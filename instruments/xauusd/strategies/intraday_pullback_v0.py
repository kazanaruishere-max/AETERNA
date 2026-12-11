# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownParameterType=false
# pyright: reportArgumentType=false
# pyright: reportAssignmentType=false
# pyright: reportCallIssue=false
# pyright: reportAttributeAccessIssue=false
# pyright: reportUnusedExpression=false
"""XAUUSD intraday pullback-continuation candidate (deterministic, research-only).

Status: HYPOTHESIS / NO_GO for demo/live/canary. No runtime wiring.
Hardened smoke gates: session_verified, NORMAL news, finite spread <= p90 band,
one-position-at-a-time simulation, max 5 signals/day.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import cast

import pandas as pd

from engine.analysis_engine.python.indicators import calculate_atr, calculate_ema


class SignalType(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


@dataclass(frozen=True)
class TradeSignal:
    signal_type: SignalType
    trigger_time_utc: str
    entry_time_utc: str
    entry_price: float
    stop_loss: float
    take_profit: float
    atr_m15: float
    invalidation_level: float
    exit_time_utc: str
    exit_reason: str
    reason: str


def _h4_direction(h4: pd.DataFrame, day_open: pd.Timestamp) -> str | None:
    prev = h4[h4["ts"] < day_open]
    if prev.empty:
        return None
    row = prev.iloc[-1]
    close = float(row["close"])
    ema = float(row["ema50"])
    if pd.isna(close) or pd.isna(ema) or close == ema:
        return None
    return "LONG" if close > ema else "SHORT"


def _spread_ok(w: pd.DataFrame, i: int, spread_points_max: int) -> bool:
    if "spread" not in w.columns or i + 1 >= len(w):
        return False
    signal_spread = float(w.loc[i, "spread"])
    entry_spread = float(w.loc[i + 1, "spread"])
    if not pd.notna(signal_spread) or not pd.notna(entry_spread):
        return False
    return signal_spread <= spread_points_max and entry_spread <= spread_points_max


def _simulate_exit(
    w: pd.DataFrame,
    i: int,
    *,
    direction: str,
    entry: float,
    sl: float,
    tp: float,
    invalidation: float,
    max_hold_bars: int = 8,
) -> tuple[int, str]:
    end = min(len(w) - 1, i + 1 + max_hold_bars)
    for j in range(i + 1, end + 1):
        high = float(w.loc[j, "high"])
        low = float(w.loc[j, "low"])
        if direction == "LONG":
            if low <= invalidation:
                return j, "INVALIDATION"
            if low <= sl:
                return j, "SL"
            if high >= tp:
                return j, "TP"
        else:
            if high >= invalidation:
                return j, "INVALIDATION"
            if high >= sl:
                return j, "SL"
            if low <= tp:
                return j, "TP"
    return end, "TIME"


def _make_signal(
    w: pd.DataFrame,
    i: int,
    *,
    direction: str,
    entry: float,
    sl: float,
    tp: float,
    atr: float,
    invalidation: float,
    exit_i: int,
    exit_reason: str,
) -> TradeSignal:
    if direction == "LONG":
        signal_type = SignalType.BUY
        reason = "H4_EMA50_LONG__M15_BREAK_PREV2HIGH__XAUUSD_NY"
    else:
        signal_type = SignalType.SELL
        reason = "H4_EMA50_SHORT__M15_BREAK_PREV2LOW__XAUUSD_NY"
    return TradeSignal(
        signal_type=signal_type,
        trigger_time_utc=str(w.loc[i, "ts"]),
        entry_time_utc=str(w.loc[i + 1, "ts"]),
        entry_price=round(entry, 3),
        stop_loss=round(sl, 3),
        take_profit=round(tp, 3),
        atr_m15=round(atr, 3),
        invalidation_level=round(invalidation, 3),
        exit_time_utc=str(w.loc[exit_i, "ts"]),
        exit_reason=exit_reason,
        reason=reason,
    )


def evaluate_day(
    m15: pd.DataFrame,
    h4: pd.DataFrame,
    day_utc: str,
    *,
    session_verified: bool = False,
    news_state: str = "UNKNOWN",
    spread_points_max: int = 260,
    atr_period: int = 14,
    atr_sl_mult: float = 1.5,
    rr: float = 2.0,
    setup_min_atr: float = 0.5,
    setup_max_atr: float = 3.0,
    entry_start_hour_utc: int = 13,
    entry_end_hour_utc: int = 16,
    entry_end_minute_utc: int = 45,
    max_signals_per_day: int = 5,
    max_hold_bars: int = 8,
) -> list[TradeSignal]:
    if not session_verified or news_state != "NORMAL":
        return []
    day_start = datetime.strptime(day_utc, "%Y-%m-%d").replace(tzinfo=UTC)
    day_open = cast(pd.Timestamp, pd.Timestamp(day_start))
    day_end = day_open + pd.Timedelta(days=1)
    needed = {"timestamp_utc", "open", "high", "low", "close"}
    if not needed.issubset(m15.columns) or not needed.issubset(h4.columns):
        return []
    m = pd.DataFrame(m15.copy())
    m["ts"] = pd.to_datetime(m["timestamp_utc"], utc=True)
    m = m.sort_values("ts").reset_index(drop=True)
    m["atr14"] = calculate_atr(
        pd.Series(m["high"]), pd.Series(m["low"]), pd.Series(m["close"]), atr_period
    )
    h = pd.DataFrame(h4.copy())
    h["ts"] = pd.to_datetime(h["timestamp_utc"], utc=True)
    h = h.sort_values("ts").reset_index(drop=True)
    h["ema50"] = calculate_ema(pd.Series(h["close"]), 50)
    direction = _h4_direction(h, day_open)
    if direction is None:
        return []
    day = pd.DataFrame(m[(m["ts"] >= day_open) & (m["ts"] < day_end)]).reset_index(
        drop=True
    )
    win_start = day_open + pd.Timedelta(hours=entry_start_hour_utc)
    win_end = day_open + pd.Timedelta(
        hours=entry_end_hour_utc, minutes=entry_end_minute_utc
    )
    w = pd.DataFrame(
        day[(day["ts"] >= win_start) & (day["ts"] <= win_end)]
    ).reset_index(drop=True)
    if w.empty:
        return []
    signals: list[TradeSignal] = []
    blocked_until_i = -1
    for i in range(2, len(w) - 1):
        if len(signals) >= max_signals_per_day:
            break
        if i <= blocked_until_i or not _spread_ok(w, i, spread_points_max):
            continue
        atr = float(w.loc[i, "atr14"])
        if pd.isna(atr) or atr <= 0:
            continue
        prev2_low = min(float(w.loc[i - 2, "low"]), float(w.loc[i - 1, "low"]))
        prev2_high = max(float(w.loc[i - 2, "high"]), float(w.loc[i - 1, "high"]))
        setup_rng = float(w.loc[i - 1, "high"]) - float(w.loc[i - 1, "low"])
        if setup_rng < setup_min_atr * atr or setup_rng > setup_max_atr * atr:
            continue
        if direction == "LONG":
            triggered = float(w.loc[i, "close"]) > prev2_high and float(
                w.loc[i, "close"]
            ) > float(w.loc[i, "open"])
            if not triggered:
                continue
            entry = float(w.loc[i + 1, "open"])
            sl = float(w.loc[i, "low"]) - atr_sl_mult * atr
            risk = entry - sl
            if risk <= 0 or not (prev2_low > sl):
                continue
            tp = entry + rr * risk
            invalidation = prev2_low
        else:
            triggered = float(w.loc[i, "close"]) < prev2_low and float(
                w.loc[i, "close"]
            ) < float(w.loc[i, "open"])
            if not triggered:
                continue
            entry = float(w.loc[i + 1, "open"])
            sl = float(w.loc[i, "high"]) + atr_sl_mult * atr
            risk = sl - entry
            if risk <= 0 or not (prev2_high < sl):
                continue
            tp = entry - rr * risk
            invalidation = prev2_high
        exit_i, exit_reason = _simulate_exit(
            w,
            i,
            direction=direction,
            entry=entry,
            sl=sl,
            tp=tp,
            invalidation=invalidation,
            max_hold_bars=max_hold_bars,
        )
        signals.append(
            _make_signal(
                w,
                i,
                direction=direction,
                entry=entry,
                sl=sl,
                tp=tp,
                atr=atr,
                invalidation=invalidation,
                exit_i=exit_i,
                exit_reason=exit_reason,
            )
        )
        blocked_until_i = exit_i
    return signals
