# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false, reportAttributeAccessIssue=false, reportCallIssue=false, reportOperatorIssue=false
"""4-Sleeve Portfolio Simulation: 3-Sleeve Baseline vs +USDJPYm H4 Winners ($50k).

Compares on shared era (2020-01-01 .. min_end_date):
  1. Baseline 3-Sleeve: XAUUSDm H4 + USTECm H1 (Intraday Flat) + BTCUSDm H4 (Squeeze Fixed)
  2. 4-Sleeve A (Winner #1 by OOS R): + USDJPYm H4 ARCH10_LONG_ONLY_FIXED (DEMA20xEMA60)
  3. 4-Sleeve B (Two-Sided 3/3-Era Check): + USDJPYm H4 ARCH06_LONG_SHORT_BE_TRAIL_1_5 (TSMOM)

Reads ALL broker cost, proportional swap, triple-swap day, and safety ceilings from
``config/cost_models.yaml`` and ``config/validation_gates.yaml`` via ``engine.shared.cost_model``.
Writes ``data/portfolio_4sleeve_report.json``.
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from engine.shared.cost_model import (
    load_cost_model,
    load_validation_gate,
    timeframe_seconds,
)
from scripts.calibrate_xau_btc import EPOCH_2020
from scripts.falsify_usdjpy_h4 import (
    _build_arch06_signals,
    _build_arch10_signals,
    _load_3sleeve_anchor_daily,
    _load_bars,
    _simulate_signals,
)
from scripts.simulate_3sleeve_portfolio import (
    INITIAL_EQUITY_USD,
    MC_BLOCK_DAYS,
    MC_PATHS,
    MC_SEED,
    TARGET_MAX_SAFE_P95_DD_PCT,
    _block_bootstrap_mc,
    _corr_matrix,
    _load_global_ceilings,
)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "data" / "portfolio_4sleeve_report.json"
DEFAULT_COST_YAML = ROOT / "config" / "cost_models.yaml"
DEFAULT_GATES_YAML = ROOT / "config" / "validation_gates.yaml"

# Fixed reference risk allocations (% of equity per trade)
ALLOC_3S_CONSERVATIVE = {
    "XAUUSDm": 0.0018,
    "USTECm": 0.0015,
    "BTCUSDm": 0.0015,
    "USDJPYm": 0.0,
}
ALLOC_4S_CONSERVATIVE = {
    "XAUUSDm": 0.0018,
    "USTECm": 0.0015,
    "BTCUSDm": 0.0015,
    "USDJPYm": 0.0015,
}
ALLOC_4S_BALANCED = {
    "XAUUSDm": 0.0020,
    "USTECm": 0.0016,
    "BTCUSDm": 0.0016,
    "USDJPYm": 0.0016,
}
ALLOC_4S_ADJ_012_CONS = {
    "XAUUSDm": 0.0018,
    "USTECm": 0.0012,
    "BTCUSDm": 0.0015,
    "USDJPYm": 0.0015,
}
ALLOC_4S_ADJ_012_TARGET = {
    "XAUUSDm": 0.0024,
    "USTECm": 0.0012,
    "BTCUSDm": 0.0016,
    "USDJPYm": 0.0012,
}


def _evaluate_curve(
    *,
    dates: list[date],
    daily_by_sleeve: dict[str, np.ndarray],
    trades_by_sleeve: dict[str, list[tuple[int, float]]],
    risk_map: dict[str, float],
    span_years: float,
    compounding: bool,
) -> dict[str, Any]:
    daily_frac = np.zeros(len(dates), dtype=float)
    for name, arr in daily_by_sleeve.items():
        rw = risk_map.get(name, 0.0)
        if rw > 0.0:
            daily_frac += arr * rw

    eq = INITIAL_EQUITY_USD
    peak = INITIAL_EQUITY_USD
    max_dd_usd = 0.0
    max_dd_pct = 0.0
    monthly_pnl: dict[str, float] = {}
    yearly_start: dict[int, float] = {}
    yearly_end: dict[int, float] = {}
    yearly_peak: dict[int, float] = {}
    yearly_dd: dict[int, float] = {}

    for d, rf in zip(dates, daily_frac, strict=True):
        yr = d.year
        mo = d.strftime("%Y-%m")
        if yr not in yearly_start:
            yearly_start[yr] = eq
            yearly_peak[yr] = eq
            yearly_dd[yr] = 0.0
        base = eq if compounding else INITIAL_EQUITY_USD
        pnl = base * float(rf)
        eq = max(eq + pnl, 1.0)
        peak = max(peak, eq)
        dd_usd = peak - eq
        max_dd_usd = max(max_dd_usd, dd_usd)
        max_dd_pct = max(max_dd_pct, (dd_usd / peak) * 100.0 if peak > 0 else 0.0)
        monthly_pnl[mo] = monthly_pnl.get(mo, 0.0) + pnl
        yearly_peak[yr] = max(yearly_peak[yr], eq)
        yearly_dd[yr] = max(
            yearly_dd[yr], ((yearly_peak[yr] - eq) / yearly_peak[yr]) * 100.0
        )
        yearly_end[yr] = eq

    tr_w = 0.0
    tr_l = 0.0
    total_trades = 0
    for name, tr_list in trades_by_sleeve.items():
        rw = risk_map.get(name, 0.0)
        if rw <= 0.0:
            continue
        for _yr, r_val in tr_list:
            total_trades += 1
            wr = r_val * rw
            if wr > 0:
                tr_w += wr
            elif wr < 0:
                tr_l += abs(wr)

    net_usd = eq - INITIAL_EQUITY_USD
    net_pct = (net_usd / INITIAL_EQUITY_USD) * 100.0
    cagr_pct = ((eq / INITIAL_EQUITY_USD) ** (1.0 / max(span_years, 0.1)) - 1.0) * 100.0
    rec = net_usd / max_dd_usd if max_dd_usd > 1e-6 else None
    pf = tr_w / tr_l if tr_l > 1e-9 else None

    months = sorted(monthly_pnl.keys())

    def _gm(ml: list[str]) -> dict[str, Any]:
        g = sum(1 for m in ml if monthly_pnl.get(m, 0.0) > 0.0)
        tot = len(ml)
        return {
            "green_months": g,
            "total_months": tot,
            "pct_green": round(g / tot * 100.0, 2) if tot else 0.0,
        }

    m25_all = [m for m in months if m >= "2025-01"]
    m25_22 = [m for m in m25_all if m <= "2026-10"]
    yearly = {}
    for yr in sorted(yearly_start.keys()):
        ym = [m for m in months if m.startswith(f"{yr}-")]
        yg = sum(1 for m in ym if monthly_pnl[m] > 0.0)
        y_net = yearly_end[yr] - yearly_start[yr]
        y_base = yearly_start[yr] if compounding else INITIAL_EQUITY_USD
        yearly[str(yr)] = {
            "net_pct": round((y_net / max(y_base, 1.0)) * 100.0, 2),
            "net_usd": round(y_net, 2),
            "max_dd_pct": round(yearly_dd[yr], 2),
            "green_months": yg,
            "total_months": len(ym),
        }

    mc = _block_bootstrap_mc(daily_frac, compounding=compounding)
    return {
        "mode": "COMPOUNDING" if compounding else "FLAT",
        "risk_pct": {k: round(v * 100.0, 3) for k, v in risk_map.items()},
        "total_trades": total_trades,
        "trades_per_week": round(total_trades / max(span_years * 52.0, 1.0), 2),
        "final_equity_usd": round(eq, 2),
        "net_profit_pct": round(net_pct, 2),
        "cagr_pct": round(cagr_pct, 2),
        "profit_factor_trade": round(pf, 3) if pf is not None else None,
        "max_empirical_dd_pct": round(max_dd_pct, 2),
        "recovery_factor": round(rec, 2) if rec is not None else None,
        "mc_p95_max_dd_pct": mc["p95_max_dd_pct"],
        "mc_p99_daily_loss_pct": mc["p99_daily_loss_pct"],
        "mc_median_net_pct": mc["median_net_pct"],
        "green_months_all": _gm(months),
        "green_months_2025_2026_22m": _gm(m25_22),
        "green_months_2025_2026_24m": _gm(m25_all),
        "yearly": yearly,
    }


def _search_4s_max_safe(
    *,
    daily_by_sleeve: dict[str, np.ndarray],
    span_years: float,
    max_risk: float,
    max_daily_loss_pct: float,
) -> dict[str, float]:
    """Deterministic exact argmax CAGR with MC p95 DD < 5.5% (descending-CAGR early stop)."""
    hi = min(0.0032, max_risk)
    grid = [round(v, 4) for v in np.arange(0.0012, hi + 1e-9, 0.0004)]
    dx = daily_by_sleeve["XAUUSDm"]
    dn = daily_by_sleeve["USTECm"]
    db = daily_by_sleeve["BTCUSDm"]
    dj = daily_by_sleeve["USDJPYm"]

    candidates: list[tuple[float, dict[str, float], np.ndarray]] = []
    for rx in grid:
        for rn in (0.0012, 0.0014, 0.0016, 0.0018):
            for rb in (0.0012, 0.0014, 0.0016, 0.0018):
                for rj in (0.0012, 0.0014, 0.0016, 0.0018, 0.0020):
                    if max(rx, rn, rb, rj) > max_risk:
                        continue
                    df = dx * rx + dn * rn + db * rb + dj * rj
                    eq = float(np.prod(np.maximum(1.0 + df, 1e-6)))
                    cagr = (eq ** (1.0 / max(span_years, 0.1)) - 1.0) * 100.0
                    candidates.append(
                        (
                            cagr,
                            {"XAUUSDm": rx, "USTECm": rn, "BTCUSDm": rb, "USDJPYm": rj},
                            df,
                        )
                    )
    candidates.sort(key=lambda item: item[0], reverse=True)
    for _cagr, alloc, df in candidates:
        mc = _block_bootstrap_mc(df, compounding=True)
        if (
            mc["p95_max_dd_pct"] < TARGET_MAX_SAFE_P95_DD_PCT
            and mc["p99_daily_loss_pct"] < max_daily_loss_pct
        ):
            return alloc
    return ALLOC_4S_CONSERVATIVE


def _load_3sleeve_trade_tuples(root: Path) -> dict[str, list[tuple[int, float]]]:
    """Load (year, net_1x_swap_r) tuples for XAU/NAS/BTC from shared simulator."""
    from scripts.calibrate_eur_nas import precompute_asset_bars
    from scripts.calibrate_xau_btc import precompute_bars
    from scripts.research_btcusd_alpha import precompute_btc_bars
    from scripts.simulate_3sleeve_portfolio import _simulate_sleeve
    from scripts.walkforward_long_horizon import RATES_CSV, _load_rate_regime_series

    cost_yaml = root / DEFAULT_COST_YAML
    rate_events = (
        _load_rate_regime_series()
        if (root / RATES_CSV).exists() or RATES_CSV.exists()
        else []
    )
    xm = load_cost_model("XAUUSDm", config_path=cost_yaml)
    nm = load_cost_model("USTECm", config_path=cost_yaml)
    bm = load_cost_model("BTCUSDm", config_path=cost_yaml)

    xb = precompute_bars(
        pd.read_parquet(root / "data/historical/xauusdm_2015_2026_h4.parquet"),
        lookbacks=(16,),
        is_24_7=xm.is_24_7,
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
    shared_end = min(int(xb.epochs[-1]), int(nb.epochs[-1]), int(bb.epochs[-1]))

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
        model=xm,
        bar_seconds=timeframe_seconds(xm.execution_profile.atr_trailing_timeframe),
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
        model=nm,
        hard_intraday_flat=True,
        bar_seconds=timeframe_seconds(nm.execution_profile.atr_trailing_timeframe),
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
        model=bm,
        bar_seconds=timeframe_seconds(bm.execution_profile.atr_trailing_timeframe),
        min_entry_epoch=EPOCH_2020,
        max_epoch=shared_end,
    )

    return {
        "XAUUSDm": [(t.year, t.net_1x_swap_r) for t in xt],
        "USTECm": [(t.year, t.net_1x_swap_r) for t in nt],
        "BTCUSDm": [(t.year, t.net_1x_swap_r) for t in bt],
    }


def run_4sleeve(root: Path = ROOT) -> dict[str, Any]:
    cost_yaml = root / DEFAULT_COST_YAML
    gates_yaml = root / DEFAULT_GATES_YAML
    ceilings = _load_global_ceilings(cost_yaml)
    gate_spec = load_validation_gate("PORTFOLIO_SLEEVE_GATE", config_path=gates_yaml)

    dates, anchor_daily = _load_3sleeve_anchor_daily(root)
    base_trades = _load_3sleeve_trade_tuples(root)
    span_years = (dates[-1] - dates[0]).days / 365.25
    didx = {d.isoformat(): i for i, d in enumerate(dates)}

    jpy_model = load_cost_model("USDJPYm", config_path=cost_yaml)
    jpy_bars = _load_bars(root / "data/historical/usdjpym_2016_2026_h4.parquet")
    max_ep = int(
        (
            datetime(
                dates[-1].year, dates[-1].month, dates[-1].day, 23, 59, 59, tzinfo=UTC
            )
        ).timestamp()
    )

    # Candidate A winner #1: ARCH10_LONG_ONLY_FIXED
    sig_a = _build_arch10_signals(jpy_bars, fast=20, slow=60, long_only=True)
    tr_a = _simulate_signals(
        jpy_bars,
        sig_a,
        sl_mult=2.0,
        rr_target=2.5,
        exit_mode="FIXED",
        max_hold=42,
        model=jpy_model,
        min_epoch=EPOCH_2020,
        max_epoch=max_ep,
    )

    # Candidate B two-sided 3/3-era runner-up: ARCH06_LONG_SHORT_BE_TRAIL_1_5
    sig_b = _build_arch06_signals(
        jpy_bars, mom_lb=120, z_thresh=0.5, vol_pct_floor=0.25, long_only=False
    )
    tr_b = _simulate_signals(
        jpy_bars,
        sig_b,
        sl_mult=2.5,
        rr_target=3.0,
        exit_mode="BE_TRAIL_1_5",
        max_hold=48,
        model=jpy_model,
        min_epoch=EPOCH_2020,
        max_epoch=max_ep,
    )

    def _to_daily(trs: list[dict[str, Any]]) -> np.ndarray:
        arr = np.zeros(len(dates), dtype=float)
        for t in trs:
            idx = didx.get(t["exit_date"])
            if idx is not None:
                arr[idx] += float(t["net_1x_swap_r"])
        return arr

    # Baseline 3-sleeve
    base_daily = {**anchor_daily, "USDJPYm": np.zeros(len(dates), dtype=float)}
    base_tr_map = {**base_trades, "USDJPYm": []}
    baseline_3s = {
        "conservative": {
            "compounding": _evaluate_curve(
                dates=dates,
                daily_by_sleeve=base_daily,
                trades_by_sleeve=base_tr_map,
                risk_map=ALLOC_3S_CONSERVATIVE,
                span_years=span_years,
                compounding=True,
            ),
            "flat": _evaluate_curve(
                dates=dates,
                daily_by_sleeve=base_daily,
                trades_by_sleeve=base_tr_map,
                risk_map=ALLOC_3S_CONSERVATIVE,
                span_years=span_years,
                compounding=False,
            ),
        }
    }

    configs_4s: dict[str, Any] = {}
    for label, jpy_trs in (
        ("4S_ARCH10_LONG_ONLY_FIXED", tr_a),
        ("4S_ARCH06_LONG_SHORT_BE_TRAIL_1_5", tr_b),
    ):
        d_map = {**anchor_daily, "USDJPYm": _to_daily(jpy_trs)}
        t_map = {
            **base_trades,
            "USDJPYm": [(int(t["year"]), float(t["net_1x_swap_r"])) for t in jpy_trs],
        }
        cols = ["XAUUSDm", "USTECm", "BTCUSDm", "USDJPYm"]
        mat = np.column_stack([d_map[c] for c in cols])
        corr = _corr_matrix(cols, mat)
        max_off_diag = 0.0
        if corr["values"]:
            for i in range(len(cols)):
                for j in range(i + 1, len(cols)):
                    max_off_diag = max(max_off_diag, abs(float(corr["values"][i][j])))

        opt_alloc = _search_4s_max_safe(
            daily_by_sleeve=d_map,
            span_years=span_years,
            max_risk=ceilings["risk_per_trade_pct_max"],
            max_daily_loss_pct=ceilings["max_daily_loss_pct_max"] * 100.0,
        )
        profile_specs: list[tuple[str, dict[str, float]]] = [
            ("conservative", ALLOC_4S_CONSERVATIVE),
            ("balanced", ALLOC_4S_BALANCED),
            ("target_max_safe", opt_alloc),
        ]
        if label == "4S_ARCH06_LONG_SHORT_BE_TRAIL_1_5":
            profile_specs.extend(
                [
                    ("adjusted_012_cons", ALLOC_4S_ADJ_012_CONS),
                    ("adjusted_012_target", ALLOC_4S_ADJ_012_TARGET),
                ]
            )
        profs: dict[str, Any] = {}
        for pname, alloc in profile_specs:
            profs[pname] = {
                "compounding": _evaluate_curve(
                    dates=dates,
                    daily_by_sleeve=d_map,
                    trades_by_sleeve=t_map,
                    risk_map=alloc,
                    span_years=span_years,
                    compounding=True,
                ),
                "flat": _evaluate_curve(
                    dates=dates,
                    daily_by_sleeve=d_map,
                    trades_by_sleeve=t_map,
                    risk_map=alloc,
                    span_years=span_years,
                    compounding=False,
                ),
            }
        configs_4s[label] = {
            "usdjpy_trades_oos": len(jpy_trs),
            "strategy_corr_daily_all": corr,
            "max_abs_pairwise_corr": round(max_off_diag, 4),
            "corr_gate_pass": max_off_diag < gate_spec.max_daily_corr,
            "profiles": profs,
        }

    return {
        "meta": {
            "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generator": "scripts/simulate_4sleeve_portfolio.py",
            "era_start_utc": dates[0].isoformat(),
            "era_end_utc": dates[-1].isoformat(),
            "span_years": round(span_years, 3),
            "mc_params": {
                "paths": MC_PATHS,
                "block_days": MC_BLOCK_DAYS,
                "seed": MC_SEED,
                "target_p95_dd_pct": TARGET_MAX_SAFE_P95_DD_PCT,
            },
            "caveat": "All USDJPYm H4 variants had random-sign bootstrap CI95 spanning 0.0 on 130-166 OOS trades; interpret uplift conservatively.",
        },
        "baseline_3sleeve": baseline_3s,
        "portfolios_4sleeve": configs_4s,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare 3-sleeve vs 4-sleeve portfolio."
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)

    report = run_4sleeve(args.root.resolve())
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    from scripts.lab_history import record_and_rebuild_lab

    record_and_rebuild_lab(
        root=args.root.resolve(),
        script_name="scripts/simulate_4sleeve_portfolio.py",
        strategy_id="PORTFOLIO_4SLEEVE",
        broker_venue="exness",
        report=report,
        source_artifact=str(args.out),
        cost_config="config/cost_models.yaml",
    )

    b = report["baseline_3sleeve"]["conservative"]["compounding"]
    print(
        f"BASE 3S CONS [COMP] : tr/wk={b['trades_per_week']} | CAGR={b['cagr_pct']}% | Net={b['net_profit_pct']}% | PF={b['profit_factor_trade']} | Rec={b['recovery_factor']} | EmpDD={b['max_empirical_dd_pct']}% | p95DD={b['mc_p95_max_dd_pct']}% | G84={b['green_months_all']['pct_green']}% G22={b['green_months_2025_2026_22m']['pct_green']}%"
    )
    for label, cfg in report["portfolios_4sleeve"].items():
        print(
            f"=== {label} (n_jpy={cfg['usdjpy_trades_oos']}, max_corr={cfg['max_abs_pairwise_corr']}, pass={cfg['corr_gate_pass']}) ==="
        )
        for pname in cfg["profiles"]:
            for mode in ("compounding", "flat"):
                m = cfg["profiles"][pname][mode]
                print(
                    f"  {pname:19s} [{mode:11s}] {list(m['risk_pct'].values())}: "
                    f"tr/wk={m['trades_per_week']} | CAGR={m['cagr_pct']}% | Net={m['net_profit_pct']}% | "
                    f"PF={m['profit_factor_trade']} | Rec={m['recovery_factor']} | EmpDD={m['max_empirical_dd_pct']}% | "
                    f"p95DD={m['mc_p95_max_dd_pct']}% | G84={m['green_months_all']['pct_green']}% G22={m['green_months_2025_2026_22m']['pct_green']}% G24={m['green_months_2025_2026_24m']['pct_green']}%"
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
