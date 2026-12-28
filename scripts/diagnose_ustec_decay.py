# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false
"""Read-only diagnosis of USTECm H1 INTRADAY_FLAT DEV -> RECENCY decay.

Reproduces the exact ``recalibrate_symmetrical.py`` trade stream for USTECm H1
(NAS_H1_DONCHIAN_NY_V1: LB20, SL2.25, RR2.5, BE_TRAIL_1_5, MH36, 13..20 UTC, ADX>=18,
hard_intraday_flat=True) using SSOT costs from ``config/cost_models.yaml`` and gate
thresholds from ``config/validation_gates.yaml``.

Does NOT modify any strategy, config, gate, or database.
Does NOT perform parameter sweeping or fitting on ``RECENCY_2024_2026``.

Writes ``data/ustec_decay_diagnosis.json``.
"""

from __future__ import annotations

import argparse
import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from engine.shared.cost_model import (
    InstrumentCostModel,
    compute_symmetrical_cost_r,
    count_business_rollovers,
    is_at_or_after_intraday_flat_open,
    is_intraday_flat_bar_close,
    load_cost_model,
    load_validation_gate,
)
from scripts.calibrate_eur_nas import precompute_asset_bars
from scripts.calibrate_xau_btc import EPOCH_2020, EPOCH_2024
from scripts.falsifier_gate import evaluate_falsifier_gate
from scripts.recalibrate_symmetrical import _era
from scripts.walkforward_long_horizon import RATES_CSV, _load_rate_regime_series

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_COST_YAML = ROOT / "config" / "cost_models.yaml"
DEFAULT_GATES_YAML = ROOT / "config" / "validation_gates.yaml"
DEFAULT_PARQUET = ROOT / "data" / "historical" / "ustecm_2016_2026_h1.parquet"
DEFAULT_OUT = ROOT / "data" / "ustec_decay_diagnosis.json"

BOOTSTRAP_DRAWS = 10_000
BOOTSTRAP_SEED = 42
POST_FLAT_HORIZON_BARS = 24
DONCHIAN_LB = 20
SL_ATR_MULT = 2.25
RR_TARGET = 2.5
SIGNAL_HOUR_MIN = 13
SIGNAL_HOUR_MAX = 20
SIGNAL_ADX_MIN = 18.0
BAR_SECONDS_H1 = 3600


@dataclass(frozen=True)
class DiagTrade:
    """Detailed single-trade diagnostic record (read-only)."""

    entry_epoch: int
    exit_epoch: int
    year: int
    half_year: str
    era: str
    signal_hour_utc: int
    entry_hour_utc: int
    exit_hour_utc: int
    side: str
    exit_reason: str
    exit_subtype: str
    hold_bars: int
    entry_px: float
    sl_dist_px: float
    atr_px: float
    atr_bps: float
    sl_dist_bps: float
    atr_ratio: float
    adx: float
    mfe_in_r: float
    mae_in_r: float
    trail_activated: bool
    flat_next_day_gap: bool
    post_flat_would_hit_tp: bool | None
    post_flat_would_hit_sl: bool | None
    post_flat_max_favorable_r: float | None
    swap_units: int
    gross_r: float
    cost_1x_r: float
    swap_r: float
    net_1x_r: float
    net_3x_r: float


def _r4(val: float | None) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return round(float(val), 4)


def _r2(val: float | None) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return round(float(val), 2)


def _max_dd_r(net_rs: list[float]) -> float:
    """Cumulative peak-to-trough drawdown in R units."""
    if not net_rs:
        return 0.0
    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    for r in net_rs:
        cum += r
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
    return max_dd


def _summarize_trades(trades: list[DiagTrade]) -> dict[str, Any]:
    """Compute core trade metrics with full gross/cost/swap/net decomposition."""
    n = len(trades)
    if n == 0:
        return {
            "n": 0,
            "wr_pct": None,
            "gross_sum_r": 0.0,
            "gross_mean_r": None,
            "cost_1x_sum_r": 0.0,
            "cost_1x_mean_r": None,
            "swap_sum_r": 0.0,
            "swap_mean_r": None,
            "swap_units": 0,
            "net_1x_sum_r": 0.0,
            "net_1x_mean_r": None,
            "net_3x_mean_r": None,
            "pf_1x": None,
            "max_dd_r": 0.0,
            "cost_pct_of_gross": None,
            "swap_pct_of_gross": None,
        }
    gross = [t.gross_r for t in trades]
    cost1 = [t.cost_1x_r for t in trades]
    swap = [t.swap_r for t in trades]
    net1 = [t.net_1x_r for t in trades]
    net3 = [t.net_3x_r for t in trades]
    wins = sum(r for r in net1 if r > 0.0)
    losses = abs(sum(r for r in net1 if r < 0.0))
    gross_sum = float(sum(gross))
    cost_sum = float(sum(cost1))
    swap_sum = float(sum(swap))
    cost_pct = (cost_sum / gross_sum * 100.0) if gross_sum > 1e-9 else None
    swap_pct = (abs(swap_sum) / gross_sum * 100.0) if gross_sum > 1e-9 else None
    return {
        "n": n,
        "wr_pct": _r2(sum(1 for r in net1 if r > 0.0) / n * 100.0),
        "gross_sum_r": round(gross_sum, 3),
        "gross_mean_r": _r4(gross_sum / n),
        "cost_1x_sum_r": round(-cost_sum, 3),
        "cost_1x_mean_r": _r4(cost_sum / n),
        "swap_sum_r": round(swap_sum, 3),
        "swap_mean_r": _r4(swap_sum / n),
        "swap_units": int(sum(t.swap_units for t in trades)),
        "net_1x_sum_r": round(float(sum(net1)), 3),
        "net_1x_mean_r": _r4(float(np.mean(net1))),
        "net_3x_mean_r": _r4(float(np.mean(net3))),
        "pf_1x": round(wins / losses, 3) if losses > 0.0 else None,
        "max_dd_r": round(_max_dd_r(net1), 3),
        "cost_pct_of_gross": _r2(cost_pct),
        "swap_pct_of_gross": _r2(swap_pct),
    }


def _check_post_flat_path(
    *,
    h: np.ndarray,
    l: np.ndarray,
    sig: int,
    entry: float,
    sl_d: float,
    initial_stop_px: float,
    tp_px: float,
    exit_k: int,
    horizon: int = POST_FLAT_HORIZON_BARS,
) -> tuple[bool, bool, float]:
    """Diagnostic-only check of next ``horizon`` bars after an INTRADAY_FLAT cut."""
    end_idx = min(len(h) - 1, exit_k + horizon)
    hit_tp = False
    hit_sl = False
    max_fav = 0.0
    for m in range(exit_k + 1, end_idx + 1):
        hm, lm = float(h[m]), float(l[m])
        if sig == 1:
            max_fav = max(max_fav, (hm - entry) / sl_d)
            if not hit_tp and not hit_sl:
                if lm <= initial_stop_px:
                    hit_sl = True
                elif hm >= tp_px:
                    hit_tp = True
        else:
            max_fav = max(max_fav, (entry - lm) / sl_d)
            if not hit_tp and not hit_sl:
                if hm >= initial_stop_px:
                    hit_sl = True
                elif lm <= tp_px:
                    hit_tp = True
    return hit_tp, hit_sl, max_fav


def _simulate_diagnostic(
    *,
    df_raw: pd.DataFrame,
    model: InstrumentCostModel,
    rate_events: list[tuple[int, str]],
    bar_close_pre_rollover: bool = False,
) -> list[DiagTrade]:
    """Simulate USTECm H1 INTRADAY_FLAT with exact per-trade diagnostic fields."""
    bars = precompute_asset_bars(
        df_raw, dc_periods=(DONCHIAN_LB,), ema_periods=(20,), rate_events=rate_events
    )
    up, lo = bars.donchian[DONCHIAN_LB]
    n_bars = len(bars.c)
    signals = np.zeros(n_bars, dtype=int)
    for i in range(140, n_bars):
        if (
            SIGNAL_HOUR_MIN <= int(bars.hours[i]) <= SIGNAL_HOUR_MAX
            and math.isfinite(bars.adx[i])
            and float(bars.adx[i]) >= SIGNAL_ADX_MIN
        ):
            if np.isfinite(up[i]) and bars.c[i] > up[i]:
                signals[i] = 1
            elif np.isfinite(lo[i]) and bars.c[i] < lo[i]:
                signals[i] = -1

    max_hold = model.execution_profile.max_hold_bars
    trail_mult = model.execution_profile.trail_atr_mult
    trades: list[DiagTrade] = []
    next_free = 0
    for i in range(n_bars - max_hold - 1):
        if i < next_free:
            continue
        sig = int(signals[i])
        if sig == 0:
            continue
        atr_v = float(bars.atr[i])
        atr_med_v = float(bars.atr_med[i])
        adx_v = float(bars.adx[i])
        if not math.isfinite(atr_v) or atr_v <= 0.0:
            continue
        entry = float(bars.o[i + 1])
        entry_ep = int(bars.epochs[i + 1])
        flat_sched = model.execution_profile.intraday_flat
        if flat_sched is None:
            raise ValueError(
                f"Missing execution_profile.intraday_flat for {model.symbol}"
            )
        if is_at_or_after_intraday_flat_open(
            entry_ep, flat_sched
        ) or is_intraday_flat_bar_close(entry_ep, BAR_SECONDS_H1, flat_sched):
            continue

        sl_d = SL_ATR_MULT * atr_v
        tp_d = RR_TARGET * sl_d
        initial_stop_px = entry - sig * sl_d
        stop_px = initial_stop_px
        tp_px = entry + sig * tp_d
        peak_px = entry
        mfe_in = 0.0
        mae_in = 0.0
        trail_activated = False
        raw_r = 0.0
        exit_k = min(n_bars - 1, i + max_hold)
        exit_reason = "MAX_HOLD"
        exit_subtype = "MAX_HOLD"
        flat_gap = False
        entry_dt = datetime.fromtimestamp(entry_ep, tz=UTC)
        entry_date = entry_dt.date()

        for k in range(i + 1, min(n_bars, i + 1 + max_hold)):
            hk, lk = float(bars.h[k]), float(bars.l[k])
            ep_k = int(bars.epochs[k])
            dt_k = datetime.fromtimestamp(ep_k, tz=UTC)
            if bar_close_pre_rollover and dt_k.date() > entry_date:
                raw_r = (sig * (float(bars.o[k]) - entry)) / sl_d
                exit_k = k
                exit_reason = "INTRADAY_FLAT"
                exit_subtype = "INTRADAY_FLAT_GAP"
                flat_gap = True
                break
            if sig == 1:
                mfe_in = max(mfe_in, (hk - entry) / sl_d)
                mae_in = min(mae_in, (lk - entry) / sl_d)
                if lk <= stop_px:
                    raw_r = (stop_px - entry) / sl_d
                    exit_k = k
                    exit_reason = "BE_TRAIL_1_5" if trail_activated else "SL"
                    exit_subtype = exit_reason
                    break
                if hk >= tp_px:
                    raw_r = RR_TARGET
                    exit_k = k
                    exit_reason = "TP"
                    exit_subtype = "TP"
                    break
                peak_px = max(peak_px, hk)
                if (
                    trail_mult > 0.0
                    and (peak_px - entry) >= sl_d
                    and math.isfinite(bars.atr[k])
                ):
                    trail_activated = True
                    stop_px = max(
                        stop_px, max(entry, peak_px - trail_mult * float(bars.atr[k]))
                    )
            else:
                mfe_in = max(mfe_in, (entry - lk) / sl_d)
                mae_in = min(mae_in, (entry - hk) / sl_d)
                if hk >= stop_px:
                    raw_r = (entry - stop_px) / sl_d
                    exit_k = k
                    exit_reason = "BE_TRAIL_1_5" if trail_activated else "SL"
                    exit_subtype = exit_reason
                    break
                if lk <= tp_px:
                    raw_r = RR_TARGET
                    exit_k = k
                    exit_reason = "TP"
                    exit_subtype = "TP"
                    break
                peak_px = min(peak_px, lk)
                if (
                    trail_mult > 0.0
                    and (entry - peak_px) >= sl_d
                    and math.isfinite(bars.atr[k])
                ):
                    trail_activated = True
                    stop_px = min(
                        stop_px, min(entry, peak_px + trail_mult * float(bars.atr[k]))
                    )

            if is_intraday_flat_bar_close(ep_k, BAR_SECONDS_H1, flat_sched):
                raw_r = (sig * (float(bars.c[k]) - entry)) / sl_d
                exit_k = k
                exit_reason = "INTRADAY_FLAT"
                exit_subtype = "INTRADAY_FLAT_CUTOFF"
                break

        if exit_reason == "MAX_HOLD":
            raw_r = (sig * (float(bars.c[exit_k]) - entry)) / sl_d

        post_tp: bool | None = None
        post_sl: bool | None = None
        post_fav: float | None = None
        if exit_reason == "INTRADAY_FLAT":
            post_tp, post_sl, post_fav = _check_post_flat_path(
                h=bars.h,
                l=bars.l,
                sig=sig,
                entry=entry,
                sl_d=sl_d,
                initial_stop_px=initial_stop_px,
                tp_px=tp_px,
                exit_k=exit_k,
            )

        exit_ep = int(bars.epochs[exit_k])
        exit_dt = datetime.fromtimestamp(exit_ep, tz=UTC)
        c1_r, swap_r, tot1_r = compute_symmetrical_cost_r(
            entry_px=entry,
            sl_dist=sl_d,
            entry_epoch=entry_ep,
            exit_epoch=exit_ep,
            direction=sig,
            model=model,
            cost_mult=1.0,
        )
        _, _, tot3_r = compute_symmetrical_cost_r(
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
        half = "H1" if entry_dt.month <= 6 else "H2"
        atr_ratio = (
            atr_v / atr_med_v
            if math.isfinite(atr_med_v) and atr_med_v > 0.0
            else float("nan")
        )
        trades.append(
            DiagTrade(
                entry_epoch=entry_ep,
                exit_epoch=exit_ep,
                year=entry_dt.year,
                half_year=f"{entry_dt.year}-{half}",
                era=_era(entry_ep),
                signal_hour_utc=int(bars.hours[i]),
                entry_hour_utc=entry_dt.hour,
                exit_hour_utc=exit_dt.hour,
                side="LONG" if sig == 1 else "SHORT",
                exit_reason=exit_reason,
                exit_subtype=exit_subtype,
                hold_bars=exit_k - (i + 1) + 1,
                entry_px=entry,
                sl_dist_px=sl_d,
                atr_px=atr_v,
                atr_bps=atr_v / entry * 10_000.0,
                sl_dist_bps=sl_d / entry * 10_000.0,
                atr_ratio=atr_ratio,
                adx=adx_v,
                mfe_in_r=mfe_in,
                mae_in_r=mae_in,
                trail_activated=trail_activated,
                flat_next_day_gap=flat_gap,
                post_flat_would_hit_tp=post_tp,
                post_flat_would_hit_sl=post_sl,
                post_flat_max_favorable_r=post_fav,
                swap_units=units,
                gross_r=float(raw_r),
                cost_1x_r=float(c1_r),
                swap_r=float(swap_r),
                net_1x_r=float(raw_r - tot1_r),
                net_3x_r=float(raw_r - tot3_r),
            )
        )
        next_free = exit_k + 1
    return trades


def _yearly_and_half_anatomy(trades: list[DiagTrade]) -> dict[str, Any]:
    """Yearly & half-yearly breakdown 2020-2026 (plus PRE_2020 reference), split LONG/SHORT."""
    years_oos = list(range(2020, 2027))
    yearly_oos: dict[str, Any] = {}
    for yr in years_oos:
        sub = [t for t in trades if t.year == yr]
        yearly_oos[str(yr)] = {
            "ALL": _summarize_trades(sub),
            "LONG": _summarize_trades([t for t in sub if t.side == "LONG"]),
            "SHORT": _summarize_trades([t for t in sub if t.side == "SHORT"]),
        }

    half_keys = sorted({t.half_year for t in trades if t.year >= 2020})
    half_yearly: dict[str, Any] = {}
    for hk in half_keys:
        sub = [t for t in trades if t.half_year == hk]
        half_yearly[hk] = {
            "ALL": _summarize_trades(sub),
            "LONG": _summarize_trades([t for t in sub if t.side == "LONG"]),
            "SHORT": _summarize_trades([t for t in sub if t.side == "SHORT"]),
        }

    yearly_pre: dict[str, Any] = {}
    for yr in sorted({t.year for t in trades if t.year < 2020}):
        sub = [t for t in trades if t.year == yr]
        yearly_pre[str(yr)] = {
            "ALL": _summarize_trades(sub),
            "LONG": _summarize_trades([t for t in sub if t.side == "LONG"]),
            "SHORT": _summarize_trades([t for t in sub if t.side == "SHORT"]),
        }

    return {
        "eras": {
            era: {
                "ALL": _summarize_trades([t for t in trades if t.era == era]),
                "LONG": _summarize_trades(
                    [t for t in trades if t.era == era and t.side == "LONG"]
                ),
                "SHORT": _summarize_trades(
                    [t for t in trades if t.era == era and t.side == "SHORT"]
                ),
            }
            for era in ("PRE_2020", "DEV_2020_2023", "RECENCY_2024_2026")
        },
        "yearly_2020_2026": yearly_oos,
        "half_yearly_2020_2026": half_yearly,
        "yearly_pre_2020_ref": yearly_pre,
    }


def _hour_breakdown(trades: list[DiagTrade]) -> dict[str, Any]:
    """Entry hour UTC (and signal hour UTC) comparison across DEV vs RECENCY vs PRE_2020."""
    entry_hours = sorted({t.entry_hour_utc for t in trades})
    signal_hours = sorted({t.signal_hour_utc for t in trades})
    by_entry: dict[str, Any] = {}
    for hr in entry_hours:
        key = f"{hr:02d}"
        by_entry[key] = {
            era: _summarize_trades(
                [t for t in trades if t.era == era and t.entry_hour_utc == hr]
            )
            for era in ("PRE_2020", "DEV_2020_2023", "RECENCY_2024_2026")
        }
    by_signal: dict[str, Any] = {}
    for hr in signal_hours:
        key = f"{hr:02d}"
        by_signal[key] = {
            era: _summarize_trades(
                [t for t in trades if t.era == era and t.signal_hour_utc == hr]
            )
            for era in ("PRE_2020", "DEV_2020_2023", "RECENCY_2024_2026")
        }
    return {"by_entry_hour_utc": by_entry, "by_signal_hour_utc": by_signal}


def _regime_breakdown(trades: list[DiagTrade]) -> dict[str, Any]:
    """Volatility & trend regime decomposition using DEV-only quantile edges (no leakage)."""
    dev_ratios = [
        t.atr_ratio
        for t in trades
        if t.era == "DEV_2020_2023" and math.isfinite(t.atr_ratio)
    ]
    q25, q50, q75 = (float(v) for v in np.quantile(dev_ratios, [0.25, 0.50, 0.75]))

    def _atr_q(val: float) -> str:
        if not math.isfinite(val):
            return "MISSING"
        if val < q25:
            return f"Q1_lt_{q25:.3f}"
        if val < q50:
            return f"Q2_{q25:.3f}_{q50:.3f}"
        if val < q75:
            return f"Q3_{q50:.3f}_{q75:.3f}"
        return f"Q4_ge_{q75:.3f}"

    def _adx_b(val: float) -> str:
        if val < 18.0:
            return "LT_18"
        if val <= 25.0:
            return "18_TO_25"
        if val <= 35.0:
            return "25_TO_35"
        return "GT_35"

    def _adx_3(val: float) -> str:
        if val < 18.0:
            return "LT_18"
        if val <= 25.0:
            return "18_TO_25"
        return "GT_25"

    def _vol_hl(val: float) -> str:
        return "HIGH_VOL_GE_1.0" if val >= 1.0 else "LOW_VOL_LT_1.0"

    def _group(fn: Callable[[DiagTrade], str], labels: list[str]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for lab in labels:
            out[lab] = {
                era: _summarize_trades(
                    [t for t in trades if t.era == era and fn(t) == lab]
                )
                for era in ("PRE_2020", "DEV_2020_2023", "RECENCY_2024_2026")
            }
        return out

    def _by_atr_q(trade: DiagTrade) -> str:
        return _atr_q(trade.atr_ratio)

    def _by_vol_hl(trade: DiagTrade) -> str:
        return _vol_hl(trade.atr_ratio)

    def _by_adx_3(trade: DiagTrade) -> str:
        return _adx_3(trade.adx)

    def _by_adx_b(trade: DiagTrade) -> str:
        return _adx_b(trade.adx)

    q_labels = [
        f"Q1_lt_{q25:.3f}",
        f"Q2_{q25:.3f}_{q50:.3f}",
        f"Q3_{q50:.3f}_{q75:.3f}",
        f"Q4_ge_{q75:.3f}",
    ]
    return {
        "dev_atr_ratio_edges": {
            "q25": round(q25, 4),
            "q50": round(q50, 4),
            "q75": round(q75, 4),
        },
        "atr_ratio_quartiles_dev_edges": _group(_by_atr_q, q_labels),
        "vol_regime_atr_ratio_1_0": _group(
            _by_vol_hl, ["LOW_VOL_LT_1.0", "HIGH_VOL_GE_1.0"]
        ),
        "adx_3_buckets": _group(_by_adx_3, ["LT_18", "18_TO_25", "GT_25"]),
        "adx_4_buckets": _group(_by_adx_b, ["LT_18", "18_TO_25", "25_TO_35", "GT_35"]),
    }


def _exit_breakdown(trades: list[DiagTrade]) -> dict[str, Any]:
    """Split TP, SL, BE_TRAIL_1_5, INTRADAY_FLAT + post-flat counterfactual diagnostics."""
    reasons = ["TP", "BE_TRAIL_1_5", "SL", "INTRADAY_FLAT"]
    by_reason: dict[str, Any] = {}
    for reason in reasons:
        row: dict[str, Any] = {}
        for era in ("PRE_2020", "DEV_2020_2023", "RECENCY_2024_2026"):
            sub = [t for t in trades if t.era == era and t.exit_reason == reason]
            era_total = sum(1 for t in trades if t.era == era)
            summary = _summarize_trades(sub)
            summary["pct_of_era_trades"] = (
                _r2(len(sub) / era_total * 100.0) if era_total else None
            )
            summary["avg_hold_bars"] = (
                _r2(float(np.mean([t.hold_bars for t in sub]))) if sub else None
            )
            summary["avg_mfe_in_r"] = (
                _r4(float(np.mean([t.mfe_in_r for t in sub]))) if sub else None
            )
            summary["avg_mae_in_r"] = (
                _r4(float(np.mean([t.mae_in_r for t in sub]))) if sub else None
            )
            if reason == "INTRADAY_FLAT" and sub:
                n_next_day = sum(1 for t in sub if t.flat_next_day_gap)
                n_pos = sum(1 for t in sub if t.net_1x_r > 0.0)
                n_mfe_ge_1 = sum(1 for t in sub if t.mfe_in_r >= 1.0)
                n_would_tp = sum(1 for t in sub if t.post_flat_would_hit_tp is True)
                n_would_sl = sum(1 for t in sub if t.post_flat_would_hit_sl is True)
                n_neither = len(sub) - n_would_tp - n_would_sl
                summary["subtypes"] = {
                    "cutoff_same_day": len(sub) - n_next_day,
                    "next_day_bar": n_next_day,
                }
                summary["positive_at_flat_pct"] = _r2(n_pos / len(sub) * 100.0)
                summary["mfe_in_ge_1r_pct"] = _r2(n_mfe_ge_1 / len(sub) * 100.0)
                summary["post_flat_24h"] = {
                    "methodology_note": "Conservative first-touch check using initial_stop_px (fixed SL, not trailing stop) vs TP 2.5R over next 24 H1 bars.",
                    "would_hit_tp_first_count": n_would_tp,
                    "would_hit_tp_first_pct": _r2(n_would_tp / len(sub) * 100.0),
                    "would_hit_sl_first_count": n_would_sl,
                    "would_hit_sl_first_pct": _r2(n_would_sl / len(sub) * 100.0),
                    "neither_count": n_neither,
                    "mean_post_max_fav_r": _r4(
                        float(
                            np.mean(
                                [
                                    t.post_flat_max_favorable_r
                                    for t in sub
                                    if t.post_flat_max_favorable_r is not None
                                ]
                            )
                        )
                    ),
                }
            row[era] = summary
        by_reason[reason] = row
    return by_reason


def _cost_share_breakdown(
    trades: list[DiagTrade], model: InstrumentCostModel
) -> dict[str, Any]:
    """Check whether narrowing intraday ATR in bps caused cost share to inflate in 2024-2026."""

    def _stats(sub: list[DiagTrade]) -> dict[str, Any]:
        if not sub:
            return {"n": 0}
        cost_r = np.asarray([t.cost_1x_r for t in sub], dtype=float)
        atr_bps = np.asarray([t.atr_bps for t in sub], dtype=float)
        sl_bps = np.asarray([t.sl_dist_bps for t in sub], dtype=float)
        px = np.asarray([t.entry_px for t in sub], dtype=float)
        swap_r = np.asarray([t.swap_r for t in sub], dtype=float)
        gross_sum = float(sum(t.gross_r for t in sub))
        return {
            "n": len(sub),
            "entry_px_median": _r2(float(np.median(px))),
            "atr_px_median": _r2(float(np.median([t.atr_px for t in sub]))),
            "atr_bps_median": _r2(float(np.median(atr_bps))),
            "atr_bps_mean": _r2(float(np.mean(atr_bps))),
            "sl_dist_bps_median": _r2(float(np.median(sl_bps))),
            "cost_1x_r_mean": _r4(float(np.mean(cost_r))),
            "cost_1x_r_median": _r4(float(np.median(cost_r))),
            "cost_1x_r_p90": _r4(float(np.quantile(cost_r, 0.90))),
            "swap_r_mean": _r4(float(np.mean(swap_r))),
            "total_swap_units": int(sum(t.swap_units for t in sub)),
            "cost_1x_sum_r": round(-float(np.sum(cost_r)), 3),
            "swap_sum_r": round(float(np.sum(swap_r)), 3),
            "gross_sum_r": round(gross_sum, 3),
            "cost_1x_pct_of_gross": _r2(float(np.sum(cost_r)) / gross_sum * 100.0)
            if gross_sum > 1e-9
            else None,
            "swap_pct_of_gross": _r2(abs(float(np.sum(swap_r))) / gross_sum * 100.0)
            if gross_sum > 1e-9
            else None,
        }

    return {
        "ssot_rt_bps": round(model.total_roundtrip_bps, 4),
        "ssot_spread_bps": model.spread_bps,
        "ssot_slippage_bps": model.slippage_bps,
        "ssot_swap_long_bps": model.swap_long_bps_per_night,
        "ssot_swap_triple_day": model.swap_triple_day,
        "by_era": {
            era: _stats([t for t in trades if t.era == era])
            for era in ("PRE_2020", "DEV_2020_2023", "RECENCY_2024_2026")
        },
        "by_year_2020_2026": {
            str(yr): _stats([t for t in trades if t.year == yr])
            for yr in range(2020, 2027)
        },
    }


def _statistical_tests(trades: list[DiagTrade]) -> dict[str, Any]:
    """Compute z-scores, Welch t-test, and bootstrap p-values (fixed seed, zero tuning)."""
    dev = np.asarray(
        [t.net_1x_r for t in trades if t.era == "DEV_2020_2023"], dtype=float
    )
    rec = np.asarray(
        [t.net_1x_r for t in trades if t.era == "RECENCY_2024_2026"], dtype=float
    )
    pre = np.asarray([t.net_1x_r for t in trades if t.era == "PRE_2020"], dtype=float)
    dev_g = np.asarray(
        [t.gross_r for t in trades if t.era == "DEV_2020_2023"], dtype=float
    )
    rec_g = np.asarray(
        [t.gross_r for t in trades if t.era == "RECENCY_2024_2026"], dtype=float
    )

    dev_m, dev_sd = float(np.mean(dev)), float(np.std(dev, ddof=1))
    rec_m, rec_sd = float(np.mean(rec)), float(np.std(rec, ddof=1))
    pre_m = float(np.mean(pre))

    # One-sample z: is RECENCY mean within +/-2 sigma of DEV mean given n_rec?
    se_one = dev_sd / math.sqrt(len(rec))
    z_rec_vs_dev_mean = (rec_m - dev_m) / se_one if se_one > 0 else 0.0

    # Two-sample Welch z/t: difference in means (REC - DEV)
    se_welch = math.sqrt((dev_sd**2) / len(dev) + (rec_sd**2) / len(rec))
    t_welch = (rec_m - dev_m) / se_welch if se_welch > 0 else 0.0

    # Gross-only Welch test (removes cost/swap confound)
    se_welch_g = math.sqrt(
        (float(np.std(dev_g, ddof=1)) ** 2) / len(dev_g)
        + (float(np.std(rec_g, ddof=1)) ** 2) / len(rec_g)
    )
    t_welch_gross = (
        (float(np.mean(rec_g)) - float(np.mean(dev_g))) / se_welch_g
        if se_welch_g > 0
        else 0.0
    )

    # Normal two-sided & one-sided p-value via math.erfc
    def _norm_cdf(x: float) -> float:
        return 0.5 * math.erfc(-x / math.sqrt(2.0))

    # Parametric-free bootstrap: resample n_rec trades from DEV distribution
    rng = np.random.default_rng(BOOTSTRAP_SEED)
    idx = rng.integers(0, len(dev), size=(BOOTSTRAP_DRAWS, len(rec)))
    boot_means = dev[idx].mean(axis=1)
    p_boot_rec_le_obs = float(np.mean(boot_means <= rec_m))
    p_boot_drop_gt_50 = float(np.mean(boot_means <= 0.5 * dev_m))

    # Permutation test on pooled (DEV + REC) difference of means
    pooled = np.concatenate([dev, rec])
    n_dev = len(dev)
    obs_diff = rec_m - dev_m
    perm_diffs = np.empty(BOOTSTRAP_DRAWS, dtype=float)
    for b in range(BOOTSTRAP_DRAWS):
        shuffled = rng.permutation(pooled)
        perm_diffs[b] = float(shuffled[n_dev:].mean() - shuffled[:n_dev].mean())
    p_perm_one_sided = float(np.mean(perm_diffs <= obs_diff))

    # Normal CI95 of RECENCY mean (check if positive edge still statistically distinguishable from 0)
    se_rec = rec_sd / math.sqrt(len(rec))
    se_dev = dev_sd / math.sqrt(len(dev))
    drop_pct = ((rec_m - dev_m) / dev_m * 100.0) if abs(dev_m) > 1e-12 else 0.0

    return {
        "n_pre": len(pre),
        "n_dev": len(dev),
        "n_rec": len(rec),
        "mean_pre_1x_r": _r4(pre_m),
        "mean_dev_1x_r": _r4(dev_m),
        "sd_dev_1x_r": _r4(dev_sd),
        "se_dev_1x_r": _r4(se_dev),
        "dev_ci95_low": _r4(dev_m - 1.96 * se_dev),
        "dev_ci95_high": _r4(dev_m + 1.96 * se_dev),
        "mean_rec_1x_r": _r4(rec_m),
        "sd_rec_1x_r": _r4(rec_sd),
        "se_rec_1x_r": _r4(se_rec),
        "rec_ci95_low": _r4(rec_m - 1.96 * se_rec),
        "rec_ci95_high": _r4(rec_m + 1.96 * se_rec),
        "diff_rec_minus_dev_r": _r4(obs_diff),
        "pct_change_dev_to_rec": _r2(drop_pct),
        "z_rec_vs_dev_baseline": _r4(z_rec_vs_dev_mean),
        "p_one_sided_z_rec_vs_dev": _r4(_norm_cdf(z_rec_vs_dev_mean)),
        "t_welch_rec_minus_dev": _r4(t_welch),
        "p_one_sided_welch": _r4(_norm_cdf(t_welch)),
        "p_two_sided_welch": _r4(2.0 * _norm_cdf(-abs(t_welch))),
        "t_welch_gross_rec_minus_dev": _r4(t_welch_gross),
        "p_one_sided_welch_gross": _r4(_norm_cdf(t_welch_gross)),
        "bootstrap_draws": BOOTSTRAP_DRAWS,
        "bootstrap_seed": BOOTSTRAP_SEED,
        "p_boot_dev_sample_le_rec_obs": _r4(p_boot_rec_le_obs),
        "p_boot_dev_sample_drop_gt_50pct": _r4(p_boot_drop_gt_50),
        "p_perm_one_sided_rec_minus_dev": _r4(p_perm_one_sided),
        "within_2sigma_one_sample": bool(abs(z_rec_vs_dev_mean) < 2.0),
        "within_2sigma_welch": bool(abs(t_welch) < 2.0),
    }


def _is_entry_21_plus(t: DiagTrade) -> bool:
    return t.entry_hour_utc >= 21


def _is_entry_14_19(t: DiagTrade) -> bool:
    return 14 <= t.entry_hour_utc <= 19


def _is_entry_14_20(t: DiagTrade) -> bool:
    return 14 <= t.entry_hour_utc <= 20


def _is_side_long(t: DiagTrade) -> bool:
    return t.side == "LONG"


def _is_side_short(t: DiagTrade) -> bool:
    return t.side == "SHORT"


def _is_adx_gt_25(t: DiagTrade) -> bool:
    return t.adx > 25.0


def _is_adx_18_25(t: DiagTrade) -> bool:
    return 18.0 <= t.adx <= 25.0


def _is_vol_high(t: DiagTrade) -> bool:
    return t.atr_ratio >= 1.0


def _is_vol_low(t: DiagTrade) -> bool:
    return t.atr_ratio < 1.0


def _is_flat_same_day(t: DiagTrade) -> bool:
    return not t.flat_next_day_gap


def _structural_leak_checks(trades: list[DiagTrade]) -> dict[str, Any]:
    """Check pre-defined structural hypotheses without fitting on RECENCY.

    Each check is evaluated symmetrically on PRE_2020, DEV_2020_2023, and RECENCY_2024_2026
    so we can see immediately whether any slice was ALREADY bad in DEV.
    """
    candidates: dict[str, Callable[[DiagTrade], bool]] = {
        "signal_hr_20_spillover_entry_21_22": _is_entry_21_plus,
        "entry_hr_14_19_core_ny": _is_entry_14_19,
        "entry_hr_14_20_no_13": _is_entry_14_20,
        "side_long_only": _is_side_long,
        "side_short_only": _is_side_short,
        "adx_gt_25": _is_adx_gt_25,
        "adx_18_to_25": _is_adx_18_25,
        "vol_high_atr_ratio_ge_1": _is_vol_high,
        "vol_low_atr_ratio_lt_1": _is_vol_low,
        "intraday_flat_same_day_only": _is_flat_same_day,
    }
    out: dict[str, Any] = {}
    for name, pred in candidates.items():
        era_stats: dict[str, Any] = {}
        for era in ("PRE_2020", "DEV_2020_2023", "RECENCY_2024_2026"):
            kept = [t for t in trades if t.era == era and pred(t)]
            era_stats[era] = _summarize_trades(kept)
        dev_m = era_stats["DEV_2020_2023"]["net_1x_mean_r"]
        rec_m = era_stats["RECENCY_2024_2026"]["net_1x_mean_r"]
        diff_r = (rec_m - dev_m) if (dev_m is not None and rec_m is not None) else None
        drop = (
            ((rec_m - dev_m) / dev_m * 100.0)
            if (dev_m is not None and rec_m is not None and dev_m > 1e-9)
            else None
        )
        out[name] = {
            "eras": era_stats,
            "diff_rec_minus_dev_r": _r4(diff_r),
            "dev_to_rec_pct_change": _r2(drop),
        }
    return out


def _friday_last_bar_hour_audit(df_raw: pd.DataFrame) -> dict[str, dict[str, int]]:
    """Count Friday last H1 bar open hour (UTC) per year to detect DST/early-close shifts."""
    ts_col = "timestamp_utc" if "timestamp_utc" in df_raw.columns else "ts"
    ts = pd.to_datetime(df_raw[ts_col], utc=True)
    last_by_date: dict[tuple[int, str], int] = {}
    for raw_t in ts.tolist():
        dt_t = raw_t.to_pydatetime() if hasattr(raw_t, "to_pydatetime") else raw_t
        if dt_t.weekday() != 4:
            continue
        key = (dt_t.year, dt_t.date().isoformat())
        prev = last_by_date.get(key, -1)
        if dt_t.hour > prev:
            last_by_date[key] = dt_t.hour
    out: dict[str, dict[str, int]] = {}
    for (yr, _d), hr in sorted(last_by_date.items()):
        yr_map = out.setdefault(str(yr), {})
        h_key = f"{hr:02d}"
        yr_map[h_key] = yr_map.get(h_key, 0) + 1
    return {yr: dict(sorted(hm.items())) for yr, hm in sorted(out.items())}


def _eval_sleeve_gate_from_spec(
    trades: list[DiagTrade],
    sleeve_gate: Any,
) -> dict[str, Any]:
    """Evaluate PORTFOLIO_SLEEVE_GATE passing explicit SSOT thresholds from gates_yaml."""
    arr_1x = np.asarray([t.net_1x_r for t in trades], dtype=float)
    arr_3x = np.asarray([t.net_3x_r for t in trades], dtype=float)
    yrs = np.asarray([t.year for t in trades], dtype=int)
    span_yrs = (
        max(
            0.1,
            (max(t.exit_epoch for t in trades) - min(t.entry_epoch for t in trades))
            / (365.25 * 86400.0),
        )
        if trades
        else 0.1
    )
    res = evaluate_falsifier_gate(
        arr_1x,
        yrs,
        mode="PORTFOLIO_SLEEVE_GATE",
        net_3x_r=arr_3x,
        span_years=span_yrs,
        min_mean_r=sleeve_gate.min_mean_r,
        min_annual_pos_frac=sleeve_gate.min_annual_pos_frac,
        min_trades=sleeve_gate.min_trades,
        min_trades_per_year=sleeve_gate.min_trades_per_year,
        require_ci95_low_gt_zero=sleeve_gate.require_ci95_low_gt_zero,
        require_3x_positive=sleeve_gate.require_3x_positive,
    )
    return res


def _cross_check_bar_close_variant(
    df_raw: pd.DataFrame,
    model: InstrumentCostModel,
    rate_events: list[tuple[int, str]],
    sleeve_gate: Any,
) -> dict[str, Any]:
    """Compare recalibrate_symmetrical cutoff vs simulate_3sleeve bar-close pre-rollover."""
    alt_trades = _simulate_diagnostic(
        df_raw=df_raw,
        model=model,
        rate_events=rate_events,
        bar_close_pre_rollover=True,
    )
    eras = {
        era: _summarize_trades([t for t in alt_trades if t.era == era])
        for era in ("PRE_2020", "DEV_2020_2023", "RECENCY_2024_2026")
    }
    dev_m = eras["DEV_2020_2023"]["net_1x_mean_r"]
    rec_m = eras["RECENCY_2024_2026"]["net_1x_mean_r"]
    drop = ((rec_m - dev_m) / dev_m * 100.0) if (dev_m and rec_m is not None) else None
    oos_trades = [t for t in alt_trades if t.era != "PRE_2020"]
    gate_oos = _eval_sleeve_gate_from_spec(oos_trades, sleeve_gate)
    n_swap_gt_0 = sum(1 for t in alt_trades if t.swap_units > 0)
    n_fri_leaks = sum(
        1
        for t in alt_trades
        if t.swap_units > 0
        and datetime.fromtimestamp(t.entry_epoch, tz=UTC).weekday() == 4
    )
    return {
        "note": (
            "Cross-check against scripts/simulate_3sleeve_portfolio.py bar-close pre-rollover cutoff. "
            "Reduces (does NOT eliminate) overnight swap units: remaining leaks are Friday early-close / "
            "1h-shifted 2022-2025 parquet bars exiting at Sunday open (INTRADAY_FLAT_GAP)."
        ),
        "total_trades": len(alt_trades),
        "total_swap_units": int(sum(t.swap_units for t in alt_trades)),
        "trades_with_swap_gt_0": n_swap_gt_0,
        "friday_leak_trades": n_fri_leaks,
        "friday_last_bar_hour_utc_by_year": _friday_last_bar_hour_audit(df_raw),
        "eras": eras,
        "dev_to_rec_pct_change": _r2(drop),
        "yearly_2020_2026": {
            str(yr): _summarize_trades([t for t in alt_trades if t.year == yr])
            for yr in range(2020, 2027)
        },
        "portfolio_sleeve_gate_oos_2020_2026": gate_oos,
    }


def run_diagnosis(
    *,
    cost_yaml: Path = DEFAULT_COST_YAML,
    gates_yaml: Path = DEFAULT_GATES_YAML,
    parquet_path: Path = DEFAULT_PARQUET,
) -> dict[str, Any]:
    """Run full read-only USTECm H1 INTRADAY_FLAT decay diagnosis."""
    model = load_cost_model("USTECm", config_path=cost_yaml)
    sleeve_gate = load_validation_gate("PORTFOLIO_SLEEVE_GATE", config_path=gates_yaml)
    rate_events = _load_rate_regime_series() if RATES_CSV.exists() else []
    df_raw = pd.read_parquet(parquet_path)

    trades = _simulate_diagnostic(
        df_raw=df_raw,
        model=model,
        rate_events=rate_events,
        bar_close_pre_rollover=False,
    )

    dev_summary = _summarize_trades([t for t in trades if t.era == "DEV_2020_2023"])
    rec_summary = _summarize_trades([t for t in trades if t.era == "RECENCY_2024_2026"])
    pre_summary = _summarize_trades([t for t in trades if t.era == "PRE_2020"])

    parity_check = {
        "expected_dev_n": 674,
        "expected_dev_mean_1x_r": 0.0906,
        "expected_dev_pf": 1.309,
        "expected_rec_n": 472,
        "expected_rec_mean_1x_r": 0.0307,
        "expected_rec_pf": 1.09,
        "actual_dev_n": dev_summary["n"],
        "actual_dev_mean_1x_r": dev_summary["net_1x_mean_r"],
        "actual_dev_pf": dev_summary["pf_1x"],
        "actual_rec_n": rec_summary["n"],
        "actual_rec_mean_1x_r": rec_summary["net_1x_mean_r"],
        "actual_rec_pf": rec_summary["pf_1x"],
        "exact_match": (
            dev_summary["n"] == 674
            and rec_summary["n"] == 472
            and dev_summary["net_1x_mean_r"] == 0.0906
            and rec_summary["net_1x_mean_r"] == 0.0307
            and dev_summary["pf_1x"] == 1.309
            and rec_summary["pf_1x"] == 1.09
        ),
    }

    # Verify year-2025 vs gradual decay diagnostic numbers
    y24 = _summarize_trades([t for t in trades if t.year == 2024])
    y25 = _summarize_trades([t for t in trades if t.year == 2025])
    y26 = _summarize_trades([t for t in trades if t.year == 2026])
    rec_excl_2025 = _summarize_trades(
        [t for t in trades if t.era == "RECENCY_2024_2026" and t.year != 2025]
    )

    oos_trades = [t for t in trades if t.era != "PRE_2020"]
    gate_oos = _eval_sleeve_gate_from_spec(oos_trades, sleeve_gate)

    return {
        "meta": {
            "generated_utc": datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generator": "scripts/diagnose_ustec_decay.py",
            "read_only": True,
            "strategy": "NAS_H1_DONCHIAN_NY_V1 (LB20, SL2.25, RR2.5, BE_TRAIL_1_5, MH36, 13..20 UTC, ADX>=18, hard_intraday_flat=True)",
            "source_parquet": str(parquet_path.relative_to(ROOT)).replace("\\", "/"),
            "cost_ssot": str(cost_yaml.relative_to(ROOT)).replace("\\", "/"),
            "gates_ssot": str(gates_yaml.relative_to(ROOT)).replace("\\", "/"),
            "portfolio_sleeve_gate_min_mean_r": sleeve_gate.min_mean_r,
            "era_boundaries": {
                "DEV_START_EPOCH": EPOCH_2020,
                "RECENCY_START_EPOCH": EPOCH_2024,
            },
            "no_recency_fitting": True,
            "gate_weakened": False,
        },
        "reproduction_parity": parity_check,
        "overview": {
            "PRE_2020": pre_summary,
            "DEV_2020_2023": dev_summary,
            "RECENCY_2024_2026": rec_summary,
            "RECENCY_EXCL_2025": rec_excl_2025,
            "year_2024_2025_2026_net_mean_r": {
                "2024": y24["net_1x_mean_r"],
                "2025": y25["net_1x_mean_r"],
                "2026": y26["net_1x_mean_r"],
            },
            "portfolio_sleeve_gate_oos_2020_2026": gate_oos,
        },
        "anatomy": _yearly_and_half_anatomy(trades),
        "decomposition": {
            "session_hours_utc": _hour_breakdown(trades),
            "volatility_and_trend_regimes": _regime_breakdown(trades),
            "exit_breakdown": _exit_breakdown(trades),
            "cost_share": _cost_share_breakdown(trades, model),
        },
        "statistical_tests": _statistical_tests(trades),
        "structural_checks_symmetrical": _structural_leak_checks(trades),
        "cross_check_bar_close_pre_rollover": _cross_check_bar_close_variant(
            df_raw, model, rate_events, sleeve_gate
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only USTECm H1 INTRADAY_FLAT decay diagnosis."
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    report = run_diagnosis()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    p = report["reproduction_parity"]
    st = report["statistical_tests"]
    print(
        f"USTEC_DECAY_DIAG exact_parity={p['exact_match']} "
        f"DEV={p['actual_dev_mean_1x_r']} (n={p['actual_dev_n']}, PF={p['actual_dev_pf']}) -> "
        f"REC={p['actual_rec_mean_1x_r']} (n={p['actual_rec_n']}, PF={p['actual_rec_pf']}) "
        f"drop={st['pct_change_dev_to_rec']}% z={st['z_rec_vs_dev_baseline']} "
        f"t_welch={st['t_welch_rec_minus_dev']} p_boot={st['p_boot_dev_sample_le_rec_obs']} "
        f"out={args.out}"
    )
    return 0 if p["exact_match"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
