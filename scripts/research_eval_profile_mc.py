"""Tahap 1 & 2 — Unified Evaluation Profile MC, Additive Haircut, Rolling Starts & 1-Step Sensitivity.

100% offline (zero MT5 imports), zero production edits, zero dummy/synthetic bars,
RAM-friendly (chunked/vectorized 1D state arrays, gc.collect() per sweep level).

Reuses trade loading, H1 bar alignment, DST-safe 17:00 America/New_York day keys,
swap accrual, and watchdog conflict filtering cleanly from
`scripts.research_floating_dd_and_throttle` without modifying it.

Outputs saved to `data/research_eval_profile_mc/` (`report.json`, `summary.txt`; uncommitted).
"""

from __future__ import annotations

import argparse
import gc
import json
import math
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from scripts.research_floating_dd_and_throttle import (
    INITIAL_EQUITY_USD,
    WINDOW_END_EPOCH,
    MTMTrade,
    _accrued_swap_r_at_bar,  # pyright: ignore[reportPrivateUsage]
    _load_simple_csv_trades,  # pyright: ignore[reportPrivateUsage]
    _load_symbol_h1_bars,  # pyright: ignore[reportPrivateUsage]
    _recover_xauusd_anchor_trades,  # pyright: ignore[reportPrivateUsage]
    filter_watchdog_symbol_conflicts,
    ny_trading_day_keys_array,
)

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "data" / "research_eval_profile_mc"

BASELINE_4_SLEEVES: tuple[str, ...] = (
    "XAUUSD_H4",
    "USDJPY_H4_VOL_COMP_EXP",
    "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD",
    "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8",
)
THREE_SLEEVE_NO_WEEKEND: tuple[str, ...] = (
    "USDJPY_H4_VOL_COMP_EXP",
    "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD",
    "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8",
)

# Parity reference from `37b002d` / `42095fb` at avg=0.18% (for verification assertion only; NOT used as weights)
PARITY_REF_018_PCT: dict[str, float] = {
    "XAUUSD_H4": 0.2107,
    "USDJPY_H4_VOL_COMP_EXP": 0.3080,
    "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD": 0.1022,
    "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8": 0.0992,
}

# Verified Master account references from `42095fb` (`floating_dd_report.json`, $50K, FULL 2020-2026)
MASTER_BASELINE_REFS_42095FB: dict[str, dict[str, Any]] = {
    "master_avg_015_no_throttle": {
        "label": "BASELINE_4 avg=0.15% no-throttle (42095fb)",
        "cagr_monthly_pct_raw": 0.456,
        "fl_worst_dd_pct": 5.90,
    },
    "master_avg_018_throttle_3_15_half": {
        "label": "BASELINE_4 avg=0.18% DD-throttle 3%->1.5% 0.5x (42095fb)",
        "cagr_monthly_pct_raw": 0.505,
        "fl_worst_dd_pct": 5.17,
    },
}

DEFAULT_RISK_SWEEP_PCT: tuple[float, ...] = (
    0.20,
    0.25,
    0.30,
    0.35,
    0.40,
    0.45,
    0.50,
    0.60,
)
SENSITIVITY_FEE_ILLUSTRATIONS_USD: tuple[float, ...] = (250.0, 300.0, 350.0)
IS_START_DATE = "2020-01-01"
IS_END_DATE = "2023-12-31"
OOS_START_DAY_KEY = 20240101
MC_PATHS_DEFAULT = 5000
MC_BLOCK_DAYS_DEFAULT = 5
MC_SEED_DEFAULT = 42
HORIZON_MONTHS: tuple[int, ...] = (3, 6, 12, 18, 24)
MIN_IS_ACTIVE_DAYS_INVVOL = 60
STOP_LIKE_CLOSE_REASONS: frozenset[str] = frozenset(
    {"SL", "SL_GAP", "BE", "BE_GAP", "TRAIL", "TRAIL_GAP"}
)
FLOATING_PROXY_TAG = "FLOATING_PROXY_H1_M15_WITH_PRE2022_H4_FALLBACK"


@dataclass(frozen=True)
class DailySeries:
    """Compact NY-trading-day (17:00 ET reset) series normalized to avg_risk=1.0 R-unit.

    Under static sizing (`risk_usd = initial_equity * avg_risk_pct / 100`), every R array
    scales strictly linearly with `avg_risk_pct`.
    """

    day_keys: np.ndarray  # int32 YYYYMMDD (17:00 America/New_York trading day)
    realized_r: np.ndarray  # sum of realized net_r * rel_weight closed on this NY day
    adverse_basis_r: (
        np.ndarray
    )  # max(0, max(B_start, E_open) - min_eq_worst) in normalized R
    floating_adverse_gap_r: (
        np.ndarray
    )  # max(0, adverse_basis_r - max(0, -realized_r)) in normalized R
    trough_vs_start_bal_r: np.ndarray  # max(0, B_start - min_eq_worst) in normalized R
    peak_close_vs_start_bal_r: (
        np.ndarray
    )  # max(0, max_eq_close - B_start) in normalized R
    open_unreal_pos_r: np.ndarray  # max(0, E_open - B_start) carried into NY day open
    opened_trades: np.ndarray  # int32 count of trades opened on this NY day
    closed_trades: np.ndarray  # int32 count of trades closed on this NY day
    span_months: float
    trading_days_per_month: float

    def slice_mask(self, mask: np.ndarray) -> DailySeries:
        n_sub = int(np.sum(mask))
        if n_sub == 0:
            raise ValueError("Empty DailySeries slice")
        d0 = _day_key_to_date(int(self.day_keys[mask][0]))
        d1 = _day_key_to_date(int(self.day_keys[mask][-1]))
        span_m = max((d1 - d0).days / 30.4375, 1.0)
        return DailySeries(
            day_keys=self.day_keys[mask].copy(),
            realized_r=self.realized_r[mask].copy(),
            adverse_basis_r=self.adverse_basis_r[mask].copy(),
            floating_adverse_gap_r=self.floating_adverse_gap_r[mask].copy(),
            trough_vs_start_bal_r=self.trough_vs_start_bal_r[mask].copy(),
            peak_close_vs_start_bal_r=self.peak_close_vs_start_bal_r[mask].copy(),
            open_unreal_pos_r=self.open_unreal_pos_r[mask].copy(),
            opened_trades=self.opened_trades[mask].copy(),
            closed_trades=self.closed_trades[mask].copy(),
            span_months=span_m,
            trading_days_per_month=n_sub / span_m,
        )


@dataclass(frozen=True)
class EvalRules:
    """Explicit evaluation rules — CLI-editable, zero hardcoded prop commercial claims."""

    initial_equity_usd: float
    mode: str  # "2step" | "1step"
    p1_target_pct: float
    p2_target_pct: float  # ignored when mode == "1step"
    daily_loss_limit_pct: float
    max_loss_limit_pct: float
    trailing_max_loss: bool
    min_trading_days: int
    max_months: int
    sizing_basis: str  # "static" | "compounding"
    rule_tag: str = "ASSUMPTION_CLI_EDITABLE"


def _day_key_to_date(day_key: int) -> datetime:
    y = day_key // 10_000
    m = (day_key // 100) % 100
    d = day_key % 100
    return datetime(y, m, d, tzinfo=UTC)


def compute_is_inverse_vol_multipliers(
    trades: list[MTMTrade],
    sleeves: tuple[str, ...],
    *,
    is_start: str = IS_START_DATE,
    is_end: str = IS_END_DATE,
) -> tuple[dict[str, float], dict[str, Any]]:
    """Compute inverse-vol multipliers strictly from IS calendar-day daily-R std (`ddof=1`).

    Zero lookahead: trades with `exit_epoch` outside `[is_start, is_end]` UTC are never read.
    Matches `research_breadth_frozen_sweep.compute_is_inverse_vol_weights` identically.
    """
    d0 = datetime.fromisoformat(is_start).replace(tzinfo=UTC).date()
    d1 = datetime.fromisoformat(is_end).replace(tzinfo=UTC).date()
    n_days = (d1 - d0).days + 1
    daily_by_sleeve: dict[str, np.ndarray] = {
        s: np.zeros(n_days, dtype=float) for s in sleeves
    }
    for t in trades:
        if t.sleeve not in daily_by_sleeve:
            continue
        dk = datetime.fromtimestamp(int(t.exit_epoch), tz=UTC).date()
        pos = (dk - d0).days
        if 0 <= pos < n_days:
            daily_by_sleeve[t.sleeve][pos] += float(t.net_r)

    stds: dict[str, float] = {}
    for s in sleeves:
        arr = daily_by_sleeve[s]
        if len(arr) >= MIN_IS_ACTIVE_DAYS_INVVOL:
            sd = float(np.std(arr, ddof=1))
            stds[s] = sd if sd > 1e-9 else float("nan")
        else:
            stds[s] = float("nan")

    valid_inv = {k: (1.0 / v) for k, v in stds.items() if math.isfinite(v) and v > 0.0}
    if not valid_inv:
        raise ValueError("Cannot compute IS inverse-vol multipliers: zero valid stds")

    med_inv = float(np.median(list(valid_inv.values())))
    raw_inv = {k: valid_inv.get(k, med_inv) for k in sleeves}
    mean_raw = float(np.mean(list(raw_inv.values())))
    multipliers = {k: float(raw_inv[k] / mean_raw) for k in sleeves}

    meta = {
        "method": "IS_2020_2023_INVERSE_VOL_CALENDAR_UTC_EXIT_DAY",
        "is_window": f"{is_start}..{is_end}",
        "is_calendar_days": n_days,
        "lookahead_free": True,
        "is_daily_r_std": {k: round(v, 5) for k, v in stds.items()},
        "normalized_multipliers": {k: round(v, 4) for k, v in multipliers.items()},
        "parity_018_pct": {k: round(v * 0.18, 4) for k, v in multipliers.items()},
    }
    return multipliers, meta


def apply_additive_haircut(
    trades: list[MTMTrade],
    *,
    haircut_frac: float = 0.25,
) -> tuple[list[MTMTrade], dict[str, Any]]:
    """Apply anti-shrink-loss additive per-trade drag so positive sleeves retain (1 - haircut_frac).

    For each sleeve with mean(net_r) > 0:
      `drag_r = haircut_frac * mean_r_sleeve`
      `r_degraded = r - drag_r`
      `entry_fee_r_degraded = entry_fee_r + drag_r`
    Losses get STRICTLY worse (`r_degraded < r` for `r < 0`), never shrunk!
    """
    if not (0.0 <= haircut_frac < 1.0):
        raise ValueError(f"haircut_frac must be in [0, 1), got {haircut_frac}")

    by_sleeve: dict[str, list[MTMTrade]] = {}
    for t in trades:
        by_sleeve.setdefault(t.sleeve, []).append(t)

    drag_by_sleeve: dict[str, float] = {}
    audit: dict[str, Any] = {}
    for s, sl_trades in by_sleeve.items():
        sum_r = sum(t.net_r for t in sl_trades)
        mean_r = sum_r / len(sl_trades) if sl_trades else 0.0
        drag_r = (haircut_frac * mean_r) if mean_r > 0.0 else 0.0
        drag_by_sleeve[s] = drag_r
        sum_after = sum(t.net_r - drag_r for t in sl_trades)
        audit[s] = {
            "n_trades": len(sl_trades),
            "sum_r_raw": round(sum_r, 4),
            "mean_r_raw": round(mean_r, 6),
            "drag_r_per_trade": round(drag_r, 6),
            "sum_r_degraded": round(sum_after, 4),
            "retained_ratio": round(sum_after / sum_r, 6) if sum_r > 0 else None,
        }

    degraded: list[MTMTrade] = []
    for t in trades:
        d = drag_by_sleeve[t.sleeve]
        degraded.append(
            replace(
                t,
                entry_fee_r=t.entry_fee_r + d,
                net_r=t.net_r - d,
            )
        )
    return degraded, {
        "mode": f"HAIRCUT_{round(haircut_frac * 100)}PCT_ADDITIVE",
        "haircut_frac": haircut_frac,
        "anti_shrink_loss": True,
        "sleeves": audit,
    }


def apply_cost_stress(
    trades: list[MTMTrade],
    *,
    fee_multiplier: float = 1.5,
) -> tuple[list[MTMTrade], dict[str, Any]]:
    """Transparent fixed-cost stress benchmark (e.g. `combined_1_5x` spread+slip+comm)."""
    if fee_multiplier < 1.0:
        raise ValueError(f"fee_multiplier must be >= 1.0, got {fee_multiplier}")
    extra = fee_multiplier - 1.0
    out: list[MTMTrade] = []
    total_extra_r = 0.0
    for t in trades:
        d = t.entry_fee_r * extra
        total_extra_r += d
        out.append(replace(t, entry_fee_r=t.entry_fee_r + d, net_r=t.net_r - d))
    return out, {
        "mode": f"COMBINED_COST_{fee_multiplier:.1f}X",
        "fee_multiplier": fee_multiplier,
        "total_extra_cost_r": round(total_extra_r, 4),
    }


def drop_phantom_weekend_bars(
    timeline: np.ndarray,
    price_map: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
) -> tuple[np.ndarray, dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]], int]:
    """Drop pre-2022-09 phantom Sat/Sun NY-day bars from XAUUSD H4->H1 expansion.

    Preserves all real Mon-Fri NY trading days (17:00 America/New_York reset) so `FULL`
    and `OOS` share identical ~21.66 trading-days/month and `block=5` means 1 full trading week.
    Zero trades are dropped: Sunday 20:00 UTC pre-open exits naturally map to Monday's open bar.
    """
    dks = ny_trading_day_keys_array(timeline)
    keep = np.array(
        [
            datetime(int(dk) // 10_000, (int(dk) // 100) % 100, int(dk) % 100).weekday()
            < 5
            for dk in dks
        ],
        dtype=bool,
    )
    dropped = int(np.count_nonzero(~keep))
    if dropped == 0:
        return timeline, price_map, 0
    tl_clean = timeline[keep].copy()
    pm_clean = {
        sym: (h[keep].copy(), lo[keep].copy(), c[keep].copy())
        for sym, (h, lo, c) in price_map.items()
    }
    return tl_clean, pm_clean, dropped


def build_daily_joint_series(
    *,
    trades: list[MTMTrade],
    timeline: np.ndarray,
    price_map: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    rel_weights: dict[str, float],
) -> DailySeries:
    """Build exact NY-trading-day (17:00 ET) joint `(realized_r, floating_adverse_gap_r)` series.

    Normalized to `avg_risk = 1.0` R-unit so downstream static-sizing MC scales exactly linearly.
    Exit-bar stop/trail/BE worst intrabar is capped at filled `exit_px`, matching
    `scripts.research_floating_dd_and_throttle.simulate_h1_floating_mtm`.
    """
    n_bars = len(timeline)
    if n_bars == 0:
        raise ValueError("Empty H1 timeline")

    day_keys_bar = ny_trading_day_keys_array(timeline)
    ordered = sorted(trades, key=lambda t: (t.entry_epoch, t.exit_epoch, t.trade_id))
    entries_by_bar: dict[int, list[MTMTrade]] = {}
    for t in ordered:
        if t.sleeve not in rel_weights:
            continue
        idx = int(np.searchsorted(timeline, t.entry_epoch, side="left"))
        if idx >= n_bars:
            continue
        entries_by_bar.setdefault(idx, []).append(t)

    active: list[tuple[MTMTrade, float, int]] = []
    bal_r = 0.0
    prev_eq_close_r = 0.0

    # Per-day accumulators
    dk_list: list[int] = []
    real_list: list[float] = []
    adv_basis_list: list[float] = []
    gap_list: list[float] = []
    trough_bal_list: list[float] = []
    peak_close_list: list[float] = []
    open_unreal_pos_list: list[float] = []
    opened_list: list[int] = []
    closed_list: list[int] = []

    cur_day = int(day_keys_bar[0])
    day_start_bal_r = 0.0
    day_open_eq_r = 0.0
    day_basis_r = 0.0
    day_min_worst_r = 0.0
    day_max_close_r = 0.0
    day_opened = 0
    day_closed = 0

    def _flush_day() -> None:
        real_d = bal_r - day_start_bal_r
        adv_basis = max(0.0, day_basis_r - day_min_worst_r)
        gap = max(0.0, adv_basis - max(0.0, -real_d))
        trough_bal = max(0.0, day_start_bal_r - day_min_worst_r)
        peak_close = max(0.0, day_max_close_r - day_start_bal_r)
        open_upos = max(0.0, day_open_eq_r - day_start_bal_r)
        dk_list.append(cur_day)
        real_list.append(real_d)
        adv_basis_list.append(adv_basis)
        gap_list.append(gap)
        trough_bal_list.append(trough_bal)
        peak_close_list.append(peak_close)
        open_unreal_pos_list.append(open_upos)
        opened_list.append(day_opened)
        closed_list.append(day_closed)

    for i in range(n_bars):
        bar_ep = int(timeline[i])
        d_key = int(day_keys_bar[i])
        if d_key != cur_day:
            _flush_day()
            cur_day = d_key
            day_start_bal_r = bal_r
            day_open_eq_r = prev_eq_close_r
            day_basis_r = max(day_start_bal_r, day_open_eq_r)
            day_min_worst_r = day_open_eq_r
            day_max_close_r = day_open_eq_r
            day_opened = 0
            day_closed = 0

        if i in entries_by_bar:
            for t in entries_by_bar[i]:
                w = float(rel_weights[t.sleeve])
                exit_idx = int(np.searchsorted(timeline, t.exit_epoch, side="left"))
                if exit_idx >= n_bars:
                    exit_idx = n_bars - 1
                active.append((t, w, exit_idx))
                day_opened += 1

        unreal_close_r = 0.0
        unreal_worst_r = 0.0
        realized_bar_r = 0.0
        still_open: list[tuple[MTMTrade, float, int]] = []
        bar_end_ep = bar_ep + 3600

        for t, w, exit_idx in active:
            if t.sl_dist <= 0.0:
                still_open.append((t, w, exit_idx))
                continue
            h_arr, l_arr, c_arr = price_map[t.symbol]
            hi = float(h_arr[i])
            lo = float(l_arr[i])
            cl = float(c_arr[i])
            swap_acc = _accrued_swap_r_at_bar(t, bar_end_ep)

            if i < exit_idx:
                raw_c = (t.direction * (cl - t.entry_px)) / t.sl_dist
                adv_px = lo if t.direction == 1 else hi
                raw_w = (t.direction * (adv_px - t.entry_px)) / t.sl_dist
                unreal_close_r += w * (raw_c - t.entry_fee_r + swap_acc)
                unreal_worst_r += w * (raw_w - t.entry_fee_r + swap_acc)
                still_open.append((t, w, exit_idx))
            else:
                raw_exit = t.raw_r
                if t.close_reason in STOP_LIKE_CLOSE_REASONS:
                    w_r = min(0.0, raw_exit) - t.entry_fee_r + t.swap_total_r
                else:
                    adv_px = lo if t.direction == 1 else hi
                    raw_w = (t.direction * (adv_px - t.entry_px)) / t.sl_dist
                    w_r = min(raw_w, raw_exit) - t.entry_fee_r + t.swap_total_r
                unreal_worst_r += w * w_r
                realized_bar_r += w * t.net_r
                day_closed += 1

        eq_worst_r = bal_r + unreal_worst_r
        bal_r += realized_bar_r
        eq_close_r = bal_r + unreal_close_r
        active = still_open

        day_min_worst_r = min(day_min_worst_r, eq_worst_r)
        day_max_close_r = max(day_max_close_r, eq_close_r)
        prev_eq_close_r = eq_close_r

    _flush_day()

    # Verify any still-open trades (should be zero since filtered by WINDOW_END_EPOCH)
    for t, w, _ in active:
        real_list[-1] += w * t.net_r
        closed_list[-1] += 1

    d0 = _day_key_to_date(dk_list[0])
    d1 = _day_key_to_date(dk_list[-1])
    span_m = max((d1 - d0).days / 30.4375, 1.0)
    n_td = len(dk_list)

    return DailySeries(
        day_keys=np.array(dk_list, dtype=np.int32),
        realized_r=np.array(real_list, dtype=np.float64),
        adverse_basis_r=np.array(adv_basis_list, dtype=np.float64),
        floating_adverse_gap_r=np.array(gap_list, dtype=np.float64),
        trough_vs_start_bal_r=np.array(trough_bal_list, dtype=np.float64),
        peak_close_vs_start_bal_r=np.array(peak_close_list, dtype=np.float64),
        open_unreal_pos_r=np.array(open_unreal_pos_list, dtype=np.float64),
        opened_trades=np.array(opened_list, dtype=np.int32),
        closed_trades=np.array(closed_list, dtype=np.int32),
        span_months=span_m,
        trading_days_per_month=n_td / span_m,
    )


def run_unified_eval_mc(
    series: DailySeries,
    *,
    avg_risk_pct: float,
    rules: EvalRules,
    n_paths: int = MC_PATHS_DEFAULT,
    block_days: int = MC_BLOCK_DAYS_DEFAULT,
    seed: int = MC_SEED_DEFAULT,
) -> dict[str, Any]:
    """Unified vectorized block-bootstrap MC state machine (`P1 -> P2 -> PASSED` or breach/timeout).

    Memory-efficient: uses 1D arrays of length `n_paths` only (no 3D path matrix).
    Probability conservation enforced: `P(pass_max_m) + P(breach_daily) + P(breach_max_loss) + P(timeout) == 1.0`.
    """
    n_days = len(series.realized_r)
    if n_days < block_days:
        raise ValueError(f"Series too short ({n_days} days) for block={block_days}")

    td_per_mo = series.trading_days_per_month
    horizon_days = max(1, round(rules.max_months * td_per_mo))
    horizon_day_cutoffs = {m: max(1, round(m * td_per_mo)) for m in HORIZON_MONTHS}
    init_eq = float(rules.initial_equity_usd)
    p1_target_usd = init_eq * (1.0 + rules.p1_target_pct / 100.0)
    p2_target_usd = init_eq * (1.0 + rules.p2_target_pct / 100.0)
    daily_lim_frac = rules.daily_loss_limit_pct / 100.0
    max_loss_usd = init_eq * (rules.max_loss_limit_pct / 100.0)
    static_floor_usd = init_eq - max_loss_usd
    risk_frac = avg_risk_pct / 100.0
    static_unit_usd = init_eq * risk_frac
    is_compounding = rules.sizing_basis == "compounding"
    is_2step = rules.mode == "2step"

    # Outcomes: 0=ACTIVE, 1=PASSED, 2=BREACH_DAILY, 3=BREACH_MAX_LOSS, 4=TIMEOUT
    rng = np.random.default_rng(seed)
    bal = np.full(n_paths, init_eq, dtype=np.float64)
    floor = np.full(n_paths, static_floor_usd, dtype=np.float64)
    phase = np.ones(n_paths, dtype=np.int8)  # 1 or 2
    tdays = np.zeros(n_paths, dtype=np.int32)
    outcome = np.zeros(n_paths, dtype=np.int8)
    finish_day = np.full(n_paths, -1, dtype=np.int32)
    p1_pass_day = np.full(n_paths, -1, dtype=np.int32)
    active = np.ones(n_paths, dtype=bool)
    max_starts = n_days - block_days + 1
    block_starts = np.zeros(n_paths, dtype=np.int32)

    real_r = series.realized_r
    adv_b_r = series.adverse_basis_r
    trough_r = series.trough_vs_start_bal_r
    peak_c_r = series.peak_close_vs_start_bal_r
    upos_r = series.open_unreal_pos_r
    opened_arr = series.opened_trades

    for step in range(horizon_days):
        if not np.any(active):
            break
        offset = step % block_days
        if offset == 0:
            block_starts = rng.integers(0, max_starts, size=n_paths, dtype=np.int32)

        act_idx = np.flatnonzero(active)
        s_idx = block_starts[act_idx] + offset

        b = bal[act_idx]
        fl = floor[act_idx]
        unit = (
            (b * risk_frac)
            if is_compounding
            else np.full(len(act_idx), static_unit_usd, dtype=np.float64)
        )
        day_basis = np.maximum(b, b + upos_r[s_idx] * unit)

        # 1. Check intrabar H1 daily loss breach (17:00 ET reset, max(bal, open_eq) basis)
        daily_drop = adv_b_r[s_idx] * unit
        br_daily = daily_drop >= (day_basis * daily_lim_frac)

        # 2. Check intrabar H1 max loss breach (static floor or conservative intraday H1 close-high trailing)
        if rules.trailing_max_loss:
            intraday_peak = b + peak_c_r[s_idx] * unit
            fl_eff = np.maximum(fl, intraday_peak - max_loss_usd)
        else:
            fl_eff = fl
        worst_eq = b - trough_r[s_idx] * unit
        br_max = (~br_daily) & (worst_eq <= fl_eff)

        # Mark daily breaches
        if np.any(br_daily):
            bi = act_idx[br_daily]
            outcome[bi] = 2
            finish_day[bi] = step + 1
            active[bi] = False

        # Mark max-loss breaches
        if np.any(br_max):
            mi = act_idx[br_max]
            outcome[mi] = 3
            finish_day[mi] = step + 1
            active[mi] = False

        # Advance survivors through EOD realized balance
        surv_mask = (~br_daily) & (~br_max)
        if not np.any(surv_mask):
            continue
        si = act_idx[surv_mask]
        ss = s_idx[surv_mask]
        u_s = unit[surv_mask]
        b_new = b[surv_mask] + real_r[ss] * u_s
        fl_s = fl_eff[surv_mask]

        # EOD max-loss breach check
        br_max_eod = b_new <= fl_s
        if np.any(br_max_eod):
            ei = si[br_max_eod]
            outcome[ei] = 3
            finish_day[ei] = step + 1
            active[ei] = False

        keep_mask = ~br_max_eod
        if not np.any(keep_mask):
            continue
        ki = si[keep_mask]
        ks = ss[keep_mask]
        bk = b_new[keep_mask]
        flk = (
            np.maximum(fl_s[keep_mask], bk - max_loss_usd)
            if rules.trailing_max_loss
            else fl_s[keep_mask]
        )
        tdk = tdays[ki] + (opened_arr[ks] > 0).astype(np.int32)
        phk = phase[ki]

        # Update trailing floor before checking targets
        floor[ki] = flk
        tdays[ki] = tdk
        bal[ki] = bk

        # Target checks (only when min_trading_days met)
        min_ok = tdk >= rules.min_trading_days
        if is_2step:
            p1_hit = (phk == 1) & min_ok & (bk >= p1_target_usd)
            if np.any(p1_hit):
                pi = ki[p1_hit]
                p1_pass_day[pi] = step + 1
                phase[pi] = 2
                bal[pi] = init_eq
                floor[pi] = static_floor_usd
                tdays[pi] = 0
            p2_hit = (phk == 2) & min_ok & (bk >= p2_target_usd)
            if np.any(p2_hit):
                wi = ki[p2_hit]
                outcome[wi] = 1
                finish_day[wi] = step + 1
                active[wi] = False
        else:
            os_hit = min_ok & (bk >= p1_target_usd)
            if np.any(os_hit):
                wi = ki[os_hit]
                p1_pass_day[wi] = step + 1
                outcome[wi] = 1
                finish_day[wi] = step + 1
                active[wi] = False

    # Mark remaining active paths as TIMEOUT
    timeout_mask = outcome == 0
    outcome[timeout_mask] = 4
    finish_day[timeout_mask] = horizon_days

    passed_mask = outcome == 1
    br_daily_mask = outcome == 2
    br_max_mask = outcome == 3
    p1_ever_passed = p1_pass_day > 0
    inv_paths = 1.0 / float(n_paths)

    pass_by_m: dict[str, float] = {}
    p1_pass_by_m: dict[str, float] = {}
    for m, d_cut in horizon_day_cutoffs.items():
        if m > rules.max_months:
            continue
        p_m = (
            int(np.count_nonzero(passed_mask & (finish_day <= d_cut))) * inv_paths
        ) * 100.0
        p1_m = (
            int(np.count_nonzero(p1_ever_passed & (p1_pass_day <= d_cut))) * inv_paths
        ) * 100.0
        pass_by_m[f"{m}m"] = round(p_m, 2)
        p1_pass_by_m[f"{m}m"] = round(p1_m, 2)

    p_pass_max = (int(np.count_nonzero(passed_mask)) * inv_paths) * 100.0
    p_br_daily = (int(np.count_nonzero(br_daily_mask)) * inv_paths) * 100.0
    p_br_max = (int(np.count_nonzero(br_max_mask)) * inv_paths) * 100.0
    p_br_total = p_br_daily + p_br_max
    p_timeout = (int(np.count_nonzero(timeout_mask)) * inv_paths) * 100.0
    prob_sum = p_pass_max + p_br_total + p_timeout
    if abs(prob_sum - 100.0) > 1e-6:
        raise RuntimeError(f"Probability conservation failed: sum={prob_sum:.8f}")

    pass_months_arr = finish_day[passed_mask].astype(np.float64) / td_per_mo
    med_mo = float(np.median(pass_months_arr)) if len(pass_months_arr) else None
    p75_mo = float(np.percentile(pass_months_arr, 75)) if len(pass_months_arr) else None

    p_pass_12m_frac = (
        int(np.count_nonzero(passed_mask & (finish_day <= horizon_day_cutoffs[12])))
        * inv_paths
        if 12 in horizon_day_cutoffs
        else 0.0
    )
    p_pass_24m_frac = int(np.count_nonzero(passed_mask)) * inv_paths
    exp_att_12m = (1.0 / p_pass_12m_frac) if p_pass_12m_frac > 0 else None
    exp_att_24m = (1.0 / p_pass_24m_frac) if p_pass_24m_frac > 0 else None

    return {
        "avg_risk_pct": round(avg_risk_pct, 4),
        "n_paths": n_paths,
        "block_days": block_days,
        "seed": seed,
        "sizing_basis": rules.sizing_basis,
        "max_months": rules.max_months,
        "p_pass_p1_pct": round(
            (int(np.count_nonzero(p1_ever_passed)) * inv_paths) * 100.0, 2
        ),
        "p_pass_p1_by_horizon_pct": p1_pass_by_m,
        "p_pass_by_horizon_pct": pass_by_m,
        "p_pass_max_pct": round(p_pass_max, 2),
        "p_breach_total_pct": round(p_br_total, 2),
        "p_breach_daily_pct": round(p_br_daily, 2),
        "p_breach_max_loss_pct": round(p_br_max, 2),
        "p_timeout_pct": round(p_timeout, 2),
        "prob_sum_pct": round(prob_sum, 6),
        "median_months_to_pass": round(med_mo, 2) if med_mo is not None else None,
        "p75_months_to_pass": round(p75_mo, 2) if p75_mo is not None else None,
        "expected_attempts_12m": round(exp_att_12m, 3)
        if exp_att_12m is not None
        else None,
        "expected_attempts_24m": round(exp_att_24m, 3)
        if exp_att_24m is not None
        else None,
        "retry_assumption": "INDEPENDENT_RETRY_ON_BREACH_TIMEOUT_SEPARATE",
    }


def run_rolling_monthly_starts(
    series: DailySeries,
    *,
    avg_risk_pct: float,
    rules: EvalRules,
) -> dict[str, Any]:
    """Deterministic rolling monthly start-date replay on actual historical H1 worst-intrabar series."""
    day_keys = series.day_keys
    n_days = len(day_keys)
    td_per_mo = series.trading_days_per_month
    horizon_days = max(1, round(rules.max_months * td_per_mo))
    init_eq = float(rules.initial_equity_usd)
    p1_target_usd = init_eq * (1.0 + rules.p1_target_pct / 100.0)
    p2_target_usd = init_eq * (1.0 + rules.p2_target_pct / 100.0)
    daily_lim_frac = rules.daily_loss_limit_pct / 100.0
    max_loss_usd = init_eq * (rules.max_loss_limit_pct / 100.0)
    static_floor = init_eq - max_loss_usd
    risk_frac = avg_risk_pct / 100.0
    is_compounding = rules.sizing_basis == "compounding"

    # Find first NY trading day index of each YYYYMM month
    months_seen: list[tuple[int, int]] = []
    seen_set: set[int] = set()
    for idx, dk in enumerate(day_keys):
        ym = int(dk) // 100
        if ym not in seen_set:
            seen_set.add(ym)
            months_seen.append((ym, idx))

    windows: list[dict[str, Any]] = []
    by_year: dict[str, dict[str, int]] = {}
    pass_months: list[float] = []
    counts_all = {
        "PASSED": 0,
        "BREACH_DAILY": 0,
        "BREACH_MAX_LOSS": 0,
        "TIMEOUT_24M": 0,
        "CENSORED_END_OF_DATA": 0,
    }
    counts_full_24m = {
        "PASSED": 0,
        "BREACH_DAILY": 0,
        "BREACH_MAX_LOSS": 0,
        "TIMEOUT_24M": 0,
    }

    for ym, start_idx in months_seen:
        end_idx = min(n_days, start_idx + horizon_days)
        full_window_available = (n_days - start_idx) >= horizon_days
        bal = init_eq
        floor = static_floor
        phase = 1
        tdays = 0
        outcome = "TIMEOUT_24M" if full_window_available else "CENSORED_END_OF_DATA"
        days_elapsed = end_idx - start_idx
        p1_days: int | None = None

        for j in range(start_idx, end_idx):
            unit = (bal * risk_frac) if is_compounding else (init_eq * risk_frac)
            day_basis = max(bal, bal + float(series.open_unreal_pos_r[j]) * unit)
            if float(series.adverse_basis_r[j]) * unit >= day_basis * daily_lim_frac:
                outcome = "BREACH_DAILY"
                days_elapsed = j - start_idx + 1
                break
            fl_eff = (
                max(
                    floor,
                    bal
                    + float(series.peak_close_vs_start_bal_r[j]) * unit
                    - max_loss_usd,
                )
                if rules.trailing_max_loss
                else floor
            )
            if bal - float(series.trough_vs_start_bal_r[j]) * unit <= fl_eff:
                outcome = "BREACH_MAX_LOSS"
                days_elapsed = j - start_idx + 1
                break
            bal += float(series.realized_r[j]) * unit
            if bal <= fl_eff:
                outcome = "BREACH_MAX_LOSS"
                days_elapsed = j - start_idx + 1
                break
            if rules.trailing_max_loss:
                floor = max(fl_eff, bal - max_loss_usd)
            if int(series.opened_trades[j]) > 0:
                tdays += 1
            if rules.mode == "2step":
                if (
                    phase == 1
                    and tdays >= rules.min_trading_days
                    and bal >= p1_target_usd
                ):
                    p1_days = j - start_idx + 1
                    phase = 2
                    bal = init_eq
                    floor = static_floor
                    tdays = 0
                elif (
                    phase == 2
                    and tdays >= rules.min_trading_days
                    and bal >= p2_target_usd
                ):
                    outcome = "PASSED"
                    days_elapsed = j - start_idx + 1
                    break
            else:
                if tdays >= rules.min_trading_days and bal >= p1_target_usd:
                    p1_days = j - start_idx + 1
                    outcome = "PASSED"
                    days_elapsed = j - start_idx + 1
                    break

        mo_elapsed = days_elapsed / td_per_mo
        counts_all[outcome] += 1
        if full_window_available and outcome in counts_full_24m:
            counts_full_24m[outcome] += 1
        if outcome == "PASSED":
            pass_months.append(mo_elapsed)

        yr_key = str(ym // 100)
        by_year.setdefault(
            yr_key,
            {
                "n": 0,
                "PASSED": 0,
                "BREACH_DAILY": 0,
                "BREACH_MAX_LOSS": 0,
                "TIMEOUT_24M": 0,
                "CENSORED_END_OF_DATA": 0,
            },
        )
        by_year[yr_key]["n"] += 1
        by_year[yr_key][outcome] += 1

        windows.append(
            {
                "start_ym": f"{ym // 100:04d}-{ym % 100:02d}",
                "start_day_key": int(day_keys[start_idx]),
                "full_24m_eligible": full_window_available,
                "outcome": outcome,
                "months_elapsed": round(mo_elapsed, 2),
                "p1_months": round(p1_days / td_per_mo, 2)
                if p1_days is not None
                else None,
            }
        )

    n_full_elig = sum(counts_full_24m.values())
    return {
        "avg_risk_pct": avg_risk_pct,
        "n_starts_total": len(windows),
        "n_starts_full_24m_eligible": n_full_elig,
        "counts_all_starts": counts_all,
        "counts_full_24m_eligible": counts_full_24m,
        "full_24m_pass_rate_pct": round(
            (counts_full_24m["PASSED"] / n_full_elig * 100.0) if n_full_elig else 0.0, 2
        ),
        "full_24m_breach_rate_pct": round(
            (
                (counts_full_24m["BREACH_DAILY"] + counts_full_24m["BREACH_MAX_LOSS"])
                / n_full_elig
                * 100.0
            )
            if n_full_elig
            else 0.0,
            2,
        ),
        "median_months_to_pass": round(float(np.median(pass_months)), 2)
        if pass_months
        else None,
        "p75_months_to_pass": round(float(np.percentile(pass_months, 75)), 2)
        if pass_months
        else None,
        "min_months_to_pass": round(float(min(pass_months)), 2)
        if pass_months
        else None,
        "max_months_to_pass": round(float(max(pass_months)), 2)
        if pass_months
        else None,
        "by_start_year": by_year,
        "windows": windows,
    }


def compute_fee_and_payback(
    *,
    fee_usd: float,
    expected_attempts: float | None,
    refund_fee_on_payout: bool,
    master_monthly_net_usd: float,
) -> dict[str, Any]:
    """Compute expected fee spent (with/without refund on first payout) and payback horizon."""
    if expected_attempts is None or expected_attempts <= 0.0:
        return {
            "fee_usd": fee_usd,
            "expected_attempts": None,
            "expected_fee_no_refund_usd": None,
            "expected_fee_with_refund_usd": None,
            "expected_fee_active_usd": None,
            "payback_months_no_refund": None,
            "payback_months_with_refund": None,
            "payback_months_active": None,
        }
    exp_no_ref = fee_usd * expected_attempts
    exp_with_ref = fee_usd * max(0.0, expected_attempts - 1.0)
    exp_active = exp_with_ref if refund_fee_on_payout else exp_no_ref
    pb_no_ref = (
        (exp_no_ref / master_monthly_net_usd) if master_monthly_net_usd > 0 else None
    )
    pb_with_ref = (
        (exp_with_ref / master_monthly_net_usd) if master_monthly_net_usd > 0 else None
    )
    pb_active = pb_with_ref if refund_fee_on_payout else pb_no_ref
    return {
        "fee_usd": round(fee_usd, 2),
        "expected_attempts": round(expected_attempts, 3),
        "expected_fee_no_refund_usd": round(exp_no_ref, 2),
        "expected_fee_with_refund_usd": round(exp_with_ref, 2),
        "expected_fee_active_usd": round(exp_active, 2),
        "payback_months_no_refund": round(pb_no_ref, 2)
        if pb_no_ref is not None
        else None,
        "payback_months_with_refund": round(pb_with_ref, 2)
        if pb_with_ref is not None
        else None,
        "payback_months_active": round(pb_active, 2) if pb_active is not None else None,
    }


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Offline Evaluation Profile Monte Carlo & 1-Step Sensitivity (BASELINE_4)"
    )
    p.add_argument("--initial-equity-usd", type=float, default=INITIAL_EQUITY_USD)
    p.add_argument("--n-paths", type=int, default=MC_PATHS_DEFAULT)
    p.add_argument("--block-days", type=int, default=MC_BLOCK_DAYS_DEFAULT)
    p.add_argument("--seed", type=int, default=MC_SEED_DEFAULT)
    p.add_argument(
        "--sizing-basis",
        choices=("static", "compounding"),
        default="static",
        help="Evaluation lot sizing basis (default: static $50,000)",
    )
    p.add_argument(
        "--risk-sweep",
        type=float,
        nargs="+",
        default=list(DEFAULT_RISK_SWEEP_PCT),
    )
    # 2-Step rules (ASSUMPTION_CLI_EDITABLE)
    p.add_argument("--p1-target-pct", type=float, default=8.0)
    p.add_argument("--p2-target-pct", type=float, default=5.0)
    p.add_argument("--daily-loss-limit-pct", type=float, default=5.0)
    p.add_argument("--max-loss-limit-pct", type=float, default=10.0)
    p.add_argument("--min-trading-days", type=int, default=3)
    p.add_argument("--max-months", type=int, default=24)
    # Commercial / fee assumptions (ASSUMPTION_CLI_EDITABLE)
    p.add_argument(
        "--fee-2step-usd",
        type=float,
        default=0.0,
        help="Explicit 2-step challenge fee USD (0.0 uses sensitivity table only)",
    )
    p.add_argument(
        "--profit-split-pct",
        type=float,
        default=80.0,
        help="Trader profit split %% (ASSUMPTION_CLI_EDITABLE)",
    )
    p.add_argument(
        "--refund-fee-on-payout",
        action="store_true",
        help="Assume challenge fee refunded on first payout (ASSUMPTION_CLI_EDITABLE)",
    )
    # 1-Step rules (ASSUMPTION_CLI_EDITABLE)
    p.add_argument("--one-step-target-pct", type=float, default=10.0)
    p.add_argument("--one-step-daily-loss-pct", type=float, default=4.0)
    p.add_argument("--one-step-max-loss-pct", type=float, default=6.0)
    p.add_argument(
        "--one-step-trailing-loss",
        action="store_true",
        help="Use trailing max-loss floor for 1-Step (conservative H1 close-high)",
    )
    p.add_argument(
        "--one-step-allow-weekend-hold",
        action="store_true",
        help="Mark 4-Sleeve (with XAUUSD H4) as active 1-Step variant if weekend hold allowed",
    )
    p.add_argument("--one-step-min-trading-days", type=int, default=3)
    p.add_argument("--out-dir", type=Path, default=OUT_DIR)
    return p.parse_args()


def _format_mc_row(risk_label: str, res: dict[str, Any]) -> str:
    bh = res["p_pass_by_horizon_pct"]
    med = (
        f"{res['median_months_to_pass']:5.2f}m"
        if res["median_months_to_pass"] is not None
        else "   N/A"
    )
    p75 = (
        f"{res['p75_months_to_pass']:5.2f}m"
        if res["p75_months_to_pass"] is not None
        else "   N/A"
    )
    ea12 = (
        f"{res['expected_attempts_12m']:5.2f}"
        if res["expected_attempts_12m"] is not None
        else "  N/A"
    )
    ea24 = (
        f"{res['expected_attempts_24m']:5.2f}"
        if res["expected_attempts_24m"] is not None
        else "  N/A"
    )
    return (
        f"  {risk_label:6s} | P6/12/24={bh.get('6m', 0):5.1f}/{bh.get('12m', 0):5.1f}/{bh.get('24m', 0):5.1f}% "
        f"| Br={res['p_breach_total_pct']:5.2f}% (D={res['p_breach_daily_pct']:4.2f}/S={res['p_breach_max_loss_pct']:5.2f}) "
        f"| TO={res['p_timeout_pct']:5.2f}% | med/p75={med}/{p75} | att12/24={ea12}/{ea24}"
    )


def main() -> None:
    args = _parse_args()
    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    risk_grid = [float(x) for x in args.risk_sweep]

    print("[EvalMC] Loading BASELINE_4 trades (offline, zero-dummy)...", flush=True)
    all_trades: list[MTMTrade] = []
    load_meta: dict[str, Any] = {}
    xau_trs, xau_meta = _recover_xauusd_anchor_trades()
    all_trades.extend(xau_trs)
    load_meta["XAUUSD_H4"] = xau_meta
    for s in THREE_SLEEVE_NO_WEEKEND:
        trs, sm = _load_simple_csv_trades(s)
        all_trades.extend(trs)
        load_meta[s] = sm

    # 1. Recompute IS-only inverse-vol weights (zero lookahead) and verify parity vs 37b002d/42095fb
    mult_4, inv_meta_4 = compute_is_inverse_vol_multipliers(
        all_trades, BASELINE_4_SLEEVES
    )
    parity_diffs = {
        k: round(abs(inv_meta_4["parity_018_pct"][k] - PARITY_REF_018_PCT[k]), 5)
        for k in BASELINE_4_SLEEVES
    }
    inv_meta_4["parity_max_diff_vs_42095fb_pct"] = max(parity_diffs.values())
    inv_meta_4["parity_exact"] = max(parity_diffs.values()) <= 0.0005
    print(
        f"[EvalMC] IS inverse-vol parity_018={inv_meta_4['parity_018_pct']} "
        f"parity_exact={inv_meta_4['parity_exact']}",
        flush=True,
    )

    trades_3s = [t for t in all_trades if t.sleeve in THREE_SLEEVE_NO_WEEKEND]
    mult_3, inv_meta_3 = compute_is_inverse_vol_multipliers(
        trades_3s, THREE_SLEEVE_NO_WEEKEND
    )

    # 2. Apply watchdog conflict policies
    _, conflict_uncon = filter_watchdog_symbol_conflicts(all_trades, mode="none")
    trades_h4pri, conflict_h4pri = filter_watchdog_symbol_conflicts(
        all_trades, mode="h4_priority"
    )
    trades_fcfs, conflict_fcfs = filter_watchdog_symbol_conflicts(
        all_trades, mode="fcfs"
    )
    trades_3s_h4pri, _ = filter_watchdog_symbol_conflicts(trades_3s, mode="h4_priority")

    # Verify h4_priority IS weights for transparency (still run sweep on frozen mult_4 for apples-to-apples)
    _, inv_meta_4_h4pri = compute_is_inverse_vol_multipliers(
        trades_h4pri, BASELINE_4_SLEEVES
    )

    # 3. Load H1 bars once, drop phantom pre-2022-09 weekend bars, build compact NY-day series
    print("[EvalMC] Loading H1 bars & building joint NY-day series...", flush=True)
    timeline, price_map, bar_meta = _load_symbol_h1_bars()
    timeline, price_map, dropped_wknd_bars = drop_phantom_weekend_bars(
        timeline, price_map
    )
    bar_meta["phantom_weekend_bars_dropped_pre_2022_09"] = dropped_wknd_bars
    bar_meta["n_h1_bars_mon_fri_ny_days"] = len(timeline)
    print(
        f"[EvalMC] Dropped {dropped_wknd_bars} phantom weekend bars "
        f"(Mon-Fri NY timeline={len(timeline)} bars).",
        flush=True,
    )

    series_bundle: dict[str, dict[str, dict[str, DailySeries]]] = {}
    haircut_audits: dict[str, Any] = {}
    cost_stress_audits: dict[str, Any] = {}

    policy_inputs: list[tuple[str, list[MTMTrade], dict[str, float]]] = [
        ("unconstrained", all_trades, mult_4),
        ("h4_priority", trades_h4pri, mult_4),
        ("fcfs_ref", trades_fcfs, mult_4),
        ("one_step_3sleeve_unconstrained", trades_3s, mult_3),
        ("one_step_3sleeve_h4_priority", trades_3s_h4pri, mult_3),
    ]
    for pname, tr_raw, w_mult in policy_inputs:
        tr_hc, hc_meta = apply_additive_haircut(tr_raw, haircut_frac=0.25)
        tr_15x, cs_meta = apply_cost_stress(tr_raw, fee_multiplier=1.5)
        haircut_audits[pname] = hc_meta
        cost_stress_audits[pname] = cs_meta

        p_dict: dict[str, dict[str, DailySeries]] = {}
        for stress_name, tr_use in (
            ("RAW_1_0X", tr_raw),
            ("HAIRCUT_25PCT_ADDITIVE", tr_hc),
            ("COMBINED_COST_1_5X", tr_15x),
        ):
            ds_full = build_daily_joint_series(
                trades=tr_use,
                timeline=timeline,
                price_map=price_map,
                rel_weights=w_mult,
            )
            oos_mask = ds_full.day_keys >= OOS_START_DAY_KEY
            p_dict[stress_name] = {
                "FULL": ds_full,
                "OOS": ds_full.slice_mask(oos_mask),
            }
        series_bundle[pname] = p_dict

    # Free heavy H1 bar matrices immediately (8 GB RAM friendly)
    del timeline, price_map
    gc.collect()

    # 4. Run 2-Step Evaluation MC sweep (`unconstrained` vs `h4_priority`, `FULL` vs `OOS`, `RAW` vs `HAIRCUT_25PCT_ADDITIVE`)
    rules_2step = EvalRules(
        initial_equity_usd=args.initial_equity_usd,
        mode="2step",
        p1_target_pct=args.p1_target_pct,
        p2_target_pct=args.p2_target_pct,
        daily_loss_limit_pct=args.daily_loss_limit_pct,
        max_loss_limit_pct=args.max_loss_limit_pct,
        trailing_max_loss=False,
        min_trading_days=args.min_trading_days,
        max_months=args.max_months,
        sizing_basis=args.sizing_basis,
    )
    two_step_mc: dict[str, Any] = {}
    for pname in ("unconstrained", "h4_priority"):
        two_step_mc[pname] = {}
        for stress_name in ("RAW_1_0X", "HAIRCUT_25PCT_ADDITIVE"):
            two_step_mc[pname][stress_name] = {}
            for win_name in ("FULL", "OOS"):
                ds = series_bundle[pname][stress_name][win_name]
                rows: dict[str, Any] = {}
                for avg_r in risk_grid:
                    rows[f"{avg_r:.2f}%"] = run_unified_eval_mc(
                        ds,
                        avg_risk_pct=avg_r,
                        rules=rules_2step,
                        n_paths=args.n_paths,
                        block_days=args.block_days,
                        seed=args.seed,
                    )
                    gc.collect()
                two_step_mc[pname][stress_name][win_name] = rows
        print(f"[EvalMC] Done 2-Step MC sweep for {pname}.", flush=True)

    # Single-row transparent references at 0.30%: FCFS, combined_1_5x, and compounding comparison
    refs_030: dict[str, Any] = {}
    rules_2step_comp = replace(rules_2step, sizing_basis="compounding")
    for ref_key, pname, stress_name, r_obj in (
        ("fcfs_030_raw", "fcfs_ref", "RAW_1_0X", rules_2step),
        ("fcfs_030_hc25", "fcfs_ref", "HAIRCUT_25PCT_ADDITIVE", rules_2step),
        ("uncon_030_cost_1_5x", "unconstrained", "COMBINED_COST_1_5X", rules_2step),
        ("uncon_030_compounding_raw", "unconstrained", "RAW_1_0X", rules_2step_comp),
        (
            "uncon_030_compounding_hc25",
            "unconstrained",
            "HAIRCUT_25PCT_ADDITIVE",
            rules_2step_comp,
        ),
        (
            "h4pri_030_compounding_hc25",
            "h4_priority",
            "HAIRCUT_25PCT_ADDITIVE",
            rules_2step_comp,
        ),
    ):
        refs_030[ref_key] = {
            win: run_unified_eval_mc(
                series_bundle[pname][stress_name][win],
                avg_risk_pct=0.30,
                rules=r_obj,
                n_paths=args.n_paths,
                block_days=args.block_days,
                seed=args.seed,
            )
            for win in ("FULL", "OOS")
        }
    gc.collect()

    # 5. Rolling monthly start-date historical check (no bootstrap!) on key Eval risk levels
    rolling_hist: dict[str, Any] = {}
    for pname in ("unconstrained", "h4_priority"):
        rolling_hist[pname] = {}
        for stress_name in ("RAW_1_0X", "HAIRCUT_25PCT_ADDITIVE"):
            rolling_hist[pname][stress_name] = {}
            for avg_r in (0.30, 0.35, 0.40, 0.45, 0.50):
                rolling_hist[pname][stress_name][f"{avg_r:.2f}%"] = (
                    run_rolling_monthly_starts(
                        series_bundle[pname][stress_name]["FULL"],
                        avg_risk_pct=avg_r,
                        rules=rules_2step,
                    )
                )

    # 6. 1-Step sensitivity comparison (4-Sleeve vs 3-Sleeve without XAUUSD H4)
    rules_1step = EvalRules(
        initial_equity_usd=args.initial_equity_usd,
        mode="1step",
        p1_target_pct=args.one_step_target_pct,
        p2_target_pct=0.0,
        daily_loss_limit_pct=args.one_step_daily_loss_pct,
        max_loss_limit_pct=args.one_step_max_loss_pct,
        trailing_max_loss=bool(args.one_step_trailing_loss),
        min_trading_days=args.one_step_min_trading_days,
        max_months=args.max_months,
        sizing_basis=args.sizing_basis,
    )
    one_step_mc: dict[str, Any] = {}
    for vname, pname in (
        ("4_sleeve_weekend_allowed_uncon", "unconstrained"),
        ("4_sleeve_weekend_allowed_h4pri", "h4_priority"),
        ("3_sleeve_no_xauusd_uncon", "one_step_3sleeve_unconstrained"),
        ("3_sleeve_no_xauusd_h4pri", "one_step_3sleeve_h4_priority"),
    ):
        one_step_mc[vname] = {}
        for stress_name in ("RAW_1_0X", "HAIRCUT_25PCT_ADDITIVE"):
            one_step_mc[vname][stress_name] = {}
            for win_name in ("FULL", "OOS"):
                ds = series_bundle[pname][stress_name][win_name]
                rows_1s: dict[str, Any] = {}
                for avg_r in (0.20, 0.25, 0.30, 0.35, 0.40, 0.45, 0.50):
                    rows_1s[f"{avg_r:.2f}%"] = run_unified_eval_mc(
                        ds,
                        avg_risk_pct=avg_r,
                        rules=rules_1step,
                        n_paths=args.n_paths,
                        block_days=args.block_days,
                        seed=args.seed,
                    )
                    gc.collect()
                one_step_mc[vname][stress_name][win_name] = rows_1s
    print("[EvalMC] Done 1-Step sensitivity (4-Sleeve vs 3-Sleeve).", flush=True)

    # 7. Fee break-even & Master payback horizon (ASSUMPTION_CLI_EDITABLE)
    split_frac = args.profit_split_pct / 100.0
    master_net_table: dict[str, dict[str, Any]] = {}
    for mk, mref in MASTER_BASELINE_REFS_42095FB.items():
        gross_pct = float(mref["cagr_monthly_pct_raw"])
        after_hc_pct = gross_pct * 0.75
        after_hc_usd = args.initial_equity_usd * (after_hc_pct / 100.0)
        net_trader_usd = after_hc_usd * split_frac
        master_net_table[mk] = {
            **mref,
            "monthly_pct_after_25pct_haircut": round(after_hc_pct, 4),
            "monthly_usd_after_25pct_haircut": round(after_hc_usd, 2),
            "profit_split_pct": args.profit_split_pct,
            "monthly_net_trader_usd": round(net_trader_usd, 2),
        }

    # Also cross-check Master monthly USD from additive haircut daily-R series (unconstrained, static)
    ds_full_hc = series_bundle["unconstrained"]["HAIRCUT_25PCT_ADDITIVE"]["FULL"]
    mean_monthly_r_hc = float(
        np.mean(ds_full_hc.realized_r) * ds_full_hc.trading_days_per_month
    )
    for tag, r_m in (("0.15%", 0.15), ("0.18%", 0.18)):
        usd_gross = args.initial_equity_usd * (r_m / 100.0) * mean_monthly_r_hc
        master_net_table[f"additive_hc_static_check_{tag}"] = {
            "label": f"Cross-check static additive HC @ avg={tag}",
            "monthly_usd_after_25pct_haircut": round(usd_gross, 2),
            "profit_split_pct": args.profit_split_pct,
            "monthly_net_trader_usd": round(usd_gross * split_frac, 2),
        }

    fee_list = list(SENSITIVITY_FEE_ILLUSTRATIONS_USD)
    if args.fee_2step_usd > 0.0 and args.fee_2step_usd not in fee_list:
        fee_list.append(float(args.fee_2step_usd))
    fee_list = sorted(fee_list)

    payback_table: dict[str, Any] = {}
    for pname in ("unconstrained", "h4_priority"):
        payback_table[pname] = {}
        for avg_r in risk_grid:
            rkey = f"{avg_r:.2f}%"
            mc_hc_full = two_step_mc[pname]["HAIRCUT_25PCT_ADDITIVE"]["FULL"][rkey]
            ea_24 = mc_hc_full["expected_attempts_24m"]
            payback_table[pname][rkey] = {
                "p_pass_24m_hc_full_pct": mc_hc_full["p_pass_max_pct"],
                "expected_attempts_24m": ea_24,
                "fee_sensitivity_tag": "SENSITIVITY_ILLUSTRATION_VERIFY_OFFICIAL_PRICE",
                "by_fee_usd": {
                    f"${round(f_usd)}": {
                        mk: compute_fee_and_payback(
                            fee_usd=f_usd,
                            expected_attempts=ea_24,
                            refund_fee_on_payout=bool(args.refund_fee_on_payout),
                            master_monthly_net_usd=mv["monthly_net_trader_usd"],
                        )
                        for mk, mv in master_net_table.items()
                        if mk in MASTER_BASELINE_REFS_42095FB
                    }
                    for f_usd in fee_list
                },
            }

    # Check daily-R parity summary (realized total R, floating gap stats)
    ds_raw_full = series_bundle["unconstrained"]["RAW_1_0X"]["FULL"]
    ds_raw_oos = series_bundle["unconstrained"]["RAW_1_0X"]["OOS"]
    ds_hc_oos = series_bundle["unconstrained"]["HAIRCUT_25PCT_ADDITIVE"]["OOS"]
    daily_diag = {
        "haircut_scope": "FULL_2020_2026_PER_SLEEVE_MEAN_FIXED",
        "n_ny_trading_days_full": len(ds_raw_full.day_keys),
        "n_ny_trading_days_oos": len(ds_raw_oos.day_keys),
        "trading_days_per_month_full": round(ds_raw_full.trading_days_per_month, 3),
        "trading_days_per_month_oos": round(ds_raw_oos.trading_days_per_month, 3),
        "sum_realized_r_raw_full": round(float(np.sum(ds_raw_full.realized_r)), 4),
        "sum_realized_r_hc25_full": round(float(np.sum(ds_full_hc.realized_r)), 4),
        "retained_ratio_full": round(
            float(np.sum(ds_full_hc.realized_r) / np.sum(ds_raw_full.realized_r)), 6
        ),
        "sum_realized_r_raw_oos": round(float(np.sum(ds_raw_oos.realized_r)), 4),
        "sum_realized_r_hc25_oos": round(float(np.sum(ds_hc_oos.realized_r)), 4),
        "retained_ratio_oos": round(
            float(np.sum(ds_hc_oos.realized_r) / np.sum(ds_raw_oos.realized_r)), 6
        ),
        "p95_floating_adverse_gap_r": round(
            float(np.percentile(ds_raw_full.floating_adverse_gap_r, 95)), 4
        ),
        "max_floating_adverse_gap_r": round(
            float(np.max(ds_raw_full.floating_adverse_gap_r)), 4
        ),
        "max_adverse_basis_r": round(float(np.max(ds_raw_full.adverse_basis_r)), 4),
        "window_end_epoch": WINDOW_END_EPOCH,
    }

    report: dict[str, Any] = {
        "meta": {
            "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "baseline_commit": "42095fb",
            "offline_only": True,
            "mt5_used": False,
            "synthetic_bars_used": False,
            "floating_proxy_tag": FLOATING_PROXY_TAG,
            "daily_reset_rule": "17:00 America/New_York (IANA DST-safe), basis=max(day_open_balance, day_open_equity)",
            "min_trading_days_definition": "NY trading day with >= 1 trade opened",
            "assumptions_tag": "ASSUMPTION_CLI_EDITABLE",
            "fee_sensitivity_tag": "SENSITIVITY_ILLUSTRATION_VERIFY_OFFICIAL_PRICE",
            "cli_args": {
                "initial_equity_usd": args.initial_equity_usd,
                "n_paths": args.n_paths,
                "block_days": args.block_days,
                "seed": args.seed,
                "sizing_basis": args.sizing_basis,
                "p1_target_pct": args.p1_target_pct,
                "p2_target_pct": args.p2_target_pct,
                "daily_loss_limit_pct": args.daily_loss_limit_pct,
                "max_loss_limit_pct": args.max_loss_limit_pct,
                "min_trading_days": args.min_trading_days,
                "max_months": args.max_months,
                "fee_2step_usd": args.fee_2step_usd,
                "profit_split_pct": args.profit_split_pct,
                "refund_fee_on_payout": bool(args.refund_fee_on_payout),
                "one_step_target_pct": args.one_step_target_pct,
                "one_step_daily_loss_pct": args.one_step_daily_loss_pct,
                "one_step_max_loss_pct": args.one_step_max_loss_pct,
                "one_step_trailing_loss": bool(args.one_step_trailing_loss),
                "one_step_allow_weekend_hold": bool(args.one_step_allow_weekend_hold),
                "active_1step_variant": (
                    "4_SLEEVE_WEEKEND_OK"
                    if args.one_step_allow_weekend_hold
                    else "3_SLEEVE_NO_XAUUSD_NO_WEEKEND"
                ),
                "one_step_min_trading_days": args.one_step_min_trading_days,
            },
            "trade_load_meta": load_meta,
            "bar_meta": bar_meta,
            "is_inv_vol_4sleeve": inv_meta_4,
            "is_inv_vol_4sleeve_h4pri_ref": inv_meta_4_h4pri,
            "is_inv_vol_3sleeve": inv_meta_3,
            "watchdog_conflicts": {
                "unconstrained": conflict_uncon,
                "h4_priority": conflict_h4pri,
                "fcfs": conflict_fcfs,
            },
            "daily_series_diagnostics": daily_diag,
            "haircut_audits": haircut_audits,
            "cost_stress_audits": cost_stress_audits,
        },
        "two_step_mc": two_step_mc,
        "references_030": refs_030,
        "rolling_monthly_starts": rolling_hist,
        "one_step_mc": one_step_mc,
        "master_net_table": master_net_table,
        "payback_sensitivity": payback_table,
    }

    (out_dir / "report.json").write_text(
        json.dumps(report, indent=2, allow_nan=False), encoding="utf-8"
    )

    lines: list[str] = [
        "=== BASELINE_4 EVALUATION PROFILE MC (OFFLINE, ZERO-DUMMY, UNIFIED STATE MACHINE) ===",
        f"Proxy tag: {FLOATING_PROXY_TAG}",
        f"Daily reset: 17:00 America/New_York | basis=max(day_open_bal, day_open_eq) | sizing={args.sizing_basis}",
        f"2-Step ASSUMPTION_CLI_EDITABLE: P1=+{args.p1_target_pct:.1f}% P2=+{args.p2_target_pct:.1f}% Daily={args.daily_loss_limit_pct:.1f}% StaticMax={args.max_loss_limit_pct:.1f}% MinDays={args.min_trading_days} MaxMo={args.max_months}",
        f"MC: paths={args.n_paths} block={args.block_days} trading days seed={args.seed} | td/mo FULL={daily_diag['trading_days_per_month_full']} OOS={daily_diag['trading_days_per_month_oos']}",
        f"IS inv-vol @0.18% (parity_exact={inv_meta_4['parity_exact']}, max_diff={inv_meta_4['parity_max_diff_vs_42095fb_pct']}%): {inv_meta_4['parity_018_pct']}",
        f"Daily R conservation: raw={daily_diag['sum_realized_r_raw_full']}R hc25={daily_diag['sum_realized_r_hc25_full']}R ratio={daily_diag['retained_ratio_full']}",
        f"Floating adverse gap R: p95={daily_diag['p95_floating_adverse_gap_r']}R max={daily_diag['max_floating_adverse_gap_r']}R max_adv_basis={daily_diag['max_adverse_basis_r']}R",
        "",
    ]

    for pname in ("unconstrained", "h4_priority"):
        for stress_name in ("RAW_1_0X", "HAIRCUT_25PCT_ADDITIVE"):
            for win_name in ("FULL", "OOS"):
                lines.append(f"[2-STEP | {pname} | {stress_name} | {win_name}]")
                for avg_r in risk_grid:
                    rkey = f"{avg_r:.2f}%"
                    lines.append(
                        _format_mc_row(
                            rkey, two_step_mc[pname][stress_name][win_name][rkey]
                        )
                    )
                lines.append("")

    lines.append("[REFERENCES @ 0.30%]")
    for ref_key, rwin in refs_030.items():
        for win in ("FULL", "OOS"):
            lines.append(
                _format_mc_row(f"{ref_key[:4]}", rwin[win]).replace(
                    "  ", f"  {ref_key}:{win} ", 1
                )
            )
    lines.append("")

    lines.append(
        "[ROLLING MONTHLY START-DATE HISTORICAL (2020-2026, H1 WORST-INTRABAR, NO BOOTSTRAP)]"
    )
    for pname in ("unconstrained", "h4_priority"):
        for stress_name in ("RAW_1_0X", "HAIRCUT_25PCT_ADDITIVE"):
            lines.append(f"  {pname} | {stress_name}:")
            for rkey, rr in rolling_hist[pname][stress_name].items():
                c24 = rr["counts_full_24m_eligible"]
                lines.append(
                    f"    avg={rkey} elig24m={rr['n_starts_full_24m_eligible']}/{rr['n_starts_total']} "
                    f"pass={c24['PASSED']} ({rr['full_24m_pass_rate_pct']:.1f}%) "
                    f"brD={c24['BREACH_DAILY']} brS={c24['BREACH_MAX_LOSS']} to={c24['TIMEOUT_24M']} "
                    f"med/p75={rr['median_months_to_pass']}/{rr['p75_months_to_pass']}m"
                )
    lines.append("")

    lines.append(
        f"[1-STEP ASSUMPTION_CLI_EDITABLE | Target=+{args.one_step_target_pct:.1f}% Daily={args.one_step_daily_loss_pct:.1f}% "
        f"Max={args.one_step_max_loss_pct:.1f}% Trailing={args.one_step_trailing_loss} "
        f"WeekendHold={args.one_step_allow_weekend_hold} -> active={report['meta']['cli_args']['active_1step_variant']}]"
    )
    for vname in (
        "4_sleeve_weekend_allowed_uncon",
        "4_sleeve_weekend_allowed_h4pri",
        "3_sleeve_no_xauusd_uncon",
        "3_sleeve_no_xauusd_h4pri",
    ):
        for stress_name in ("HAIRCUT_25PCT_ADDITIVE",):
            for win_name in ("FULL", "OOS"):
                lines.append(f"  {vname} | {stress_name} | {win_name}:")
                for rkey in (
                    "0.20%",
                    "0.25%",
                    "0.30%",
                    "0.35%",
                    "0.40%",
                    "0.45%",
                    "0.50%",
                ):
                    lines.append(
                        _format_mc_row(
                            rkey, one_step_mc[vname][stress_name][win_name][rkey]
                        )
                    )
    lines.append("")

    lines.append(
        f"[PAYBACK HORIZON | SENSITIVITY_ILLUSTRATION_VERIFY_OFFICIAL_PRICE | split={args.profit_split_pct:.1f}% refund={args.refund_fee_on_payout}]"
    )
    for mk, mv in master_net_table.items():
        lines.append(
            f"  Master {mk}: after_hc=${mv['monthly_usd_after_25pct_haircut']:.2f}/mo | net_trader=${mv['monthly_net_trader_usd']:.2f}/mo"
        )
    for pname in ("unconstrained", "h4_priority"):
        lines.append(f"  Policy={pname} (HAIRCUT_25PCT_ADDITIVE FULL, 24m retry):")
        for rkey in ("0.25%", "0.30%", "0.35%", "0.40%", "0.45%", "0.50%", "0.60%"):
            if rkey not in payback_table[pname]:
                continue
            pv = payback_table[pname][rkey]
            f300 = pv["by_fee_usd"].get("$300", {})
            m15 = f300.get("master_avg_015_no_throttle", {})
            m18 = f300.get("master_avg_018_throttle_3_15_half", {})
            lines.append(
                f"    avg={rkey} P24={pv['p_pass_24m_hc_full_pct']:5.1f}% att={pv['expected_attempts_24m']} "
                f"| @$300 expNoRef=${m15.get('expected_fee_no_refund_usd')} expRef=${m15.get('expected_fee_with_refund_usd')} "
                f"| PB(M0.15)={m15.get('payback_months_no_refund')}/{m15.get('payback_months_with_refund')}m "
                f"| PB(M0.18thr)={m18.get('payback_months_no_refund')}/{m18.get('payback_months_with_refund')}m"
            )

    summary_txt = "\n".join(lines) + "\n"
    (out_dir / "summary.txt").write_text(summary_txt, encoding="utf-8")
    print(summary_txt, flush=True)


if __name__ == "__main__":
    main()
