# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportArgumentType=false
"""XAUUSD H4 Donchian(20) Breakout >= 2.5R StrategyEvaluator (Task Packet #3B).

Module: instruments.xauusd.strategies.h4_donchian_breakout_v1
Responsibility: Zero-lookahead H4 Donchian(20) breakout evaluator with Wilder
    ATR(14) SL = 2.0 * ATR and TP = 5.0 * ATR (2.5R) or Chandelier trailing.
Owner: aeterna-strategy
Tier: B
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

import pandas as pd

from engine.analysis_engine.python.indicators import (
    calculate_atr,
    calculate_donchian_channel,
)
from engine.analysis_engine.python.types import CandleDict


class H4BreakoutSignalType(str, Enum):
    """Normalized signal enum compatible with AnalysisLoopB."""

    BUY = "BUY"
    SELL = "SELL"


@dataclass(frozen=True)
class H4BreakoutSignal:
    """Signal satisfying Loop B SignalLike protocol with 2.5R minimum."""

    signal_type: H4BreakoutSignalType
    entry_price: float
    stop_loss: float
    take_profit: float
    confidence: float
    strategy_id: str
    hypothesis: str


class H4DonchianBreakoutEvaluator:
    """Zero-lookahead XAUUSD H4 Donchian(20) >= 2.5R StrategyEvaluator."""

    strategy_id = "xauusd_h4_donchian20_bo_2_5r"

    def __init__(
        self,
        donchian_period: int = 20,
        atr_period: int = 14,
        sl_atr_mult: float = 2.0,
        rr_target: float = 2.5,
    ) -> None:
        if rr_target < 2.0:
            raise ValueError(f"rr_target must be >= 2.0, got {rr_target}")
        self.donchian_period = int(donchian_period)
        self.atr_period = int(atr_period)
        self.sl_atr_mult = float(sl_atr_mult)
        self.rr_target = float(rr_target)

    def evaluate_signals(
        self,
        m15_candles: list[CandleDict],
        h4_candles: list[CandleDict],
        macro: Any = None,
        sentiment: Any = None,
    ) -> list[H4BreakoutSignal]:
        """Evaluate closed H4 Donchian(20) breakout; M15 used only for latest mark price."""
        del macro, sentiment
        min_h4 = max(self.donchian_period, self.atr_period) + 2
        if len(h4_candles) < min_h4:
            return []

        df = pd.DataFrame(h4_candles)
        ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "ts"
        df["ts"] = pd.to_datetime(df[ts_col], utc=True)
        df = df.sort_values("ts").reset_index(drop=True)

        highs = df["high"].astype(float)
        lows = df["low"].astype(float)
        closes = df["close"].astype(float)
        atr_s = calculate_atr(highs, lows, closes, period=self.atr_period)
        upper, _mid, lower = calculate_donchian_channel(
            highs, lows, period=self.donchian_period
        )

        atr = float(atr_s.iloc[-1])
        up_val = float(upper.iloc[-1])
        lo_val = float(lower.iloc[-1])
        h4_close = float(closes.iloc[-1])
        if pd.isna(atr) or atr <= 0.0 or pd.isna(up_val) or pd.isna(lo_val):
            return []

        entry = float(m15_candles[-1]["close"]) if m15_candles else h4_close
        sl_dist = self.sl_atr_mult * atr
        tp_dist = sl_dist * self.rr_target

        direction: H4BreakoutSignalType | None = None
        if h4_close > up_val:
            direction = H4BreakoutSignalType.BUY
        elif h4_close < lo_val:
            direction = H4BreakoutSignalType.SELL
        if direction is None:
            return []

        if direction == H4BreakoutSignalType.BUY:
            sl, tp = entry - sl_dist, entry + tp_dist
        else:
            sl, tp = entry + sl_dist, entry - tp_dist

        return [
            H4BreakoutSignal(
                signal_type=direction,
                entry_price=entry,
                stop_loss=sl,
                take_profit=tp,
                confidence=70.0,
                strategy_id=self.strategy_id,
                hypothesis="H4 Donchian(20) structural breakout with 2.0*ATR SL and 2.5R TP",
            )
        ]
