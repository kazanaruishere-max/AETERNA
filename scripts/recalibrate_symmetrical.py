# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false
"""Honest symmetrical re-calibration for XAUUSDm H4, USTECm H1, and BTCUSDm H4.

Reads ALL cost, proportional swap, triple-swap day, and gate thresholds strictly from
``config/cost_models.yaml`` and ``config/validation_gates.yaml`` via ``engine.shared.cost_model``.
Eliminates:
  * fixed-point swap 10-year distortion (uses proportional swap_bps_per_night)
  * weekend triple-swap double-count (uses business-day rollover count)
  * fixed cost_px asymmetry across asset classes

Writes ``data/clean_recalibration_xau_nas_btc.json`` without modifying any strategy/DB files.
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from engine.shared.cost_model import (
    ConfigurationError,
    InstrumentCostModel,
    compute_symmetrical_cost_r,
    count_business_rollovers,
    is_at_or_after_intraday_flat_open,
    is_intraday_flat_bar_close,
    load_cost_model,
    timeframe_seconds,
)
from scripts.audit_swap_xau_nas import block_mc_dd_50k
from scripts.calibrate_eur_nas import precompute_asset_bars
from scripts.calibrate_xau_btc import EPOCH_2020, EPOCH_2024, precompute_bars
from scripts.falsifier_gate import evaluate_falsifier_gate
from scripts.research_btcusd_alpha import precompute_btc_bars
from scripts.walkforward_long_horizon import RATES_CSV, _load_rate_regime_series

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "data" / "clean_recalibration_xau_nas_btc.json"


def _r4(val: float | None) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return round(float(val), 4)


def _era(epoch_s: int) -> str:
    if epoch_s < EPOCH_2020:
        return "PRE_2020"
    if epoch_s < EPOCH_2024:
        return "DEV_2020_2023"
    return "RECENCY_2024_2026"


def _utc_session(hour: int) -> str:
    if 0 <= hour < 7:
        return "ASIA_00_06"
    if 7 <= hour < 13:
        return "LONDON_07_12"
    if 13 <= hour < 21:
        return "NY_13_20"
    return "LATE_21_23"


def _stats(vals: list[float]) -> dict[str, Any]:
    if not vals:
        return {"n": 0, "mean_r": None, "sum_r": 0.0, "pf": None, "win_rate_pct": None}
    wins = sum(v for v in vals if v > 0)
    losses = abs(sum(v for v in vals if v < 0))
    return {
        "n": len(vals),
        "mean_r": _r4(float(np.mean(vals))),
        "sum_r": round(float(sum(vals)), 3),
        "pf": round(wins / losses, 3) if losses > 0 else None,
        "win_rate_pct": round(sum(1 for v in vals if v > 0) / len(vals) * 100.0, 2),
    }


def _simulate_trades(
    *,
    o: np.ndarray,
    h: np.ndarray,
    l: np.ndarray,
    c: np.ndarray,
    atr: np.ndarray,
    epochs: np.ndarray,
    signals: np.ndarray,
    sl_mult: float,
    rr_target: float,
    exit_mode: str,
    max_hold: int,
    model: InstrumentCostModel,
    hard_intraday_flat: bool = False,
) -> list[dict[str, Any]]:
    n_bars = len(c)
    next_free = 0
    trail_mult = (
        1.5
        if exit_mode == "BE_TRAIL_1_5"
        else (2.0 if exit_mode == "BE_TRAIL_2_0" else 0.0)
    )
    flat_sched = model.execution_profile.intraday_flat
    bar_seconds = timeframe_seconds(model.execution_profile.atr_trailing_timeframe)
    if hard_intraday_flat and flat_sched is None:
        raise ConfigurationError(
            f"hard_intraday_flat=True requires execution_profile.intraday_flat in SSOT config for {model.symbol}"
        )
    trades: list[dict[str, Any]] = []
    for i in range(n_bars - max_hold - 1):
        if i < next_free:
            continue
        sig = int(signals[i])
        if sig == 0:
            continue
        atr_v = float(atr[i])
        if not math.isfinite(atr_v) or atr_v <= 0:
            continue
        entry = float(o[i + 1])
        entry_ep = int(epochs[i + 1])
        if (
            hard_intraday_flat
            and flat_sched is not None
            and (
                is_at_or_after_intraday_flat_open(entry_ep, flat_sched)
                or is_intraday_flat_bar_close(entry_ep, bar_seconds, flat_sched)
            )
        ):
            continue
        sl_d = sl_mult * atr_v
        tp_d = rr_target * sl_d
        stop_px = entry - sig * sl_d
        tp_px = entry + sig * tp_d
        peak_px = entry
        raw_r = 0.0
        exit_k = min(n_bars - 1, i + max_hold)
        exit_reason = "MAX_HOLD"
        entry_date = datetime.fromtimestamp(entry_ep, tz=UTC).date()
        for k in range(i + 1, min(n_bars, i + 1 + max_hold)):
            hk, lk = float(h[k]), float(l[k])
            ep_k = int(epochs[k])
            dt_k = datetime.fromtimestamp(ep_k, tz=UTC)
            if hard_intraday_flat and dt_k.date() > entry_date:
                raw_r = (sig * (float(o[k]) - entry)) / sl_d
                exit_k, exit_reason = k, "INTRADAY_FLAT_GAP"
                break
            # Conservative intrabar stop-before-target
            if sig == 1:
                if lk <= stop_px:
                    raw_r = (stop_px - entry) / sl_d
                    exit_k, exit_reason = k, "SL_OR_TRAIL"
                    break
                if hk >= tp_px:
                    raw_r = rr_target
                    exit_k, exit_reason = k, "TP"
                    break
                if trail_mult > 0.0:
                    peak_px = max(peak_px, hk)
                    if (peak_px - entry) >= sl_d and math.isfinite(atr[k]):
                        stop_px = max(
                            stop_px, max(entry, peak_px - trail_mult * float(atr[k]))
                        )
            else:
                if hk >= stop_px:
                    raw_r = (entry - stop_px) / sl_d
                    exit_k, exit_reason = k, "SL_OR_TRAIL"
                    break
                if lk <= tp_px:
                    raw_r = rr_target
                    exit_k, exit_reason = k, "TP"
                    break
                if trail_mult > 0.0:
                    peak_px = min(peak_px, lk)
                    if (entry - peak_px) >= sl_d and math.isfinite(atr[k]):
                        stop_px = min(
                            stop_px, min(entry, peak_px + trail_mult * float(atr[k]))
                        )
            if (
                hard_intraday_flat
                and flat_sched is not None
                and is_intraday_flat_bar_close(ep_k, bar_seconds, flat_sched)
            ):
                raw_r = (sig * (float(c[k]) - entry)) / sl_d
                exit_k, exit_reason = k, "INTRADAY_FLAT"
                break
        if exit_reason == "MAX_HOLD":
            raw_r = (sig * (float(c[exit_k]) - entry)) / sl_d

        exit_ep = int(epochs[exit_k])
        c1_r, swap_r, tot1_r = compute_symmetrical_cost_r(
            entry_px=entry,
            sl_dist=sl_d,
            entry_epoch=entry_ep,
            exit_epoch=exit_ep,
            direction=sig,
            model=model,
            cost_mult=1.0,
        )
        c3_r, _, tot3_r = compute_symmetrical_cost_r(
            entry_px=entry,
            sl_dist=sl_d,
            entry_epoch=entry_ep,
            exit_epoch=exit_ep,
            direction=sig,
            model=model,
            cost_mult=3.0,
        )
        units = count_business_rollovers(
            entry_ep, exit_ep, model.triple_python_weekday, is_24_7=model.is_24_7
        )
        dt_entry = datetime.fromtimestamp(entry_ep, tz=UTC)
        trades.append(
            {
                "year": dt_entry.year,
                "entry_weekday": dt_entry.weekday(),
                "era": _era(entry_ep),
                "session": _utc_session(dt_entry.hour),
                "side": "LONG" if sig == 1 else "SHORT",
                "exit_reason": exit_reason,
                "swap_units": units,
                "raw_r": raw_r,
                "spread_slip_1x_r": c1_r,
                "spread_slip_3x_r": c3_r,
                "swap_r": swap_r,
                "net_1x_noswap": raw_r - c1_r,
                "net_3x_noswap": raw_r - c3_r,
                "net_1x_swap": raw_r - tot1_r,
                "net_3x_swap": raw_r - tot3_r,
            }
        )
        next_free = exit_k + 1
    return trades


def _summarize(
    trades: list[dict[str, Any]],
    *,
    span_years: float,
    risk_levels: tuple[float, ...],
) -> dict[str, Any]:
    def _grp(key: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name in sorted({str(t[key]) for t in trades}):
            sub = [t for t in trades if str(t[key]) == name]
            out[name] = {
                "noswap_1x": _stats([r["net_1x_noswap"] for r in sub]),
                "swap_1x": _stats([r["net_1x_swap"] for r in sub]),
                "swap_3x": _stats([r["net_3x_swap"] for r in sub]),
                "mean_swap_r": _r4(float(np.mean([r["swap_r"] for r in sub]))),
            }
        return out

    arr_1x = np.asarray([t["net_1x_swap"] for t in trades], dtype=float)
    arr_3x = np.asarray([t["net_3x_swap"] for t in trades], dtype=float)
    yrs = np.asarray([t["year"] for t in trades], dtype=int)
    oos_mask = np.asarray([t["era"] != "PRE_2020" for t in trades], dtype=bool)
    arr_oos = arr_1x[oos_mask]
    arr_oos_3x = arr_3x[oos_mask]
    yrs_oos = yrs[oos_mask]
    oos_span = max(0.1, float(len({int(y) for y in yrs_oos}))) if len(yrs_oos) else 0.1

    return {
        "n_trades": len(trades),
        "trades_per_year": round(len(trades) / max(span_years, 0.1), 1),
        "trades_per_week": round(len(trades) / max(span_years * 52.0, 1.0), 2),
        "total_swap_units": int(sum(t["swap_units"] for t in trades)),
        "nonzero_swap_trades": int(sum(1 for t in trades if t["swap_units"] > 0)),
        "friday_swap_trades": int(
            sum(
                1 for t in trades if t["swap_units"] > 0 and t.get("entry_weekday") == 4
            )
        ),
        "mean_swap_r": _r4(float(np.mean([t["swap_r"] for t in trades])))
        if trades
        else None,
        "before_swap_1x": _stats([t["net_1x_noswap"] for t in trades]),
        "before_swap_3x": _stats([t["net_3x_noswap"] for t in trades]),
        "after_swap_1x": _stats([t["net_1x_swap"] for t in trades]),
        "after_swap_3x": _stats([t["net_3x_swap"] for t in trades]),
        "by_era": _grp("era"),
        "by_side": _grp("side"),
        "by_session": _grp("session"),
        "year_2025": _stats([t["net_1x_swap"] for t in trades if t["year"] == 2025]),
        "year_2025_noswap": _stats(
            [t["net_1x_noswap"] for t in trades if t["year"] == 2025]
        ),
        "gates_full_after_swap": {
            "STANDALONE_GATE": evaluate_falsifier_gate(
                arr_1x,
                yrs,
                mode="STANDALONE_GATE",
                net_3x_r=arr_3x,
                span_years=span_years,
            ),
            "PORTFOLIO_SLEEVE_GATE": evaluate_falsifier_gate(
                arr_1x,
                yrs,
                mode="PORTFOLIO_SLEEVE_GATE",
                net_3x_r=arr_3x,
                span_years=span_years,
            ),
        },
        "gates_oos_2020_2026_after_swap": {
            "STANDALONE_GATE": evaluate_falsifier_gate(
                arr_oos,
                yrs_oos,
                mode="STANDALONE_GATE",
                net_3x_r=arr_oos_3x,
                span_years=oos_span,
            ),
            "PORTFOLIO_SLEEVE_GATE": evaluate_falsifier_gate(
                arr_oos,
                yrs_oos,
                mode="PORTFOLIO_SLEEVE_GATE",
                net_3x_r=arr_oos_3x,
                span_years=oos_span,
            ),
        },
        "mc_50k_after_swap_1x": {
            f"{rp * 100:.2f}%": block_mc_dd_50k(
                [t["net_1x_swap"] for t in trades], risk_pct=rp
            )
            for rp in risk_levels
        },
    }


def _span_years(epochs: np.ndarray) -> float:
    return max(0.1, (int(epochs[-1]) - int(epochs[0])) / (365.25 * 86400.0))


def run_recalibration(root: Path) -> dict[str, Any]:
    rate_events = (
        _load_rate_regime_series()
        if (root / RATES_CSV).exists() or RATES_CSV.exists()
        else []
    )

    # 1. XAUUSDm H4 (DC16, SL2.25, RR3.0, BE_TRAIL_1_5, MH48)
    xau_model = load_cost_model("XAUUSDm", config_path=root / "config/cost_models.yaml")
    df_xau = pd.read_parquet(root / "data/historical/xauusdm_2015_2026_h4.parquet")
    xbars = precompute_bars(
        df_xau, lookbacks=(16,), is_24_7=False, rate_events=rate_events
    )
    x_up, x_lo = xbars.donchian[16]
    x_sig = np.zeros(len(xbars.c), dtype=int)
    for i in range(140, len(xbars.c)):
        if np.isfinite(x_up[i]) and xbars.c[i] > x_up[i]:
            x_sig[i] = 1
        elif np.isfinite(x_lo[i]) and xbars.c[i] < x_lo[i]:
            x_sig[i] = -1
    xau_tr = _simulate_trades(
        o=xbars.o,
        h=xbars.h,
        l=xbars.l,
        c=xbars.c,
        atr=xbars.atr,
        epochs=xbars.epochs,
        signals=x_sig,
        sl_mult=2.25,
        rr_target=3.0,
        exit_mode="BE_TRAIL_1_5",
        max_hold=48,
        model=xau_model,
    )

    # 2. USTECm H1 (NAS_H1_DONCHIAN_NY_V1: LB20, SL2.25, RR2.5, BE_TRAIL_1_5, MH36, 13-20 UTC, ADX>=18)
    nas_model = load_cost_model("USTECm", config_path=root / "config/cost_models.yaml")
    df_nas = pd.read_parquet(root / "data/historical/ustecm_2016_2026_h1.parquet")
    nbars = precompute_asset_bars(
        df_nas, dc_periods=(20,), ema_periods=(20,), rate_events=rate_events
    )
    n_up, n_lo = nbars.donchian[20]
    n_sig = np.zeros(len(nbars.c), dtype=int)
    for i in range(140, len(nbars.c)):
        if (
            13 <= int(nbars.hours[i]) <= 20
            and math.isfinite(nbars.adx[i])
            and float(nbars.adx[i]) >= 18.0
        ):
            if np.isfinite(n_up[i]) and nbars.c[i] > n_up[i]:
                n_sig[i] = 1
            elif np.isfinite(n_lo[i]) and nbars.c[i] < n_lo[i]:
                n_sig[i] = -1
    nas_overnight = _simulate_trades(
        o=nbars.o,
        h=nbars.h,
        l=nbars.l,
        c=nbars.c,
        atr=nbars.atr,
        epochs=nbars.epochs,
        signals=n_sig,
        sl_mult=2.25,
        rr_target=2.5,
        exit_mode="BE_TRAIL_1_5",
        max_hold=36,
        model=nas_model,
        hard_intraday_flat=False,
    )
    nas_intraday = _simulate_trades(
        o=nbars.o,
        h=nbars.h,
        l=nbars.l,
        c=nbars.c,
        atr=nbars.atr,
        epochs=nbars.epochs,
        signals=n_sig,
        sl_mult=2.25,
        rr_target=2.5,
        exit_mode="BE_TRAIL_1_5",
        max_hold=36,
        model=nas_model,
        hard_intraday_flat=True,
    )

    # 3. BTCUSDm H4 (BTC_SQUEEZE_EXPANSION_V1: LB16, SL2.0, RR3.0, FIXED, HURST>0.50, MH36)
    btc_model = load_cost_model("BTCUSDm", config_path=root / "config/cost_models.yaml")
    df_btc = pd.read_parquet(
        root / "data/historical/btcusdt_binance_2017_2026_h4.parquet"
    )
    bbars = precompute_btc_bars(df_btc, dc_periods=(16,), ema_periods=(20,))
    b_up, b_lo = bbars.donchian[16]
    b_ema20 = bbars.emas[20]
    b_sig = np.zeros(len(bbars.c), dtype=int)
    for i in range(140, len(bbars.c)):
        if float(bbars.hurst[i]) > 0.50 and bool(
            np.nanmin(bbars.atr_pct_rank[i - 6 : i + 1]) <= 0.35
        ):
            if (
                np.isfinite(b_up[i])
                and bbars.c[i] > b_up[i]
                and float(b_ema20[i]) > float(bbars.ema_slow[i])
            ):
                b_sig[i] = 1
            elif (
                np.isfinite(b_lo[i])
                and bbars.c[i] < b_lo[i]
                and float(b_ema20[i]) < float(bbars.ema_slow[i])
            ):
                b_sig[i] = -1
    btc_tr = _simulate_trades(
        o=bbars.o,
        h=bbars.h,
        l=bbars.l,
        c=bbars.c,
        atr=bbars.atr,
        epochs=bbars.epochs,
        signals=b_sig,
        sl_mult=2.0,
        rr_target=3.0,
        exit_mode="FIXED",
        max_hold=36,
        model=btc_model,
    )

    return {
        "meta": {
            "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generator": "scripts/recalibrate_symmetrical.py",
            "cost_ssot": "config/cost_models.yaml",
            "gates_ssot": "config/validation_gates.yaml",
            "swap_mode": "proportional_bps_business_day_rollover",
        },
        "XAUUSDm": {
            "cost_model": {
                "rt_bps": xau_model.total_roundtrip_bps,
                "swap_long_bps_per_night": xau_model.swap_long_bps_per_night,
                "swap_triple_day": xau_model.swap_triple_day,
                "is_24_7": xau_model.is_24_7,
            },
            "result": _summarize(
                xau_tr,
                span_years=_span_years(xbars.epochs),
                risk_levels=(0.0025, 0.0018),
            ),
        },
        "USTECm": {
            "cost_model": {
                "rt_bps": nas_model.total_roundtrip_bps,
                "swap_long_bps_per_night": nas_model.swap_long_bps_per_night,
                "swap_triple_day": nas_model.swap_triple_day,
                "is_24_7": nas_model.is_24_7,
            },
            "overnight_allowed": _summarize(
                nas_overnight,
                span_years=_span_years(nbars.epochs),
                risk_levels=(0.0015, 0.0020),
            ),
            "hard_intraday_flat": _summarize(
                nas_intraday,
                span_years=_span_years(nbars.epochs),
                risk_levels=(0.0015, 0.0020),
            ),
        },
        "BTCUSDm": {
            "cost_model": {
                "rt_bps": btc_model.total_roundtrip_bps,
                "swap_long_bps_per_night": btc_model.swap_long_bps_per_night,
                "swap_triple_day": btc_model.swap_triple_day,
                "is_24_7": btc_model.is_24_7,
            },
            "squeeze_fixed": _summarize(
                btc_tr,
                span_years=_span_years(bbars.epochs),
                risk_levels=(0.0015, 0.0025),
            ),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Symmetrical proportional-swap re-calibration."
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    report = run_recalibration(args.root.resolve())
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    from scripts.lab_history import record_and_rebuild_lab

    record_and_rebuild_lab(
        root=args.root.resolve(),
        script_name="scripts/recalibrate_symmetrical.py",
        strategy_id="CLEAN_RECAL_XAU_NAS_BTC",
        broker_venue="exness",
        report=report,
        source_artifact=str(args.out),
        cost_config="config/cost_models.yaml",
    )

    x = report["XAUUSDm"]["result"]
    no = report["USTECm"]["overnight_allowed"]
    ni = report["USTECm"]["hard_intraday_flat"]
    b = report["BTCUSDm"]["squeeze_fixed"]
    print(
        f"XAUUSDm H4: n={x['n_trades']} ({x['trades_per_week']}/wk) | before1x={x['before_swap_1x']['mean_r']}R | after1x={x['after_swap_1x']['mean_r']}R after3x={x['after_swap_3x']['mean_r']}R | swap={x['mean_swap_r']}R | p95DD(0.25%)={x['mc_50k_after_swap_1x']['0.25%']['p95_max_dd_pct']}% p95DD(0.18%)={x['mc_50k_after_swap_1x']['0.18%']['p95_max_dd_pct']}%"
    )
    print(
        f"USTECm H1 OVERNIGHT: n={no['n_trades']} ({no['trades_per_week']}/wk) | after1x={no['after_swap_1x']['mean_r']}R after3x={no['after_swap_3x']['mean_r']}R | swap={no['mean_swap_r']}R | p95DD(0.15%)={no['mc_50k_after_swap_1x']['0.15%']['p95_max_dd_pct']}%"
    )
    print(
        f"USTECm H1 INTRADAY : n={ni['n_trades']} ({ni['trades_per_week']}/wk) | after1x={ni['after_swap_1x']['mean_r']}R after3x={ni['after_swap_3x']['mean_r']}R | swap={ni['mean_swap_r']}R | p95DD(0.15%)={ni['mc_50k_after_swap_1x']['0.15%']['p95_max_dd_pct']}%"
    )
    print(
        f"BTCUSDm H4 SQUEEZE : n={b['n_trades']} ({b['trades_per_week']}/wk) | after1x={b['after_swap_1x']['mean_r']}R after3x={b['after_swap_3x']['mean_r']}R | swap={b['mean_swap_r']}R | sleeve={b['gates_oos_2020_2026_after_swap']['PORTFOLIO_SLEEVE_GATE']['verdict']} | p95DD(0.15%)={b['mc_50k_after_swap_1x']['0.15%']['p95_max_dd_pct']}% p95DD(0.25%)={b['mc_50k_after_swap_1x']['0.25%']['p95_max_dd_pct']}%"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
