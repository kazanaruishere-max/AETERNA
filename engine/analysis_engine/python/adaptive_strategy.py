# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportArgumentType=false
"""Character-driven >= 2R StrategyEvaluator SSoT backed by MultiHorizonQuantEngine.

Module: engine.analysis_engine.python.adaptive_strategy
Responsibility: Implement deterministic, zero-lookahead StrategyEvaluator classes
    whose active windows, SL/TP ATR multiples, and directional filters derive from
    Task Packet #2 empirical character profiles and MultiHorizonQuantEngine.
Owner: aeterna-strategy
Tier: B
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal

import pandas as pd

from engine.analysis_engine.python.indicators import (
    calculate_atr,
    calculate_donchian_channel,
    calculate_ema,
)
from engine.analysis_engine.python.types import CandleDict
from engine.models.quant_engine import MultiHorizonQuantEngine


class AdaptiveSignalType(str, Enum):
    """Normalized signal enum compatible with AnalysisLoopB."""

    BUY = "BUY"
    SELL = "SELL"


@dataclass(frozen=True)
class AdaptiveTradeSignal:
    """Trade signal satisfying Loop B SignalLike protocol with >= 2.0R invariant."""

    signal_type: AdaptiveSignalType
    entry_price: float
    stop_loss: float
    take_profit: float
    confidence: float
    strategy_id: str
    hypothesis: str


@dataclass(frozen=True)
class InstrumentAdaptiveSpec:
    """Per-instrument character-derived parameters (no universal copy-paste)."""

    instrument_id: str
    strategy_id: str
    active_hours_utc: tuple[int, ...]
    mode: Literal["session_breakout", "pullback_continuation"]
    donchian_period: int = 16
    ema_fast: int = 20
    ema_slow: int = 50
    atr_period: int = 14
    sl_atr_mult: float = 1.5
    rr_target: float = 2.2
    max_hold_bars: int = 32
    adx_threshold: float = 20.0
    require_quant_alignment: bool = True

    def __post_init__(self) -> None:
        if self.rr_target < 2.0:
            raise ValueError(f"rr_target must be >= 2.0, got {self.rr_target}")
        if self.sl_atr_mult <= 0.0:
            raise ValueError(f"sl_atr_mult must be > 0, got {self.sl_atr_mult}")


class CharacterAdaptiveEvaluator:
    """Zero-lookahead StrategyEvaluator implementing character-driven >= 2R rules."""

    def __init__(self, spec: InstrumentAdaptiveSpec) -> None:
        self.spec = spec
        self.quant_engine = MultiHorizonQuantEngine(
            adx_trend_threshold=spec.adx_threshold
        )

    def evaluate_signals(
        self,
        m15_candles: list[CandleDict],
        h4_candles: list[CandleDict],
        macro: Any = None,
        sentiment: Any = None,
    ) -> list[AdaptiveTradeSignal]:
        """Evaluate closed M15 + H4 candles into 0 or 1 >=2R signal."""
        del sentiment
        min_bars = max(self.spec.ema_slow, self.spec.donchian_period, self.spec.atr_period) + 2
        if len(m15_candles) < min_bars:
            return []

        quant = self.quant_engine.evaluate(h4_candles, macro=macro)
        df = pd.DataFrame(m15_candles)
        ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "ts"
        df["ts"] = pd.to_datetime(df[ts_col], utc=True)
        df = df.sort_values("ts").reset_index(drop=True)

        last_ts = df["ts"].iloc[-1]
        if int(last_ts.hour) not in self.spec.active_hours_utc:
            return []

        highs = df["high"].astype(float)
        lows = df["low"].astype(float)
        closes = df["close"].astype(float)
        atr_s = calculate_atr(highs, lows, closes, period=self.spec.atr_period)
        atr = float(atr_s.iloc[-1])
        if pd.isna(atr) or atr <= 0.0:
            return []

        entry = float(closes.iloc[-1])
        sl_dist = self.spec.sl_atr_mult * atr
        tp_dist = sl_dist * self.spec.rr_target

        direction: AdaptiveSignalType | None = None
        if self.spec.mode == "session_breakout":
            upper, _middle, lower = calculate_donchian_channel(
                highs, lows, period=self.spec.donchian_period
            )
            up_val = float(upper.iloc[-1])
            lo_val = float(lower.iloc[-1])
            if pd.notna(up_val) and entry > up_val:
                direction = AdaptiveSignalType.BUY
            elif pd.notna(lo_val) and entry < lo_val:
                direction = AdaptiveSignalType.SELL
        else:
            ef = calculate_ema(closes, period=self.spec.ema_fast)
            es = calculate_ema(closes, period=self.spec.ema_slow)
            ef_now, es_now = float(ef.iloc[-1]), float(es.iloc[-1])
            prev_close = float(closes.iloc[-2])
            ef_prev = float(ef.iloc[-2])
            if pd.notna(ef_now) and pd.notna(es_now) and pd.notna(ef_prev):
                if ef_now > es_now and prev_close <= ef_prev and entry > ef_now:
                    direction = AdaptiveSignalType.BUY
                elif ef_now < es_now and prev_close >= ef_prev and entry < ef_now:
                    direction = AdaptiveSignalType.SELL

        if direction is None:
            return []

        if self.spec.require_quant_alignment:
            if direction == AdaptiveSignalType.BUY and not quant.allow_long:
                return []
            if direction == AdaptiveSignalType.SELL and not quant.allow_short:
                return []

        if direction == AdaptiveSignalType.BUY:
            sl = entry - sl_dist
            tp = entry + tp_dist
        else:
            sl = entry + sl_dist
            tp = entry - tp_dist

        conf = min(95.0, max(55.0, 50.0 + abs(quant.alignment_score) * 30.0 + min(quant.adx_h4, 40.0) * 0.5))
        return [
            AdaptiveTradeSignal(
                signal_type=direction,
                entry_price=entry,
                stop_loss=sl,
                take_profit=tp,
                confidence=conf,
                strategy_id=self.spec.strategy_id,
                hypothesis=(
                    f"{self.spec.instrument_id} {self.spec.mode} aligned with "
                    f"{quant.h4_regime}/D1={quant.d1_bias}/W1={quant.w1_bias}"
                ),
            )
        ]
