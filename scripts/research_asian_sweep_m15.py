# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportAttributeAccessIssue=false, reportArgumentType=false
"""Strategy B (RESEARCH-ONLY): Asian Range Sweep & Reclaim M15 on FundingPips 2-Step Standard.

Evaluates `EURUSD` and `GBPUSD` under Standard non-Swing ($5/lot RT FX/Metals) costs with:
- IANA timezone `Europe/London` (DST-safe!): Asian range 00:00-06:00, exec 07:00-10:00, hard flat 11:30.
- Sweep bar `s` penetrates Asia High/Low by >= 0.10 * ATR_14, reclaims back inside range with
  CloseLocation <= 0.35 (short) / >= 0.65 (long), followed by next bar `t = s + 1` closing beyond
  sweep bar midpoint -> entry at open[t+1].
- Optional ablation: `BASE` vs `+TVRatio > 1.2` (`TV_t / Median(TV_{t-20:t-1})`).
- SL = sweep extreme + 0.15 * ATR_14 (reject if `cost_to_sl_pct > 10%`).
- TP = 1.5R (tested 1.4-1.8R) capped by opposite Asian boundary; reject if target < 1.3R.
- BE at +1.0R on bar close (with RT cost compensation), time-stop 6 M15 bars, hard flat 11:30 London.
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
    LONDON_TZ,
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
    london_time_utc_ns,
    run_fundingpips_2step_mc,
    run_walk_forward,
    simulate_intraday_trade,
    trades_to_dataframe,
)

STRATEGY_ID = "ASIAN_SWEEP_M15"
STRATEGY_VERSION = "1.0.0"

DEFAULT_DATA_PATHS: dict[str, tuple[Path, ...]] = {
    "EURUSD": (
        ROOT / "data" / "historical" / "fundingpips_eurusd_m15.parquet",
        ROOT / "data" / "historical" / "eurusdm_m15.parquet",
    ),
    "GBPUSD": (ROOT / "data" / "historical" / "fundingpips_gbpusd_m15.parquet",),
}


@dataclass(frozen=True)
class AsianSweepParams:
    """Deterministic parameter set for Asian Range Sweep & Reclaim M15."""

    sweep_atr: float = 0.10
    close_loc: float = 0.35
    sl_atr_buffer: float = 0.15
    rr_target: float = 1.50
    min_planned_rr: float = 1.30
    max_hold_bars: int = 6
    be_trigger_r: float = 1.0
    max_cost_to_sl_pct: float = 10.0
    session_shift_minutes: int = 0
    use_tv_ratio_filter: bool = False
    tv_ratio_min: float = 1.20
    max_trades_per_day: int = 2


@dataclass(frozen=True)
class AsianRangePrecomputed:
    """DST-safe Europe/London Asian range levels and causal tick-volume ratio."""

    lon_dates: list[Any]
    lon_minutes: np.ndarray
    asia_high: np.ndarray
    asia_low: np.ndarray
    hard_flat_ns: np.ndarray
    tv_ratio: np.ndarray


def precompute_asian_ranges(
    ds: M15Dataset,
    *,
    session_shift_minutes: int = 0,
) -> AsianRangePrecomputed:
    """Build Europe/London DST-safe Asian range (00:00-06:00) and TVRatio arrays."""
    n = len(ds.close)
    lon_idx = ds.ts_utc.tz_convert(LONDON_TZ)
    lon_dates = list(lon_idx.date)
    lon_minutes = (lon_idx.hour * 60 + lon_idx.minute).to_numpy(dtype=np.int32)

    asia_start_m = 0 + session_shift_minutes
    asia_end_m = 6 * 60 + session_shift_minutes

    asia_high_by_day: dict[Any, float] = {}
    asia_low_by_day: dict[Any, float] = {}
    asia_count_by_day: dict[Any, int] = {}
    for i in range(n):
        m = int(lon_minutes[i])
        if asia_start_m <= m < asia_end_m:
            d = lon_dates[i]
            hi = float(ds.high[i])
            lo = float(ds.low[i])
            asia_high_by_day[d] = max(asia_high_by_day.get(d, -1e18), hi)
            asia_low_by_day[d] = min(asia_low_by_day.get(d, 1e18), lo)
            asia_count_by_day[d] = asia_count_by_day.get(d, 0) + 1

    asia_high = np.full(n, np.nan, dtype=np.float64)
    asia_low = np.full(n, np.nan, dtype=np.float64)
    hard_flat_ns = np.empty(n, dtype=np.int64)
    flat_cache: dict[Any, int] = {}
    for i in range(n):
        d = lon_dates[i]
        # Require at least 12 bars (3h) in Asian range to avoid thin holiday stubs.
        if asia_count_by_day.get(d, 0) >= 12:
            asia_high[i] = asia_high_by_day[d]
            asia_low[i] = asia_low_by_day[d]
        if d not in flat_cache:
            flat_cache[d] = london_time_utc_ns(
                d, (11, 30), shift_minutes=session_shift_minutes
            )
        hard_flat_ns[i] = flat_cache[d]

    # Causal TVRatio = TV_t / Median(TV_{t-20:t-1}).
    tv_s = pd.Series(ds.tick_volume, dtype=np.float64)
    med_prev = (
        tv_s.shift(1).rolling(20, min_periods=10).median().to_numpy(dtype=np.float64)
    )
    with np.errstate(divide="ignore", invalid="ignore"):
        tv_ratio = np.where(
            (np.isfinite(med_prev)) & (med_prev > 0.0),
            ds.tick_volume / med_prev,
            np.nan,
        )

    return AsianRangePrecomputed(
        lon_dates=lon_dates,
        lon_minutes=lon_minutes,
        asia_high=asia_high,
        asia_low=asia_low,
        hard_flat_ns=hard_flat_ns,
        tv_ratio=tv_ratio,
    )


def simulate_asian_sweep(
    ds: M15Dataset,
    spec: StandardSymbolSpec,
    pre: AsianRangePrecomputed,
    params: AsianSweepParams,
    mults: CostMultipliers | None = None,
) -> SimResult:
    """Run causal closed-bar Asian Range Sweep & Reclaim M15 simulation."""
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
    exec_start_m = 7 * 60 + params.session_shift_minutes
    exec_end_m = 10 * 60 + params.session_shift_minutes

    busy_until_idx = -1
    trades_per_day: dict[str, int] = {}
    trade_seq = 0

    for i in range(22, n - 1):
        # Sweep candle is s = i - 1; confirmation candle is i; entry is open[i + 1].
        s = i - 1
        d = pre.lon_dates[i]
        if pre.lon_dates[s] != d or pre.lon_dates[i + 1] != d:
            continue
        m_s = int(pre.lon_minutes[s])
        m_i = int(pre.lon_minutes[i])
        if not (exec_start_m <= m_s < exec_end_m and exec_start_m <= m_i < exec_end_m):
            continue

        ah = float(pre.asia_high[i])
        al = float(pre.asia_low[i])
        atr_s = float(ds.atr14[s])
        atr_i = float(ds.atr14[i])
        if not (
            math.isfinite(ah)
            and math.isfinite(al)
            and ah > al
            and math.isfinite(atr_s)
            and atr_s > 0.0
            and math.isfinite(atr_i)
            and atr_i > 0.0
        ):
            continue

        s_hi = float(ds.high[s])
        s_lo = float(ds.low[s])
        s_cl = float(ds.close[s])
        s_rng = s_hi - s_lo
        if s_rng <= 1e-12:
            continue
        close_loc = (s_cl - s_lo) / s_rng
        s_mid = 0.5 * (s_hi + s_lo)
        c_i = float(ds.close[i])

        direction: str | None = None
        if (
            s_hi >= ah + params.sweep_atr * atr_s
            and s_cl < ah
            and close_loc <= params.close_loc
            and c_i < s_mid
            and c_i < ah
        ):
            direction = "SHORT"
        elif (
            s_lo <= al - params.sweep_atr * atr_s
            and s_cl > al
            and close_loc >= (1.0 - params.close_loc)
            and c_i > s_mid
            and c_i > al
        ):
            direction = "LONG"

        if direction is None:
            continue

        if params.use_tv_ratio_filter:
            # Check tick-volume expansion on sweep candle or confirmation candle (using sweep candle `s`).
            tvr = float(pre.tv_ratio[s])
            if not math.isfinite(tvr) or tvr <= params.tv_ratio_min:
                continue

        diag["signals_raw"] += 1
        entry_idx = i + 1
        if entry_idx <= busy_until_idx:
            diag["OVERLAP_SKIP"] += 1
            continue

        sid = f"LON_{d}"
        if trades_per_day.get(sid, 0) >= params.max_trades_per_day:
            diag["DAILY_QUOTA_SKIP"] += 1
            continue

        entry_px = float(ds.open[entry_idx])
        if direction == "SHORT":
            sl_price = s_hi + params.sl_atr_buffer * atr_i
            risk = sl_price - entry_px
            if risk <= 0.0:
                diag["INVALID_SL_TP"] += 1
                continue
            raw_tp = entry_px - params.rr_target * risk
            # Cap TP by opposite Asian range boundary (Asia Low).
            tp_price = max(raw_tp, al)
        else:
            sl_price = s_lo - params.sl_atr_buffer * atr_i
            risk = entry_px - sl_price
            if risk <= 0.0:
                diag["INVALID_SL_TP"] += 1
                continue
            raw_tp = entry_px + params.rr_target * risk
            # Cap TP by opposite Asian range boundary (Asia High).
            tp_price = min(raw_tp, ah)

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
    pre: AsianRangePrecomputed,
    base_params: AsianSweepParams,
    data_start: datetime,
    data_end: datetime,
) -> dict[str, Any]:
    configs = (
        ("BASE_NO_TVRATIO", replace(base_params, use_tv_ratio_filter=False)),
        (
            "PLUS_TVRATIO_1_2",
            replace(base_params, use_tv_ratio_filter=True, tv_ratio_min=1.20),
        ),
    )
    out: dict[str, Any] = {}
    fold_means: dict[str, list[float]] = {}
    for label, p in configs:
        res = simulate_asian_sweep(ds, spec, pre, p)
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

    base_f = fold_means["BASE_NO_TVRATIO"]
    cur_f = fold_means["PLUS_TVRATIO_1_2"]
    n_f = min(len(base_f), len(cur_f))
    if n_f == 0:
        out["PLUS_TVRATIO_1_2"]["filter_adds_10pct_in_70pct_folds"] = False
        out["PLUS_TVRATIO_1_2"]["fold_win_frac"] = 0.0
    else:
        wins = 0
        for b, c in zip(base_f[:n_f], cur_f[:n_f]):
            thresh = b + 0.10 * abs(b) if b != 0.0 else 0.01
            if c >= thresh:
                wins += 1
        frac = wins / n_f
        out["PLUS_TVRATIO_1_2"]["fold_win_frac"] = round(frac, 3)
        out["PLUS_TVRATIO_1_2"]["filter_adds_10pct_in_70pct_folds"] = bool(frac >= 0.70)
    return out


def _evaluate_plateau(
    ds: M15Dataset,
    spec: StandardSymbolSpec,
    pre: AsianRangePrecomputed,
    base_params: AsianSweepParams,
    oos_start_iso: str,
    oos_end_iso: str,
) -> dict[str, Any]:
    base_res = simulate_asian_sweep(ds, spec, pre, base_params)
    base_oos = [t for t in base_res.trades if oos_start_iso <= t.entry_ts < oos_end_iso]
    base_m = compute_trade_metrics(base_oos)
    base_e = float(base_m["mean_net_r"])

    neighbors: list[tuple[str, AsianSweepParams, AsianRangePrecomputed]] = [
        ("sweep_atr_0.08", replace(base_params, sweep_atr=0.08), pre),
        ("sweep_atr_0.12", replace(base_params, sweep_atr=0.12), pre),
        ("sweep_atr_0.075", replace(base_params, sweep_atr=0.075), pre),
        ("sweep_atr_0.125", replace(base_params, sweep_atr=0.125), pre),
        ("close_loc_0.28", replace(base_params, close_loc=0.28), pre),
        ("close_loc_0.315", replace(base_params, close_loc=0.315), pre),
        ("close_loc_0.385", replace(base_params, close_loc=0.385), pre),
        ("close_loc_0.42", replace(base_params, close_loc=0.42), pre),
        ("sl_buf_0.12", replace(base_params, sl_atr_buffer=0.12), pre),
        ("sl_buf_0.1875", replace(base_params, sl_atr_buffer=0.1875), pre),
        ("rr_target_1.4", replace(base_params, rr_target=1.4), pre),
        ("rr_target_1.6", replace(base_params, rr_target=1.6), pre),
        ("rr_target_1.7", replace(base_params, rr_target=1.7), pre),
        ("rr_target_1.8", replace(base_params, rr_target=1.8), pre),
        ("max_hold_4", replace(base_params, max_hold_bars=4), pre),
        ("max_hold_5", replace(base_params, max_hold_bars=5), pre),
        ("max_hold_7", replace(base_params, max_hold_bars=7), pre),
        ("max_hold_8", replace(base_params, max_hold_bars=8), pre),
        ("min_rr_1.1", replace(base_params, min_planned_rr=1.1), pre),
        ("min_rr_1.2", replace(base_params, min_planned_rr=1.2), pre),
        ("min_rr_1.4", replace(base_params, min_planned_rr=1.4), pre),
        ("min_rr_1.5", replace(base_params, min_planned_rr=1.5), pre),
    ]

    session_shifts: dict[str, Any] = {}
    for sm in (-60, -30, -15, 15, 30, 60):
        pre_s = precompute_asian_ranges(ds, session_shift_minutes=sm)
        ps = replace(base_params, session_shift_minutes=sm)
        res_s = simulate_asian_sweep(ds, spec, pre_s, ps)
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
        res = simulate_asian_sweep(ds, spec, use_pre, p)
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
    pre = precompute_asian_ranges(ds)
    params = AsianSweepParams()

    data_start = datetime.fromtimestamp(int(ds.ts_ns[0]) / 1e9, tz=UTC)
    data_end = datetime.fromtimestamp(int(ds.ts_ns[-1]) / 1e9, tz=UTC)

    base_res = simulate_asian_sweep(ds, spec, pre, params)
    full_metrics = compute_trade_metrics(base_res.trades)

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
        lambda m: simulate_asian_sweep(ds, spec, pre, params, mults=m),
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

    meta = {
        "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generator": "scripts/research_asian_sweep_m15.py",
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
        description="Research Strategy B: Asian Range Sweep & Reclaim M15."
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument(
        "--out-dir", type=Path, default=ROOT / "data" / "research_intraday_m15"
    )
    parser.add_argument("--mc-paths", type=int, default=5000)
    parser.add_argument("--eur-data", type=str, default=None)
    parser.add_argument("--gbp-data", type=str, default=None)
    parser.add_argument("--no-lab-hook", action="store_true")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    all_reports: dict[str, Any] = {}
    for sym, override in (("EURUSD", args.eur_data), ("GBPUSD", args.gbp_data)):
        dp = _resolve_data_path(sym, override)
        rep, _ = run_symbol_study(
            symbol=sym,
            data_path=dp,
            root=root,
            n_mc_paths=args.mc_paths,
            out_dir=out_dir,
        )
        out_json = out_dir / f"asian_sweep_{sym.lower()}_report.json"
        json_dump_atomic(out_json, rep)
        all_reports[sym] = rep

        om = rep["oos_metrics"]
        ex = rep["extra"]
        r020 = (rep["mc_fundingpips_2step"].get("by_risk") or {}).get(
            "risk_0.20pct"
        ) or {}
        c5 = (r020.get("caps") or {}).get("daily_5pct") or {}
        print(
            f"[ASIAN {sym}] verdict={rep['verdict']} | n_full={ex['full_metrics']['n_trades']} "
            f"n_oos18={om['n_trades']} ({om['trades_per_week']}/wk) | WR={om['win_rate_pct']}% | "
            f"E={om['mean_net_r']:+.4f}R | PF={om['profit_factor']} | "
            f"cost_rej={ex['rejected_cost_to_sl_pct']}% | cost/SL={om['avg_cost_to_sl_pct']}% | "
            f"p95DD(0.2%)={r020.get('dd_1y_p95_pct')}% | P(pass5%)={c5.get('p_pass_p1_p2_pct')}%"
        )

        if not args.no_lab_hook:
            from scripts.lab_history import record_and_rebuild_lab

            record_and_rebuild_lab(
                root=root,
                script_name="scripts/research_asian_sweep_m15.py",
                strategy_id=f"{STRATEGY_ID}_{sym}",
                broker_venue="fundingpips_50k_standard",
                report=rep,
                source_artifact=str(out_json),
                cost_config="config/cost_models_fundingpips_50k.yaml",
            )

    summary_path = out_dir / "asian_sweep_summary.json"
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
