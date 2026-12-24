# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportAttributeAccessIssue=false, reportArgumentType=false, reportOperatorIssue=false
"""Research Strategy C: NDX100 NY Opening Range Failed Auction (M15).

RESEARCH-ONLY module:
- Does NOT modify `engine/`, `instruments/`, `instrument_registry.py`, or `portfolio_allocations`.
- 100% read-only against historical parquet (`data/historical/fundingpips_ndx100_m15.parquet`).
- Uses FundingPips 2-Step Standard `NDX100` (`NAS100`) costs from SSOT:
  `contract_size=20`, `commission=$0/lot`, probe spread median `100 pts` (`0.3651 bps` floor),
  slippage `ASSUMPTION_EXNESS_BASELINE / NEEDS_TRIAL_FILL_CHECK`.
- Re-uses `scripts/research_intraday_m15_common.py` for simulation, WFA, cost stress,
  correlation, 2-Step MC, and `scripts/lab_history.py` dashboard logging.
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
    TradeRecord,
    build_lab_report_payload,
    compute_legacy_portfolio_correlation,
    compute_rt_costs,
    compute_trade_metrics,
    determine_honest_verdict,
    evaluate_cost_sensitivity,
    json_dump_atomic,
    load_fundingpips_standard_spec,
    load_m15_dataset,
    ny_hard_flat_utc_ns,
    run_fundingpips_2step_mc,
    run_walk_forward,
    simulate_intraday_trade,
    trades_to_dataframe,
)

STRATEGY_ID = "NY_OR_FAILED_AUCTION_M15"
STRATEGY_VERSION = "1.0.0"
DEFAULT_DATA_PATH = ROOT / "data" / "historical" / "fundingpips_ndx100_m15.parquet"
BAR_MINUTES = 15


@dataclass(frozen=True)
class NyOrParams:
    """Deterministic parameters for NY Opening Range Failed Auction M15."""

    tp_mode: str = "OR_M"  # "OR_M" or "SESSION_VWAP"
    use_er_h1_filter: bool = True
    er_h1_period: int = 3
    er_h1_max: float = 0.45
    sweep_atr: float = 0.10
    reclaim_max_bars: int = 2
    sl_atr_buffer: float = 0.15
    min_planned_rr: float = 1.30  # Strictly enforced AFTER round-trip costs
    max_cost_to_sl_pct: float = 10.0
    max_hold_bars: int = 6
    be_trigger_r: float = 1.0
    or_start_hhmm: tuple[int, int] = (9, 30)
    or_end_hhmm: tuple[int, int] = (10, 0)
    exec_end_hhmm: tuple[int, int] = (11, 30)
    or_shift_minutes: int = 0
    exec_shift_minutes: int = 0
    wide_or_cap_quantile: float | None = None  # e.g. 0.80 causal rolling p80
    wide_or_lookback_days: int = 60


@dataclass(frozen=True)
class PrecomputedNyOr:
    """Cached NY wall-clock fields, causal H1 ER(period), and NY session VWAP."""

    ny_dates: np.ndarray  # object array of datetime.date
    ny_minutes: np.ndarray  # int32 minute-of-day in America/New_York
    ny_weekdays: np.ndarray  # int8 (0=Mon .. 4=Fri)
    h1_er_causal: np.ndarray  # float64 ER_{H1,3} strictly from closed H1 bars
    ny_vwap_causal: np.ndarray  # float64 cumulative tick-volume VWAP from 09:30 NY


def load_ndx100_fundingpips_spec(root: Path = ROOT) -> StandardSymbolSpec:
    """Load FundingPips `NAS100` (`NDX100`) spec with `pip_size=1.0` (1 index point)."""
    base = load_fundingpips_standard_spec("NAS100", root=root)
    return replace(base, symbol="NDX100", pip_size=1.0)


def ny_or_hard_flat_utc_ns(
    entry_dt_utc: datetime,
    *,
    shift_minutes: int = 0,
) -> int:
    """Friday-safe NY intraday hard flat:

    - Friday: `15:30 America/New_York` (`19:30 UTC EDT` / `20:30 UTC EST`),
      leaving >= 15 min buffer before FundingPips auto-close.
    - Mon-Thu: `15:45 America/New_York` (`19:45 UTC EDT` / `20:45 UTC EST`).
    """
    ny_dt = entry_dt_utc.astimezone(NEW_YORK_TZ)
    cutoff = (15, 30) if ny_dt.weekday() == 4 else (15, 45)
    return ny_hard_flat_utc_ns(
        entry_dt_utc, ny_cutoff_hhmm=cutoff, shift_minutes=shift_minutes
    )


def compute_causal_h1_er(
    ts_utc: pd.DatetimeIndex,
    close: np.ndarray,
    *,
    period: int = 3,
) -> np.ndarray:
    """Compute Kaufman Efficiency Ratio `ER_{H1,period}` strictly from **closed** H1 bars.

    Resamples M15 closes to H1 using `label='left', closed='left'`, so an H1 bar covering
    `[H:00, H+1:00)` is ONLY visible once its close time `H+1:00` is `<=` the closing time
    of the evaluated M15 bar (`ts_utc[i] + 15min`). Zero lookahead.
    """
    n = len(close)
    out = np.full(n, np.nan, dtype=np.float64)
    if n == 0 or period <= 0:
        return out

    m15_ser = pd.Series(close, index=ts_utc)
    h1_close = m15_ser.resample("1h", label="left", closed="left").last().dropna()
    if len(h1_close) < period + 1:
        return out

    hc = h1_close.to_numpy(dtype=np.float64)
    h_close_ns = h1_close.index.as_unit("ns").asi8.astype(np.int64) + 3_600_000_000_000

    # ER[t] = |C_t - C_{t-p}| / sum_{i=1..p} |C_{t-i+1} - C_{t-i}|
    er_h1 = np.full(len(hc), np.nan, dtype=np.float64)
    diffs = np.abs(np.diff(hc))
    for t in range(period, len(hc)):
        denom = float(np.sum(diffs[t - period : t]))
        num = abs(hc[t] - hc[t - period])
        er_h1[t] = (num / denom) if denom > 1e-12 else 0.0

    # An M15 bar opening at ts_utc[i] closes at ts_utc[i] + 15min.
    m15_close_ns = ts_utc.as_unit("ns").asi8.astype(np.int64) + (
        BAR_MINUTES * 60 * 1_000_000_000
    )
    # Index of latest closed H1 bar with h_close_ns <= m15_close_ns.
    idx = np.searchsorted(h_close_ns, m15_close_ns, side="right") - 1
    valid = idx >= 0
    out[valid] = er_h1[idx[valid]]
    return out


def compute_ny_session_vwap(
    ny_dates: np.ndarray,
    ny_minutes: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    tick_volume: np.ndarray,
    *,
    session_start_min: int = 9 * 60 + 30,
) -> np.ndarray:
    """Causal intraday VWAP anchored at `09:30 America/New_York` using `tick_volume`."""
    n = len(close)
    vwap = np.full(n, np.nan, dtype=np.float64)
    tp = (high + low + close) / 3.0
    cur_date: Any = None
    cum_pv = 0.0
    cum_v = 0.0
    for i in range(n):
        d = ny_dates[i]
        m = int(ny_minutes[i])
        if d != cur_date:
            cur_date = d
            cum_pv = 0.0
            cum_v = 0.0
        if m >= session_start_min:
            v = float(tick_volume[i])
            if v > 0.0:
                cum_pv += float(tp[i]) * v
                cum_v += v
            if cum_v > 0.0:
                vwap[i] = cum_pv / cum_v
    return vwap


def precompute_ny_or_context(
    ds: M15Dataset,
    *,
    er_h1_period: int = 3,
    or_start_hhmm: tuple[int, int] = (9, 30),
) -> PrecomputedNyOr:
    """Precompute NY local timestamps, causal closed-bar H1 ER, and NY session VWAP."""
    ts_ny = ds.ts_utc.tz_convert(NEW_YORK_TZ)
    ny_dates = ts_ny.date
    ny_minutes = (ts_ny.hour * 60 + ts_ny.minute).to_numpy(dtype=np.int32)
    ny_weekdays = ts_ny.day_of_week.to_numpy(dtype=np.int8)
    h1_er = compute_causal_h1_er(ds.ts_utc, ds.close, period=er_h1_period)
    s_min = or_start_hhmm[0] * 60 + or_start_hhmm[1]
    vwap = compute_ny_session_vwap(
        ny_dates,
        ny_minutes,
        ds.high,
        ds.low,
        ds.close,
        ds.tick_volume,
        session_start_min=s_min,
    )
    return PrecomputedNyOr(
        ny_dates=ny_dates,
        ny_minutes=ny_minutes,
        ny_weekdays=ny_weekdays,
        h1_er_causal=h1_er,
        ny_vwap_causal=vwap,
    )


def _hhmm_to_min(hhmm: tuple[int, int], shift_minutes: int = 0) -> int:
    return hhmm[0] * 60 + hhmm[1] + shift_minutes


def simulate_ny_or_failed_auction(
    ds: M15Dataset,
    spec: StandardSymbolSpec,
    params: NyOrParams,
    *,
    ctx: PrecomputedNyOr | None = None,
    mults: CostMultipliers | None = None,
    strategy_id: str = STRATEGY_ID,
    strategy_version: str = STRATEGY_VERSION,
) -> SimResult:
    """Run deterministic zero-lookahead NY OR Failed Auction simulation on M15 arrays."""
    cost_mults = mults or CostMultipliers()
    c = ctx or precompute_ny_or_context(
        ds, er_h1_period=params.er_h1_period, or_start_hhmm=params.or_start_hhmm
    )

    or_start_m = _hhmm_to_min(params.or_start_hhmm, params.or_shift_minutes)
    or_end_m = _hhmm_to_min(params.or_end_hhmm, params.or_shift_minutes)
    exec_start_m = or_end_m
    exec_end_m = _hhmm_to_min(params.exec_end_hhmm, params.exec_shift_minutes)

    n = len(ds.close)
    diag: dict[str, int] = {
        "days_total": 0,
        "days_valid_or": 0,
        "days_wide_or_skipped": 0,
        "signals_raw": 0,
        "signals_er_filtered": 0,
        "signals_no_vwap": 0,
        "MIN_RR_REJECT": 0,
        "COST_TO_SL_REJECT": 0,
        "INVALID_SL_TP": 0,
        "PAST_HARD_FLAT": 0,
        "trades_taken": 0,
    }
    trades: list[TradeRecord] = []
    hist_or_widths: list[float] = []

    # Group bar indices by NY calendar date (preserves strict chronological order).
    day_bounds: list[tuple[Any, int, int]] = []
    if n > 0:
        start_i = 0
        cur_d = c.ny_dates[0]
        for i in range(1, n):
            if c.ny_dates[i] != cur_d:
                day_bounds.append((cur_d, start_i, i))
                cur_d = c.ny_dates[i]
                start_i = i
        day_bounds.append((cur_d, start_i, n))

    trade_seq = 0
    for _d, s_i, e_i in day_bounds:
        diag["days_total"] += 1
        # Collect Opening Range bars strictly within [or_start_m, or_end_m).
        or_h = -math.inf
        or_l = math.inf
        or_cnt = 0
        for i in range(s_i, e_i):
            m = int(c.ny_minutes[i])
            if or_start_m <= m < or_end_m:
                or_h = max(or_h, float(ds.high[i]))
                or_l = min(or_l, float(ds.low[i]))
                or_cnt += 1
        if or_cnt < 2 or not (
            math.isfinite(or_h) and math.isfinite(or_l) and or_h > or_l
        ):
            continue

        or_m = 0.5 * (or_h + or_l)
        or_width = or_h - or_l

        # Optional causal wide-OR cap using strictly PRIOR completed days.
        wide_skip = False
        if params.wide_or_cap_quantile is not None:
            look = hist_or_widths[-params.wide_or_lookback_days :]
            if len(look) >= 20:
                q_val = float(np.quantile(look, params.wide_or_cap_quantile))
                if or_width > q_val:
                    wide_skip = True
        hist_or_widths.append(or_width)
        if wide_skip:
            diag["days_wide_or_skipped"] += 1
            continue
        diag["days_valid_or"] += 1

        # Track per-direction state for the day: max 1 trade per direction, NO re-entry after SL.
        taken_long = False
        taken_short = False
        # Enforce max 1 concurrent open position invariant across directions.
        busy_until_idx = -1
        # Active failed-auction sweep tracking.
        up_sweep_idx: int | None = None
        up_sweep_high = -math.inf
        dn_sweep_idx: int | None = None
        dn_sweep_low = math.inf

        for i in range(s_i, e_i):
            m = int(c.ny_minutes[i])
            if m < exec_start_m or m >= exec_end_m:
                continue
            atr_i = float(ds.atr14[i])
            if not (math.isfinite(atr_i) and atr_i > 0.0):
                continue

            bar_h = float(ds.high[i])
            bar_l = float(ds.low[i])
            bar_c = float(ds.close[i])

            # Check SHORT failed auction (upside sweep of OR_H, then reclaim close < OR_H).
            short_signal = False
            if not taken_short:
                if up_sweep_idx is None:
                    if bar_h >= or_h + params.sweep_atr * atr_i:
                        up_sweep_idx = i
                        up_sweep_high = bar_h
                else:
                    up_sweep_high = max(up_sweep_high, bar_h)
                    if i - up_sweep_idx > params.reclaim_max_bars:
                        up_sweep_idx = None
                        up_sweep_high = -math.inf
                if up_sweep_idx is not None and bar_c < or_h:
                    short_signal = True

            # Check LONG failed auction (downside sweep of OR_L, then reclaim close > OR_L).
            long_signal = False
            if not taken_long:
                if dn_sweep_idx is None:
                    if bar_l <= or_l - params.sweep_atr * atr_i:
                        dn_sweep_idx = i
                        dn_sweep_low = bar_l
                else:
                    dn_sweep_low = min(dn_sweep_low, bar_l)
                    if i - dn_sweep_idx > params.reclaim_max_bars:
                        dn_sweep_idx = None
                        dn_sweep_low = math.inf
                if dn_sweep_idx is not None and bar_c > or_l:
                    long_signal = True

            # Execute closed-bar signals on next bar open (i + 1).
            candidates: list[tuple[str, float]] = []
            if short_signal:
                candidates.append(
                    ("SHORT", up_sweep_high + params.sl_atr_buffer * atr_i)
                )
                up_sweep_idx = None
                up_sweep_high = -math.inf
            if long_signal:
                candidates.append(("LONG", dn_sweep_low - params.sl_atr_buffer * atr_i))
                dn_sweep_idx = None
                dn_sweep_low = math.inf

            for direction, sl_price in candidates:
                entry_idx = i + 1
                if entry_idx >= e_i or entry_idx <= busy_until_idx:
                    continue
                diag["signals_raw"] += 1

                # Causal H1 ER filter (strictly closed H1 bars).
                if params.use_er_h1_filter:
                    er_val = float(c.h1_er_causal[i])
                    if not math.isfinite(er_val) or er_val >= params.er_h1_max:
                        diag["signals_er_filtered"] += 1
                        continue

                # Determine Take-Profit target.
                if params.tp_mode == "OR_M":
                    tp_price = or_m
                elif params.tp_mode == "SESSION_VWAP":
                    tp_val = float(c.ny_vwap_causal[i])
                    if not math.isfinite(tp_val):
                        diag["signals_no_vwap"] += 1
                        continue
                    tp_price = tp_val
                else:
                    raise ValueError(f"Unsupported tp_mode: {params.tp_mode}")

                # Enforce strict post-cost min_planned_rr >= params.min_planned_rr.
                entry_px = float(ds.open[entry_idx])
                is_long = direction == "LONG"
                risk_px = (entry_px - sl_price) if is_long else (sl_price - entry_px)
                reward_px = (tp_price - entry_px) if is_long else (entry_px - tp_price)
                if not (
                    math.isfinite(risk_px)
                    and risk_px > 0.0
                    and math.isfinite(reward_px)
                    and reward_px > 0.0
                ):
                    diag["INVALID_SL_TP"] += 1
                    continue

                _, _, _, cost_px = compute_rt_costs(
                    entry_px, float(ds.spread_pts[entry_idx]), spec, cost_mults
                )
                post_cost_rr = (reward_px - cost_px) / risk_px
                if post_cost_rr < params.min_planned_rr:
                    diag["MIN_RR_REJECT"] += 1
                    continue

                entry_dt_utc = datetime.fromtimestamp(
                    int(ds.ts_ns[entry_idx]) / 1e9, tz=UTC
                )
                flat_ns = ny_or_hard_flat_utc_ns(entry_dt_utc, shift_minutes=0)
                rec, exit_idx, rej = simulate_intraday_trade(
                    ds=ds,
                    spec=spec,
                    mults=cost_mults,
                    strategy_id=strategy_id,
                    strategy_version=strategy_version,
                    session_id=f"NY_OR_{params.tp_mode}",
                    trade_seq=trade_seq + 1,
                    entry_idx=entry_idx,
                    direction=direction,
                    sl_price=sl_price,
                    tp_price=tp_price,
                    hard_flat_utc_ns=flat_ns,
                    max_hold_bars=params.max_hold_bars,
                    be_trigger_r=params.be_trigger_r,
                    max_cost_to_sl_pct=params.max_cost_to_sl_pct,
                    min_planned_rr=0.0,  # Already enforced strictly after costs above
                    bar_minutes=BAR_MINUTES,
                )
                if rej is not None:
                    diag[rej] = diag.get(rej, 0) + 1
                    continue
                assert rec is not None
                trade_seq += 1
                trades.append(rec)
                diag["trades_taken"] += 1
                busy_until_idx = max(busy_until_idx, exit_idx)
                if is_long:
                    taken_long = True
                else:
                    taken_short = True

    return SimResult(trades=trades, diagnostics=diag)


def _eval_plateau_and_sensitivity(
    ds: M15Dataset,
    spec: StandardSymbolSpec,
    ctx: PrecomputedNyOr,
    base_params: NyOrParams,
    base_wfa_oos_mean_r: float,
    data_start_utc: datetime,
    data_end_utc: datetime,
) -> dict[str, Any]:
    """Run ±10-25% perturbations, hold ±1-2, min_rr ±0.1-0.3, window shifts ±15/30/60m."""
    grid: list[tuple[str, Any, NyOrParams]] = []
    for v in (0.075, 0.09, 0.10, 0.11, 0.125):
        grid.append(("sweep_atr", v, replace(base_params, sweep_atr=v)))
    if base_params.use_er_h1_filter:
        for v in (0.35, 0.40, 0.45, 0.50, 0.55):
            grid.append(("er_h1_max", v, replace(base_params, er_h1_max=v)))
    for v in (0.11, 0.135, 0.15, 0.165, 0.19):
        grid.append(("sl_atr_buffer", v, replace(base_params, sl_atr_buffer=v)))
    for v in (4, 5, 6, 7, 8):
        grid.append(("max_hold_bars", v, replace(base_params, max_hold_bars=v)))
    for v in (1.00, 1.20, 1.30, 1.40, 1.60):
        grid.append(("min_planned_rr", v, replace(base_params, min_planned_rr=v)))
    for v in (-60, -30, -15, 0, 15, 30, 60):
        grid.append(
            (
                "window_shift_min",
                v,
                replace(base_params, or_shift_minutes=v, exec_shift_minutes=v),
            )
        )

    rows: list[dict[str, Any]] = []
    for p_name, p_val, cfg in grid:
        res = simulate_ny_or_failed_auction(ds, spec, cfg, ctx=ctx)
        wfa = run_walk_forward(
            res.trades,
            data_start_utc=data_start_utc,
            data_end_utc=data_end_utc,
            is_months=18,
            oos_months=6,
            step_months=6,
            max_hold_minutes=cfg.max_hold_bars * BAR_MINUTES,
        )
        om = wfa["oos_metrics"]
        rows.append(
            {
                "param": p_name,
                "value": p_val,
                "n_oos": om["n_trades"],
                "mean_net_r": om["mean_net_r"],
                "pf": om["profit_factor"],
                "wr_pct": om["win_rate_pct"],
            }
        )

    n_pos = sum(1 for r in rows if r["mean_net_r"] > 0.0)
    pos_frac = n_pos / len(rows) if rows else 0.0
    med_n = float(np.median([r["n_oos"] for r in rows])) if rows else 0.0
    med_pf = float(np.median([r["pf"] for r in rows])) if rows else 0.0
    med_e = float(np.median([r["mean_net_r"] for r in rows])) if rows else 0.0
    drop_pct = (
        ((base_wfa_oos_mean_r - med_e) / abs(base_wfa_oos_mean_r)) * 100.0
        if base_wfa_oos_mean_r > 0.0
        else 999.0
    )
    plateau_pass = (
        pos_frac >= 0.70 and med_n >= 15.0 and med_pf > 1.10 and drop_pct <= 25.0
    )
    return {
        "n_neighbors": len(rows),
        "positive_neighbors": n_pos,
        "positive_frac": round(pos_frac, 3),
        "median_n_oos": round(med_n, 1),
        "median_pf": round(med_pf, 3),
        "median_mean_net_r": round(med_e, 4),
        "expectancy_drop_pct": round(drop_pct, 2),
        "plateau_rules_pass": plateau_pass,
        "grid": rows,
    }


def _compute_donchian_h1_overlap(
    start_iso: str,
    end_iso: str,
    root: Path = ROOT,
) -> dict[str, Any]:
    """Run NDX100 H1 Donchian (`NAS_H1_DONCHIAN_NY_V1`) on exact overlap date window."""
    h1_path = root / "data" / "historical" / "ustecm_2016_2026_h1.parquet"
    if not h1_path.is_file():
        return {"status": "MISSING_H1_PARQUET"}

    from scripts.calibrate_eur_nas import (
        EurNasSpec,
        precompute_asset_bars,
        simulate_asset_spec,
    )

    df = pd.read_parquet(h1_path)
    bars = precompute_asset_bars(
        df, dc_periods=(20,), ema_periods=(20,), rate_events=[]
    )
    spec = EurNasSpec(
        "NAS100", "NAS_H1_DONCHIAN_NY_V1", 20, 2.25, 2.5, "BE_TRAIL_1_5", 36
    )
    samps = simulate_asset_spec(bars, spec)

    t0_s = datetime.fromisoformat(start_iso).timestamp()
    t1_s = datetime.fromisoformat(end_iso).timestamp()
    ov = [s for s in samps if t0_s <= s.epoch_s <= t1_s]
    if not ov:
        return {"status": "NO_OVERLAP_TRADES"}

    net = np.array([float(s.net_r_1x) for s in ov], dtype=np.float64)
    w_arr = net[net > 0.0]
    l_arr = net[net < 0.0]
    wins = float(np.sum(w_arr))
    losses = float(abs(np.sum(l_arr)))
    avg_w = float(np.mean(w_arr)) if len(w_arr) else 0.0
    avg_l = float(np.mean(l_arr)) if len(l_arr) else 0.0
    payoff = (avg_w / abs(avg_l)) if abs(avg_l) > 1e-12 else 0.0
    eq = np.cumsum(net)
    pk = np.maximum.accumulate(np.insert(eq, 0, 0.0))[1:]
    max_dd = float(np.max(pk - eq)) if len(eq) else 0.0
    span_wk = max((t1_s - t0_s) / (7.0 * 86400.0), 1.0)

    by_year: dict[str, dict[str, Any]] = {}
    yr_map: dict[str, list[float]] = {}
    for s in ov:
        yr = datetime.fromtimestamp(s.epoch_s, tz=UTC).strftime("%Y")
        yr_map.setdefault(yr, []).append(float(s.net_r_1x))
    for yr, vals in sorted(yr_map.items()):
        arr = np.array(vals, dtype=np.float64)
        w = float(np.sum(arr[arr > 0.0]))
        ls = float(abs(np.sum(arr[arr < 0.0])))
        by_year[yr] = {
            "n": len(vals),
            "mean_r": round(float(np.mean(arr)), 4),
            "sum_r": round(float(np.sum(arr)), 3),
            "wr_pct": round(100.0 * float(np.sum(arr > 0.0)) / len(vals), 2),
            "pf": round(w / ls, 3) if ls > 0 else 0.0,
        }

    return {
        "status": "OK",
        "strategy_id": "NAS_H1_DONCHIAN_NY_V1",
        "window_utc": f"{start_iso}..{end_iso}",
        "n_trades": len(ov),
        "trades_per_week": round(len(ov) / span_wk, 2),
        "win_rate_pct": round(100.0 * float(np.sum(net > 0.0)) / len(ov), 2),
        "avg_win_r": round(avg_w, 4),
        "avg_loss_r": round(avg_l, 4),
        "realized_payoff_ratio": round(payoff, 3),
        "mean_net_r": round(float(np.mean(net)), 4),
        "sum_net_r": round(float(np.sum(net)), 3),
        "profit_factor": round(wins / losses, 3) if losses > 0 else 0.0,
        "max_dd_r": round(max_dd, 3),
        "recovery_factor": round(float(np.sum(net)) / max_dd, 3) if max_dd > 0 else 0.0,
        "by_year": by_year,
    }


def _summarize_variant(
    label: str,
    res: SimResult,
    data_start_utc: datetime,
    data_end_utc: datetime,
) -> dict[str, Any]:
    wfa_18 = run_walk_forward(
        res.trades,
        data_start_utc=data_start_utc,
        data_end_utc=data_end_utc,
        is_months=18,
        oos_months=6,
        step_months=6,
        max_hold_minutes=6 * BAR_MINUTES,
    )
    raw_sig = max(res.diagnostics.get("signals_raw", 0), 1)
    return {
        "label": label,
        "diagnostics": res.diagnostics,
        "rejected_cost_to_sl_pct": round(
            100.0 * res.diagnostics.get("COST_TO_SL_REJECT", 0) / raw_sig, 2
        ),
        "rejected_min_rr_pct": round(
            100.0 * res.diagnostics.get("MIN_RR_REJECT", 0) / raw_sig, 2
        ),
        "rejected_invalid_sl_tp_pct": round(
            100.0 * res.diagnostics.get("INVALID_SL_TP", 0) / raw_sig, 2
        ),
        "full_metrics": compute_trade_metrics(res.trades),
        "oos_18_6_metrics": wfa_18["oos_metrics"],
        "wfa_18_6_folds": wfa_18["folds"],
        "wfe_expectancy_median": wfa_18["wfe_expectancy_median"],
        "wfe_sharpe_median": wfa_18["wfe_sharpe_median"],
        "positive_folds": wfa_18["positive_folds"],
        "n_folds": wfa_18["n_folds"],
    }


def run_study(
    *,
    data_path: Path = DEFAULT_DATA_PATH,
    root: Path = ROOT,
    out_dir: Path = ROOT / "data" / "research_intraday_m15",
    n_mc_paths: int = 5000,
    no_lab_hook: bool = False,
) -> dict[str, Any]:
    """Execute complete NY OR Failed Auction M15 falsification study."""
    out_dir.mkdir(parents=True, exist_ok=True)
    spec = load_ndx100_fundingpips_spec(root=root)
    ds = load_m15_dataset(data_path, symbol="NDX100")
    ctx = precompute_ny_or_context(ds, er_h1_period=3, or_start_hhmm=(9, 30))

    data_start_utc = ds.ts_utc[0].to_pydatetime().astimezone(UTC)
    data_end_utc = ds.ts_utc[-1].to_pydatetime().astimezone(UTC)

    # Primary deterministic variant (OR_M, ER_H1 < 0.45) + ablation matrix.
    variants: dict[str, NyOrParams] = {
        "OR_M_BASE": NyOrParams(tp_mode="OR_M", use_er_h1_filter=False),
        "OR_M_ER_H1": NyOrParams(tp_mode="OR_M", use_er_h1_filter=True),
        "VWAP_BASE": NyOrParams(tp_mode="SESSION_VWAP", use_er_h1_filter=False),
        "VWAP_ER_H1": NyOrParams(tp_mode="SESSION_VWAP", use_er_h1_filter=True),
        "OR_M_ER_H1_WIDE_CAP": NyOrParams(
            tp_mode="OR_M",
            use_er_h1_filter=True,
            wide_or_cap_quantile=0.80,
            wide_or_lookback_days=60,
        ),
    }

    sim_results: dict[str, SimResult] = {}
    ablation: dict[str, Any] = {}
    for label, p in variants.items():
        res = simulate_ny_or_failed_auction(ds, spec, p, ctx=ctx)
        sim_results[label] = res
        ablation[label] = _summarize_variant(label, res, data_start_utc, data_end_utc)

    primary_label = "OR_M_ER_H1"
    primary_params = variants[primary_label]
    base_res = sim_results[primary_label]
    full_metrics = compute_trade_metrics(base_res.trades)

    # Save unified trade log CSV for primary variant.
    trades_csv = out_dir / "ny_or_failed_auction_ndx100_trades.csv"
    trades_to_dataframe(base_res.trades).to_csv(trades_csv, index=False)

    wfa_18 = run_walk_forward(
        base_res.trades,
        data_start_utc=data_start_utc,
        data_end_utc=data_end_utc,
        is_months=18,
        oos_months=6,
        step_months=6,
        max_hold_minutes=primary_params.max_hold_bars * BAR_MINUTES,
    )
    wfa_36 = run_walk_forward(
        base_res.trades,
        data_start_utc=data_start_utc,
        data_end_utc=data_end_utc,
        is_months=36,
        oos_months=6,
        step_months=6,
        max_hold_minutes=primary_params.max_hold_bars * BAR_MINUTES,
    )
    wfa_anch = run_walk_forward(
        base_res.trades,
        data_start_utc=data_start_utc,
        data_end_utc=data_end_utc,
        is_months=18,
        oos_months=6,
        step_months=6,
        max_hold_minutes=primary_params.max_hold_bars * BAR_MINUTES,
        anchored=True,
    )

    oos_trades = wfa_18["oos_trades"]
    oos_metrics = wfa_18["oos_metrics"]
    oos_start_iso = wfa_18["folds"][0]["oos_start"] if wfa_18["folds"] else None
    oos_end_iso = wfa_18["folds"][-1]["oos_end"] if wfa_18["folds"] else None

    # Fixed-set cost stress (primary gate) + re-filtered secondary.
    cost_sens = evaluate_cost_sensitivity(
        lambda m: simulate_ny_or_failed_auction(
            ds, spec, primary_params, ctx=ctx, mults=m
        ),
        base_oos_trades=oos_trades,
        oos_start_iso=oos_start_iso,
        oos_end_iso=oos_end_iso,
    )
    cost_1_5x_ok = (
        float(cost_sens["combined_1_5x"]["mean_net_r"]) > 0.0
        and float(cost_sens["spread_1_5x"]["mean_net_r"]) > 0.0
    )

    plateau = _eval_plateau_and_sensitivity(
        ds,
        spec,
        ctx,
        primary_params,
        float(oos_metrics["mean_net_r"]),
        data_start_utc,
        data_end_utc,
    )
    plateau_pass = bool(plateau["plateau_rules_pass"] and cost_1_5x_ok)

    # Head-to-head vs NDX100 H1 Donchian on exact OOS overlap window (and full overlap).
    h2h_full = _compute_donchian_h1_overlap(
        ds.audit["start_utc"], ds.audit["end_utc"], root=root
    )
    h2h_oos = (
        _compute_donchian_h1_overlap(
            oos_start_iso + "T00:00:00Z", oos_end_iso + "T00:00:00Z", root=root
        )
        if (oos_start_iso and oos_end_iso)
        else {"status": "NO_OOS_WINDOW"}
    )

    corr = compute_legacy_portfolio_correlation(
        {
            "OR_M_BASE": sim_results["OR_M_BASE"].trades,
            "OR_M_ER_H1": sim_results["OR_M_ER_H1"].trades,
            "VWAP_ER_H1": sim_results["VWAP_ER_H1"].trades,
        },
        root=root,
    )

    mc = run_fundingpips_2step_mc(
        oos_trades if len(oos_trades) >= 10 else base_res.trades,
        data_start_utc=data_start_utc,
        data_end_utc=data_end_utc,
        risk_levels_pct=(0.10, 0.20, 0.30),
        daily_loss_caps_pct=(3.0, 5.0),
        n_paths=n_mc_paths,
        seed=42,
    )
    r020 = (mc.get("by_risk") or {}).get("risk_0.20pct") or {}
    c5 = (r020.get("caps") or {}).get("daily_5pct") or {}

    verdict, reasons = determine_honest_verdict(
        oos_metrics=oos_metrics,
        plateau_pass=plateau_pass,
        cost_1_5x_positive=cost_1_5x_ok,
        wfa_positive_folds=wfa_18["positive_folds"],
        wfa_total_folds=wfa_18["n_folds"],
        mc_p95_dd_020=r020.get("dd_1y_p95_pct"),
        mc_pass_p1p2_020=c5.get("p_pass_p1_p2_pct"),
    )

    raw_sig = base_res.diagnostics.get("signals_raw", 0)
    rej_cost = base_res.diagnostics.get("COST_TO_SL_REJECT", 0)
    rej_rr = base_res.diagnostics.get("MIN_RR_REJECT", 0)
    rej_inv = base_res.diagnostics.get("INVALID_SL_TP", 0)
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
        HONESTY_FLAG_NEWS,
        HONESTY_FLAG_SLIPPAGE,
        f"{HONESTY_FLAG_TICK_VOL} (VWAP_VARIANT_ONLY)",
        f"ACTUAL_HISTORY_MONTHS:{ds.audit['span_months']}",
        f"WFA_36_6_FOLDS:{wfa_36['n_folds']}",
        "MC_INTRADAY_FLOATING:UNAVAILABLE_TRADE_CLOSE_ONLY",
        "FRIDAY_HARD_FLAT:15:30_NY_MON_THU_15:45_NY",
    ]
    if wfa_36["n_folds"] < 4:
        honesty_flags.append(
            "INSUFFICIENT_HISTORY_FOR_LONG_ROLLING_WFA_USED_18_6_DIAGNOSTIC"
        )

    meta = {
        "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generator": "scripts/research_ny_or_failed_auction_m15.py",
        "strategy_id": f"{STRATEGY_ID}_{primary_label}",
        "strategy_version": STRATEGY_VERSION,
        "broker_tier": "FundingPips 2-Step Standard (NDX100, $0/lot RT)",
        "symbol": "NDX100",
        "slippage_source": spec.slippage_source,
        "contract_size": spec.contract_size,
        "commission_usd_per_lot_rt": spec.commission_usd_per_lot_rt,
        "probe_median_spread_pts": spec.probe_median_spread_pts,
    }
    extra = {
        "primary_variant": primary_label,
        "data_audit": ds.audit,
        "diagnostics": base_res.diagnostics,
        "rejected_cost_to_sl_pct": round(100.0 * rej_cost / raw_sig, 2)
        if raw_sig
        else 0.0,
        "rejected_min_rr_pct": round(100.0 * rej_rr / raw_sig, 2) if raw_sig else 0.0,
        "rejected_invalid_sl_tp_pct": round(100.0 * rej_inv / raw_sig, 2)
        if raw_sig
        else 0.0,
        "avg_rt_cost_bps": avg_rt_bps,
        "verdict_reasons": reasons,
        "full_metrics": full_metrics,
        "wfa_36_6": {k: v for k, v in wfa_36.items() if k != "oos_trades"},
        "wfa_anchored_18_6": {k: v for k, v in wfa_anch.items() if k != "oos_trades"},
        "plateau": {**plateau, "plateau_pass_with_cost_gate": plateau_pass},
        "ablation": ablation,
        "head_to_head_donchian_h1_full_overlap": h2h_full,
        "head_to_head_donchian_h1_oos_overlap": h2h_oos,
        "legacy_correlation": corr,
        "trades_csv": str(trades_csv),
    }
    report = build_lab_report_payload(
        strategy_id=f"{STRATEGY_ID}_{primary_label}",
        symbol="NDX100",
        verdict=verdict,
        oos_metrics=oos_metrics,
        wfa_primary=wfa_18,
        mc_block=mc,
        cost_sensitivity=cost_sens,
        honesty_flags=honesty_flags,
        meta=meta,
        extra=extra,
    )

    out_json = out_dir / "ny_or_failed_auction_ndx100_report.json"
    json_dump_atomic(out_json, report)

    if not no_lab_hook:
        from scripts.lab_history import record_and_rebuild_lab

        record_and_rebuild_lab(
            root=root,
            script_name="scripts/research_ny_or_failed_auction_m15.py",
            strategy_id=f"{STRATEGY_ID}_{primary_label}",
            broker_venue="fundingpips_50k_standard",
            report=report,
            source_artifact=str(out_json),
            cost_config="config/cost_models_fundingpips_50k.yaml",
        )

    print(
        f"[NY_OR NDX100 {primary_label}] verdict={verdict} | "
        f"n_full={full_metrics['n_trades']} n_oos18={oos_metrics['n_trades']} "
        f"({oos_metrics['trades_per_week']}/wk) | WR={oos_metrics['win_rate_pct']}% | "
        f"avgW={oos_metrics['avg_win_r']:+.4f}R avgL={oos_metrics['avg_loss_r']:+.4f}R "
        f"payoff={oos_metrics['realized_payoff_ratio']:.3f} | "
        f"E={oos_metrics['mean_net_r']:+.4f}R | PF={oos_metrics['profit_factor']} | "
        f"RF={oos_metrics['recovery_factor']} | cost_rej={extra['rejected_cost_to_sl_pct']}% | "
        f"rr_rej={extra['rejected_min_rr_pct']}% | inv_rej={extra['rejected_invalid_sl_tp_pct']}% | "
        f"p95DD(0.2%)={r020.get('dd_1y_p95_pct')}% | P(pass5%)={c5.get('p_pass_p1_p2_pct')}%"
    )
    print(f"Saved report: {out_json}")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Research Strategy C: NDX100 NY Opening Range Failed Auction M15."
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA_PATH)
    parser.add_argument(
        "--out-dir", type=Path, default=ROOT / "data" / "research_intraday_m15"
    )
    parser.add_argument("--mc-paths", type=int, default=5000)
    parser.add_argument("--no-lab-hook", action="store_true")
    args = parser.parse_args(argv)

    run_study(
        data_path=args.data.resolve(),
        root=args.root.resolve(),
        out_dir=args.out_dir.resolve(),
        n_mc_paths=args.mc_paths,
        no_lab_hook=args.no_lab_hook,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
