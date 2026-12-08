"""
Module: scripts.run_eurusd_walkforward
Responsibility: Deterministic costed walk-forward evidence runner for eurusd_london_momentum_v0.
Owner: aeterna-lead
Tier: B
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd  # pyright: ignore[reportMissingTypeStubs]

pd_any: Any = pd
np_any: Any = np

# Fixed pre-registered parameters (eurusd_london_momentum_v0)
EMA_FAST = 20
EMA_SLOW = 50
H1_LOOKBACK = 20
ATR_PERIOD = 14
SL_ATR_MULT = 1.5
TP_RR = 2.0
MAX_HOLD_BARS = 8
MAX_CONCURRENT_POSITIONS = 1
MAX_TRADES_PER_DAY = 5

# Verified adapter constants (instruments/eurusd/adapter.yaml)
CONTRACT_SIZE = 100000.0
TICK_SIZE = 0.00001
PIP_SIZE = 0.0001
TICK_VALUE_USD_PER_LOT = 1.0
PIP_VALUE_USD_PER_LOT = 10.0  # 10 ticks per pip * $1.0/tick
SWAP_LONG_POINTS = -5.8
SWAP_SHORT_POINTS = 0.0
RISK_PER_TRADE_PCT = 0.5  # Project invariant: 1R = 0.5% risk unit

M15_EARLIEST_UTC = datetime(2022, 11, 30, 0, 0, 0, tzinfo=UTC)

DEFAULT_H4_PATH = Path("data/historical/eurusdm_h4.parquet")
DEFAULT_H1_PATH = Path("data/historical/eurusdm_h1.parquet")
DEFAULT_M15_PATH = Path("data/historical/eurusdm_m15.parquet")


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

    stage: str
    direction: int  # +1 long, -1 short
    entry_time: Any
    exit_time: Any
    entry_price: float
    exit_price: float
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
    out = out.sort_values("ts").drop_duplicates(subset=["ts"]).reset_index(drop=True)
    return out


def compute_atr(df: Any, period: int = ATR_PERIOD) -> Any:
    """Compute Wilder ATR(period) causally."""
    prev_close = df["close"].shift(1)
    tr1 = df["high"] - df["low"]
    tr2 = (df["high"] - prev_close).abs()
    tr3 = (df["low"] - prev_close).abs()
    tr = pd_any.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def prepare_h4_bias(h4: Any) -> Any:
    """Compute causal H4 EMA20/EMA50 bias indexed by H4 bar close time."""
    df: Any = h4.copy()
    ema_fast = df["close"].ewm(span=EMA_FAST, adjust=False, min_periods=EMA_FAST).mean()
    ema_slow = df["close"].ewm(span=EMA_SLOW, adjust=False, min_periods=EMA_SLOW).mean()
    bias = np_any.where(
        ema_fast > ema_slow, 1, np_any.where(ema_fast < ema_slow, -1, 0)
    )
    bias = np_any.where(ema_fast.isna() | ema_slow.isna(), 0, bias)
    df["h4_bias"] = bias.astype(int)
    df["h4_known_at"] = df["ts"] + pd_any.Timedelta(hours=4)
    return (
        df[["h4_known_at", "h4_bias"]].sort_values("h4_known_at").reset_index(drop=True)
    )


def attach_h4_bias(df: Any, h4_bias_df: Any, known_col: str) -> Any:
    """Attach latest completed H4 bias known at `known_col` without lookahead."""
    left: Any = df[[known_col]].rename(columns={known_col: "query_ts"})
    merged: Any = pd_any.merge_asof(
        left.sort_values("query_ts"),
        h4_bias_df,
        left_on="query_ts",
        right_on="h4_known_at",
        direction="backward",
    )
    merged.index = left.sort_values("query_ts").index
    return merged.sort_index()["h4_bias"].fillna(0).astype(int)


def prepare_h1_signals(h1: Any, h4_bias_df: Any) -> Any:
    """Compute causal H1 breakout setups aligned with completed H4 bias."""
    df: Any = h1.copy()
    df["h1_close_ts"] = df["ts"] + pd_any.Timedelta(hours=1)
    df["atr"] = compute_atr(df, ATR_PERIOD)
    df["prior_high_20"] = df["high"].shift(1).rolling(H1_LOOKBACK).max()
    df["prior_low_20"] = df["low"].shift(1).rolling(H1_LOOKBACK).min()
    df["h4_bias_at_close"] = attach_h4_bias(df, h4_bias_df, "h1_close_ts")
    long_sig = (df["h4_bias_at_close"] == 1) & (df["close"] > df["prior_high_20"])
    short_sig = (df["h4_bias_at_close"] == -1) & (df["close"] < df["prior_low_20"])
    df["signal_dir"] = np_any.where(long_sig, 1, np_any.where(short_sig, -1, 0))
    df["breakout_level"] = np_any.where(
        long_sig,
        df["prior_high_20"],
        np_any.where(short_sig, df["prior_low_20"], np_any.nan),
    )
    return df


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
        mult = 3 if cur.weekday() == 2 else 1  # Wednesday triple swap
        total_pts += swap_pts * mult
        cur = pd_any.Timestamp(cur).date() + pd_any.Timedelta(days=1)
    return (
        -total_pts / 10.0
    )  # Convert swap points (negative=debit) to positive cost pips


def _check_bar_exit(
    direction: int,
    bar_open: float,
    bar_high: float,
    bar_low: float,
    bar_close: float,
    sl: float,
    tp: float,
    h4_bias: int,
    bars_held: int,
) -> tuple[float, str] | None:
    """Evaluate 5-layer exit rules on a single execution bar (conservative SL-first)."""
    if direction == 1:
        if bar_open <= sl:
            return bar_open, "SL_GAP"
        if bar_low <= sl:
            return sl, "SL"
        if bar_open >= tp:
            return bar_open, "TP_GAP"
        if bar_high >= tp:
            return tp, "TP"
    else:
        if bar_open >= sl:
            return bar_open, "SL_GAP"
        if bar_high >= sl:
            return sl, "SL"
        if bar_open <= tp:
            return bar_open, "TP_GAP"
        if bar_low <= tp:
            return tp, "TP"
    if h4_bias == -direction:
        return bar_close, "H4_FLIP"
    if bars_held >= MAX_HOLD_BARS:
        return bar_close, "TIME_STOP"
    return None


def _simulate_position(
    df: Any,
    entry_idx: int,
    direction: int,
    atr_val: float,
    stage: str,
) -> tuple[RawTrade, int]:
    """Simulate a single trade from entry_idx until exit; returns (RawTrade, exit_idx)."""
    entry_row = df.iloc[entry_idx]
    entry_px = float(entry_row["open"])
    entry_ts = pd_any.Timestamp(entry_row["ts"])
    stop_dist = SL_ATR_MULT * atr_val
    tp_dist = TP_RR * stop_dist
    sl = entry_px - direction * stop_dist
    tp = entry_px + direction * tp_dist
    entry_spread_pips = float(entry_row["spread"]) / 10.0

    exit_idx = entry_idx
    exit_px = float(entry_row["close"])
    exit_reason = "END_OF_DATA"

    for j in range(entry_idx, len(df)):
        row = df.iloc[j]
        bars_held = j - entry_idx + 1
        res = _check_bar_exit(
            direction=direction,
            bar_open=float(row["open"]),
            bar_high=float(row["high"]),
            bar_low=float(row["low"]),
            bar_close=float(row["close"]),
            sl=sl,
            tp=tp,
            h4_bias=int(row["h4_bias_at_close"]),
            bars_held=bars_held,
        )
        exit_idx = j
        if res is not None:
            exit_px, exit_reason = res
            break
        exit_px = float(row["close"])

    exit_row = df.iloc[exit_idx]
    exit_ts = pd_any.Timestamp(exit_row["ts"])
    exit_spread_pips = float(exit_row["spread"]) / 10.0
    gross_pips = direction * (exit_px - entry_px) / PIP_SIZE
    gross_r = (gross_pips * PIP_SIZE) / stop_dist
    spread_cost_pips = 0.5 * (entry_spread_pips + exit_spread_pips)
    swap_cost_pips = compute_swap_pips(entry_ts, exit_ts, direction)

    trade = RawTrade(
        stage=stage,
        direction=direction,
        entry_time=entry_ts,
        exit_time=exit_ts,
        entry_price=entry_px,
        exit_price=exit_px,
        stop_distance=stop_dist,
        gross_pips=gross_pips,
        gross_r=gross_r,
        spread_cost_pips=spread_cost_pips,
        swap_cost_pips=swap_cost_pips,
        exposure_bars=exit_idx - entry_idx + 1,
        exit_reason=exit_reason,
    )
    return trade, exit_idx


def run_stage_a(h1_sig: Any, start_dt: datetime, end_dt: datetime) -> list[RawTrade]:
    """Run Stage A (H1/H4 screening proxy) walk-forward simulation."""
    trades: list[RawTrade] = []
    daily_counts: dict[Any, int] = {}
    i = 0
    n = len(h1_sig)
    while i < n - 1:
        row = h1_sig.iloc[i]
        sig_dir = int(row["signal_dir"])
        atr_val = float(row["atr"]) if pd_any.notna(row["atr"]) else 0.0
        next_ts = pd_any.Timestamp(h1_sig.iloc[i + 1]["ts"])
        if sig_dir == 0 or atr_val <= 0.0 or next_ts < start_dt or next_ts >= end_dt:
            i += 1
            continue
        day = next_ts.tz_convert("UTC").date()
        if daily_counts.get(day, 0) >= MAX_TRADES_PER_DAY:
            i += 1
            continue
        trade, exit_idx = _simulate_position(h1_sig, i + 1, sig_dir, atr_val, "h1h4")
        trades.append(trade)
        daily_counts[day] = daily_counts.get(day, 0) + 1
        i = exit_idx + 1
    return trades


def _find_m15_confirmation(
    m15_df: Any,
    start_pos: int,
    h1_dir: int,
    level: float,
    window_end: Any,
) -> int | None:
    """Find first M15 bar closing beyond H1 breakout level within window."""
    n = len(m15_df)
    pos = start_pos
    while pos < n - 1:
        row = m15_df.iloc[pos]
        ts = pd_any.Timestamp(row["ts"])
        if ts >= window_end:
            return None
        bias = int(row["h4_bias_at_close"])
        if bias != h1_dir:
            return None
        close_px = float(row["close"])
        confirmed = (h1_dir == 1 and close_px > level) or (
            h1_dir == -1 and close_px < level
        )
        if confirmed and pd_any.notna(row["atr"]) and float(row["atr"]) > 0.0:
            return pos + 1
        pos += 1
    return None


def run_stage_b(
    h1_sig: Any,
    m15: Any,
    h4_bias_df: Any,
    start_dt: datetime,
    end_dt: datetime,
) -> list[RawTrade]:
    """Run Stage B (M15 confirmation) walk-forward simulation from >= 2022-11-30."""
    if start_dt < M15_EARLIEST_UTC:
        raise ValueError(f"Stage B M15 start must be >= {M15_EARLIEST_UTC.isoformat()}")
    m15_df: Any = m15.copy()
    m15_df["m15_close_ts"] = m15_df["ts"] + pd_any.Timedelta(minutes=15)
    m15_df["atr"] = compute_atr(m15_df, ATR_PERIOD)
    m15_df["h4_bias_at_close"] = attach_h4_bias(m15_df, h4_bias_df, "m15_close_ts")

    trades: list[RawTrade] = []
    daily_counts: dict[Any, int] = {}
    last_exit_ts = pd_any.Timestamp.min.tz_localize("UTC")

    valid_h1 = h1_sig[
        (h1_sig["signal_dir"] != 0)
        & (h1_sig["h1_close_ts"] >= start_dt)
        & (h1_sig["h1_close_ts"] < end_dt)
    ]
    for _, h1_row in valid_h1.iterrows():
        sig_time = pd_any.Timestamp(h1_row["h1_close_ts"])
        if sig_time <= last_exit_ts:
            continue
        start_pos = int(m15_df["ts"].searchsorted(sig_time, side="left"))
        entry_idx = _find_m15_confirmation(
            m15_df=m15_df,
            start_pos=start_pos,
            h1_dir=int(h1_row["signal_dir"]),
            level=float(h1_row["breakout_level"]),
            window_end=sig_time + pd_any.Timedelta(hours=1),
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
            m15_df, entry_idx, int(h1_row["signal_dir"]), atr_val, "m15"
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


def _window_label(ts: Any) -> str:
    half = "H1" if ts.month <= 6 else "H2"
    return f"{ts.year}-{half}"


def _year_label(ts: Any) -> str:
    return str(ts.year)


def format_metrics_table(
    rows: list[dict[str, Any]], key_fn: Any, label_header: str
) -> str:
    """Format per-window or per-year metrics markdown table."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        k = key_fn(r["entry_time"])
        groups.setdefault(k, []).append(r)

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


def build_stage_section(
    stage: str,
    cmd_str: str,
    input_summary: list[str],
    trades: list[RawTrade],
) -> tuple[str, dict[str, Any]]:
    """Build markdown section and summary metadata for a stage."""
    lines = [
        f"### Stage {'A (`h1h4`)' if stage == 'h1h4' else 'B (`m15`)'}",
        "",
        f"- Command: `{cmd_str}`",
    ]
    lines.extend([f"- Input: {s}" for s in input_summary])
    lines.append("")
    lines.append("#### Cost Scenario Summary (All Trades)")
    lines.append("")
    lines.append(
        "| Scenario | Label | Trades | Win% | Net Exp (pips) | Net Exp (R) | PF | MaxDD (R / %Risk) | Largest Loss (R) |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|")

    primary_net_r: float | None = None
    for sc in COST_SCENARIOS:
        adj = apply_scenario(trades, sc)
        m = summarize_slice(adj)
        if sc.name == "S1_OBSERVED_SPREAD_SWAP":
            primary_net_r = m.net_expectancy_r
        lines.append(
            f"| `{sc.name}` | {sc.label} | {m.trade_count} | {_fmt(m.win_rate, 1)}% | "
            f"{_fmt(m.net_expectancy_pips, 2)} | {_fmt(m.net_expectancy_r, 3)} | "
            f"{_fmt(m.profit_factor, 2)} | {_fmt(m.max_drawdown_r, 2)}R / {_fmt(m.max_drawdown_pct_risk_units, 2)}% | "
            f"{_fmt(m.largest_loss_r, 2)}R |"
        )

    primary_rows = apply_scenario(trades, COST_SCENARIOS[1])
    lines.extend(["", "#### Per-Year Metrics (`S1_OBSERVED_SPREAD_SWAP`)", ""])
    lines.append(format_metrics_table(primary_rows, _year_label, "Year"))
    lines.extend(
        ["", "#### Per-Window Metrics (`S1_OBSERVED_SPREAD_SWAP`, 6-Month OOS)", ""]
    )
    lines.append(format_metrics_table(primary_rows, _window_label, "Window"))

    meta = {"trade_count": len(trades), "primary_net_r": primary_net_r}
    return "\n".join(lines), meta


def determine_conclusion(
    stage_a_meta: dict[str, Any] | None, stage_b_meta: dict[str, Any] | None
) -> str:
    """Apply TASK-EURUSD-03B decision rule without automatic promotion."""
    for meta in (stage_b_meta, stage_a_meta):
        if meta is not None:
            exp = meta.get("primary_net_r")
            if exp is not None and exp <= 0.0:
                return "REJECT_BASELINE"
    if stage_b_meta is None:
        return "SCREEN_ONLY"
    return "EVIDENCE_INCOMPLETE"


def _extract_existing_stage(
    text: str, stage: str
) -> tuple[str | None, dict[str, Any] | None]:
    pattern = rf"<!-- STAGE:{stage}:BEGIN -->\n(.*?)\n<!-- STAGE:{stage}:END -->"
    m = re.search(pattern, text, flags=re.DOTALL)
    if not m:
        return None, None
    meta_pat = rf"<!-- META:{stage}:(.*?) -->"
    mm = re.search(meta_pat, text)
    meta = json.loads(mm.group(1)) if mm else None
    return m.group(1), meta


def write_report(
    output_path: Path,
    stage: str,
    stage_md: str,
    stage_meta: dict[str, Any],
) -> str:
    """Write/update combined walk-forward report preserving the other stage if present."""
    existing = output_path.read_text(encoding="utf-8") if output_path.exists() else ""
    other = "m15" if stage == "h1h4" else "h1h4"
    other_md, other_meta = _extract_existing_stage(existing, other)

    a_md, a_meta = (stage_md, stage_meta) if stage == "h1h4" else (other_md, other_meta)
    b_md, b_meta = (stage_md, stage_meta) if stage == "m15" else (other_md, other_meta)
    conclusion = determine_conclusion(a_meta, b_meta)

    a_block = a_md or "### Stage A (`h1h4`)\n\n- Status: `NOT_RUN`"
    b_block = b_md or "### Stage B (`m15`)\n\n- Status: `NOT_RUN`"

    header = [
        "# EURUSD-03B Costed Walk-Forward Evidence (`eurusd_london_momentum_v0`)",
        "",
        "- Task: `TASK-EURUSD-03B`",
        "- Strategy: `eurusd_london_momentum_v0` (fixed parameters, zero full-sample optimization)",
        "- Canary status: `canary_blocked: true` | `canary_eligibility: BLOCKED` | `performance_claim: NONE`",
        f"- Overall conclusion: **{conclusion}**",
        "",
        "## 1. Parameter Freeze & Stage Definitions",
        "",
        f"- **H4 Regime Filter**: `EMA{EMA_FAST} > EMA{EMA_SLOW}` (long) / `EMA{EMA_FAST} < EMA{EMA_SLOW}` (short), causal at completed H4 bar close (`ts + 4h`).",
        f"- **H1 Setup**: Breakout above/below prior {H1_LOOKBACK} completed H1 bars in direction of H4 bias.",
        f"- **Stage A (`h1h4`)**: Entry at next H1 open; SL `={SL_ATR_MULT} * ATR({ATR_PERIOD})` (H1), TP `={TP_RR}R`; exits on H1 SL/TP (SL-first tiebreak), H4 bias flip, or {MAX_HOLD_BARS} H1 bars.",
        f"- **Stage B (`m15`)**: Only from `2022-11-30T20:00:00Z`; requires M15 close beyond H1 breakout level within 1h; entry at next M15 open; SL `={SL_ATR_MULT} * ATR({ATR_PERIOD})` (M15), TP `={TP_RR}R`; exits on M15 SL/TP, H4 bias flip, or {MAX_HOLD_BARS} M15 bars.",
        f"- **Invariants**: `max_concurrent_positions={MAX_CONCURRENT_POSITIONS}`, `max_trades_per_day={MAX_TRADES_PER_DAY}`, `min_rr={TP_RR}`.",
        "",
        "## 2. Cost Conventions (FACT vs HYPOTHESIS / UNKNOWN)",
        "",
        "- **Spread (`FACT` parquet points)**: `spread_pips = spread_points / 10.0`. Convention: Bid-OHLC reference, charged as `0.5 * (entry_spread_pips + exit_spread_pips)` (1.0x round-trip).",
        f"- **Swap (`FACT` adapter)**: `swap_long={SWAP_LONG_POINTS}` pts, `swap_short={SWAP_SHORT_POINTS}` pts per UTC day boundary crossed; Wednesday triple-swap (`3x`) applied explicitly.",
        "- **Commission (`UNKNOWN` -> `HYPOTHESIS`)**: `0`, `3`, `7` USD/lot round-trip (`0.0`, `0.3`, `0.7` pips at `$10/pip/lot`).",
        "- **Slippage (`UNKNOWN` -> `HYPOTHESIS`)**: `0.0`, `0.2`, `0.5` pips/side (`0.0`, `0.4`, `1.0` pips round-trip).",
        f"- **Risk units**: `contract_size={CONTRACT_SIZE}`, `tick_size={TICK_SIZE}`, `1R = {RISK_PER_TRADE_PCT}%` notional risk unit (no equity/leverage invented).",
        "",
        "## 3. Walk-Forward Results",
        "",
        f"<!-- META:h1h4:{json.dumps(a_meta)} -->",
        "<!-- STAGE:h1h4:BEGIN -->",
        a_block,
        "<!-- STAGE:h1h4:END -->",
        "",
        f"<!-- META:m15:{json.dumps(b_meta)} -->",
        "<!-- STAGE:m15:BEGIN -->",
        b_block,
        "<!-- STAGE:m15:END -->",
        "",
        "## 4. Conclusion & Non-Authorization Statement",
        "",
        f"- **Conclusion**: `{conclusion}`",
        "- **Basis**: Primary observed-spread scenario (`S1_OBSERVED_SPREAD_SWAP`) and stressed cost scenarios (`S2..S4`) evaluated across all OOS windows/years. Commission, slippage, full EUR news calendar, and ad-hoc holidays remain `UNKNOWN`.",
        "- **Non-authorization**: No runtime wiring, no canary activation, no live/demo order (`order_send`/`PositionModify` not used), `canary_blocked: true` retained.",
    ]
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(header) + "\n", encoding="utf-8")
    return conclusion


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="EURUSD costed walk-forward evidence runner."
    )
    parser.add_argument("--stage", required=True, choices=("h1h4", "m15"))
    parser.add_argument("--start", required=True, help="UTC start date (YYYY-MM-DD)")
    parser.add_argument("--end", required=True, help="UTC end date (YYYY-MM-DD)")
    parser.add_argument(
        "--output", required=True, type=Path, help="Output markdown report path"
    )
    return parser.parse_args()


def main() -> int:
    """CLI entrypoint for EURUSD costed walk-forward evidence runner."""
    args = _parse_args()
    start_dt = parse_utc_date(args.start)
    end_dt = parse_utc_date(args.end)
    if start_dt >= end_dt:
        raise SystemExit(f"[ERROR] start ({start_dt}) must be before end ({end_dt})")

    h4 = load_parquet_bars(DEFAULT_H4_PATH)
    h1 = load_parquet_bars(DEFAULT_H1_PATH)
    h4_bias_df = prepare_h4_bias(h4)
    h1_sig = prepare_h1_signals(h1, h4_bias_df)

    input_summary = [
        f"H4 `{DEFAULT_H4_PATH}`: {len(h4)} bars ({h4['timestamp_utc'].iloc[0]}..{h4['timestamp_utc'].iloc[-1]})",
        f"H1 `{DEFAULT_H1_PATH}`: {len(h1)} bars ({h1['timestamp_utc'].iloc[0]}..{h1['timestamp_utc'].iloc[-1]})",
    ]
    if args.stage == "h1h4":
        trades = run_stage_a(h1_sig, start_dt, end_dt)
    else:
        m15 = load_parquet_bars(DEFAULT_M15_PATH)
        input_summary.append(
            f"M15 `{DEFAULT_M15_PATH}`: {len(m15)} bars ({m15['timestamp_utc'].iloc[0]}..{m15['timestamp_utc'].iloc[-1]})"
        )
        trades = run_stage_b(h1_sig, m15, h4_bias_df, start_dt, end_dt)

    cmd_str = (
        f"uv run python scripts/run_eurusd_walkforward.py --stage {args.stage} "
        f"--start {args.start} --end {args.end} --output {args.output.as_posix()}"
    )
    stage_md, stage_meta = build_stage_section(
        args.stage, cmd_str, input_summary, trades
    )
    conclusion = write_report(args.output, args.stage, stage_md, stage_meta)
    print(
        f"STAGE={args.stage} TRADES={len(trades)} "
        f"PRIMARY_NET_R={_fmt(stage_meta['primary_net_r'], 4)} CONCLUSION={conclusion}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
