"""XAUUSD Quant-aligned session pullback >= 2.2R strategy (London/NY overlap 13:00-15:00 UTC)."""

from __future__ import annotations

from engine.analysis_engine.python.adaptive_strategy import (
    CharacterAdaptiveEvaluator,
    InstrumentAdaptiveSpec,
)

XAUUSD_QUANT_SPEC = InstrumentAdaptiveSpec(
    instrument_id="XAUUSD",
    strategy_id="xauusd_quant_session_pullback_v1",
    active_hours_utc=(13, 14, 15),
    mode="pullback_continuation",
    ema_fast=20,
    ema_slow=50,
    sl_atr_mult=1.5,
    rr_target=2.2,
    max_hold_bars=32,
    adx_threshold=20.0,
)


class XauusdQuantSessionPullbackEvaluator(CharacterAdaptiveEvaluator):
    """XAUUSD StrategyEvaluator restricted to low-cost overlap hours 13:00-15:00 UTC."""

    def __init__(self) -> None:
        super().__init__(XAUUSD_QUANT_SPEC)
