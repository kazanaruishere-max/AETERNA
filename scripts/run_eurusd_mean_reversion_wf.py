"""
Module: scripts.run_eurusd_mean_reversion_wf
Responsibility: Deterministic zero-tuning costed walk-forward falsifier for eurusd_mean_reversion_v0.
Owner: aeterna-lead
Tier: B
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd  # pyright: ignore[reportMissingTypeStubs]

pd_any: Any = pd
np_any: Any = np
NY_TZ = ZoneInfo("America/New_York")

# Pre-registered frozen parameters (EURUSD-05A-WALKFORWARD-PLAN.md)
H4_ADX_PERIOD = 14
H4_ADX_MAX_ENTRY = 25.0
H4_EMA_FAST = 20
H4_EMA_SLOW = 50
H4_ATR_PERIOD = 14
H4_EMA_SEP_MAX_ATR = 1.0
H4_REGIME_EXIT_ADX = 30.0

H1_EMA_PERIOD = 20
H1_ATR_PERIOD = 14
H1_EXT_ATR_MULT = 1.75
H1_SWEEP_LOOKBACK = 20
H1_SWEEP_MIN_ATR = 1.0

SETUP_TTL_M15_BARS = 4
SESSION_START_UTC = 7
SESSION_END_UTC = 16
M15_ATR_PERIOD = 14
SL_ATR_MULT = 1.5
TP_RR = 2.0
PARTIAL_AT_R = 1.0
TIME_INVALIDATION_BARS = 8
ROLLOVER_BUFFER_MIN = 15
MAX_SPREAD_TO_SL_RATIO = 0.25
MAX_CONCURRENT_POSITIONS = 1
MAX_TRADES_PER_DAY = 5
RISK_PER_TRADE_PCT = 0.5

# EWMA spread state machine invariants (invariant-cheatsheet.md §3)
EWMA_ALPHA = 0.08
EWMA_STD_WINDOW = 96
EWMA_PAUSE_Z = 3.0
EWMA_RECOVER_Z = 1.5
EWMA_RECOVER_K = 12

# Verified adapter constants (instruments/eurusd/adapter.yaml)
PIP_SIZE = 0.0001
PIP_VALUE_USD_PER_LOT = 10.0
SWAP_LONG_POINTS = -5.8
SWAP_SHORT_POINTS = 0.0
M15_EARLIEST_UTC = datetime(2022, 11, 30, 0, 0, 0, tzinfo=UTC)

DEFAULT_H4_PATH = Path("data/historical/eurusdm_h4.parquet")
DEFAULT_H1_PATH = Path("data/historical/eurusdm_h1.parquet")
DEFAULT_M15_PATH = Path("data/historical/eurusdm_m15.parquet")
OOS_WINDOWS = (
    "2023-H1",
    "2023-H2",
    "2024-H1",
    "2024-H2",
    "2025-H1",
    "2025-H2",
    "2026-H1",
    "2026-H2",
)


@dataclass(frozen=True)
class CostScenario:
    """Cost model scenario with explicit FACT/HYPOTHESIS labeling."""

    name: str
    use_observed_spread: bool
    use_swap: bool
    commission_usd_per_lot: float
    slippage_pips_per_side: float
    label: str


COST_SCENARIOS: tuple[CostScenario, ...] = (
    CostScenario("S0_GROSS", False, False, 0.0, 0.0, "GROSS_NO_COST (baseline)"),
    CostScenario(
        "S1_OBSERVED_SPREAD_SWAP",
        True,
        True,
        0.0,
        0.0,
        "PRIMARY_OBSERVED_SPREAD_SWAP (HYPOTHESIS: comm=0, slip=0)",
    ),
    CostScenario(
        "S2_COMM3_SLIP02",
        True,
        True,
        3.0,
        0.2,
        "HYPOTHESIS (comm=$3/lot RT, slip=0.2 pips/side)",
    ),
    CostScenario(
        "S3_COMM7_SLIP02",
        True,
        True,
        7.0,
        0.2,
        "HYPOTHESIS (comm=$7/lot RT, slip=0.2 pips/side)",
    ),
    CostScenario(
        "S4_COMM7_SLIP05_STRESS",
        True,
        True,
        7.0,
        0.5,
        "HYPOTHESIS_STRESS (comm=$7/lot RT, slip=0.5 pips/side)",
    ),
)


@dataclass(frozen=True)
class RawTrade:
    """Simulated trade before scenario-specific commission/slippage adjustments."""

    direction: int
    entry_time: Any
    exit_time: Any
    entry_price: float
    stop_distance: float
    gross_pips: float
    gross_r: float
    spread_cost_pips: float
    swap_cost_pips: float
    exposure_bars: int
    exit_reason: str


@dataclass(frozen=True)
class MetricsSummary:
    """Aggregated performance metrics for a slice; None means UNKNOWN."""

    trade_count: int
    win_rate: float | None
    gross_expectancy_pips: float | None
    gross_expectancy_r: float | None
    net_expectancy_pips: float | None
    net_expectancy_r: float | None
    profit_factor: float | None
    gross_profit_r: float | None
    gross_loss_r: float | None
    max_drawdown_r: float | None
    max_drawdown_pct_risk_units: float | None
    largest_loss_r: float | None
    exposure_bars: int


def parse_utc_date(raw: str) -> datetime:
    """Parse ISO date or datetime string into UTC datetime."""
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def load_parquet_bars(path: Path) -> Any:
    """Load and validate historical OHLCV + spread parquet file."""
    if not path.exists():
        raise FileNotFoundError(f"Required parquet file missing: {path}")
    df: Any = pd_any.read_parquet(path)
    required = {"timestamp_utc", "open", "high", "low", "close", "spread"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"{path} missing columns: {sorted(missing)}")
    out = df.copy()
    out["ts"] = pd_any.to_datetime(out["timestamp_utc"], utc=True)
    return out.sort_values("ts").drop_duplicates(subset=["ts"]).reset_index(drop=True)


def compute_atr(df: Any, period: int) -> Any:
    """Compute Wilder ATR(period) causally."""
    prev_close = df["close"].shift(1)
    tr1 = df["high"] - df["low"]
    tr2 = (df["high"] - prev_close).abs()
    tr3 = (df["low"] - prev_close).abs()
    tr = pd_any.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def compute_adx(df: Any, period: int = H4_ADX_PERIOD) -> Any:
    """Compute Wilder ADX(period) causally."""
    up_move = df["high"] - df["high"].shift(1)
    down_move = df["low"].shift(1) - df["low"]
    plus_dm = np_any.where((up_move > down_move) & (up_move > 0.0), up_move, 0.0)
    minus_dm = np_any.where((down_move > up_move) & (down_move > 0.0), down_move, 0.0)
    atr = compute_atr(df, period)
    alpha = 1.0 / period
    plus_s = (
        pd_any.Series(plus_dm, index=df.index)
        .ewm(alpha=alpha, adjust=False, min_periods=period)
        .mean()
    )
    minus_s = (
        pd_any.Series(minus_dm, index=df.index)
        .ewm(alpha=alpha, adjust=False, min_periods=period)
        .mean()
    )
    plus_di = 100.0 * plus_s / atr.replace(0.0, np_any.nan)
    minus_di = 100.0 * minus_s / atr.replace(0.0, np_any.nan)
    di_sum = (plus_di + minus_di).replace(0.0, np_any.nan)
    dx = (100.0 * (plus_di - minus_di).abs() / di_sum).fillna(0.0)
    return dx.ewm(alpha=alpha, adjust=False, min_periods=period).mean()


def prepare_h4_regime(h4: Any) -> Any:
    """Compute causal H4 bounded-regime and runaway-invalidation flags."""
    df: Any = h4.copy()
    ema_fast = (
        df["close"].ewm(span=H4_EMA_FAST, adjust=False, min_periods=H4_EMA_FAST).mean()
    )
    ema_slow = (
        df["close"].ewm(span=H4_EMA_SLOW, adjust=False, min_periods=H4_EMA_SLOW).mean()
    )
    atr = compute_atr(df, H4_ATR_PERIOD)
    adx = compute_adx(df, H4_ADX_PERIOD)
    sep = (ema_fast - ema_slow).abs() / atr.replace(0.0, np_any.nan)
    valid = (
        ema_fast.notna()
        & ema_slow.notna()
        & atr.notna()
        & (atr > 0.0)
        & adx.notna()
        & sep.notna()
    )
    df["h4_bounded"] = valid & (adx <= H4_ADX_MAX_ENTRY) & (sep <= H4_EMA_SEP_MAX_ATR)
    trend = np_any.where(
        ema_fast > ema_slow, 1, np_any.where(ema_fast < ema_slow, -1, 0)
    )
    runaway = valid & (adx > H4_REGIME_EXIT_ADX) & (sep > H4_EMA_SEP_MAX_ATR)
    df["h4_runaway_dir"] = np_any.where(runaway, trend, 0).astype(int)
    df["h4_known_at"] = df["ts"] + pd_any.Timedelta(hours=4)
    return (
        df[["h4_known_at", "h4_bounded", "h4_runaway_dir"]]
        .sort_values("h4_known_at")
        .reset_index(drop=True)
    )


def attach_h4_regime(df: Any, h4_reg_df: Any, known_col: str) -> tuple[Any, Any]:
    """Attach latest completed H4 regime flags known at `known_col` without lookahead."""
    left: Any = df[[known_col]].rename(columns={known_col: "query_ts"})
    sorted_left = left.sort_values("query_ts")
    merged: Any = pd_any.merge_asof(
        sorted_left,
        h4_reg_df,
        left_on="query_ts",
        right_on="h4_known_at",
        direction="backward",
    )
    merged.index = sorted_left.index
    aligned = merged.sort_index()
    bounded = aligned["h4_bounded"].fillna(False).astype(bool)
    runaway_dir = aligned["h4_runaway_dir"].fillna(0).astype(int)
    return bounded, runaway_dir


def prepare_h1_setups(h1: Any, h4_reg_df: Any) -> Any:
    """Compute causal H1 overextension and failed-sweep mean-reversion setups."""
    df: Any = h1.copy()
    df["h1_close_ts"] = df["ts"] + pd_any.Timedelta(hours=1)
    df["ema20_h1"] = (
        df["close"]
        .ewm(span=H1_EMA_PERIOD, adjust=False, min_periods=H1_EMA_PERIOD)
        .mean()
    )
    df["atr_h1"] = compute_atr(df, H1_ATR_PERIOD)
    prior_high = df["high"].shift(1).rolling(H1_SWEEP_LOOKBACK).max()
    prior_low = df["low"].shift(1).rolling(H1_SWEEP_LOOKBACK).min()
    h4_bounded, _ = attach_h4_regime(df, h4_reg_df, "h1_close_ts")
    df["h4_bounded_at_close"] = h4_bounded

    valid = (
        h4_bounded
        & df["ema20_h1"].notna()
        & df["atr_h1"].notna()
        & (df["atr_h1"] > 0.0)
    )
    long_ext = df["close"] <= df["ema20_h1"] - H1_EXT_ATR_MULT * df["atr_h1"]
    long_sweep = (
        (df["low"] < prior_low)
        & (df["close"] > prior_low)
        & (df["close"] <= df["ema20_h1"] - H1_SWEEP_MIN_ATR * df["atr_h1"])
    )
    short_ext = df["close"] >= df["ema20_h1"] + H1_EXT_ATR_MULT * df["atr_h1"]
    short_sweep = (
        (df["high"] > prior_high)
        & (df["close"] < prior_high)
        & (df["close"] >= df["ema20_h1"] + H1_SWEEP_MIN_ATR * df["atr_h1"])
    )
    long_sig = valid & (long_ext | long_sweep)
    short_sig = valid & (short_ext | short_sweep)
    df["signal_dir"] = np_any.where(
        long_sig & ~short_sig, 1, np_any.where(short_sig & ~long_sig, -1, 0)
    )
    return df


def compute_ewma_spread_normal(m15_df: Any) -> Any:
    """Compute causal EWMA spread state machine NORMAL boolean series."""
    spreads = m15_df["spread"].to_numpy(dtype=float) / 10.0
    n = len(spreads)
    normal = np_any.ones(n, dtype=bool)
    if n == 0:
        return pd_any.Series(normal, index=m15_df.index)
    roll_std = (
        pd_any.Series(spreads)
        .rolling(EWMA_STD_WINDOW, min_periods=20)
        .std(ddof=0)
        .to_numpy(dtype=float)
    )
    baseline = spreads[0]
    paused = False
    recover_streak = 0
    for i in range(n):
        s_val = spreads[i]
        baseline = EWMA_ALPHA * s_val + (1.0 - EWMA_ALPHA) * baseline
        sigma = roll_std[i]
        z_val = (
            (s_val - baseline) / sigma
            if (np_any.isfinite(sigma) and sigma > 0.0)
            else 0.0
        )
        if not paused:
            if z_val >= EWMA_PAUSE_Z:
                paused = True
                recover_streak = 0
        else:
            recover_streak = recover_streak + 1 if z_val < EWMA_RECOVER_Z else 0
            if recover_streak >= EWMA_RECOVER_K:
                paused = False
                recover_streak = 0
        normal[i] = not paused
    return pd_any.Series(normal, index=m15_df.index)


def compute_swap_pips(entry_ts: Any, exit_ts: Any, direction: int) -> float:
    """Compute overnight swap cost in pips (positive = cost, negative = credit)."""
    entry_day = entry_ts.tz_convert("UTC").date()
    exit_day = exit_ts.tz_convert("UTC").date()
    if exit_day <= entry_day:
        return 0.0
    swap_pts = SWAP_LONG_POINTS if direction == 1 else SWAP_SHORT_POINTS
    if swap_pts == 0.0:
        return 0.0
    total_pts = 0.0
    cur = entry_day
    while cur < exit_day:
        mult = 3 if cur.weekday() == 2 else 1
        total_pts += swap_pts * mult
        cur = pd_any.Timestamp(cur).date() + pd_any.Timedelta(days=1)
    return -total_pts / 10.0


def _is_rollover_window(close_ts: Any) -> bool:
    """Return True if M15 close is within 15m of US-ET DST daily/weekend break."""
    dt_utc = close_ts.to_pydatetime().astimezone(UTC)
    dt_ny = dt_utc.astimezone(NY_TZ)
    is_edt = bool(dt_ny.dst() and dt_ny.dst().total_seconds() > 0)
    break_hour = 21 if is_edt else 22
    cutoff_minutes = break_hour * 60 - ROLLOVER_BUFFER_MIN
    cur_minutes = dt_utc.hour * 60 + dt_utc.minute
    return cur_minutes >= cutoff_minutes


def _check_sl_tp_bar(
    direction: int,
    bar_open: float,
    bar_high: float,
    bar_low: float,
    level: float,
    is_sl: bool,
) -> float | None:
    """Check if SL or TP price level was touched on this bar."""
    if (direction == 1 and is_sl) or (direction == -1 and not is_sl):
        if bar_open <= level:
            return bar_open
        if bar_low <= level:
            return level
        return None
    if bar_open >= level:
        return bar_open
    if bar_high >= level:
        return level
    return None


def _simulate_position(
    df: Any,
    entry_idx: int,
    direction: int,
    atr_val: float,
) -> tuple[RawTrade, int]:
    """Simulate 5-layer exit with pessimistic intrabar SL-first ordering."""
    entry_row = df.iloc[entry_idx]
    entry_px = float(entry_row["open"])
    entry_ts = pd_any.Timestamp(entry_row["ts"])
    stop_dist = SL_ATR_MULT * atr_val
    sl_px = entry_px - direction * stop_dist
    be_trigger = entry_px + direction * PARTIAL_AT_R * stop_dist
    tp_px = entry_px + direction * TP_RR * stop_dist
    entry_spread_pips = float(entry_row["spread"]) / 10.0

    rem_frac = 1.0
    partial_done = False
    current_sl = sl_px
    realized_pips = 0.0
    exit_idx = entry_idx
    exit_reason = "END_OF_DATA"

    for j in range(entry_idx, len(df)):
        row = df.iloc[j]
        bars_held = j - entry_idx + 1
        b_open = float(row["open"])
        b_high = float(row["high"])
        b_low = float(row["low"])
        b_close = float(row["close"])
        exit_idx = j

        sl_hit = _check_sl_tp_bar(direction, b_open, b_high, b_low, current_sl, True)
        if sl_hit is not None:
            realized_pips += rem_frac * direction * (sl_hit - entry_px) / PIP_SIZE
            exit_reason = "PARTIAL_1R_BE" if partial_done else "SL"
            rem_frac = 0.0
            break

        if not partial_done:
            be_hit = _check_sl_tp_bar(
                direction, b_open, b_high, b_low, be_trigger, False
            )
            if be_hit is not None:
                realized_pips += 0.5 * direction * (be_hit - entry_px) / PIP_SIZE
                partial_done = True
                rem_frac = 0.5
                current_sl = entry_px

        tp_hit = _check_sl_tp_bar(direction, b_open, b_high, b_low, tp_px, False)
        if tp_hit is not None:
            realized_pips += rem_frac * direction * (tp_hit - entry_px) / PIP_SIZE
            exit_reason = "TP_2R"
            rem_frac = 0.0
            break

        close_ts = pd_any.Timestamp(row["m15_close_ts"])
        if _is_rollover_window(close_ts):
            realized_pips += rem_frac * direction * (b_close - entry_px) / PIP_SIZE
            exit_reason = "ROLLOVER_15M"
            rem_frac = 0.0
            break
        if int(row["h4_runaway_dir"]) == -direction:
            realized_pips += rem_frac * direction * (b_close - entry_px) / PIP_SIZE
            exit_reason = "REGIME_H4"
            rem_frac = 0.0
            break
        if bars_held >= TIME_INVALIDATION_BARS:
            realized_pips += rem_frac * direction * (b_close - entry_px) / PIP_SIZE
            exit_reason = "TIME_8BAR"
            rem_frac = 0.0
            break

    if rem_frac > 0.0:
        last_close = float(df.iloc[exit_idx]["close"])
        realized_pips += rem_frac * direction * (last_close - entry_px) / PIP_SIZE

    exit_row = df.iloc[exit_idx]
    exit_ts = pd_any.Timestamp(exit_row["ts"])
    exit_spread_pips = float(exit_row["spread"]) / 10.0
    gross_r = (realized_pips * PIP_SIZE) / stop_dist
    spread_cost_pips = 0.5 * (entry_spread_pips + exit_spread_pips)
    swap_cost_pips = compute_swap_pips(entry_ts, exit_ts, direction)

    return (
        RawTrade(
            direction=direction,
            entry_time=entry_ts,
            exit_time=exit_ts,
            entry_price=entry_px,
            stop_distance=stop_dist,
            gross_pips=realized_pips,
            gross_r=gross_r,
            spread_cost_pips=spread_cost_pips,
            swap_cost_pips=swap_cost_pips,
            exposure_bars=exit_idx - entry_idx + 1,
            exit_reason=exit_reason,
        ),
        exit_idx,
    )


def _find_m15_entry(
    m15_df: Any,
    start_pos: int,
    direction: int,
    ema20_h1: float,
    window_end: Any,
    use_ewma_gate: bool,
) -> int | None:
    """Find causal M15 rejection bar within setup TTL and return next-bar entry_idx."""
    n = len(m15_df)
    end_pos = min(n - 1, start_pos + SETUP_TTL_M15_BARS)
    for pos in range(max(1, start_pos), end_pos):
        row = m15_df.iloc[pos]
        if pd_any.Timestamp(row["ts"]) >= window_end:
            return None
        if not bool(row["h4_bounded_at_close"]):
            return None
        if use_ewma_gate and not bool(row["ewma_normal"]):
            return None
        prev_row = m15_df.iloc[pos - 1]
        c_px = float(row["close"])
        o_px = float(row["open"])
        rejected = (
            (c_px > o_px and c_px > float(prev_row["high"]))
            if direction == 1
            else (c_px < o_px and c_px < float(prev_row["low"]))
        )
        if not rejected:
            continue
        atr_val = float(row["atr"]) if pd_any.notna(row["atr"]) else 0.0
        if atr_val <= 0.0:
            continue
        entry_idx = pos + 1
        entry_row = m15_df.iloc[entry_idx]
        entry_ts = pd_any.Timestamp(entry_row["ts"])
        if entry_ts.weekday() >= 5 or not (
            SESSION_START_UTC <= entry_ts.hour < SESSION_END_UTC
        ):
            continue
        sl_dist = SL_ATR_MULT * atr_val
        entry_px = float(entry_row["open"])
        room = (ema20_h1 - entry_px) if direction == 1 else (entry_px - ema20_h1)
        if room < TP_RR * sl_dist:
            continue
        spread_pips = float(entry_row["spread"]) / 10.0
        if spread_pips > MAX_SPREAD_TO_SL_RATIO * (sl_dist / PIP_SIZE):
            continue
        return entry_idx
    return None


def prepare_m15_frame(m15: Any, h4_reg_df: Any) -> Any:
    """Precompute causal M15 ATR, H4 regime alignment, and EWMA spread state."""
    df: Any = m15.copy()
    df["m15_close_ts"] = df["ts"] + pd_any.Timedelta(minutes=15)
    df["atr"] = compute_atr(df, M15_ATR_PERIOD)
    bounded, runaway_dir = attach_h4_regime(df, h4_reg_df, "m15_close_ts")
    df["h4_bounded_at_close"] = bounded
    df["h4_runaway_dir"] = runaway_dir
    df["ewma_normal"] = compute_ewma_spread_normal(df)
    return df


def run_walkforward(
    h1_setups: Any,
    m15_df: Any,
    start_dt: datetime,
    end_dt: datetime,
    use_ewma_gate: bool,
) -> list[RawTrade]:
    """Run deterministic zero-tuning M15 mean-reversion walk-forward simulation."""
    if start_dt < M15_EARLIEST_UTC:
        raise ValueError(f"M15 start must be >= {M15_EARLIEST_UTC.isoformat()}")
    trades: list[RawTrade] = []
    daily_counts: dict[Any, int] = {}
    last_exit_ts = pd_any.Timestamp.min.tz_localize("UTC")
    m15_ts = m15_df["ts"]

    valid_h1 = h1_setups[
        (h1_setups["signal_dir"] != 0)
        & (h1_setups["h1_close_ts"] >= start_dt)
        & (h1_setups["h1_close_ts"] < end_dt)
    ]
    for _, h1_row in valid_h1.iterrows():
        sig_time = pd_any.Timestamp(h1_row["h1_close_ts"])
        if sig_time <= last_exit_ts:
            continue
        start_pos = int(m15_ts.searchsorted(sig_time, side="left"))
        entry_idx = _find_m15_entry(
            m15_df=m15_df,
            start_pos=start_pos,
            direction=int(h1_row["signal_dir"]),
            ema20_h1=float(h1_row["ema20_h1"]),
            window_end=sig_time + pd_any.Timedelta(minutes=15 * SETUP_TTL_M15_BARS),
            use_ewma_gate=use_ewma_gate,
        )
        if entry_idx is None:
            continue
        entry_ts = pd_any.Timestamp(m15_df.iloc[entry_idx]["ts"])
        if entry_ts < start_dt or entry_ts >= end_dt:
            continue
        day = entry_ts.tz_convert("UTC").date()
        if daily_counts.get(day, 0) >= MAX_TRADES_PER_DAY:
            continue
        atr_val = float(m15_df.iloc[entry_idx - 1]["atr"])
        trade, exit_idx = _simulate_position(
            m15_df, entry_idx, int(h1_row["signal_dir"]), atr_val
        )
        trades.append(trade)
        daily_counts[day] = daily_counts.get(day, 0) + 1
        last_exit_ts = pd_any.Timestamp(m15_df.iloc[exit_idx]["ts"])
    return trades


def apply_scenario(trades: list[RawTrade], sc: CostScenario) -> list[dict[str, Any]]:
    """Apply cost scenario to raw trades and return net pips and R multiples."""
    rows: list[dict[str, Any]] = []
    comm_pips = sc.commission_usd_per_lot / PIP_VALUE_USD_PER_LOT
    slip_pips = 2.0 * sc.slippage_pips_per_side
    for t in trades:
        spread_p = t.spread_cost_pips if sc.use_observed_spread else 0.0
        swap_p = t.swap_cost_pips if sc.use_swap else 0.0
        total_cost_pips = spread_p + swap_p + comm_pips + slip_pips
        net_pips = t.gross_pips - total_cost_pips
        cost_r = (total_cost_pips * PIP_SIZE) / t.stop_distance
        net_r = t.gross_r - cost_r
        rows.append(
            {
                "entry_time": t.entry_time,
                "direction": "Long" if t.direction == 1 else "Short",
                "exit_reason": t.exit_reason,
                "gross_pips": t.gross_pips,
                "gross_r": t.gross_r,
                "net_pips": net_pips,
                "net_r": net_r,
                "exposure_bars": t.exposure_bars,
            }
        )
    return rows


def summarize_slice(rows: list[dict[str, Any]]) -> MetricsSummary:
    """Compute metrics for a list of scenario-adjusted trades; None => UNKNOWN."""
    n = len(rows)
    if n == 0:
        return MetricsSummary(
            0, None, None, None, None, None, None, None, None, None, None, None, 0
        )
    net_r = np_any.array([r["net_r"] for r in rows], dtype=float)
    net_pips = np_any.array([r["net_pips"] for r in rows], dtype=float)
    gross_r = np_any.array([r["gross_r"] for r in rows], dtype=float)
    gross_pips = np_any.array([r["gross_pips"] for r in rows], dtype=float)
    exposure = sum(int(r["exposure_bars"]) for r in rows)

    wins = net_r[net_r > 0]
    losses = net_r[net_r <= 0]
    gp = float(wins.sum()) if len(wins) > 0 else 0.0
    gl = float(np_any.abs(losses.sum())) if len(losses) > 0 else 0.0
    pf: float | None = gp / gl if gl > 0 else None

    equity = np_any.cumsum(net_r)
    peak = np_any.maximum.accumulate(np_any.insert(equity, 0, 0.0))[1:]
    dd_r = float(np_any.max(peak - equity)) if len(equity) > 0 else 0.0
    dd_pct = dd_r * RISK_PER_TRADE_PCT
    largest_loss = float(np_any.min(net_r))

    return MetricsSummary(
        trade_count=n,
        win_rate=float(np_any.mean(net_r > 0) * 100.0),
        gross_expectancy_pips=float(np_any.mean(gross_pips)),
        gross_expectancy_r=float(np_any.mean(gross_r)),
        net_expectancy_pips=float(np_any.mean(net_pips)),
        net_expectancy_r=float(np_any.mean(net_r)),
        profit_factor=pf,
        gross_profit_r=gp,
        gross_loss_r=gl,
        max_drawdown_r=dd_r,
        max_drawdown_pct_risk_units=dd_pct,
        largest_loss_r=largest_loss,
        exposure_bars=exposure,
    )


def _fmt(val: float | None, decimals: int = 3, suffix: str = "") -> str:
    return "UNKNOWN" if val is None else f"{val:.{decimals}f}{suffix}"


def _window_label(row: dict[str, Any]) -> str:
    ts = row["entry_time"]
    if ts.year == 2022:
        return "2022-12 (stub)"
    return f"{ts.year}-{'H1' if ts.month <= 6 else 'H2'}"


def _year_label(row: dict[str, Any]) -> str:
    return (
        "2022 (stub)" if row["entry_time"].year == 2022 else str(row["entry_time"].year)
    )


def _hour_label(row: dict[str, Any]) -> str:
    return f"{row['entry_time'].hour:02d}:00 UTC"


def _direction_label(row: dict[str, Any]) -> str:
    return str(row["direction"])


def _exit_reason_label(row: dict[str, Any]) -> str:
    return str(row["exit_reason"])


def format_group_table(
    rows: list[dict[str, Any]], key_fn: Any, label_header: str
) -> str:
    """Format grouped metrics markdown table."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault(key_fn(r), []).append(r)

    lines = [
        f"| {label_header} | Trades | Win% | Gross Exp (pips/R) | Net Exp (pips/R) | PF | GP/GL (R) | MaxDD (R / %Risk) | Largest Loss (R) | Exp Bars |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for k in sorted(groups.keys()):
        m = summarize_slice(groups[k])
        lines.append(
            f"| {k} | {m.trade_count} | {_fmt(m.win_rate, 1)}% | "
            f"{_fmt(m.gross_expectancy_pips, 2)} / {_fmt(m.gross_expectancy_r, 3)} | "
            f"{_fmt(m.net_expectancy_pips, 2)} / {_fmt(m.net_expectancy_r, 3)} | "
            f"{_fmt(m.profit_factor, 2)} | {_fmt(m.gross_profit_r, 2)} / {_fmt(m.gross_loss_r, 2)} | "
            f"{_fmt(m.max_drawdown_r, 2)}R / {_fmt(m.max_drawdown_pct_risk_units, 2)}% | "
            f"{_fmt(m.largest_loss_r, 2)}R | {m.exposure_bars} |"
        )
    overall = summarize_slice(rows)
    lines.append(
        f"| **ALL** | **{overall.trade_count}** | **{_fmt(overall.win_rate, 1)}%** | "
        f"**{_fmt(overall.gross_expectancy_pips, 2)} / {_fmt(overall.gross_expectancy_r, 3)}** | "
        f"**{_fmt(overall.net_expectancy_pips, 2)} / {_fmt(overall.net_expectancy_r, 3)}** | "
        f"**{_fmt(overall.profit_factor, 2)}** | **{_fmt(overall.gross_profit_r, 2)} / {_fmt(overall.gross_loss_r, 2)}** | "
        f"**{_fmt(overall.max_drawdown_r, 2)}R / {_fmt(overall.max_drawdown_pct_risk_units, 2)}%** | "
        f"**{_fmt(overall.largest_loss_r, 2)}R** | **{overall.exposure_bars}** |"
    )
    return "\n".join(lines)


def evaluate_decision_matrix(
    trades: list[RawTrade],
) -> tuple[str, list[dict[str, str]]]:
    """Evaluate frozen EURUSD-05A decision matrix deterministically."""
    s0 = summarize_slice(apply_scenario(trades, COST_SCENARIOS[0]))
    s1_rows = apply_scenario(trades, COST_SCENARIOS[1])
    s1 = summarize_slice(s1_rows)
    s2 = summarize_slice(apply_scenario(trades, COST_SCENARIOS[2]))

    win_groups: dict[str, list[dict[str, Any]]] = {}
    for r in s1_rows:
        win_groups.setdefault(_window_label(r), []).append(r)
    pos_windows = sum(
        1
        for w in OOS_WINDOWS
        if (summarize_slice(win_groups.get(w, [])).net_expectancy_r or -999.0) > 0.0
    )
    recent_rows = [r for r in s1_rows if r["entry_time"].year in (2025, 2026)]
    recent_r = summarize_slice(recent_rows).net_expectancy_r

    rows: list[dict[str, str]] = []
    n_trades = len(trades)
    rows.append(
        {
            "criterion": "Total OOS Trades (`>= 100`)",
            "observed": f"{n_trades}",
            "status": "REJECT" if n_trades < 100 else "PASS",
        }
    )
    s0_r = s0.gross_expectancy_r
    rows.append(
        {
            "criterion": "`S0_GROSS` Expectancy (`> +0.15R`)",
            "observed": f"{_fmt(s0_r, 4)}R",
            "status": (
                "REJECT"
                if s0_r is None or s0_r <= 0.0
                else ("PASS" if s0_r > 0.15 else "INCOMPLETE")
            ),
        }
    )
    s1_r, s1_pf = s1.net_expectancy_r, s1.profit_factor
    s1_rej = s1_r is None or s1_r <= 0.0 or s1_pf is None or s1_pf < 1.05
    s1_pass = (
        not s1_rej
        and s1_r is not None
        and s1_r > 0.05
        and s1_pf is not None
        and s1_pf >= 1.10
    )
    rows.append(
        {
            "criterion": "`S1` Net Exp / PF (`> +0.05R`, `PF >= 1.10`)",
            "observed": f"{_fmt(s1_r, 4)}R / PF {_fmt(s1_pf, 2)}",
            "status": "REJECT" if s1_rej else ("PASS" if s1_pass else "INCOMPLETE"),
        }
    )
    s2_r = s2.net_expectancy_r
    rows.append(
        {
            "criterion": "`S2_COMM3_SLIP02` Net Exp (`> 0.0R`)",
            "observed": f"{_fmt(s2_r, 4)}R",
            "status": "REJECT" if s2_r is None or s2_r <= 0.0 else "PASS",
        }
    )
    oos_rej = pos_windows <= 4 or recent_r is None or recent_r <= 0.0
    rows.append(
        {
            "criterion": "OOS Stability (`>= 5/8` & `2025-2026 > 0R`)",
            "observed": f"{pos_windows}/8 pos; 2025-26 {_fmt(recent_r, 4)}R",
            "status": "REJECT" if oos_rej else "PASS",
        }
    )
    dd1, dd2 = s1.max_drawdown_pct_risk_units, s2.max_drawdown_pct_risk_units
    dd_rej = dd1 is None or dd2 is None or dd1 > 10.0 or dd2 > 10.0
    rows.append(
        {
            "criterion": "MaxDD `S1` & `S2` (`<= 10.0%` / `20.0R`)",
            "observed": f"S1 {_fmt(dd1, 2)}% / S2 {_fmt(dd2, 2)}%",
            "status": "REJECT" if dd_rej else "PASS",
        }
    )

    statuses = {r["status"] for r in rows}
    if "REJECT" in statuses:
        return "REJECT_BASELINE", rows
    if statuses == {"PASS"}:
        return "PROCEED_TO_05C_IMPL", rows
    return "EVIDENCE_INCOMPLETE", rows


def _scenario_table(trades: list[RawTrade]) -> str:
    lines = [
        "| Scenario | Label | Trades | Win% | Net Exp (pips) | Net Exp (R) | PF | MaxDD (R / %Risk) | Largest Loss (R) | Breakeven Buffer (pips) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for sc in COST_SCENARIOS:
        m = summarize_slice(apply_scenario(trades, sc))
        lines.append(
            f"| `{sc.name}` | {sc.label} | {m.trade_count} | {_fmt(m.win_rate, 1)}% | "
            f"{_fmt(m.net_expectancy_pips, 2)} | {_fmt(m.net_expectancy_r, 3)} | "
            f"{_fmt(m.profit_factor, 2)} | {_fmt(m.max_drawdown_r, 2)}R / {_fmt(m.max_drawdown_pct_risk_units, 2)}% | "
            f"{_fmt(m.largest_loss_r, 2)}R | {_fmt(m.net_expectancy_pips, 2)} |"
        )
    return "\n".join(lines)


def build_report(
    cmd_str: str,
    input_summary: list[str],
    base_trades: list[RawTrade],
    ewma_trades: list[RawTrade],
    conclusion: str,
    matrix_rows: list[dict[str, str]],
) -> str:
    """Build complete EURUSD-05B walk-forward markdown report."""
    s0_m = summarize_slice(apply_scenario(base_trades, COST_SCENARIOS[0]))
    s1_base = apply_scenario(base_trades, COST_SCENARIOS[1])
    s2_base = apply_scenario(base_trades, COST_SCENARIOS[2])

    frozen_desc = (
        f"- Frozen Parameters: `H4 ADX({H4_ADX_PERIOD}) <= {H4_ADX_MAX_ENTRY}`, "
        f"`|EMA{H4_EMA_FAST}-EMA{H4_EMA_SLOW}|/ATR({H4_ATR_PERIOD}) <= {H4_EMA_SEP_MAX_ATR}`, "
        f"`H1 ext >= {H1_EXT_ATR_MULT}*ATR({H1_ATR_PERIOD})` or failed `{H1_SWEEP_LOOKBACK}`-bar sweep `>= {H1_SWEEP_MIN_ATR}*ATR`, "
        f"`TTL={SETUP_TTL_M15_BARS} M15`, `window={SESSION_START_UTC:02d}:00-{SESSION_END_UTC:02d}:00 UTC`, "
        f"`SL={SL_ATR_MULT}*ATR_M15({M15_ATR_PERIOD})`, `TP={TP_RR}R`, `partial/BE={PARTIAL_AT_R}R`, "
        f"`time={TIME_INVALIDATION_BARS} bars`, `H4_exit_ADX>{H4_REGIME_EXIT_ADX}`, `spread_cap={MAX_SPREAD_TO_SL_RATIO}*SL`."
    )
    lines = [
        "# EURUSD-05B Costed Walk-Forward Evidence (`eurusd_mean_reversion_v0`)",
        "",
        "- **Task**: `TASK-EURUSD-05B` (zero-tuning pre-registered falsifier)",
        f"- **Command**: `{cmd_str}`",
        "- **Canary Status**: `canary_blocked: true` | `canary_eligibility: BLOCKED` | `performance_claim: NONE`",
        f"- **Overall Conclusion**: **{conclusion}**",
        "",
        "## 1. Input Bounds & Frozen Parameter Table",
        "",
        *[f"- Input: {s}" for s in input_summary],
        frozen_desc,
        "",
        "## 2. Step-1 Gross Edge Check (`S0_GROSS`) & Cost Scenarios (Unfiltered Baseline)",
        "",
        f"- **`S0_GROSS` Check**: Trades=`{s0_m.trade_count}`, Expectancy=`{_fmt(s0_m.gross_expectancy_r, 4)}R` (`{_fmt(s0_m.gross_expectancy_pips, 2)} pips`), PF=`{_fmt(s0_m.profit_factor, 2)}`.",
        "",
        _scenario_table(base_trades),
        "",
        "## 3. EWMA Spread-Gate Ablation (`Z >= 3.0` Pause / `Z < 1.5` for `K=12` Recovery)",
        "",
        _scenario_table(ewma_trades),
        "",
        "## 4. Breakdowns (`S1_OBSERVED_SPREAD_SWAP` & `S2_COMM3_SLIP02`)",
        "",
        "### Per-Year (`S1_OBSERVED_SPREAD_SWAP`)",
        "",
        format_group_table(s1_base, _year_label, "Year"),
        "",
        "### Per-6-Month OOS Window (`S1_OBSERVED_SPREAD_SWAP`)",
        "",
        format_group_table(s1_base, _window_label, "Window"),
        "",
        "### Per-6-Month OOS Window (`S2_COMM3_SLIP02`)",
        "",
        format_group_table(s2_base, _window_label, "Window"),
        "",
        "### Per-Hour UTC (`S1_OBSERVED_SPREAD_SWAP`)",
        "",
        format_group_table(s1_base, _hour_label, "Hour"),
        "",
        "### Per-Direction (`S1_OBSERVED_SPREAD_SWAP`)",
        "",
        format_group_table(s1_base, _direction_label, "Direction"),
        "",
        "### Per-Exit Reason (`S1_OBSERVED_SPREAD_SWAP`)",
        "",
        format_group_table(s1_base, _exit_reason_label, "Exit Reason"),
        "",
        "## 5. Frozen Decision Matrix Evaluation (`EURUSD-05A`)",
        "",
        "| Criterion | Observed | Gate Status |",
        "|---|---|---|",
        *[
            f"| {r['criterion']} | {r['observed']} | `{r['status']}` |"
            for r in matrix_rows
        ],
        "",
        f"- **Verdict**: `{conclusion}` (zero post-hoc parameter tuning applied).",
        "",
        "## 6. News Masking & Non-Authorization Disclosure",
        "",
        "- **Historical USD+EUR News Masking**: `UNKNOWN` (no verified 2022-2026 USD+EUR scheduled calendar artifact in `data/historical/`; EWMA `Z>=3.0` serves only as a causal spread-shock proxy).",
        "- **Canary & Runtime Status**: `canary_blocked: true`, `canary_eligibility: BLOCKED`, `performance_claim: NONE`. No runtime wiring, no strategy registration, and no broker orders (`order_send`/`PositionModify` absent).",
    ]
    return "\n".join(lines) + "\n"


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="EURUSD mean-reversion zero-tuning walk-forward falsifier."
    )
    parser.add_argument("--start", required=True, help="UTC start date (YYYY-MM-DD)")
    parser.add_argument("--end", required=True, help="UTC end date (YYYY-MM-DD)")
    parser.add_argument(
        "--output", required=True, type=Path, help="Markdown output path"
    )
    return parser.parse_args()


def main() -> int:
    """CLI entrypoint for EURUSD-05B zero-tuning walk-forward."""
    args = _parse_args()
    start_dt = parse_utc_date(args.start)
    end_dt = parse_utc_date(args.end)
    if start_dt >= end_dt:
        raise SystemExit(f"[ERROR] start ({start_dt}) must be before end ({end_dt})")

    h4 = load_parquet_bars(DEFAULT_H4_PATH)
    h1 = load_parquet_bars(DEFAULT_H1_PATH)
    m15 = load_parquet_bars(DEFAULT_M15_PATH)

    h4_reg = prepare_h4_regime(h4)
    h1_setups = prepare_h1_setups(h1, h4_reg)
    m15_df = prepare_m15_frame(m15, h4_reg)

    base_trades = run_walkforward(
        h1_setups, m15_df, start_dt, end_dt, use_ewma_gate=False
    )
    ewma_trades = run_walkforward(
        h1_setups, m15_df, start_dt, end_dt, use_ewma_gate=True
    )
    conclusion, matrix_rows = evaluate_decision_matrix(base_trades)

    cmd_str = (
        f"uv run python scripts/run_eurusd_mean_reversion_wf.py "
        f"--start {args.start} --end {args.end} --output {args.output.as_posix()}"
    )
    input_summary = [
        f"H4 `{DEFAULT_H4_PATH}`: {len(h4)} bars ({h4['timestamp_utc'].iloc[0]}..{h4['timestamp_utc'].iloc[-1]})",
        f"H1 `{DEFAULT_H1_PATH}`: {len(h1)} bars ({h1['timestamp_utc'].iloc[0]}..{h1['timestamp_utc'].iloc[-1]})",
        f"M15 `{DEFAULT_M15_PATH}`: {len(m15)} bars ({m15['timestamp_utc'].iloc[0]}..{m15['timestamp_utc'].iloc[-1]})",
    ]
    report = build_report(
        cmd_str, input_summary, base_trades, ewma_trades, conclusion, matrix_rows
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(report, encoding="utf-8")

    s0 = summarize_slice(apply_scenario(base_trades, COST_SCENARIOS[0]))
    s1 = summarize_slice(apply_scenario(base_trades, COST_SCENARIOS[1]))
    s2 = summarize_slice(apply_scenario(base_trades, COST_SCENARIOS[2]))
    print(
        f"TRADES={len(base_trades)} EWMA_TRADES={len(ewma_trades)} "
        f"S0_R={_fmt(s0.gross_expectancy_r, 4)} "
        f"S1_R={_fmt(s1.net_expectancy_r, 4)} S1_PF={_fmt(s1.profit_factor, 2)} "
        f"S2_R={_fmt(s2.net_expectancy_r, 4)} CONCLUSION={conclusion}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
