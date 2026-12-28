# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false, reportAttributeAccessIssue=false, reportCallIssue=false, reportOperatorIssue=false
"""Compare 4-Sleeve Portfolio (`4S_ARCH06_LONG_SHORT_BE_TRAIL_1_5`) under Exness vs FTMO 50K specs.

Fail-closed & zero-dummy:
  - If any required field in ``config/cost_models_ftmo_50k.yaml`` is still
    ``NEEDS_FTMO_PROBE`` (or missing), reports the exact checklist and returns status
    ``NEEDS_FTMO_PROBE`` without fabricating any comparison numbers.
  - Once populated from a live FTMO MT5 trial probe, runs identical bar-by-bar 2020-2026
    simulations for BOTH Exness and FTMO cost/commission/swap models and verifies:
      * MC block-bootstrap ``p95 DD < 6.0%``
      * ``p99 daily loss < 2.0%``
    for both ``MaxSafe (0.24/0.16/0.16/0.12%)`` and ``Conservative (0.18/0.15/0.15/0.15%)``.
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd
import yaml

from engine.shared.cost_model import (
    ExecutionProfile,
    InstrumentCostModel,
    load_cost_model,
)
from scripts.calibrate_eur_nas import precompute_asset_bars
from scripts.calibrate_xau_btc import EPOCH_2020, precompute_bars
from scripts.falsify_usdjpy_h4 import (
    _build_arch06_signals,
    _load_bars,
    _simulate_signals,
)
from scripts.research_btcusd_alpha import precompute_btc_bars
from scripts.simulate_3sleeve_portfolio import _simulate_sleeve
from scripts.simulate_4sleeve_portfolio import _evaluate_curve
from scripts.walkforward_long_horizon import RATES_CSV, _load_rate_regime_series

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EXNESS_YAML = ROOT / "config" / "cost_models.yaml"
DEFAULT_FTMO_YAML = ROOT / "config" / "cost_models_ftmo_50k.yaml"
DEFAULT_OUT = ROOT / "data" / "exness_vs_ftmo_4sleeve_report.json"

REQUIRED_INST_KEYS: tuple[str, ...] = (
    "ftmo_symbol",
    "tick_size",
    "contract_size",
    "is_24_7",
    "spread_bps",
    "commission_bps_rt",
    "slippage_bps",
    "swap_long_bps_per_night",
    "swap_short_bps_per_night",
    "swap_triple_day",
)
FTMO_TO_EXNESS_SYMBOL: dict[str, str] = {
    "XAUUSD": "XAUUSDm",
    "NAS100": "USTECm",
    "BTCUSD": "BTCUSDm",
    "USDJPY": "USDJPYm",
}

ALLOC_CONSERVATIVE = {"XAUUSDm": 0.0018, "USTECm": 0.0015, "BTCUSDm": 0.0015, "USDJPYm": 0.0015}
ALLOC_MAX_SAFE = {"XAUUSDm": 0.0024, "USTECm": 0.0016, "BTCUSDm": 0.0016, "USDJPYm": 0.0012}


def audit_ftmo_config_completeness(ftmo_yaml: Path) -> tuple[bool, list[str], dict[str, Any]]:
    """Return ``(is_complete, missing_fields, parsed_doc)`` without guessing any values."""
    if not ftmo_yaml.is_file():
        return False, [f"MISSING_FILE:{ftmo_yaml}"], {}
    raw: Any = yaml.safe_load(ftmo_yaml.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return False, [f"INVALID_YAML:{ftmo_yaml}"], {}
    doc = cast(dict[str, Any], raw)
    missing: list[str] = []

    rules_raw = doc.get("challenge_rules_50k")
    if isinstance(rules_raw, dict):
        rules = cast(dict[str, Any], rules_raw)
        for rk in ("news_trading_rule", "weekend_holding_rule", "rollover_daily_break_utc"):
            val = rules.get(rk)
            if val is None or str(val).strip().upper() == "NEEDS_FTMO_PROBE":
                missing.append(f"challenge_rules_50k.{rk}")
    else:
        missing.append("challenge_rules_50k")

    inst_raw = doc.get("instruments")
    if not isinstance(inst_raw, dict):
        missing.append("instruments")
        return False, missing, doc
    inst_map = cast(dict[str, Any], inst_raw)
    for ftmo_key in FTMO_TO_EXNESS_SYMBOL:
        blk_raw = inst_map.get(ftmo_key)
        if not isinstance(blk_raw, dict):
            missing.append(f"instruments.{ftmo_key}")
            continue
        blk = cast(dict[str, Any], blk_raw)
        for field in REQUIRED_INST_KEYS:
            val = blk.get(field)
            if val is None or str(val).strip().upper() == "NEEDS_FTMO_PROBE":
                missing.append(f"instruments.{ftmo_key}.{field}")

    return len(missing) == 0, missing, doc


def _build_ftmo_cost_models(doc: dict[str, Any], exness_yaml: Path) -> dict[str, InstrumentCostModel]:
    """Build InstrumentCostModel map using FTMO spread+commission+slippage+swap & Exness execution profiles."""
    inst_map = cast(dict[str, Any], doc["instruments"])
    models: dict[str, InstrumentCostModel] = {}
    for ftmo_key, ex_sym in FTMO_TO_EXNESS_SYMBOL.items():
        blk = cast(dict[str, Any], inst_map[ftmo_key])
        ex_m = load_cost_model(ex_sym, config_path=exness_yaml)
        # Fold round-trip commission bps into slippage_bps so total_roundtrip_bps = spread + slippage + comm
        eff_slip = float(blk["slippage_bps"]) + float(blk["commission_bps_rt"])
        triple_day = int(blk["swap_triple_day"])
        if not (1 <= triple_day <= 7):
            raise ValueError(f"Invalid swap_triple_day={triple_day} for FTMO {ftmo_key}")
        exec_prof: ExecutionProfile = ex_m.execution_profile
        models[ex_sym] = InstrumentCostModel(
            symbol=str(blk["ftmo_symbol"]),
            instrument_id=ftmo_key,
            asset_class=ex_m.asset_class,
            tick_size=float(blk["tick_size"]),
            contract_size=float(blk["contract_size"]),
            is_24_7=bool(blk["is_24_7"]),
            spread_bps=float(blk["spread_bps"]),
            slippage_bps=eff_slip,
            swap_long_bps_per_night=float(blk["swap_long_bps_per_night"]),
            swap_short_bps_per_night=float(blk["swap_short_bps_per_night"]),
            swap_triple_day=triple_day,
            execution_profile=exec_prof,
        )
    return models


def _simulate_4sleeve_with_models(
    root: Path,
    models: dict[str, InstrumentCostModel],
) -> dict[str, Any]:
    rate_events = _load_rate_regime_series() if (root / RATES_CSV).exists() or RATES_CSV.exists() else []
    xb = precompute_bars(pd.read_parquet(root / "data/historical/xauusdm_2015_2026_h4.parquet"), lookbacks=(16,), is_24_7=models["XAUUSDm"].is_24_7, rate_events=rate_events)
    nb = precompute_asset_bars(pd.read_parquet(root / "data/historical/ustecm_2016_2026_h1.parquet"), dc_periods=(20,), ema_periods=(20,), rate_events=rate_events)
    bb = precompute_btc_bars(pd.read_parquet(root / "data/historical/btcusdt_binance_2017_2026_h4.parquet"), dc_periods=(16,), ema_periods=(20,))
    jb = _load_bars(root / "data/historical/usdjpym_2016_2026_h4.parquet")

    shared_end = min(int(xb.epochs[-1]), int(nb.epochs[-1]), int(bb.epochs[-1]), int(jb.epochs[-1]))
    d0 = datetime.fromtimestamp(EPOCH_2020, tz=UTC).date()
    d1 = datetime.fromtimestamp(shared_end, tz=UTC).date()
    from datetime import timedelta

    dates = [d0 + timedelta(days=k) for k in range((d1 - d0).days + 1)]
    didx = {d.isoformat(): i for i, d in enumerate(dates)}
    span_years = (shared_end - EPOCH_2020) / (365.25 * 86400.0)

    x_up, x_lo = xb.donchian[16]
    xs = np.zeros(len(xb.c), dtype=int)
    for i in range(140, len(xb.c)):
        if np.isfinite(x_up[i]) and xb.c[i] > x_up[i]:
            xs[i] = 1
        elif np.isfinite(x_lo[i]) and xb.c[i] < x_lo[i]:
            xs[i] = -1
    xt = _simulate_sleeve(sleeve_name="XAUUSDm", o=xb.o, h=xb.h, l=xb.l, c=xb.c, atr=xb.atr, epochs=xb.epochs, signals=xs, sl_mult=2.25, rr_target=3.0, exit_mode="BE_TRAIL_1_5", max_hold=48, model=models["XAUUSDm"], bar_seconds=14400, min_entry_epoch=EPOCH_2020, max_epoch=shared_end)

    n_up, n_lo = nb.donchian[20]
    ns = np.zeros(len(nb.c), dtype=int)
    for i in range(140, len(nb.c)):
        if 13 <= int(nb.hours[i]) <= 20 and math.isfinite(nb.adx[i]) and float(nb.adx[i]) >= 18.0:
            if np.isfinite(n_up[i]) and nb.c[i] > n_up[i]:
                ns[i] = 1
            elif np.isfinite(n_lo[i]) and nb.c[i] < n_lo[i]:
                ns[i] = -1
    nt = _simulate_sleeve(sleeve_name="USTECm", o=nb.o, h=nb.h, l=nb.l, c=nb.c, atr=nb.atr, epochs=nb.epochs, signals=ns, sl_mult=2.25, rr_target=2.5, exit_mode="BE_TRAIL_1_5", max_hold=36, model=models["USTECm"], hard_intraday_flat=True, bar_seconds=3600, min_entry_epoch=EPOCH_2020, max_epoch=shared_end)

    b_up, b_lo = bb.donchian[16]
    b_e20 = bb.emas[20]
    bs = np.zeros(len(bb.c), dtype=int)
    for i in range(140, len(bb.c)):
        if float(bb.hurst[i]) > 0.50 and bool(np.nanmin(bb.atr_pct_rank[i - 6 : i + 1]) <= 0.35):
            if np.isfinite(b_up[i]) and bb.c[i] > b_up[i] and float(b_e20[i]) > float(bb.ema_slow[i]):
                bs[i] = 1
            elif np.isfinite(b_lo[i]) and bb.c[i] < b_lo[i] and float(b_e20[i]) < float(bb.ema_slow[i]):
                bs[i] = -1
    bt = _simulate_sleeve(sleeve_name="BTCUSDm", o=bb.o, h=bb.h, l=bb.l, c=bb.c, atr=bb.atr, epochs=bb.epochs, signals=bs, sl_mult=2.0, rr_target=3.0, exit_mode="FIXED", max_hold=36, model=models["BTCUSDm"], bar_seconds=14400, min_entry_epoch=EPOCH_2020, max_epoch=shared_end)

    js = _build_arch06_signals(jb, mom_lb=120, z_thresh=0.5, vol_pct_floor=0.25, long_only=False)
    jt = _simulate_signals(jb, js, sl_mult=2.5, rr_target=3.0, exit_mode="BE_TRAIL_1_5", max_hold=48, model=models["USDJPYm"], min_epoch=EPOCH_2020, max_epoch=shared_end)

    daily: dict[str, np.ndarray] = {k: np.zeros(len(dates), dtype=float) for k in ("XAUUSDm", "USTECm", "BTCUSDm", "USDJPYm")}
    tr_map: dict[str, list[tuple[int, float]]] = {k: [] for k in daily}
    for name, trs in (("XAUUSDm", xt), ("USTECm", nt), ("BTCUSDm", bt)):
        for t in trs:
            idx = didx.get(t.exit_date.isoformat())
            if idx is not None:
                daily[name][idx] += t.net_1x_swap_r
            tr_map[name].append((t.year, t.net_1x_swap_r))
    for t in jt:
        idx = didx.get(t["exit_date"])
        if idx is not None:
            daily["USDJPYm"][idx] += float(t["net_1x_swap_r"])
        tr_map["USDJPYm"].append((int(t["year"]), float(t["net_1x_swap_r"])))

    out_profs: dict[str, Any] = {}
    for pname, alloc in (("conservative", ALLOC_CONSERVATIVE), ("max_safe", ALLOC_MAX_SAFE)):
        comp = _evaluate_curve(dates=dates, daily_by_sleeve=daily, trades_by_sleeve=tr_map, risk_map=alloc, span_years=span_years, compounding=True)
        out_profs[pname] = {
            **comp,
            "pass_p95_dd_lt_6": comp["mc_p95_max_dd_pct"] < 6.0,
            "pass_daily_loss_lt_2": comp["mc_p99_daily_loss_pct"] < 2.0,
        }
    return out_profs


def run_comparison(
    *,
    root: Path = ROOT,
    exness_yaml: Path = DEFAULT_EXNESS_YAML,
    ftmo_yaml: Path = DEFAULT_FTMO_YAML,
) -> dict[str, Any]:
    complete, missing, ftmo_doc = audit_ftmo_config_completeness(ftmo_yaml)
    if not complete:
        return {
            "meta": {
                "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "generator": "scripts/compare_exness_vs_ftmo_4sleeve.py",
                "exness_yaml": str(exness_yaml),
                "ftmo_yaml": str(ftmo_yaml),
            },
            "status": "NEEDS_FTMO_PROBE",
            "missing_fields_count": len(missing),
            "missing_fields": missing,
            "message": "FTMO 50K specs incomplete; refusing to fabricate comparison numbers.",
        }

    ex_models = {sym: load_cost_model(sym, config_path=exness_yaml) for sym in ("XAUUSDm", "USTECm", "BTCUSDm", "USDJPYm")}
    ft_models = _build_ftmo_cost_models(ftmo_doc, exness_yaml)
    ex_res = _simulate_4sleeve_with_models(root, ex_models)
    ft_res = _simulate_4sleeve_with_models(root, ft_models)
    all_pass = all(
        ft_res[p]["pass_p95_dd_lt_6"] and ft_res[p]["pass_daily_loss_lt_2"]
        for p in ("conservative", "max_safe")
    )
    return {
        "meta": {
            "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generator": "scripts/compare_exness_vs_ftmo_4sleeve.py",
            "exness_yaml": str(exness_yaml),
            "ftmo_yaml": str(ftmo_yaml),
        },
        "status": "FTMO_READY_PASS" if all_pass else "FTMO_GUARDRAIL_BREACH",
        "exness": ex_res,
        "ftmo_50k": ft_res,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare 4-sleeve Exness vs FTMO 50K specs.")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--exness-yaml", type=Path, default=DEFAULT_EXNESS_YAML)
    parser.add_argument("--ftmo-yaml", type=Path, default=DEFAULT_FTMO_YAML)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)

    res = run_comparison(root=args.root.resolve(), exness_yaml=args.exness_yaml, ftmo_yaml=args.ftmo_yaml)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(res, indent=2, allow_nan=False), encoding="utf-8")

    print(f"STATUS={res['status']}")
    if res["status"] == "NEEDS_FTMO_PROBE":
        print(f"MISSING_FIELDS={res['missing_fields_count']} (first 5: {res['missing_fields'][:5]})")
        return 0
    for pname in ("conservative", "max_safe"):
        e = res["exness"][pname]
        f = res["ftmo_50k"][pname]
        print(
            f"  {pname:12s} | Exness: CAGR={e['cagr_pct']}% Rec={e['recovery_factor']} p95DD={e['mc_p95_max_dd_pct']}% "
            f"| FTMO: CAGR={f['cagr_pct']}% Rec={f['recovery_factor']} p95DD={f['mc_p95_max_dd_pct']}% "
            f"p99Day={f['mc_p99_daily_loss_pct']}% pass={f['pass_p95_dd_lt_6'] and f['pass_daily_loss_lt_2']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
