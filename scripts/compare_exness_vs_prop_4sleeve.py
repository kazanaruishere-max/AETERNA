# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false, reportAttributeAccessIssue=false, reportCallIssue=false, reportOperatorIssue=false
"""Compare 4-Sleeve Portfolio (`4S_ARCH06_LONG_SHORT_BE_TRAIL_1_5`) under Exness vs Prop 50K specs.

Fail-closed & zero-dummy:
  - Supports ``config/cost_models_fundingpips_50k.yaml`` (default) and ``cost_models_ftmo_50k.yaml``.
  - If any required field is still ``NEEDS_PROP_PROBE``, ``NEEDS_FTMO_PROBE``, or
    ``NEEDS_MANUAL_VERIFY`` (or missing), reports the exact checklist and returns status
    ``NEEDS_PROP_PROBE`` without fabricating any comparison numbers.
  - Once populated from a live prop MT5 trial probe + contract verification, runs identical
    bar-by-bar 2020-2026 simulations for BOTH Exness and Prop cost/commission/swap models and
    checks ``MC p95 DD < 6.0%`` and ``p99 daily loss < 2.0%``.
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd
import yaml

from engine.runtime.loop_a import trading_day_start_utc
from engine.shared.cost_model import (
    ExecutionProfile,
    InstrumentCostModel,
    load_cost_model,
    parse_execution_profile,
    timeframe_seconds,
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
from scripts.simulate_4sleeve_portfolio import (
    ALLOC_4S_ADJ_012_CONS,
    ALLOC_4S_ADJ_012_TARGET,
    _evaluate_curve,
)
from scripts.walkforward_long_horizon import RATES_CSV, _load_rate_regime_series

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EXNESS_YAML = ROOT / "config" / "cost_models.yaml"
DEFAULT_PROP_YAML = ROOT / "config" / "cost_models_fundingpips_50k.yaml"
DEFAULT_OUT = ROOT / "data" / "exness_vs_fundingpips_4sleeve_report.json"

PENDING_SENTINELS: frozenset[str] = frozenset(
    {"NEEDS_PROP_PROBE", "NEEDS_FTMO_PROBE", "NEEDS_MANUAL_VERIFY"}
)
REQUIRED_INST_KEYS: tuple[str, ...] = (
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
PROP_TO_EXNESS_SYMBOL: dict[str, str] = {
    "XAUUSD": "XAUUSDm",
    "NAS100": "USTECm",
    "BTCUSD": "BTCUSDm",
    "USDJPY": "USDJPYm",
}


def _is_pending(val: Any) -> bool:
    return val is None or str(val).strip().upper() in PENDING_SENTINELS


def _extract_broker_symbol(blk: dict[str, Any]) -> Any:
    if "broker_symbol" in blk:
        return blk.get("broker_symbol")
    return blk.get("ftmo_symbol")


def audit_prop_config_completeness(
    prop_yaml: Path,
) -> tuple[bool, list[str], dict[str, Any]]:
    """Return ``(is_complete, missing_fields, parsed_doc)`` without guessing any values."""
    if not prop_yaml.is_file():
        return False, [f"MISSING_FILE:{prop_yaml}"], {}
    raw: Any = yaml.safe_load(prop_yaml.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return False, [f"INVALID_YAML:{prop_yaml}"], {}
    doc = cast(dict[str, Any], raw)
    missing: list[str] = []

    rules_raw = doc.get("challenge_rules_50k")
    if isinstance(rules_raw, dict):
        rules = cast(dict[str, Any], rules_raw)
        for rk in (
            "ea_allowed_rule",
            "news_trading_rule",
            "weekend_holding_rule",
            "rollover_daily_break_utc",
        ):
            if (rk in rules and _is_pending(rules.get(rk))) or (
                rk != "ea_allowed_rule" and rk not in rules
            ):
                missing.append(f"challenge_rules_50k.{rk}")
    else:
        missing.append("challenge_rules_50k")

    inst_raw = doc.get("instruments")
    if not isinstance(inst_raw, dict):
        missing.append("instruments")
        return False, missing, doc
    inst_map = cast(dict[str, Any], inst_raw)
    for prop_key in PROP_TO_EXNESS_SYMBOL:
        blk_raw = inst_map.get(prop_key)
        if not isinstance(blk_raw, dict):
            missing.append(f"instruments.{prop_key}")
            continue
        blk = cast(dict[str, Any], blk_raw)
        if _is_pending(_extract_broker_symbol(blk)):
            missing.append(f"instruments.{prop_key}.broker_symbol")
        for field in REQUIRED_INST_KEYS:
            if _is_pending(blk.get(field)):
                missing.append(f"instruments.{prop_key}.{field}")

    return len(missing) == 0, missing, doc


def _build_prop_cost_models(
    doc: dict[str, Any],
    exness_yaml: Path,
    *,
    btc_commission_override_bps: float | None = None,
) -> dict[str, InstrumentCostModel]:
    """Build InstrumentCostModel map folding commission_bps_rt into round-trip cost."""
    inst_map = cast(dict[str, Any], doc["instruments"])
    models: dict[str, InstrumentCostModel] = {}
    for prop_key, ex_sym in PROP_TO_EXNESS_SYMBOL.items():
        blk = cast(dict[str, Any], inst_map[prop_key])
        ex_m = load_cost_model(ex_sym, config_path=exness_yaml)
        comm_bps = (
            float(btc_commission_override_bps)
            if (prop_key == "BTCUSD" and btc_commission_override_bps is not None)
            else float(blk["commission_bps_rt"])
        )
        eff_slip = float(blk["slippage_bps"]) + comm_bps
        triple_day = int(blk["swap_triple_day"])
        if not (1 <= triple_day <= 7):
            raise ValueError(
                f"Invalid swap_triple_day={triple_day} for prop {prop_key}"
            )
        exec_prof: ExecutionProfile = ex_m.execution_profile
        prop_prof_raw = blk.get("execution_profile")
        if isinstance(prop_prof_raw, dict):
            exec_prof = parse_execution_profile(
                cast(dict[str, Any], prop_prof_raw),
                f"instruments.{prop_key}.execution_profile",
            )
        models[ex_sym] = InstrumentCostModel(
            symbol=str(_extract_broker_symbol(blk)),
            instrument_id=prop_key,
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


def compute_fundingpips_daily_loss_stats(
    trade_events: list[tuple[int, float]],
    *,
    initial_equity_usd: float = 50_000.0,
    opening_equity_by_day: dict[str, float] | None = None,
    min_intraday_equity_by_day: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Audit FundingPips daily loss using max(opening_balance, opening_equity) per NY 17:00 day.

    ``trade_events`` is a list of ``(exit_epoch_utc, realized_pnl_usd)``.
    When ``opening_equity_by_day`` / ``min_intraday_equity_by_day`` are omitted, reports
    ``intraday_floating_status = UNAVAILABLE_TRADE_CLOSE_ONLY`` honestly without fabricating
    an intraday floating curve.
    """
    pnl_by_day: dict[str, float] = {}
    for exit_epoch, pnl_usd in sorted(trade_events, key=lambda x: x[0]):
        dt_utc = datetime.fromtimestamp(exit_epoch, tz=UTC)
        day_key = trading_day_start_utc(dt_utc).strftime("%Y-%m-%d")
        pnl_by_day[day_key] = pnl_by_day.get(day_key, 0.0) + float(pnl_usd)

    balance = float(initial_equity_usd)
    worst_loss_pct = 0.0
    worst_day: str | None = None
    worst_base_usd = balance
    worst_open_bal = balance
    worst_open_eq = balance
    daily_losses_pct: list[float] = []
    has_floating = bool(opening_equity_by_day) or bool(min_intraday_equity_by_day)

    for day_key in sorted(pnl_by_day.keys()):
        open_bal = balance
        open_eq = (
            float(opening_equity_by_day[day_key])
            if (opening_equity_by_day is not None and day_key in opening_equity_by_day)
            else open_bal
        )
        daily_base = max(open_bal, open_eq)
        end_bal = open_bal + pnl_by_day[day_key]
        low_eq = (
            min(
                end_bal,
                float(min_intraday_equity_by_day[day_key]),
            )
            if (
                min_intraday_equity_by_day is not None
                and day_key in min_intraday_equity_by_day
            )
            else end_bal
        )
        loss_usd = max(0.0, daily_base - low_eq)
        loss_pct = (loss_usd / daily_base) * 100.0 if daily_base > 0.0 else 0.0
        daily_losses_pct.append(loss_pct)
        if loss_pct >= worst_loss_pct:
            worst_loss_pct = loss_pct
            worst_day = day_key
            worst_base_usd = daily_base
            worst_open_bal = open_bal
            worst_open_eq = open_eq
        balance = end_bal

    p99 = float(np.percentile(daily_losses_pct, 99)) if daily_losses_pct else 0.0
    return {
        "basis_formula": "max(opening_balance, opening_equity)",
        "reset_boundary": "17:00 America/New_York (22:00 UTC EST / 21:00 UTC EDT)",
        "intraday_floating_status": (
            "PROVIDED" if has_floating else "UNAVAILABLE_TRADE_CLOSE_ONLY"
        ),
        "n_trading_days_with_exits": len(daily_losses_pct),
        "p99_daily_loss_active_days_pct": round(p99, 4),
        "worst_daily_loss_pct": round(worst_loss_pct, 4),
        "worst_day": worst_day,
        "worst_day_open_balance_usd": round(worst_open_bal, 2),
        "worst_day_open_equity_usd": round(worst_open_eq, 2),
        "worst_day_daily_base_usd": round(worst_base_usd, 2),
    }


def _simulate_4sleeve_with_models(
    root: Path,
    models: dict[str, InstrumentCostModel],
) -> dict[str, Any]:
    rate_events = (
        _load_rate_regime_series()
        if (root / RATES_CSV).exists() or RATES_CSV.exists()
        else []
    )
    xb = precompute_bars(
        pd.read_parquet(root / "data/historical/xauusdm_2015_2026_h4.parquet"),
        lookbacks=(16,),
        is_24_7=models["XAUUSDm"].is_24_7,
        rate_events=rate_events,
    )
    nb = precompute_asset_bars(
        pd.read_parquet(root / "data/historical/ustecm_2016_2026_h1.parquet"),
        dc_periods=(20,),
        ema_periods=(20,),
        rate_events=rate_events,
    )
    bb = precompute_btc_bars(
        pd.read_parquet(root / "data/historical/btcusdt_binance_2017_2026_h4.parquet"),
        dc_periods=(16,),
        ema_periods=(20,),
    )
    jb = _load_bars(root / "data/historical/usdjpym_2016_2026_h4.parquet")

    shared_end = min(
        int(xb.epochs[-1]),
        int(nb.epochs[-1]),
        int(bb.epochs[-1]),
        int(jb.epochs[-1]),
    )
    d0 = datetime.fromtimestamp(EPOCH_2020, tz=UTC).date()
    d1 = datetime.fromtimestamp(shared_end, tz=UTC).date()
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
    xt = _simulate_sleeve(
        sleeve_name="XAUUSDm",
        o=xb.o,
        h=xb.h,
        l=xb.l,
        c=xb.c,
        atr=xb.atr,
        epochs=xb.epochs,
        signals=xs,
        sl_mult=2.25,
        rr_target=3.0,
        exit_mode="BE_TRAIL_1_5",
        max_hold=48,
        model=models["XAUUSDm"],
        bar_seconds=timeframe_seconds(
            models["XAUUSDm"].execution_profile.atr_trailing_timeframe
        ),
        min_entry_epoch=EPOCH_2020,
        max_epoch=shared_end,
    )

    n_up, n_lo = nb.donchian[20]
    ns = np.zeros(len(nb.c), dtype=int)
    for i in range(140, len(nb.c)):
        if (
            13 <= int(nb.hours[i]) <= 20
            and math.isfinite(nb.adx[i])
            and float(nb.adx[i]) >= 18.0
        ):
            if np.isfinite(n_up[i]) and nb.c[i] > n_up[i]:
                ns[i] = 1
            elif np.isfinite(n_lo[i]) and nb.c[i] < n_lo[i]:
                ns[i] = -1
    nt = _simulate_sleeve(
        sleeve_name="USTECm",
        o=nb.o,
        h=nb.h,
        l=nb.l,
        c=nb.c,
        atr=nb.atr,
        epochs=nb.epochs,
        signals=ns,
        sl_mult=2.25,
        rr_target=2.5,
        exit_mode="BE_TRAIL_1_5",
        max_hold=36,
        model=models["USTECm"],
        hard_intraday_flat=True,
        bar_seconds=timeframe_seconds(
            models["USTECm"].execution_profile.atr_trailing_timeframe
        ),
        min_entry_epoch=EPOCH_2020,
        max_epoch=shared_end,
    )

    b_up, b_lo = bb.donchian[16]
    b_e20 = bb.emas[20]
    bs = np.zeros(len(bb.c), dtype=int)
    for i in range(140, len(bb.c)):
        if float(bb.hurst[i]) > 0.50 and bool(
            np.nanmin(bb.atr_pct_rank[i - 6 : i + 1]) <= 0.35
        ):
            if (
                np.isfinite(b_up[i])
                and bb.c[i] > b_up[i]
                and float(b_e20[i]) > float(bb.ema_slow[i])
            ):
                bs[i] = 1
            elif (
                np.isfinite(b_lo[i])
                and bb.c[i] < b_lo[i]
                and float(b_e20[i]) < float(bb.ema_slow[i])
            ):
                bs[i] = -1
    bt = _simulate_sleeve(
        sleeve_name="BTCUSDm",
        o=bb.o,
        h=bb.h,
        l=bb.l,
        c=bb.c,
        atr=bb.atr,
        epochs=bb.epochs,
        signals=bs,
        sl_mult=2.0,
        rr_target=3.0,
        exit_mode="FIXED",
        max_hold=36,
        model=models["BTCUSDm"],
        bar_seconds=timeframe_seconds(
            models["BTCUSDm"].execution_profile.atr_trailing_timeframe
        ),
        min_entry_epoch=EPOCH_2020,
        max_epoch=shared_end,
    )

    js = _build_arch06_signals(
        jb, mom_lb=120, z_thresh=0.5, vol_pct_floor=0.25, long_only=False
    )
    jt = _simulate_signals(
        jb,
        js,
        sl_mult=2.5,
        rr_target=3.0,
        exit_mode="BE_TRAIL_1_5",
        max_hold=48,
        model=models["USDJPYm"],
        min_epoch=EPOCH_2020,
        max_epoch=shared_end,
    )

    daily: dict[str, np.ndarray] = {
        k: np.zeros(len(dates), dtype=float)
        for k in ("XAUUSDm", "USTECm", "BTCUSDm", "USDJPYm")
    }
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

    out_sleeves: dict[str, Any] = {}
    for name, trs_list in (
        ("XAUUSDm", [t.net_1x_swap_r for t in xt]),
        ("USTECm", [t.net_1x_swap_r for t in nt]),
        ("BTCUSDm", [t.net_1x_swap_r for t in bt]),
        ("USDJPYm", [float(t["net_1x_swap_r"]) for t in jt]),
    ):
        sw_list = (
            [t.swap_r for t in xt]
            if name == "XAUUSDm"
            else (
                [t.swap_r for t in nt]
                if name == "USTECm"
                else (
                    [t.swap_r for t in bt]
                    if name == "BTCUSDm"
                    else [float(t["swap_r"]) for t in jt]
                )
            )
        )
        wins = sum(r for r in trs_list if r > 0.0)
        losses = abs(sum(r for r in trs_list if r < 0.0))
        out_sleeves[name] = {
            "symbol": models[name].symbol,
            "rt_bps": round(models[name].total_roundtrip_bps, 4),
            "n_trades": len(trs_list),
            "mean_swap_r": round(float(np.mean(sw_list)), 4) if sw_list else 0.0,
            "mean_net_1x_r": round(float(np.mean(trs_list)), 4) if trs_list else 0.0,
            "sum_net_1x_r": round(float(sum(trs_list)), 3) if trs_list else 0.0,
            "pf_1x": round(wins / losses, 3) if losses > 0.0 else None,
            "win_rate_pct": round(
                sum(1 for r in trs_list if r > 0.0) / len(trs_list) * 100.0, 2
            )
            if trs_list
            else 0.0,
        }

    out_profs: dict[str, Any] = {}
    for pname, alloc in (
        ("adjusted_012_cons", ALLOC_4S_ADJ_012_CONS),
        ("adjusted_012_target", ALLOC_4S_ADJ_012_TARGET),
    ):
        comp = _evaluate_curve(
            dates=dates,
            daily_by_sleeve=daily,
            trades_by_sleeve=tr_map,
            risk_map=alloc,
            span_years=span_years,
            compounding=True,
        )
        # FundingPips NY 17:00 daily-loss audit (trade-close only; honest about missing intraday floating).
        eq_tmp = 50_000.0
        trade_events: list[tuple[int, float]] = []
        raw_ev: list[tuple[int, str, float]] = []
        for s_name, trs in (("XAUUSDm", xt), ("USTECm", nt), ("BTCUSDm", bt)):
            for t in trs:
                raw_ev.append((t.exit_epoch, s_name, t.net_1x_swap_r))
        for t in jt:
            raw_ev.append((int(t["exit_epoch"]), "USDJPYm", float(t["net_1x_swap_r"])))
        for ep, s_name, net_r in sorted(raw_ev, key=lambda x: x[0]):
            pnl_usd = eq_tmp * float(net_r) * float(alloc[s_name])
            eq_tmp = max(eq_tmp + pnl_usd, 1.0)
            trade_events.append((ep, pnl_usd))
        fp_daily_audit = compute_fundingpips_daily_loss_stats(
            trade_events, initial_equity_usd=50_000.0
        )
        out_profs[pname] = {
            **comp,
            "fundingpips_daily_loss_audit": fp_daily_audit,
            "pass_p95_dd_lt_6": comp["mc_p95_max_dd_pct"] < 6.0,
            "pass_daily_loss_lt_2": comp["mc_p99_daily_loss_pct"] < 2.0,
        }
    return {"sleeves": out_sleeves, "profiles": out_profs}


def run_comparison(
    *,
    root: Path = ROOT,
    exness_yaml: Path = DEFAULT_EXNESS_YAML,
    prop_yaml: Path = DEFAULT_PROP_YAML,
    broker_id: str = "fundingpips",
) -> dict[str, Any]:
    complete, missing, prop_doc = audit_prop_config_completeness(prop_yaml)
    if not complete:
        return {
            "meta": {
                "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "generator": "scripts/compare_exness_vs_prop_4sleeve.py",
                "broker_id": broker_id,
                "exness_yaml": str(exness_yaml),
                "prop_yaml": str(prop_yaml),
            },
            "status": "NEEDS_PROP_PROBE",
            "missing_fields_count": len(missing),
            "missing_fields": missing,
            "message": "Prop 50K specs incomplete; refusing to fabricate comparison numbers.",
        }

    ex_models = {
        sym: load_cost_model(sym, config_path=exness_yaml)
        for sym in ("XAUUSDm", "USTECm", "BTCUSDm", "USDJPYm")
    }
    prop_models = _build_prop_cost_models(prop_doc, exness_yaml)
    ex_res = _simulate_4sleeve_with_models(root, ex_models)
    prop_res = _simulate_4sleeve_with_models(root, prop_models)
    all_pass = all(
        prop_res["profiles"][p]["pass_p95_dd_lt_6"]
        and prop_res["profiles"][p]["pass_daily_loss_lt_2"]
        for p in ("adjusted_012_cons", "adjusted_012_target")
    )
    out: dict[str, Any] = {
        "meta": {
            "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generator": "scripts/compare_exness_vs_prop_4sleeve.py",
            "broker_id": broker_id,
            "exness_yaml": str(exness_yaml),
            "prop_yaml": str(prop_yaml),
        },
        "status": "PROP_READY_PASS" if all_pass else "PROP_GUARDRAIL_BREACH",
        "exness": ex_res,
        "prop_50k": prop_res,
    }
    btc_blk = cast(dict[str, Any], prop_doc["instruments"]).get("BTCUSD")
    if (
        isinstance(btc_blk, dict)
        and btc_blk.get("commission_bps_rt_sensitivity") is not None
    ):
        sens_bps = float(btc_blk["commission_bps_rt_sensitivity"])
        sens_models = _build_prop_cost_models(
            prop_doc, exness_yaml, btc_commission_override_bps=sens_bps
        )
        out["prop_50k_btc_sensitivity"] = {
            "btc_commission_bps_rt": sens_bps,
            **_simulate_4sleeve_with_models(root, sens_models),
        }
    return out


def main(argv: list[str] | None = None) -> int:
    broker_defaults = {
        "fundingpips": (
            ROOT / "config" / "cost_models_fundingpips_50k.yaml",
            ROOT / "data" / "exness_vs_fundingpips_4sleeve_report.json",
        ),
        "ftmo": (
            ROOT / "config" / "cost_models_ftmo_50k.yaml",
            ROOT / "data" / "exness_vs_ftmo_4sleeve_report.json",
        ),
    }
    parser = argparse.ArgumentParser(
        description="Compare 4-sleeve portfolio under Exness vs Prop 50K specs."
    )
    parser.add_argument(
        "--broker",
        choices=sorted(broker_defaults),
        default="fundingpips",
        help="Target prop broker profile (default: fundingpips)",
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--exness-yaml", type=Path, default=DEFAULT_EXNESS_YAML)
    parser.add_argument("--prop-yaml", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    def_yaml, def_out = broker_defaults[args.broker]
    prop_yaml = args.prop_yaml if args.prop_yaml is not None else def_yaml
    out_path = args.out if args.out is not None else def_out

    res = run_comparison(
        root=args.root.resolve(),
        exness_yaml=args.exness_yaml,
        prop_yaml=prop_yaml,
        broker_id=args.broker,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(res, indent=2, allow_nan=False), encoding="utf-8")
    from scripts.lab_history import record_and_rebuild_lab

    record_and_rebuild_lab(
        root=args.root.resolve(),
        script_name="scripts/compare_exness_vs_prop_4sleeve.py",
        strategy_id="PORTFOLIO_4SLEEVE",
        broker_venue=f"{args.broker}_50k",
        report=res,
        source_artifact=str(out_path),
        cost_config=str(prop_yaml),
    )
    print(f"PROP_COMPARE broker={args.broker} status={res['status']} out={out_path}")
    if res["status"] == "NEEDS_PROP_PROBE":
        print(
            f"  missing_fields_count={res['missing_fields_count']} (first 8: {res['missing_fields'][:8]})"
        )
        return 0

    for label, blk in (
        ("EXNESS", res["exness"]),
        ("PROP_50K_BTC4", res["prop_50k"]),
        *(
            [("PROP_50K_BTC8", res["prop_50k_btc_sensitivity"])]
            if "prop_50k_btc_sensitivity" in res
            else []
        ),
    ):
        print(f"=== {label} ===")
        for sname, s in blk["sleeves"].items():
            print(
                f"  SLEEVE {sname:7s} ({s['symbol']:7s}, {s['rt_bps']:5.2f}bps): "
                f"n={s['n_trades']:4d} | mean={s['mean_net_1x_r']:+.4f}R | sum={s['sum_net_1x_r']:+7.3f}R | "
                f"PF={s['pf_1x']} | swap={s['mean_swap_r']:+.4f}R | WR={s['win_rate_pct']}%"
            )
        for pname, p in blk["profiles"].items():
            print(
                f"  {pname:19s}: CAGR={p['cagr_pct']}% | Net={p['net_profit_pct']}% | PF={p['profit_factor_trade']} | "
                f"Rec={p['recovery_factor']} | EmpDD={p['max_empirical_dd_pct']}% | p95DD={p['mc_p95_max_dd_pct']}% | "
                f"p99Day={p['mc_p99_daily_loss_pct']}% | G84={p['green_months_all']['pct_green']}%"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
