# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false
"""Read-only trade-level anatomy & DEV plateau diagnostics for the Visual Diagnostic Lab.

Reuses the repository's existing causal indicator/bar loaders without modifying any
strategy, instrument config, database, or existing report artifact. Computes:
  * Per-trade MAE, MFE (in-trade & full max_hold horizon), exit reason (TP/SL/BE_TRAIL/MAX_HOLD)
  * Paired exit comparison (BE_TRAIL_1_5 vs FIXED) on identical entry signals
  * Gross-to-net cost drag waterfall (1x, 3x, verified swap where pinned) per year
  * UTC session & rolling expectancy (20-trade window) diagnostics
  * 2D DEV (2020-2023) parameter plateau grid (lookback x sl_mult -> mean_1x_r)
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from engine.shared.cost_model import (
    IntradayFlatSchedule,
    is_at_or_after_intraday_flat_open,
    is_intraday_flat_bar_close,
    load_cost_model,
    timeframe_seconds,
)
from scripts.calibrate_eur_nas import (
    AssetBars,
    asset_trade_cost,
    precompute_asset_bars,
)
from scripts.calibrate_xau_btc import (
    EPOCH_2020,
    EPOCH_2024,
    PrecomputedBars,
    precompute_bars,
)
from scripts.research_btcusd_alpha import (
    AlphaSpec,
    BtcPrecomputed,
    precompute_btc_bars,
    proportional_btc_cost,
)
from scripts.walkforward_long_horizon import RATES_CSV, _load_rate_regime_series

# Pinned Exness BTCUSDm swap evidence (data/btcusd_swap_probe.json)
_BTC_SWAP_LONG_PTS = -983.6
_BTC_SWAP_SHORT_PTS = 0.0
_BTC_POINT = 0.01
_BTC_ROLLOVER_3X_WD = 4  # Friday (Python weekday=4, MT5 swap_rollover3days=5)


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


def _btc_swap_px(entry_epoch: int, exit_epoch: int, sig: int) -> float:
    """Compute pinned Exness swap in price units for BTCUSDm (3x on Friday)."""
    per_day = (_BTC_SWAP_LONG_PTS if sig == 1 else _BTC_SWAP_SHORT_PTS) * _BTC_POINT
    if per_day == 0.0 or exit_epoch <= entry_epoch:
        return 0.0
    d0 = datetime.fromtimestamp(entry_epoch, tz=UTC).date()
    d1 = datetime.fromtimestamp(exit_epoch, tz=UTC).date()
    days = (d1 - d0).days
    if days <= 0:
        return 0.0
    total = 0.0
    for offset in range(days):
        wd = datetime.fromtimestamp(entry_epoch + offset * 86400, tz=UTC).weekday()
        total += per_day * (3.0 if wd == _BTC_ROLLOVER_3X_WD else 1.0)
    return total  # negative = cost


def _simulate_trade_detail(
    *,
    o: np.ndarray,
    h: np.ndarray,
    l: np.ndarray,
    c: np.ndarray,
    atr_arr: np.ndarray,
    epochs: np.ndarray,
    i: int,
    sig: int,
    sl_mult: float,
    rr_target: float,
    exit_mode: str,
    max_hold: int,
    cost_1x_px: float,
    cost_3x_px: float,
    apply_btc_swap: bool,
    intraday_flat: IntradayFlatSchedule | None = None,
    bar_seconds: int = 3600,
) -> tuple[dict[str, Any], int]:
    """Simulate one trade with exact MAE, MFE (in-trade & full horizon), and exit label."""
    n_bars = len(c)
    atr = float(atr_arr[i])
    entry = float(o[i + 1])
    entry_ep = int(epochs[i + 1])
    entry_date = datetime.fromtimestamp(entry_ep, tz=UTC).date()
    sl_d = sl_mult * atr
    tp_d = rr_target * sl_d
    trail_mult = (
        1.5
        if exit_mode == "BE_TRAIL_1_5"
        else (2.0 if exit_mode == "BE_TRAIL_2_0" else 0.0)
    )
    initial_stop = entry - sig * sl_d
    stop_px = initial_stop
    tp_px = entry + sig * tp_d
    peak_px = entry
    be_moved = False
    mae_r = 0.0
    mfe_in_r = 0.0
    end_idx = min(n_bars - 1, i + max_hold)
    exit_k = end_idx
    exit_reason = "MAX_HOLD"
    raw_r = 0.0

    for k in range(i + 1, min(n_bars, i + 1 + max_hold)):
        hk = float(h[k])
        lk = float(l[k])
        ep_k = int(epochs[k])
        dt_k = datetime.fromtimestamp(ep_k, tz=UTC)
        if intraday_flat is not None and dt_k.date() > entry_date:
            raw_r = (sig * (float(o[k]) - entry)) / sl_d
            exit_k = k
            exit_reason = "INTRADAY_FLAT_GAP"
            break
        fav_k = (hk - entry) / sl_d if sig == 1 else (entry - lk) / sl_d
        adv_k = (lk - entry) / sl_d if sig == 1 else (entry - hk) / sl_d
        mae_r = min(mae_r, adv_k)
        if sig == 1:
            if lk <= stop_px:
                raw_r = (stop_px - entry) / sl_d
                exit_k = k
                exit_reason = "BE_TRAIL" if be_moved else "SL"
                break
            mfe_in_r = max(mfe_in_r, fav_k)
            if hk >= tp_px:
                raw_r = rr_target
                exit_k = k
                exit_reason = "TP"
                break
            if trail_mult > 0.0:
                peak_px = max(peak_px, hk)
                if (peak_px - entry) >= sl_d and math.isfinite(atr_arr[k]):
                    cand = max(entry, peak_px - trail_mult * float(atr_arr[k]))
                    if cand > stop_px:
                        stop_px = cand
                        be_moved = True
        else:
            if hk >= stop_px:
                raw_r = (entry - stop_px) / sl_d
                exit_k = k
                exit_reason = "BE_TRAIL" if be_moved else "SL"
                break
            mfe_in_r = max(mfe_in_r, fav_k)
            if lk <= tp_px:
                raw_r = rr_target
                exit_k = k
                exit_reason = "TP"
                break
            if trail_mult > 0.0:
                peak_px = min(peak_px, lk)
                if (entry - peak_px) >= sl_d and math.isfinite(atr_arr[k]):
                    cand = min(entry, peak_px + trail_mult * float(atr_arr[k]))
                    if cand < stop_px:
                        stop_px = cand
                        be_moved = True
        if intraday_flat is not None and is_intraday_flat_bar_close(
            ep_k, bar_seconds, intraday_flat
        ):
            raw_r = (sig * (float(c[k]) - entry)) / sl_d
            exit_k = k
            exit_reason = "INTRADAY_FLAT"
            break

    if exit_reason == "MAX_HOLD":
        raw_r = (sig * (float(c[exit_k]) - entry)) / sl_d
        mfe_in_r = max(
            mfe_in_r,
            float(
                max(
                    (
                        (float(h[k]) - entry) / sl_d
                        if sig == 1
                        else (entry - float(l[k])) / sl_d
                    )
                    for k in range(i + 1, exit_k + 1)
                )
            ),
        )

    # Full uncapped horizon MFE over [i+1 .. end_idx] (shows true runner potential even after early stop)
    mfe_horizon_r = 0.0
    for k in range(i + 1, end_idx + 1):
        fav_k = (
            (float(h[k]) - entry) / sl_d if sig == 1 else (entry - float(l[k])) / sl_d
        )
        mfe_horizon_r = max(mfe_horizon_r, fav_k)

    # Post-stop MFE: only meaningful when stopped out by SL or BE_TRAIL before end_idx
    post_exit_mfe_r = 0.0
    if exit_reason in ("SL", "BE_TRAIL") and exit_k < end_idx:
        for k in range(exit_k + 1, end_idx + 1):
            fav_k = (
                (float(h[k]) - entry) / sl_d
                if sig == 1
                else (entry - float(l[k])) / sl_d
            )
            post_exit_mfe_r = max(post_exit_mfe_r, fav_k)

    entry_ep = int(epochs[i + 1])
    exit_ep = int(epochs[exit_k])
    swap_px = _btc_swap_px(entry_ep, exit_ep, sig) if apply_btc_swap else 0.0
    swap_r = swap_px / sl_d  # negative = cost
    c1_r = cost_1x_px / sl_d
    c3_r = cost_3x_px / sl_d
    net_1x_r = raw_r - c1_r + swap_r
    net_3x_r = raw_r - c3_r + swap_r
    entry_dt = datetime.fromtimestamp(entry_ep, tz=UTC)
    exit_dt = datetime.fromtimestamp(exit_ep, tz=UTC)

    trade: dict[str, Any] = {
        "entry_utc": entry_dt.strftime("%Y-%m-%d %H:%M"),
        "exit_utc": exit_dt.strftime("%Y-%m-%d %H:%M"),
        "exit_date": exit_dt.strftime("%Y-%m-%d"),
        "epoch_s": entry_ep,
        "year": entry_dt.year,
        "era": _era(entry_ep),
        "hour_utc": entry_dt.hour,
        "session": _utc_session(entry_dt.hour),
        "side": "LONG" if sig == 1 else "SHORT",
        "hold_bars": int(exit_k - i),
        "exit_reason": exit_reason,
        "gross_r": round(raw_r, 4),
        "cost_1x_r": round(c1_r, 4),
        "cost_3x_r": round(c3_r, 4),
        "swap_r": round(swap_r, 4),
        "net_1x_r": round(net_1x_r, 4),
        "net_3x_r": round(net_3x_r, 4),
        "mae_r": round(mae_r, 4),
        "mfe_in_r": round(mfe_in_r, 4),
        "mfe_horizon_r": round(mfe_horizon_r, 4),
        "post_exit_mfe_r": round(post_exit_mfe_r, 4),
        "entry_px": round(entry, 5),
        "sl_d": round(sl_d, 5),
    }
    return trade, exit_k + 1


def _run_donchian_bars(
    bars: PrecomputedBars,
    *,
    lookback: int,
    sl_mult: float,
    rr_target: float,
    exit_mode: str,
    max_hold: int,
    hurst_min: float,
    cost_fn: Any,
    apply_btc_swap: bool,
) -> list[dict[str, Any]]:
    up_arr, lo_arr = bars.donchian[lookback]
    n_bars = len(bars.c)
    start_i = max(lookback, 130)
    next_free = 0
    trades: list[dict[str, Any]] = []
    for i in range(start_i, n_bars - max_hold - 1):
        if i < next_free:
            continue
        atr = float(bars.atr[i])
        adx = float(bars.adx[i])
        atr_m = float(bars.atr_med[i])
        if (
            not math.isfinite(atr)
            or atr <= 0
            or not math.isfinite(adx)
            or not math.isfinite(atr_m)
        ):
            continue
        sig = 0
        if np.isfinite(up_arr[i]) and bars.c[i] > up_arr[i]:
            sig = 1
        elif np.isfinite(lo_arr[i]) and bars.c[i] < lo_arr[i]:
            sig = -1
        if sig == 0:
            continue
        if hurst_min > 0.0 and float(bars.hurst[i]) <= hurst_min:
            continue
        entry = float(bars.o[i + 1])
        c1_px, c3_px = cost_fn(entry)
        tr, next_free = _simulate_trade_detail(
            o=bars.o,
            h=bars.h,
            l=bars.l,
            c=bars.c,
            atr_arr=bars.atr,
            epochs=bars.epochs,
            i=i,
            sig=sig,
            sl_mult=sl_mult,
            rr_target=rr_target,
            exit_mode=exit_mode,
            max_hold=max_hold,
            cost_1x_px=c1_px,
            cost_3x_px=c3_px,
            apply_btc_swap=apply_btc_swap,
        )
        tr["adx"] = round(adx, 2)
        tr["atr_ratio"] = round(atr / max(atr_m, 1e-9), 3)
        trades.append(tr)
    return trades


def _run_nas_bars(
    bars: AssetBars,
    *,
    lookback: int,
    sl_mult: float,
    rr_target: float,
    exit_mode: str,
    max_hold: int,
    intraday_flat: IntradayFlatSchedule | None = None,
    bar_seconds: int = 3600,
) -> list[dict[str, Any]]:
    up_arr, lo_arr = bars.donchian[lookback]
    n_bars = len(bars.c)
    start_i = max(lookback + 10, 140)
    next_free = 0
    trades: list[dict[str, Any]] = []
    for i in range(start_i, n_bars - max_hold - 1):
        if i < next_free:
            continue
        atr = float(bars.atr[i])
        adx = float(bars.adx[i])
        atr_m = float(bars.atr_med[i])
        if (
            not math.isfinite(atr)
            or atr <= 0
            or not math.isfinite(adx)
            or not math.isfinite(atr_m)
        ):
            continue
        hr = int(bars.hours[i])
        sig = 0
        if 13 <= hr <= 20 and adx >= 18.0:
            if np.isfinite(up_arr[i]) and bars.c[i] > up_arr[i]:
                sig = 1
            elif np.isfinite(lo_arr[i]) and bars.c[i] < lo_arr[i]:
                sig = -1
        if sig == 0:
            continue
        entry_ep = int(bars.epochs[i + 1])
        if intraday_flat is not None and (
            is_at_or_after_intraday_flat_open(entry_ep, intraday_flat)
            or is_intraday_flat_bar_close(entry_ep, bar_seconds, intraday_flat)
        ):
            continue
        entry = float(bars.o[i + 1])
        c1_px, c3_px = asset_trade_cost("NAS100", entry)
        tr, next_free = _simulate_trade_detail(
            o=bars.o,
            h=bars.h,
            l=bars.l,
            c=bars.c,
            atr_arr=bars.atr,
            epochs=bars.epochs,
            i=i,
            sig=sig,
            sl_mult=sl_mult,
            rr_target=rr_target,
            exit_mode=exit_mode,
            max_hold=max_hold,
            cost_1x_px=c1_px,
            cost_3x_px=c3_px,
            apply_btc_swap=False,
            intraday_flat=intraday_flat,
            bar_seconds=bar_seconds,
        )
        tr["adx"] = round(adx, 2)
        tr["atr_ratio"] = round(atr / max(atr_m, 1e-9), 3)
        trades.append(tr)
    return trades


def _run_btc_squeeze(bars: BtcPrecomputed, spec: AlphaSpec) -> list[dict[str, Any]]:
    up_arr, lo_arr = bars.donchian[spec.lookback]
    ema20 = bars.emas.get(20, bars.emas[min(bars.emas.keys())])
    n_bars = len(bars.c)
    start_i = max(spec.lookback + 10, 140)
    next_free = 0
    trades: list[dict[str, Any]] = []
    for i in range(start_i, n_bars - spec.max_hold - 1):
        if i < next_free:
            continue
        atr = float(bars.atr[i])
        adx = float(bars.adx[i])
        atr_m = float(bars.atr_med[i])
        es = float(bars.ema_slow[i])
        if (
            not math.isfinite(atr)
            or atr <= 0
            or not math.isfinite(adx)
            or not math.isfinite(atr_m)
            or not math.isfinite(es)
        ):
            continue
        recent_sq = bool(np.nanmin(bars.atr_pct_rank[i - 6 : i + 1]) <= 0.35)
        sig = 0
        if recent_sq and float(bars.hurst[i]) > spec.hurst_min:
            ef_v = float(ema20[i])
            if np.isfinite(up_arr[i]) and bars.c[i] > up_arr[i] and ef_v > es:
                sig = 1
            elif np.isfinite(lo_arr[i]) and bars.c[i] < lo_arr[i] and ef_v < es:
                sig = -1
        if sig == 0:
            continue
        entry = float(bars.o[i + 1])
        c1_px, c3_px = proportional_btc_cost(entry)
        tr, next_free = _simulate_trade_detail(
            o=bars.o,
            h=bars.h,
            l=bars.l,
            c=bars.c,
            atr_arr=bars.atr,
            epochs=bars.epochs,
            i=i,
            sig=sig,
            sl_mult=spec.sl_mult,
            rr_target=spec.rr_target,
            exit_mode=spec.exit_mode,
            max_hold=spec.max_hold,
            cost_1x_px=c1_px,
            cost_3x_px=c3_px,
            apply_btc_swap=True,
        )
        tr["adx"] = round(adx, 2)
        tr["atr_ratio"] = round(atr / max(atr_m, 1e-9), 3)
        trades.append(tr)
    return trades


def _summarize_trades(
    trades: list[dict[str, Any]], *, span_years: float, rr_target: float
) -> dict[str, Any]:
    if not trades:
        return {"status": "NO_DATA", "n_trades": 0}
    n = len(trades)
    gross = [t["gross_r"] for t in trades]
    c1 = [t["cost_1x_r"] for t in trades]
    c3 = [t["cost_3x_r"] for t in trades]
    sw = [t["swap_r"] for t in trades]
    n1 = [t["net_1x_r"] for t in trades]
    n3 = [t["net_3x_r"] for t in trades]
    sum_gross = float(sum(gross))
    sum_c1 = float(sum(c1))
    sum_c3 = float(sum(c3))
    sum_sw = float(sum(sw))

    # Exit breakdown
    exit_buckets: dict[str, list[dict[str, Any]]] = {}
    for t in trades:
        exit_buckets.setdefault(t["exit_reason"], []).append(t)
    exit_rows = [
        {
            "reason": reason,
            "n_positions": len(rows),
            "pct_of_trades": round(len(rows) / n * 100.0, 2),
            "net_1x_r_sum": round(sum(r["net_1x_r"] for r in rows), 3),
            "net_1x_r_mean": round(sum(r["net_1x_r"] for r in rows) / len(rows), 4),
            "avg_hold_bars": round(sum(r["hold_bars"] for r in rows) / len(rows), 2),
            "avg_mfe_horizon_r": round(
                sum(r["mfe_horizon_r"] for r in rows) / len(rows), 3
            ),
        }
        for reason, rows in sorted(exit_buckets.items(), key=lambda kv: -len(kv[1]))
    ]

    # Runner chokehold (MFE >= 3R and >= 4R over full max_hold horizon)
    def _cut_stats(thresh: float) -> dict[str, Any]:
        hits = [t for t in trades if t["mfe_horizon_r"] >= thresh]
        if not hits:
            return {
                "count": 0,
                "pct_of_trades": 0.0,
                "cut_by_be_trail": 0,
                "cut_by_max_hold": 0,
                "hit_tp": 0,
                "hit_sl_before_run": 0,
                "mean_realized_r": None,
                "mean_mfe_horizon_r": None,
                "mean_r_gap_be_trail": None,
                "total_r_gap_be_trail": 0.0,
            }
        be = [t for t in hits if t["exit_reason"] == "BE_TRAIL"]
        mh = [t for t in hits if t["exit_reason"] == "MAX_HOLD"]
        tp = [t for t in hits if t["exit_reason"] == "TP"]
        sl = [t for t in hits if t["exit_reason"] == "SL"]
        be_gap = [t["mfe_horizon_r"] - t["gross_r"] for t in be]
        return {
            "count": len(hits),
            "pct_of_trades": round(len(hits) / n * 100.0, 2),
            "cut_by_be_trail": len(be),
            "cut_by_max_hold": len(mh),
            "hit_tp": len(tp),
            "hit_sl_before_run": len(sl),
            "mean_realized_r": _r4(float(np.mean([t["gross_r"] for t in hits]))),
            "mean_mfe_horizon_r": _r4(
                float(np.mean([t["mfe_horizon_r"] for t in hits]))
            ),
            "mean_r_gap_be_trail": _r4(float(np.mean(be_gap))) if be_gap else None,
            "total_r_gap_be_trail": round(float(sum(be_gap)), 2),
            "mean_r_gap_max_hold": _r4(
                float(np.mean([t["mfe_horizon_r"] - t["gross_r"] for t in mh]))
            )
            if mh
            else None,
            "total_r_gap_max_hold": round(
                float(sum(t["mfe_horizon_r"] - t["gross_r"] for t in mh)), 2
            ),
        }

    # SL-too-tight check: SL exits whose post-exit MFE reached >= 2R inside max_hold
    sl_rows = exit_buckets.get("SL", [])
    sl_then_2r = sum(1 for t in sl_rows if t["post_exit_mfe_r"] >= 2.0)

    # Yearly cost waterfall in R
    years = sorted({t["year"] for t in trades})
    yearly_r: list[dict[str, Any]] = []
    for yr in years:
        yr_rows = [t for t in trades if t["year"] == yr]
        yearly_r.append(
            {
                "year": yr,
                "n": len(yr_rows),
                "gross_r": round(sum(r["gross_r"] for r in yr_rows), 3),
                "cost_1x_r": round(-sum(r["cost_1x_r"] for r in yr_rows), 3),
                "cost_3x_r": round(-sum(r["cost_3x_r"] for r in yr_rows), 3),
                "swap_r": round(sum(r["swap_r"] for r in yr_rows), 3),
                "net_1x_r": round(sum(r["net_1x_r"] for r in yr_rows), 3),
                "net_3x_r": round(sum(r["net_3x_r"] for r in yr_rows), 3),
            }
        )

    # UTC session breakdown
    sess_order = ["ASIA_00_06", "LONDON_07_12", "NY_13_20", "LATE_21_23"]
    sessions: list[dict[str, Any]] = []
    for s_name in sess_order:
        s_rows = [t for t in trades if t["session"] == s_name]
        if not s_rows:
            continue
        sessions.append(
            {
                "session": s_name,
                "n": len(s_rows),
                "mean_gross_r": _r4(float(np.mean([r["gross_r"] for r in s_rows]))),
                "mean_net_1x_r": _r4(float(np.mean([r["net_1x_r"] for r in s_rows]))),
                "win_rate_pct": round(
                    sum(1 for r in s_rows if r["net_1x_r"] > 0) / len(s_rows) * 100.0, 2
                ),
            }
        )

    # Rolling 20-trade expectancy series
    win = 20
    roll_x: list[str] = []
    roll_y: list[float] = []
    if n >= win:
        arr = np.asarray(n1, dtype=float)
        for idx in range(win - 1, n):
            roll_x.append(trades[idx]["exit_date"])
            roll_y.append(round(float(np.mean(arr[idx - win + 1 : idx + 1])), 4))

    mu = float(np.mean(n1))
    sd = float(np.std(n1, ddof=1)) if n > 1 else 0.0
    # Cumulative 1x vs 3x R curve (daily / per-trade)
    cum1 = np.cumsum(n1)
    cum3 = np.cumsum(n3)
    eq_dates = [t["exit_date"] for t in trades]
    eq_eras = [t["era"] for t in trades]

    # Profit factor in R
    win_sum = sum(r for r in n1 if r > 0)
    loss_sum = abs(sum(r for r in n1 if r < 0))
    pf_1x = round(win_sum / loss_sum, 3) if loss_sum > 0 else None

    return {
        "status": "OK",
        "n_trades": n,
        "span_years": round(span_years, 2),
        "trades_per_year": round(n / max(span_years, 0.1), 1),
        "trades_per_week": round(n / max(span_years * 52.0, 1.0), 2),
        "rr_target": rr_target,
        "win_rate_1x_pct": round(sum(1 for r in n1 if r > 0) / n * 100.0, 2),
        "pf_1x": pf_1x,
        "cost_waterfall_r": {
            "gross_sum_r": round(sum_gross, 3),
            "cost_1x_sum_r": round(-sum_c1, 3),
            "cost_3x_sum_r": round(-sum_c3, 3),
            "swap_sum_r": round(sum_sw, 3),
            "net_1x_sum_r": round(float(sum(n1)), 3),
            "net_3x_sum_r": round(float(sum(n3)), 3),
            "mean_gross_r": _r4(float(np.mean(gross))),
            "mean_cost_1x_r": _r4(float(np.mean(c1))),
            "mean_cost_3x_r": _r4(float(np.mean(c3))),
            "mean_swap_r": _r4(float(np.mean(sw))),
            "mean_net_1x_r": _r4(mu),
            "mean_net_3x_r": _r4(float(np.mean(n3))),
            "cost_1x_pct_of_gross": round(sum_c1 / abs(sum_gross) * 100.0, 2)
            if sum_gross != 0
            else None,
            "swap_pct_of_gross": round(abs(sum_sw) / abs(sum_gross) * 100.0, 2)
            if sum_gross != 0
            else None,
            "yearly": yearly_r,
        },
        "exit_buckets": exit_rows,
        "runner_chokehold": {
            "mfe_ge_3r": _cut_stats(3.0),
            "mfe_ge_4r": _cut_stats(4.0),
            "sl_count": len(sl_rows),
            "sl_then_mfe_ge_2r": sl_then_2r,
            "sl_then_mfe_ge_2r_pct": round(sl_then_2r / len(sl_rows) * 100.0, 2)
            if sl_rows
            else 0.0,
        },
        "mae_mfe_quantiles": {
            "mae_p50_r": _r4(float(np.percentile([t["mae_r"] for t in trades], 50))),
            "mae_p90_r": _r4(float(np.percentile([t["mae_r"] for t in trades], 10))),
            "mfe_in_p50_r": _r4(
                float(np.percentile([t["mfe_in_r"] for t in trades], 50))
            ),
            "mfe_in_p90_r": _r4(
                float(np.percentile([t["mfe_in_r"] for t in trades], 90))
            ),
            "mfe_horizon_p75_r": _r4(
                float(np.percentile([t["mfe_horizon_r"] for t in trades], 75))
            ),
            "mfe_horizon_p90_r": _r4(
                float(np.percentile([t["mfe_horizon_r"] for t in trades], 90))
            ),
        },
        "sessions_utc": sessions,
        "rolling_expectancy": {
            "status": "OK" if roll_x else "NO_DATA",
            "window": win,
            "x": roll_x,
            "y": roll_y,
            "mu": _r4(mu),
            "sigma": _r4(sd),
            "band_lo": _r4(mu - 2.0 * sd / math.sqrt(win)),
            "band_hi": _r4(mu + 2.0 * sd / math.sqrt(win)),
        },
        "equity_1x_3x_r": {
            "status": "OK",
            "dates": eq_dates,
            "eras": eq_eras,
            "cum_1x_r": [round(float(v), 3) for v in cum1],
            "cum_3x_r": [round(float(v), 3) for v in cum3],
        },
        "scatter_points": [
            {
                "mae": t["mae_r"],
                "mfe": t["mfe_in_r"],
                "mfe_h": t["mfe_horizon_r"],
                "net_r": t["net_1x_r"],
                "adx": t["adx"],
                "atr_ratio": t["atr_ratio"],
                "hold": t["hold_bars"],
                "exit": t["exit_reason"],
                "era": t["era"],
            }
            for t in trades
        ],
    }


def _dev_grid_xau_or_btc(
    bars: PrecomputedBars,
    *,
    lookbacks: list[int],
    sl_mults: list[float],
    rr_target: float,
    exit_mode: str,
    max_hold: int,
    hurst_min: float,
    cost_fn: Any,
    apply_btc_swap: bool,
) -> dict[str, Any]:
    z: list[list[float | None]] = []
    for sl in sl_mults:
        row: list[float | None] = []
        for lb in lookbacks:
            tr = [
                t
                for t in _run_donchian_bars(
                    bars,
                    lookback=lb,
                    sl_mult=sl,
                    rr_target=rr_target,
                    exit_mode=exit_mode,
                    max_hold=max_hold,
                    hurst_min=hurst_min,
                    cost_fn=cost_fn,
                    apply_btc_swap=apply_btc_swap,
                )
                if t["era"] == "DEV_2020_2023"
            ]
            row.append(_r4(float(np.mean([t["net_1x_r"] for t in tr]))) if tr else None)
        z.append(row)
    flat = [v for row in z for v in row if v is not None]
    pos_frac = round(sum(1 for v in flat if v > 0) / len(flat), 3) if flat else None
    return {
        "status": "OK" if flat else "NO_DATA",
        "x_label": "Donchian lookback",
        "y_label": "SL ATR mult",
        "z_label": "DEV mean net 1x R",
        "x": lookbacks,
        "y": sl_mults,
        "z": z,
        "positive_cell_frac": pos_frac,
        "window": "DEV_2020_2023_ONLY",
    }


def _dev_grid_nas(
    bars: AssetBars,
    *,
    lookbacks: list[int],
    sl_mults: list[float],
    rr_target: float,
    exit_mode: str,
    max_hold: int,
    intraday_flat: IntradayFlatSchedule | None = None,
    bar_seconds: int = 3600,
) -> dict[str, Any]:
    z: list[list[float | None]] = []
    for sl in sl_mults:
        row: list[float | None] = []
        for lb in lookbacks:
            tr = [
                t
                for t in _run_nas_bars(
                    bars,
                    lookback=lb,
                    sl_mult=sl,
                    rr_target=rr_target,
                    exit_mode=exit_mode,
                    max_hold=max_hold,
                    intraday_flat=intraday_flat,
                    bar_seconds=bar_seconds,
                )
                if t["era"] == "DEV_2020_2023"
            ]
            row.append(_r4(float(np.mean([t["net_1x_r"] for t in tr]))) if tr else None)
        z.append(row)
    flat = [v for row in z for v in row if v is not None]
    pos_frac = round(sum(1 for v in flat if v > 0) / len(flat), 3) if flat else None
    return {
        "status": "OK" if flat else "NO_DATA",
        "x_label": "Donchian lookback",
        "y_label": "SL ATR mult",
        "z_label": "DEV mean net 1x R",
        "x": lookbacks,
        "y": sl_mults,
        "z": z,
        "positive_cell_frac": pos_frac,
        "window": "DEV_2020_2023_ONLY",
    }


def _paired_summary(active: dict[str, Any], fixed: dict[str, Any]) -> dict[str, Any]:
    if active.get("status") != "OK" or fixed.get("status") != "OK":
        return {"status": "NO_DATA"}
    return {
        "status": "OK",
        "active_mode_mean_1x_r": active["cost_waterfall_r"]["mean_net_1x_r"],
        "fixed_mode_mean_1x_r": fixed["cost_waterfall_r"]["mean_net_1x_r"],
        "delta_active_minus_fixed_r": _r4(
            active["cost_waterfall_r"]["mean_net_1x_r"]
            - fixed["cost_waterfall_r"]["mean_net_1x_r"]
        ),
        "active_mfe_ge_3r_be_cuts": active["runner_chokehold"]["mfe_ge_3r"][
            "cut_by_be_trail"
        ],
        "fixed_mfe_ge_3r_tp_hits": fixed["runner_chokehold"]["mfe_ge_3r"]["hit_tp"],
    }


def _bottleneck_tags(
    summary: dict[str, Any], *, risk_pct: float | None, swap_status: str
) -> list[str]:
    tags: list[str] = []
    if summary.get("status") != "OK":
        return ["NO_TRADE_ANATOMY_DATA"]
    cw = summary["cost_waterfall_r"]
    ch = summary["runner_chokehold"]
    if risk_pct is not None and risk_pct <= 0.25:
        tags.append(f"RISK_PCT_LOW ({risk_pct}%)")
    if summary["trades_per_week"] < 1.0:
        tags.append(f"FREQ_LOW ({summary['trades_per_week']}/wk)")
    if cw["mean_net_1x_r"] <= 0:
        tags.append("NEGATIVE_NET_EXPECTANCY_1X")
    elif cw["mean_net_3x_r"] <= 0:
        tags.append("FRAGILE_AT_3X_COST")
    if (
        cw["cost_1x_pct_of_gross"] is not None
        and abs(cw["cost_1x_pct_of_gross"]) >= 25.0
    ):
        tags.append(f"HIGH_COST_DRAG ({cw['cost_1x_pct_of_gross']}%_of_gross)")
    if ch["mfe_ge_3r"]["cut_by_be_trail"] > 0:
        tags.append(
            f"BE_TRAIL_CUTS_3R_RUNNERS ({ch['mfe_ge_3r']['cut_by_be_trail']}/{ch['mfe_ge_3r']['count']})"
        )
    if ch["mfe_ge_3r"]["cut_by_max_hold"] > 0:
        tags.append(
            f"MAX_HOLD_CUTS_3R_RUNNERS ({ch['mfe_ge_3r']['cut_by_max_hold']}/{ch['mfe_ge_3r']['count']})"
        )
    if swap_status == "UNKNOWN":
        tags.append("SWAP_UNKNOWN")
    return tags


def _parquet_span_years(df: pd.DataFrame) -> float:
    ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "ts"
    ts = pd.to_datetime(df[ts_col], utc=True)
    return max(0.1, (ts.max() - ts.min()).total_seconds() / (365.25 * 86400.0))


def _xau_spread_check(df: pd.DataFrame) -> dict[str, Any]:
    if "spread" not in df.columns:
        return {"status": "NO_DATA"}
    sp = pd.Series(pd.to_numeric(df["spread"], errors="coerce")).dropna()
    if sp.empty:
        return {"status": "NO_DATA"}
    # Check price decimal precision in parquet to avoid guessing point size.
    med_pts = float(sp.median())
    return {
        "parquet_spread_points_median": round(med_pts, 1),
        "parquet_spread_points_p90": round(float(sp.quantile(0.90)), 1),
        "note": "Task Packet #6 used fixed cost_px=0.34 (The5ers Raw+$4/lot). Verify Exness Standard point size before treating 0.34 as live cost.",
    }


def _fixed_cost_fn(cost_1x: float, cost_3x: float) -> Any:
    def _fn(_entry: float) -> tuple[float, float]:
        return (cost_1x, cost_3x)

    return _fn


def compute_all_anatomy(root: Path) -> dict[str, Any]:
    """Compute real trade-level anatomy & DEV plateau grids for supported instruments."""
    # Cleanly reuse existing rate regime loader (uses repo RATES_CSV)
    rate_events = (
        _load_rate_regime_series()
        if (root / RATES_CSV).exists() or RATES_CSV.exists()
        else []
    )
    out: dict[str, Any] = {}

    # 1. XAUUSDm (calibrated canonical: dc=16, sl=2.25, rr=3.0, BE_TRAIL_1_5, max_hold=48, cost=0.34)
    xau_path = root / "data/historical/xauusdm_2015_2026_h4.parquet"
    if xau_path.exists():
        df_xau = pd.read_parquet(xau_path)
        span_x = _parquet_span_years(df_xau)
        xbars = precompute_bars(
            df_xau,
            lookbacks=(12, 16, 20, 24, 28),
            is_24_7=False,
            rate_events=rate_events,
        )
        x_cost = _fixed_cost_fn(0.34, 1.02)
        x_active = _summarize_trades(
            _run_donchian_bars(
                xbars,
                lookback=16,
                sl_mult=2.25,
                rr_target=3.0,
                exit_mode="BE_TRAIL_1_5",
                max_hold=48,
                hurst_min=0.0,
                cost_fn=x_cost,
                apply_btc_swap=False,
            ),
            span_years=span_x,
            rr_target=3.0,
        )
        x_fixed = _summarize_trades(
            _run_donchian_bars(
                xbars,
                lookback=16,
                sl_mult=2.25,
                rr_target=3.0,
                exit_mode="FIXED",
                max_hold=48,
                hurst_min=0.0,
                cost_fn=x_cost,
                apply_btc_swap=False,
            ),
            span_years=span_x,
            rr_target=3.0,
        )
        x_exness = _summarize_trades(
            _run_donchian_bars(
                xbars,
                lookback=16,
                sl_mult=2.25,
                rr_target=3.0,
                exit_mode="BE_TRAIL_1_5",
                max_hold=48,
                hurst_min=0.0,
                cost_fn=_fixed_cost_fn(0.60, 1.80),
                apply_btc_swap=False,
            ),
            span_years=span_x,
            rr_target=3.0,
        )
        x_grid = _dev_grid_xau_or_btc(
            xbars,
            lookbacks=[12, 16, 20, 24, 28],
            sl_mults=[1.5, 1.75, 2.0, 2.25, 2.5],
            rr_target=3.0,
            exit_mode="BE_TRAIL_1_5",
            max_hold=48,
            hurst_min=0.0,
            cost_fn=x_cost,
            apply_btc_swap=False,
        )
        out["XAUUSDm"] = {
            "status": "OK",
            "source_parquet": "data/historical/xauusdm_2015_2026_h4.parquet",
            "spec_label": "XAU_H4_DC16_SL2.25_RR3.0_BE_TRAIL_1_5_MH48 (Task #6 cost_px=0.34)",
            "cost_model": "fixed $0.34/oz 1x ($1.02 3x) The5ers Raw+$4/lot proxy; swap=UNKNOWN",
            "exness_spread_check": _xau_spread_check(df_xau),
            "exness_proxy_sensitivity_0_60": {
                "mean_net_1x_r": x_exness["cost_waterfall_r"]["mean_net_1x_r"],
                "mean_net_3x_r": x_exness["cost_waterfall_r"]["mean_net_3x_r"],
                "cost_1x_pct_of_gross": x_exness["cost_waterfall_r"][
                    "cost_1x_pct_of_gross"
                ],
            },
            "active": x_active,
            "paired_fixed": x_fixed,
            "paired_comparison": _paired_summary(x_active, x_fixed),
            "plateau_grid_dev": x_grid,
            "bottlenecks": _bottleneck_tags(
                x_active, risk_pct=0.25, swap_status="UNKNOWN"
            ),
        }
    else:
        out["XAUUSDm"] = {
            "status": "NO_DATA",
            "reason": "xauusdm_2015_2026_h4.parquet missing",
        }

    # 2. USTECm (NAS100 calibrated: NAS_H1_DONCHIAN_NY_V1, lb=20, sl=2.25, rr=2.5, BE_TRAIL_1_5, max_hold=36)
    nas_path = root / "data/historical/ustecm_2016_2026_h1.parquet"
    if nas_path.exists():
        nas_model = load_cost_model(
            "USTECm", config_path=root / "config/cost_models.yaml"
        )
        nas_flat = nas_model.execution_profile.intraday_flat
        nas_bar_s = timeframe_seconds(
            nas_model.execution_profile.atr_trailing_timeframe
        )
        df_nas = pd.read_parquet(nas_path)
        span_n = _parquet_span_years(df_nas)
        nbars = precompute_asset_bars(
            df_nas,
            dc_periods=(14, 18, 20, 24, 28),
            ema_periods=(20,),
            rate_events=rate_events,
        )
        n_active = _summarize_trades(
            _run_nas_bars(
                nbars,
                lookback=20,
                sl_mult=2.25,
                rr_target=2.5,
                exit_mode="BE_TRAIL_1_5",
                max_hold=36,
                intraday_flat=nas_flat,
                bar_seconds=nas_bar_s,
            ),
            span_years=span_n,
            rr_target=2.5,
        )
        n_fixed = _summarize_trades(
            _run_nas_bars(
                nbars,
                lookback=20,
                sl_mult=2.25,
                rr_target=2.5,
                exit_mode="FIXED",
                max_hold=36,
                intraday_flat=nas_flat,
                bar_seconds=nas_bar_s,
            ),
            span_years=span_n,
            rr_target=2.5,
        )
        n_grid = _dev_grid_nas(
            nbars,
            lookbacks=[14, 18, 20, 24, 28],
            sl_mults=[1.5, 1.75, 2.0, 2.25, 2.5],
            rr_target=2.5,
            exit_mode="BE_TRAIL_1_5",
            max_hold=36,
            intraday_flat=nas_flat,
            bar_seconds=nas_bar_s,
        )
        out["USTECm"] = {
            "status": "OK",
            "source_parquet": "data/historical/ustecm_2016_2026_h1.parquet",
            "spec_label": "NAS_H1_DONCHIAN_NY_V1_LB20_SL2.25_RR2.5_BE_TRAIL_1_5_MH36",
            "cost_model": "max(0.85pt, 0.6bps) 1x / 3x; swap=UNKNOWN",
            "active": n_active,
            "paired_fixed": n_fixed,
            "paired_comparison": _paired_summary(n_active, n_fixed),
            "plateau_grid_dev": n_grid,
            "bottlenecks": _bottleneck_tags(
                n_active, risk_pct=0.15, swap_status="UNKNOWN"
            ),
        }
    else:
        out["USTECm"] = {
            "status": "NO_DATA",
            "reason": "ustecm_2016_2026_h1.parquet missing",
        }

    # 3. BTCUSDm (Task #6 canonical dc=28, sl=2.0, rr=3.5, FIXED, mh=32, hurst=0.54 + Squeeze candidate)
    btc_path = root / "data/historical/btcusdt_binance_2017_2026_h4.parquet"
    if btc_path.exists():
        df_btc = pd.read_parquet(btc_path)
        span_b = _parquet_span_years(df_btc)
        bbars = precompute_bars(
            df_btc,
            lookbacks=(16, 20, 24, 28, 32),
            is_24_7=True,
            rate_events=rate_events,
        )
        b_fixed = _summarize_trades(
            _run_donchian_bars(
                bbars,
                lookback=28,
                sl_mult=2.0,
                rr_target=3.5,
                exit_mode="FIXED",
                max_hold=32,
                hurst_min=0.54,
                cost_fn=proportional_btc_cost,
                apply_btc_swap=True,
            ),
            span_years=span_b,
            rr_target=3.5,
        )
        b_trail = _summarize_trades(
            _run_donchian_bars(
                bbars,
                lookback=28,
                sl_mult=2.0,
                rr_target=3.5,
                exit_mode="BE_TRAIL_1_5",
                max_hold=32,
                hurst_min=0.54,
                cost_fn=proportional_btc_cost,
                apply_btc_swap=True,
            ),
            span_years=span_b,
            rr_target=3.5,
        )
        # Squeeze expansion candidate (exact stage1_winner from data/btcusd_alpha_report.json)
        sq_bars = precompute_btc_bars(
            df_btc, dc_periods=(16, 20, 24), ema_periods=(20,)
        )
        sq_spec_f = AlphaSpec(
            "BTC_SQUEEZE_EXPANSION_V1",
            lookback=16,
            sl_mult=2.0,
            rr_target=3.0,
            exit_mode="FIXED",
            hurst_min=0.50,
            max_hold=36,
        )
        sq_spec_t = AlphaSpec(
            "BTC_SQUEEZE_EXPANSION_V1",
            lookback=16,
            sl_mult=2.0,
            rr_target=3.0,
            exit_mode="BE_TRAIL_1_5",
            hurst_min=0.50,
            max_hold=36,
        )
        sq_fixed = _summarize_trades(
            _run_btc_squeeze(sq_bars, sq_spec_f), span_years=span_b, rr_target=3.0
        )
        sq_trail = _summarize_trades(
            _run_btc_squeeze(sq_bars, sq_spec_t), span_years=span_b, rr_target=3.0
        )
        b_grid = _dev_grid_xau_or_btc(
            bbars,
            lookbacks=[16, 20, 24, 28, 32],
            sl_mults=[1.5, 2.0, 2.5, 3.0],
            rr_target=3.5,
            exit_mode="FIXED",
            max_hold=32,
            hurst_min=0.54,
            cost_fn=proportional_btc_cost,
            apply_btc_swap=True,
        )
        out["BTCUSDm"] = {
            "status": "OK",
            "source_parquet": "data/historical/btcusdt_binance_2017_2026_h4.parquet",
            "spec_label": "BTC_H4_DC28_SL2.0_RR3.5_FIXED_MH32_H0.54 (Task #6 + prop bps + Exness swap)",
            "cost_model": "max($12, 10bps) 1x / max($36, 30bps) 3x + pinned swap_long=-983.6pts (3x Fri) / short=0",
            "active": b_fixed,
            "paired_trail": b_trail,
            "paired_comparison": _paired_summary(b_trail, b_fixed),
            "candidate_squeeze_fixed": sq_fixed,
            "candidate_squeeze_be_trail": sq_trail,
            "plateau_grid_dev": b_grid,
            "bottlenecks": _bottleneck_tags(
                b_fixed, risk_pct=0.0, swap_status="VERIFIED"
            ),
        }
    else:
        out["BTCUSDm"] = {
            "status": "NO_DATA",
            "reason": "btcusdt_binance_2017_2026_h4.parquet missing",
        }

    # 4. USDJPYm — ARCH06_LONG_SHORT_BE_TRAIL_1_5 (TSMOM 120b, z=0.5, SL=2.5, RR=3.0, BE_TRAIL_1_5, MH=48)
    jpy_path = root / "data/historical/usdjpym_2016_2026_h4.parquet"
    cost_yaml = root / "config/cost_models.yaml"
    if jpy_path.exists() and cost_yaml.exists():
        from engine.shared.cost_model import compute_symmetrical_cost_r
        from scripts.falsify_usdjpy_h4 import _build_arch06_signals, _load_bars

        jpy_model = load_cost_model("USDJPYm", config_path=cost_yaml)
        jpy_bars = _load_bars(jpy_path)
        span_j = max(
            0.1,
            (int(jpy_bars.epochs[-1]) - int(jpy_bars.epochs[0])) / (365.25 * 86400.0),
        )

        def _run_usdjpy_arch06(
            *,
            mom_lb: int,
            sl_mult: float,
            rr_target: float,
            exit_mode: str,
            max_hold: int,
        ) -> list[dict[str, Any]]:
            sigs = _build_arch06_signals(
                jpy_bars,
                mom_lb=mom_lb,
                z_thresh=0.5,
                vol_pct_floor=0.25,
                long_only=False,
            )
            n_b = len(jpy_bars.c)
            next_free = 0
            rows: list[dict[str, Any]] = []
            for idx in range(n_b - max_hold - 1):
                if idx < next_free:
                    continue
                sig = int(sigs[idx])
                if (
                    sig == 0
                    or not math.isfinite(jpy_bars.atr[idx])
                    or float(jpy_bars.atr[idx]) <= 0.0
                ):
                    continue
                entry = float(jpy_bars.o[idx + 1])
                sl_d = sl_mult * float(jpy_bars.atr[idx])
                c1_px = entry * (jpy_model.total_roundtrip_bps / 10_000.0)
                c3_px = c1_px * 3.0
                tr, next_free = _simulate_trade_detail(
                    o=jpy_bars.o,
                    h=jpy_bars.h,
                    l=jpy_bars.l,
                    c=jpy_bars.c,
                    atr_arr=jpy_bars.atr,
                    epochs=jpy_bars.epochs,
                    i=idx,
                    sig=sig,
                    sl_mult=sl_mult,
                    rr_target=rr_target,
                    exit_mode=exit_mode,
                    max_hold=max_hold,
                    cost_1x_px=c1_px,
                    cost_3x_px=c3_px,
                    apply_btc_swap=False,
                )
                # Apply verified SSOT proportional Exness swap (3x Wed, business-day rollover)
                exit_ep = int(
                    datetime.strptime(tr["exit_utc"], "%Y-%m-%d %H:%M")
                    .replace(tzinfo=UTC)
                    .timestamp()
                )
                _, swap_r, _ = compute_symmetrical_cost_r(
                    entry_px=entry,
                    sl_dist=sl_d,
                    entry_epoch=int(tr["epoch_s"]),
                    exit_epoch=exit_ep,
                    direction=sig,
                    model=jpy_model,
                    cost_mult=1.0,
                )
                tr["swap_r"] = round(float(swap_r), 4)
                tr["net_1x_r"] = round(
                    float(tr["gross_r"]) - float(tr["cost_1x_r"]) + float(swap_r), 4
                )
                tr["net_3x_r"] = round(
                    float(tr["gross_r"]) - float(tr["cost_3x_r"]) + float(swap_r), 4
                )
                tr["adx"] = 0.0
                tr["atr_ratio"] = 1.0
                rows.append(tr)
            return rows

        j_active = _summarize_trades(
            _run_usdjpy_arch06(
                mom_lb=120,
                sl_mult=2.5,
                rr_target=3.0,
                exit_mode="BE_TRAIL_1_5",
                max_hold=48,
            ),
            span_years=span_j,
            rr_target=3.0,
        )
        j_fixed = _summarize_trades(
            _run_usdjpy_arch06(
                mom_lb=120, sl_mult=2.5, rr_target=3.0, exit_mode="FIXED", max_hold=48
            ),
            span_years=span_j,
            rr_target=3.0,
        )
        j_lbs = [60, 90, 120, 150, 180]
        j_sls = [1.75, 2.0, 2.5, 3.0, 3.5]
        j_z: list[list[float | None]] = []
        for sl_m in j_sls:
            j_row: list[float | None] = []
            for lb_m in j_lbs:
                dev_tr = [
                    t
                    for t in _run_usdjpy_arch06(
                        mom_lb=lb_m,
                        sl_mult=sl_m,
                        rr_target=3.0,
                        exit_mode="BE_TRAIL_1_5",
                        max_hold=48,
                    )
                    if t["era"] == "DEV_2020_2023"
                ]
                j_row.append(
                    _r4(float(np.mean([t["net_1x_r"] for t in dev_tr])))
                    if dev_tr
                    else None
                )
            j_z.append(j_row)
        j_flat = [v for row in j_z for v in row if v is not None]
        j_grid = {
            "status": "OK" if j_flat else "NO_DATA",
            "x_label": "TSMOM lookback (H4 bars)",
            "y_label": "SL ATR mult",
            "z_label": "DEV mean net 1x R",
            "x": j_lbs,
            "y": j_sls,
            "z": j_z,
            "positive_cell_frac": round(
                sum(1 for v in j_flat if v > 0) / len(j_flat), 3
            )
            if j_flat
            else None,
            "window": "DEV_2020_2023_ONLY",
        }
        out["USDJPYm"] = {
            "status": "OK",
            "source_parquet": "data/historical/usdjpym_2016_2026_h4.parquet",
            "spec_label": "USDJPY_H4_ARCH06_TSMOM120_Z0.5_SL2.5_RR3.0_BE_TRAIL_1_5_MH48",
            "cost_model": (
                f"{jpy_model.total_roundtrip_bps:.4f} bps RT 1x / "
                f"{jpy_model.total_roundtrip_bps * 3.0:.4f} bps 3x + "
                f"Exness swap ({jpy_model.swap_long_bps_per_night}/{jpy_model.swap_short_bps_per_night} bps, 3x day={jpy_model.swap_triple_day})"
            ),
            "active": j_active,
            "paired_fixed": j_fixed,
            "paired_comparison": _paired_summary(j_active, j_fixed),
            "plateau_grid_dev": j_grid,
            "bottlenecks": _bottleneck_tags(
                j_active, risk_pct=0.12, swap_status="VERIFIED"
            ),
        }
    else:
        out["USDJPYm"] = {
            "status": "NO_DATA",
            "reason": "usdjpym_2016_2026_h4.parquet or config/cost_models.yaml missing",
            "bottlenecks": ["NO_TRADE_ANATOMY_DATA"],
        }
    return out


def build_diagnostic_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract compact AI-readable summary (no full scatter arrays) for data/diagnostic_summary.json."""
    inst_out: dict[str, Any] = {}
    for key, inst in payload["instruments"].items():
        an_raw = inst.get("anatomy")
        an: dict[str, Any] = (
            an_raw if isinstance(an_raw, dict) else {"status": "NO_DATA"}
        )
        active_raw = an.get("active") if an.get("status") == "OK" else None
        active: dict[str, Any] | None = (
            active_raw if isinstance(active_raw, dict) else None
        )
        entry: dict[str, Any] = {
            "verdict": inst["status"]["verdict"],
            "swap_status": inst["status"]["swap"],
            "honesty_triggered": inst["backtest"]["honesty"]["triggered_count"],
            "honesty_evaluated": inst["backtest"]["honesty"]["evaluated_count"],
            "honesty_flags": [
                {"id": f["id"], "triggered": f["triggered"], "value": f["value"]}
                for f in inst["backtest"]["honesty"]["flags"]
            ],
            "anatomy_status": an.get("status", "NO_DATA"),
            "bottlenecks": an.get("bottlenecks", []),
        }
        if active is not None and active.get("status") == "OK":
            entry["spec_label"] = an.get("spec_label")
            entry["cost_model"] = an.get("cost_model")
            entry["n_trades"] = active["n_trades"]
            entry["span_years"] = active["span_years"]
            entry["trades_per_year"] = active["trades_per_year"]
            entry["trades_per_week"] = active["trades_per_week"]
            entry["win_rate_1x_pct"] = active["win_rate_1x_pct"]
            entry["pf_1x"] = active["pf_1x"]
            entry["cost_waterfall_r"] = active["cost_waterfall_r"]
            entry["exit_buckets"] = active["exit_buckets"]
            entry["runner_chokehold"] = active["runner_chokehold"]
            entry["mae_mfe_quantiles"] = active["mae_mfe_quantiles"]
            entry["sessions_utc"] = active["sessions_utc"]
            entry["paired_comparison"] = an.get("paired_comparison")
            if "exness_spread_check" in an:
                entry["exness_spread_check"] = an["exness_spread_check"]
                entry["exness_proxy_sensitivity_0_60"] = an[
                    "exness_proxy_sensitivity_0_60"
                ]
            if "candidate_squeeze_fixed" in an:
                sqf: dict[str, Any] = an["candidate_squeeze_fixed"]
                sqt: dict[str, Any] = an["candidate_squeeze_be_trail"]
                entry["candidate_squeeze_comparison"] = {
                    "spec": "BTC_SQUEEZE_EXPANSION_V1 lb=16 sl=2.0 rr=3.0 hurst=0.50 mh=36 (prop bps + Exness swap)",
                    "fixed": {
                        "n": sqf.get("n_trades"),
                        "trades_per_week": sqf.get("trades_per_week"),
                        "cost_waterfall_r": {
                            k: sqf["cost_waterfall_r"][k]
                            for k in (
                                "mean_gross_r",
                                "mean_cost_1x_r",
                                "mean_cost_3x_r",
                                "mean_swap_r",
                                "mean_net_1x_r",
                                "mean_net_3x_r",
                                "cost_1x_pct_of_gross",
                                "swap_pct_of_gross",
                            )
                        },
                        "exit_buckets": sqf.get("exit_buckets"),
                        "runner_chokehold": sqf.get("runner_chokehold"),
                    },
                    "be_trail_1_5": {
                        "n": sqt.get("n_trades"),
                        "trades_per_week": sqt.get("trades_per_week"),
                        "cost_waterfall_r": {
                            k: sqt["cost_waterfall_r"][k]
                            for k in (
                                "mean_gross_r",
                                "mean_cost_1x_r",
                                "mean_cost_3x_r",
                                "mean_swap_r",
                                "mean_net_1x_r",
                                "mean_net_3x_r",
                                "cost_1x_pct_of_gross",
                                "swap_pct_of_gross",
                            )
                        },
                        "exit_buckets": sqt.get("exit_buckets"),
                        "runner_chokehold": sqt.get("runner_chokehold"),
                    },
                }
            grid = an.get("plateau_grid_dev")
            if isinstance(grid, dict) and grid.get("status") == "OK":
                entry["plateau_grid_dev"] = {
                    "status": "OK",
                    "window": grid["window"],
                    "positive_cell_frac": grid["positive_cell_frac"],
                    "x_label": grid["x_label"],
                    "y_label": grid["y_label"],
                    "x": grid["x"],
                    "y": grid["y"],
                    "z": grid["z"],
                }
        else:
            entry["reason"] = an.get("reason", "NO_DATA")
        inst_out[key] = entry

    return {
        "meta": payload["meta"],
        "portfolio": {
            "demo_status": payload["portfolio"]["demo"]["status"],
            "demo_trades_rows": payload["portfolio"]["demo"]["trades_rows"],
            "real_status": payload["portfolio"]["real"]["status"],
            "real_message": payload["portfolio"]["real"]["message"],
            "correlation": payload["portfolio"]["correlation"],
            "recommended_portfolio_xau_nas": payload["portfolio"]["exposure"][
                "recommended"
            ],
        },
        "instruments": inst_out,
    }
