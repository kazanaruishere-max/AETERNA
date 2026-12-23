# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportAttributeAccessIssue=false, reportArgumentType=false
"""Strategy A (RESEARCH-ONLY): Session VWAP Reversion M15 on FundingPips 2-Step Standard.

Evaluates `XAUUSD` and `EURUSD` under Standard non-Swing ($5/lot RT FX/Metals) costs with:
- Session VWAP reset at 17:00 America/New_York (DST-safe) using MT5 tick_volume proxy.
- Regime ablation: `BASE` vs `+ER` (`ER_8 < 0.30`) vs `+ER+S_VWAP` (`S_VWAP < 0.20`).
- Closed-bar evaluation, next-bar open entry, pessimistic SL-first intrabar, RT cost-compensated BE.
- Hard flat 20:30 UTC (EDT) / 21:30 UTC (EST) via `America/New_York` 16:30.
- Rolling WFA (36m/6m/6m + diagnostic 18m/6m/6m) & Anchored WFA, strict embargo.
- Plateau/sensitivity (params, max_hold, min_planned_rr, session shift, cost stress).
- Daily block bootstrap MC (5,000 paths, FundingPips 2-Step P1 +8% -> reset -> P2 +5%).
- Auto-log to AETERNA Visual Diagnostic Lab via `record_and_rebuild_lab`.
"""

from __future__ import annotations

import argparse
import math
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.research_intraday_m15_common import (
    HONESTY_FLAG_NEWS,
    HONESTY_FLAG_SLIPPAGE,
    HONESTY_FLAG_TICK_VOL,
    NEW_YORK_TZ,
    ROOT,
    CostMultipliers,
    M15Dataset,
    SimResult,
    StandardSymbolSpec,
    build_lab_report_payload,
    compute_legacy_portfolio_correlation,
    compute_trade_metrics,
    determine_honest_verdict,
    evaluate_cost_sensitivity,
    json_dump_atomic,
    load_fundingpips_standard_spec,
    load_m15_dataset,
    run_fundingpips_2step_mc,
    run_walk_forward,
    simulate_intraday_trade,
    trades_to_dataframe,
)

STRATEGY_ID = "VWAP_REVERSION_M15"
STRATEGY_VERSION = "1.0.0"

DEFAULT_DATA_PATHS: dict[str, tuple[Path, ...]] = {
    "XAUUSD": (
        ROOT / "data" / "historical" / "fundingpips_xauusd_m15.parquet",
        ROOT / "data" / "historical" / "xauusdm_m15.parquet",
    ),
    "EURUSD": (
        ROOT / "data" / "historical" / "fundingpips_eurusd_m15.parquet",
        ROOT / "data" / "historical" / "eurusdm_m15.parquet",
    ),
}


@dataclass(frozen=True)
class VwapParams:
    """Deterministic parameter set for Session VWAP Reversion M15."""

    z_entry: float = 2.0
    z_reclaim: float = 1.5
    er_period: int = 8
    er_max: float = 0.30
    vwap_slope_lb: int = 4
    vwap_slope_max: float = 0.20
    sl_atr_buffer: float = 0.15
    min_planned_rr: float = 1.20
    max_hold_bars: int = 6
    be_trigger_r: float = 1.0
    max_cost_to_sl_pct: float = 10.0
    session_shift_minutes: int = 0
    use_er_filter: bool = True
    use_slope_filter: bool = True
    max_trades_per_day: int = 5


@dataclass(frozen=True)
class VwapPrecomputed:
    """Session VWAP, volume-weighted std dev, Z-score, ER, and trading-day keys."""

    session_ids: np.ndarray
    session_dates_ny: list[Any]
    vwap: np.ndarray
    vw_std: np.ndarray
    z_score: np.ndarray
    er: np.ndarray
    vwap_slope: np.ndarray
    bar_in_session: np.ndarray
    ny_minutes: np.ndarray
    hard_flat_ns: np.ndarray


def precompute_session_vwap(
    ds: M15Dataset,
    *,
    er_period: int = 8,
    vwap_slope_lb: int = 4,
    session_shift_minutes: int = 0,
) -> VwapPrecomputed:
    """Compute causal session VWAP resetting at 17:00 America/New_York (DST-safe)."""
    n = len(ds.close)
    ny_idx = ds.ts_utc.tz_convert(NEW_YORK_TZ)
    # Shift by +7h (adjusted by session_shift_minutes) so shifted 17:00 NY rolls over to next day.
    shifted = (
        ny_idx + pd.Timedelta(hours=7) - pd.Timedelta(minutes=session_shift_minutes)
    )
    ny_dates = shifted.date
    ny_mins = (ny_idx.hour * 60 + ny_idx.minute).to_numpy(dtype=np.int32)

    tp = (ds.high + ds.low + ds.close) / 3.0
    vol = np.where(ds.tick_volume > 0.0, ds.tick_volume, 1.0)

    vwap = np.full(n, np.nan, dtype=np.float64)
    vw_std = np.full(n, np.nan, dtype=np.float64)
    z_score = np.full(n, np.nan, dtype=np.float64)
    bar_in_session = np.zeros(n, dtype=np.int32)
    session_ids = np.empty(n, dtype=object)
    hard_flat_ns = np.empty(n, dtype=np.int64)

    flat_cache: dict[Any, int] = {}
    cum_v = 0.0
    cum_pv = 0.0
    cum_p2v = 0.0
    prev_day: Any = None
    sess_k = 0
    for i in range(n):
        d = ny_dates[i]
        if d != prev_day:
            cum_v = 0.0
            cum_pv = 0.0
            cum_p2v = 0.0
            sess_k = 0
            prev_day = d
        v = float(vol[i])
        p = float(tp[i])
        cum_v += v
        cum_pv += p * v
        cum_p2v += p * p * v
        sess_k += 1
        bar_in_session[i] = sess_k
        session_ids[i] = f"NY_{d}"

        if d not in flat_cache:
            # Trading day `d` ends at 16:30 NY on calendar date `d`.
            cutoff_dt = datetime(d.year, d.month, d.day, 16, 30, tzinfo=NEW_YORK_TZ)
            flat_cache[d] = int(
                (cutoff_dt + pd.Timedelta(minutes=session_shift_minutes))
                .astimezone(UTC)
                .timestamp()
                * 1e9
            )
        hard_flat_ns[i] = flat_cache[d]

        if cum_v > 0.0:
            mean_p = cum_pv / cum_v
            var_p = max(0.0, (cum_p2v / cum_v) - mean_p * mean_p)
            std_p = math.sqrt(var_p)
            vwap[i] = mean_p
            vw_std[i] = std_p
            if std_p > 1e-12:
                z_score[i] = (float(ds.close[i]) - mean_p) / std_p

    # Kaufman Efficiency Ratio ER_8 (strictly causal).
    er = np.full(n, np.nan, dtype=np.float64)
    if n > er_period:
        abs_diff = np.abs(np.diff(ds.close))
        vol_sum = (
            pd.Series(abs_diff).rolling(er_period).sum().to_numpy(dtype=np.float64)
        )
        net_chg = np.abs(ds.close[er_period:] - ds.close[:-er_period])
        denom = vol_sum[er_period - 1 :]
        with np.errstate(divide="ignore", invalid="ignore"):
            er[er_period:] = np.where(denom > 1e-12, net_chg / denom, 0.0)

    # Normalized VWAP slope: |VWAP_t - VWAP_{t-4}| / ATR_14[t] (within same session).
    vwap_slope = np.full(n, np.nan, dtype=np.float64)
    for i in range(vwap_slope_lb, n):
        if (
            bar_in_session[i] > vwap_slope_lb
            and math.isfinite(vwap[i])
            and math.isfinite(vwap[i - vwap_slope_lb])
            and math.isfinite(ds.atr14[i])
            and ds.atr14[i] > 1e-12
        ):
            vwap_slope[i] = abs(vwap[i] - vwap[i - vwap_slope_lb]) / ds.atr14[i]

    return VwapPrecomputed(
        session_ids=session_ids,
        session_dates_ny=list(ny_dates),
        vwap=vwap,
        vw_std=vw_std,
        z_score=z_score,
        er=er,
        vwap_slope=vwap_slope,
        bar_in_session=bar_in_session,
        ny_minutes=ny_mins,
        hard_flat_ns=hard_flat_ns,
    )


def simulate_vwap_reversion(
    ds: M15Dataset,
    spec: StandardSymbolSpec,
    pre: VwapPrecomputed,
    params: VwapParams,
    mults: CostMultipliers | None = None,
) -> SimResult:
    """Run causal closed-bar Session VWAP Reversion M15 simulation."""
    use_mults = mults if mults is not None else CostMultipliers()
    n = len(ds.close)
    trades = []
    diag: dict[str, int] = {
        "signals_raw": 0,
        "OVERLAP_SKIP": 0,
        "DAILY_QUOTA_SKIP": 0,
        "PAST_HARD_FLAT": 0,
        "MIN_RR_REJECT": 0,
        "COST_TO_SL_REJECT": 0,
        "INVALID_SL_TP": 0,
        "INVALID_ENTRY": 0,
        "OUT_OF_RANGE": 0,
    }
    busy_until_idx = -1
    trades_per_day: dict[str, int] = {}
    trade_seq = 0
    # Avoid entries in final 30m before shift-adjusted NY 16:30 hard flat or first 8 bars of session.
    flat_entry_limit_min = 16 * 60 + params.session_shift_minutes
    reset_min = (17 * 60 + params.session_shift_minutes) % (24 * 60)

    for i in range(max(20, params.er_period + 1), n - 1):
        # Need previous bar in the same session with valid VWAP/Z.
        if pre.bar_in_session[i] < 8 or pre.bar_in_session[i - 1] < 7:
            continue
        if pre.session_ids[i] != pre.session_ids[i - 1]:
            continue
        # Only enter before shift-adjusted 16:00 NY, leaving >=30m before hard flat.
        ny_m = int(pre.ny_minutes[i])
        if flat_entry_limit_min <= ny_m < reset_min:
            continue

        z_prev = float(pre.z_score[i - 1])
        z_curr = float(pre.z_score[i])
        atr = float(ds.atr14[i])
        vw = float(pre.vwap[i])
        if not (
            math.isfinite(z_prev)
            and math.isfinite(z_curr)
            and math.isfinite(atr)
            and atr > 0.0
            and math.isfinite(vw)
        ):
            continue

        # Regime filters (ablated independently).
        if params.use_er_filter:
            er_v = float(pre.er[i])
            if not math.isfinite(er_v) or er_v >= params.er_max:
                continue
        if params.use_slope_filter:
            slp_v = float(pre.vwap_slope[i])
            if not math.isfinite(slp_v) or slp_v >= params.vwap_slope_max:
                continue

        direction: str | None = None
        if z_prev > params.z_entry and z_curr < params.z_reclaim:
            direction = "SHORT"
        elif z_prev < -params.z_entry and z_curr > -params.z_reclaim:
            direction = "LONG"
        if direction is None:
            continue

        diag["signals_raw"] += 1
        entry_idx = i + 1
        if entry_idx <= busy_until_idx:
            diag["OVERLAP_SKIP"] += 1
            continue

        sid = str(pre.session_ids[entry_idx])
        if trades_per_day.get(sid, 0) >= params.max_trades_per_day:
            diag["DAILY_QUOTA_SKIP"] += 1
            continue

        # Ensure entry bar is in same session and before hard flat.
        if str(pre.session_ids[i]) != sid:
            diag["PAST_HARD_FLAT"] += 1
            continue

        if direction == "SHORT":
            extreme = max(float(ds.high[i - 1]), float(ds.high[i]))
            sl_price = extreme + params.sl_atr_buffer * atr
            tp_price = vw
        else:
            extreme = min(float(ds.low[i - 1]), float(ds.low[i]))
            sl_price = extreme - params.sl_atr_buffer * atr
            tp_price = vw

        trade_seq += 1
        rec, last_idx, rej = simulate_intraday_trade(
            ds=ds,
            spec=spec,
            mults=use_mults,
            strategy_id=STRATEGY_ID,
            strategy_version=STRATEGY_VERSION,
            session_id=sid,
            trade_seq=trade_seq,
            entry_idx=entry_idx,
            direction=direction,
            sl_price=sl_price,
            tp_price=tp_price,
            hard_flat_utc_ns=int(pre.hard_flat_ns[entry_idx]),
            max_hold_bars=params.max_hold_bars,
            be_trigger_r=params.be_trigger_r,
            max_cost_to_sl_pct=params.max_cost_to_sl_pct,
            min_planned_rr=params.min_planned_rr,
        )
        if rec is None:
            if rej is not None:
                diag[rej] = diag.get(rej, 0) + 1
            continue

        trades.append(rec)
        busy_until_idx = last_idx
        trades_per_day[sid] = trades_per_day.get(sid, 0) + 1

    return SimResult(trades=trades, diagnostics=diag)


def _resolve_data_path(symbol: str, override: str | None = None) -> Path:
    if override:
        return Path(override)
    for cand in DEFAULT_DATA_PATHS[symbol]:
        if cand.is_file():
            return cand
    raise FileNotFoundError(
        f"No M15 parquet found for {symbol}: {DEFAULT_DATA_PATHS[symbol]}"
    )


def _evaluate_ablation(
    ds: M15Dataset,
    spec: StandardSymbolSpec,
    pre: VwapPrecomputed,
    base_params: VwapParams,
    data_start: datetime,
    data_end: datetime,
) -> dict[str, Any]:
    configs = (
        (
            "BASE_NO_FILTER",
            replace(base_params, use_er_filter=False, use_slope_filter=False),
        ),
        ("PLUS_ER", replace(base_params, use_er_filter=True, use_slope_filter=False)),
        (
            "PLUS_ER_AND_SVWAP",
            replace(base_params, use_er_filter=True, use_slope_filter=True),
        ),
    )
    out: dict[str, Any] = {}
    fold_means: dict[str, list[float]] = {}
    for label, p in configs:
        res = simulate_vwap_reversion(ds, spec, pre, p)
        wfa = run_walk_forward(
            res.trades,
            data_start_utc=data_start,
            data_end_utc=data_end,
            is_months=18,
            oos_months=6,
            step_months=6,
            max_hold_minutes=p.max_hold_bars * 15,
        )
        fold_means[label] = [float(f["oos_mean_r"]) for f in wfa["folds"]]
        out[label] = {
            "n_trades_full": len(res.trades),
            "full_metrics": compute_trade_metrics(res.trades),
            "oos_18_6_metrics": wfa["oos_metrics"],
            "fold_means_r": fold_means[label],
            "diagnostics": res.diagnostics,
        }

    # Check whether each filter raises OOS expectancy >= +10% in >= 70% of folds.
    base_f = fold_means["BASE_NO_FILTER"]
    for label in ("PLUS_ER", "PLUS_ER_AND_SVWAP"):
        cur_f = fold_means[label]
        n_f = min(len(base_f), len(cur_f))
        if n_f == 0:
            out[label]["filter_adds_10pct_in_70pct_folds"] = False
            out[label]["fold_win_frac"] = 0.0
            continue
        wins = 0
        for b, c in zip(base_f[:n_f], cur_f[:n_f]):
            thresh = b + 0.10 * abs(b) if b != 0.0 else 0.01
            if c >= thresh:
                wins += 1
        frac = wins / n_f
        out[label]["fold_win_frac"] = round(frac, 3)
        out[label]["filter_adds_10pct_in_70pct_folds"] = bool(frac >= 0.70)
    return out


def _evaluate_plateau(
    ds: M15Dataset,
    spec: StandardSymbolSpec,
    pre: VwapPrecomputed,
    base_params: VwapParams,
    oos_start_iso: str,
    oos_end_iso: str,
) -> dict[str, Any]:
    """Perturb key parameters +/-10-25%, max_hold +/-1-2, min_rr +/-0.1-0.3, session +/-15/30/60m."""
    base_res = simulate_vwap_reversion(ds, spec, pre, base_params)
    base_oos = [t for t in base_res.trades if oos_start_iso <= t.entry_ts < oos_end_iso]
    base_m = compute_trade_metrics(base_oos)
    base_e = float(base_m["mean_net_r"])

    neighbors: list[tuple[str, VwapParams, VwapPrecomputed]] = [
        ("z_entry_-10pct", replace(base_params, z_entry=1.8), pre),
        ("z_entry_+10pct", replace(base_params, z_entry=2.2), pre),
        ("z_entry_-20pct", replace(base_params, z_entry=1.6), pre),
        ("z_entry_+25pct", replace(base_params, z_entry=2.5), pre),
        ("z_reclaim_-15pct", replace(base_params, z_reclaim=1.275), pre),
        ("z_reclaim_+15pct", replace(base_params, z_reclaim=1.725), pre),
        ("er_max_-20pct", replace(base_params, er_max=0.24), pre),
        ("er_max_+20pct", replace(base_params, er_max=0.36), pre),
        ("slope_-20pct", replace(base_params, vwap_slope_max=0.16), pre),
        ("slope_+25pct", replace(base_params, vwap_slope_max=0.25), pre),
        ("sl_buf_-20pct", replace(base_params, sl_atr_buffer=0.12), pre),
        ("sl_buf_+25pct", replace(base_params, sl_atr_buffer=0.1875), pre),
        ("max_hold_4", replace(base_params, max_hold_bars=4), pre),
        ("max_hold_5", replace(base_params, max_hold_bars=5), pre),
        ("max_hold_7", replace(base_params, max_hold_bars=7), pre),
        ("max_hold_8", replace(base_params, max_hold_bars=8), pre),
        ("min_rr_1.0", replace(base_params, min_planned_rr=1.0), pre),
        ("min_rr_1.1", replace(base_params, min_planned_rr=1.1), pre),
        ("min_rr_1.3", replace(base_params, min_planned_rr=1.3), pre),
        ("min_rr_1.5", replace(base_params, min_planned_rr=1.5), pre),
    ]

    # Session shifts +/-15/30/60 min (separate precompute for cutoff ns).
    session_shifts: dict[str, Any] = {}
    for sm in (-60, -30, -15, 15, 30, 60):
        pre_s = precompute_session_vwap(ds, session_shift_minutes=sm)
        ps = replace(base_params, session_shift_minutes=sm)
        res_s = simulate_vwap_reversion(ds, spec, pre_s, ps)
        oos_s = [t for t in res_s.trades if oos_start_iso <= t.entry_ts < oos_end_iso]
        ms = compute_trade_metrics(oos_s)
        session_shifts[f"shift_{sm:+d}m"] = {
            "n_trades": ms["n_trades"],
            "mean_net_r": ms["mean_net_r"],
            "pf": ms["profit_factor"],
        }

    rows: list[dict[str, Any]] = []
    pfs: list[float] = []
    n_list: list[int] = []
    pos_cnt = 0
    for label, p, use_pre in neighbors:
        res = simulate_vwap_reversion(ds, spec, use_pre, p)
        oos = [t for t in res.trades if oos_start_iso <= t.entry_ts < oos_end_iso]
        m = compute_trade_metrics(oos)
        if m["mean_net_r"] > 0.0:
            pos_cnt += 1
        pfs.append(float(m["profit_factor"]))
        n_list.append(int(m["n_trades"]))
        rows.append(
            {
                "label": label,
                "n_trades": m["n_trades"],
                "mean_net_r": m["mean_net_r"],
                "pf": m["profit_factor"],
            }
        )

    pos_frac = pos_cnt / len(neighbors) if neighbors else 0.0
    med_pf = float(np.median(pfs)) if pfs else 0.0
    med_n = float(np.median(n_list)) if n_list else 0.0
    med_e = float(np.median([r["mean_net_r"] for r in rows])) if rows else 0.0
    drop_ok = (med_e >= 0.75 * base_e) if base_e > 0.0 else False
    sample_ok = med_n >= 15.0
    return {
        "n_neighbors": len(neighbors),
        "positive_frac": round(pos_frac, 3),
        "median_n_trades": round(med_n, 1),
        "median_pf": round(med_pf, 3),
        "median_mean_net_r": round(med_e, 4),
        "base_mean_net_r": round(base_e, 4),
        "expectancy_drop_le_25pct": bool(drop_ok),
        "sample_size_ok_ge_15": bool(sample_ok),
        "plateau_pass_no_cost_gate": bool(
            sample_ok and pos_frac >= 0.70 and med_pf > 1.10 and drop_ok
        ),
        "neighbors": rows,
        "session_shifts": session_shifts,
    }


def run_symbol_study(
    *,
    symbol: str,
    data_path: Path,
    root: Path = ROOT,
    n_mc_paths: int = 5000,
    out_dir: Path | None = None,
) -> tuple[dict[str, Any], list[Any]]:
    spec = load_fundingpips_standard_spec(symbol, root=root)
    ds = load_m15_dataset(data_path, symbol)
    pre = precompute_session_vwap(ds)
    params = VwapParams()

    data_start = datetime.fromtimestamp(int(ds.ts_ns[0]) / 1e9, tz=UTC)
    data_end = datetime.fromtimestamp(int(ds.ts_ns[-1]) / 1e9, tz=UTC)

    base_res = simulate_vwap_reversion(ds, spec, pre, params)
    full_metrics = compute_trade_metrics(base_res.trades)

    # Save unified trade log CSV.
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        trades_to_dataframe(base_res.trades).to_csv(
            out_dir / f"{STRATEGY_ID.lower()}_{symbol.lower()}_trades.csv", index=False
        )

    wfa_36 = run_walk_forward(
        base_res.trades,
        data_start_utc=data_start,
        data_end_utc=data_end,
        is_months=36,
        oos_months=6,
        step_months=6,
        max_hold_minutes=params.max_hold_bars * 15,
    )
    wfa_18 = run_walk_forward(
        base_res.trades,
        data_start_utc=data_start,
        data_end_utc=data_end,
        is_months=18,
        oos_months=6,
        step_months=6,
        max_hold_minutes=params.max_hold_bars * 15,
    )
    wfa_anch = run_walk_forward(
        base_res.trades,
        data_start_utc=data_start,
        data_end_utc=data_end,
        is_months=18,
        oos_months=6,
        step_months=6,
        max_hold_minutes=params.max_hold_bars * 15,
        anchored=True,
    )

    # Use exact diagnostic 18m/6m OOS window [oos_start_iso, oos_end_iso) across stress, plateau, and MC.
    oos_start_iso = (
        wfa_18["folds"][0]["oos_start"] + "T00:00:00Z"
        if wfa_18["folds"]
        else data_start.strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    oos_end_iso = (
        wfa_18["folds"][-1]["oos_end"] + "T00:00:00Z"
        if wfa_18["folds"]
        else data_end.strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    oos_trades = wfa_18["oos_trades"]

    cost_sens = evaluate_cost_sensitivity(
        lambda m: simulate_vwap_reversion(ds, spec, pre, params, mults=m),
        base_oos_trades=oos_trades,
        oos_start_iso=oos_start_iso,
        oos_end_iso=oos_end_iso,
    )
    plateau = _evaluate_plateau(ds, spec, pre, params, oos_start_iso, oos_end_iso)
    ablation = _evaluate_ablation(ds, spec, pre, params, data_start, data_end)
    corr = compute_legacy_portfolio_correlation(
        {f"{STRATEGY_ID}_{symbol}": base_res.trades}, root=root
    )
    mc = run_fundingpips_2step_mc(
        oos_trades if len(oos_trades) >= 20 else base_res.trades,
        data_start_utc=datetime.fromisoformat(oos_start_iso)
        if len(oos_trades) >= 20
        else data_start,
        data_end_utc=datetime.fromisoformat(oos_end_iso)
        if len(oos_trades) >= 20
        else data_end,
        n_paths=n_mc_paths,
        seed=42,
    )

    cost_1_5x_pos = float(cost_sens["combined_1_5x"]["mean_net_r"]) > 0.0
    plateau_pass = bool(plateau["plateau_pass_no_cost_gate"] and cost_1_5x_pos)
    r020 = (mc.get("by_risk") or {}).get("risk_0.20pct") or {}
    c5 = (r020.get("caps") or {}).get("daily_5pct") or {}
    verdict, reasons = determine_honest_verdict(
        oos_metrics=wfa_18["oos_metrics"],
        plateau_pass=plateau_pass,
        cost_1_5x_positive=cost_1_5x_pos,
        wfa_positive_folds=wfa_18["positive_folds"],
        wfa_total_folds=wfa_18["n_folds"],
        mc_p95_dd_020=r020.get("dd_1y_p95_pct"),
        mc_pass_p1p2_020=c5.get("p_pass_p1_p2_pct"),
    )

    raw_sig = base_res.diagnostics.get("signals_raw", 0)
    rej_cost = base_res.diagnostics.get("COST_TO_SL_REJECT", 0)
    rej_rr = base_res.diagnostics.get("MIN_RR_REJECT", 0)
    avg_rt_bps = (
        round(
            float(
                np.mean(
                    [
                        t.spread_bps + t.comm_bps + t.slippage_bps
                        for t in base_res.trades
                    ]
                )
            ),
            4,
        )
        if base_res.trades
        else None
    )

    honesty_flags = [
        HONESTY_FLAG_TICK_VOL,
        HONESTY_FLAG_NEWS,
        HONESTY_FLAG_SLIPPAGE,
        f"ACTUAL_HISTORY_MONTHS:{ds.audit['span_months']}",
        f"WFA_36_6_FOLDS:{wfa_36['n_folds']}",
        "MC_INTRADAY_FLOATING:UNAVAILABLE_TRADE_CLOSE_ONLY",
    ]
    if wfa_36["n_folds"] < 4:
        honesty_flags.append(
            "INSUFFICIENT_HISTORY_FOR_LONG_ROLLING_WFA_USED_18_6_DIAGNOSTIC"
        )
    if spec.tick_value_warning:
        honesty_flags.append("XAUUSD_MT5_TICK_VALUE_100X_WARNING")

    meta = {
        "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generator": "scripts/research_vwap_reversion_m15.py",
        "strategy_id": STRATEGY_ID,
        "strategy_version": STRATEGY_VERSION,
        "broker_tier": "FundingPips 2-Step Standard (non-Swing, $5/lot RT FX/Metals)",
        "symbol": symbol,
        "slippage_source": spec.slippage_source,
        "commission_usd_per_lot_rt": spec.commission_usd_per_lot_rt,
        "probe_median_spread_pts": spec.probe_median_spread_pts,
    }
    extra = {
        "data_audit": ds.audit,
        "diagnostics": base_res.diagnostics,
        "rejected_cost_to_sl_pct": round(100.0 * rej_cost / raw_sig, 2)
        if raw_sig
        else 0.0,
        "rejected_min_rr_pct": round(100.0 * rej_rr / raw_sig, 2) if raw_sig else 0.0,
        "avg_rt_cost_bps": avg_rt_bps,
        "verdict_reasons": reasons,
        "full_metrics": full_metrics,
        "wfa_36_6": {k: v for k, v in wfa_36.items() if k != "oos_trades"},
        "wfa_anchored_18_6": {k: v for k, v in wfa_anch.items() if k != "oos_trades"},
        "plateau": {**plateau, "plateau_pass_with_cost_gate": plateau_pass},
        "ablation": ablation,
        "legacy_correlation": corr.get(f"{STRATEGY_ID}_{symbol}"),
    }
    report = build_lab_report_payload(
        strategy_id=f"{STRATEGY_ID}_{symbol}",
        symbol=symbol,
        verdict=verdict,
        oos_metrics=wfa_18["oos_metrics"],
        wfa_primary=wfa_18,
        mc_block=mc,
        cost_sensitivity=cost_sens,
        honesty_flags=honesty_flags,
        meta=meta,
        extra=extra,
    )
    return report, base_res.trades


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Research Strategy A: Session VWAP Reversion M15."
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument(
        "--out-dir", type=Path, default=ROOT / "data" / "research_intraday_m15"
    )
    parser.add_argument("--mc-paths", type=int, default=5000)
    parser.add_argument("--xau-data", type=str, default=None)
    parser.add_argument("--eur-data", type=str, default=None)
    parser.add_argument("--no-lab-hook", action="store_true")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    all_reports: dict[str, Any] = {}
    combined_trades: list[Any] = []
    for sym, override in (("XAUUSD", args.xau_data), ("EURUSD", args.eur_data)):
        dp = _resolve_data_path(sym, override)
        rep, trs = run_symbol_study(
            symbol=sym,
            data_path=dp,
            root=root,
            n_mc_paths=args.mc_paths,
            out_dir=out_dir,
        )
        out_json = out_dir / f"vwap_reversion_{sym.lower()}_report.json"
        json_dump_atomic(out_json, rep)
        all_reports[sym] = rep
        combined_trades.extend(trs)

        om = rep["oos_metrics"]
        ex = rep["extra"]
        r020 = (rep["mc_fundingpips_2step"].get("by_risk") or {}).get(
            "risk_0.20pct"
        ) or {}
        c5 = (r020.get("caps") or {}).get("daily_5pct") or {}
        print(
            f"[VWAP {sym}] verdict={rep['verdict']} | n_full={ex['full_metrics']['n_trades']} "
            f"n_oos18={om['n_trades']} ({om['trades_per_week']}/wk) | WR={om['win_rate_pct']}% | "
            f"E={om['mean_net_r']:+.4f}R | PF={om['profit_factor']} | "
            f"cost_rej={ex['rejected_cost_to_sl_pct']}% | cost/SL={om['avg_cost_to_sl_pct']}% | "
            f"p95DD(0.2%)={r020.get('dd_1y_p95_pct')}% | P(pass5%)={c5.get('p_pass_p1_p2_pct')}%"
        )

        if not args.no_lab_hook:
            from scripts.lab_history import record_and_rebuild_lab

            record_and_rebuild_lab(
                root=root,
                script_name="scripts/research_vwap_reversion_m15.py",
                strategy_id=f"{STRATEGY_ID}_{sym}",
                broker_venue="fundingpips_50k_standard",
                report=rep,
                source_artifact=str(out_json),
                cost_config="config/cost_models_fundingpips_50k.yaml",
            )

    summary_path = out_dir / "vwap_reversion_summary.json"
    json_dump_atomic(
        summary_path,
        {
            "meta": {
                "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "strategy_id": STRATEGY_ID,
                "strategy_version": STRATEGY_VERSION,
            },
            "symbols": {k: v["verdict"] for k, v in all_reports.items()},
            "reports": all_reports,
        },
    )
    print(f"Saved summary: {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
