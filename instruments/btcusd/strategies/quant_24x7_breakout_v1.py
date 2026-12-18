"""BTCUSD Quant-aligned 24/7 breakout >= 2.2R strategy (14:00-17:00 UTC lowest-cost window)."""

from __future__ import annotations

from engine.analysis_engine.python.adaptive_strategy import (
    CharacterAdaptiveEvaluator,
    InstrumentAdaptiveSpec,
)

BTCUSD_QUANT_SPEC = InstrumentAdaptiveSpec(
    instrument_id="BTCUSD",
    strategy_id="btcusd_quant_24x7_breakout_v1",
    active_hours_utc=(14, 15, 16, 17),
    mode="session_breakout",
    donchian_period=20,
    sl_atr_mult=1.5,
    rr_target=2.2,
    max_hold_bars=32,
    adx_threshold=20.0,
)


class BtcusdQuantBreakoutEvaluator(CharacterAdaptiveEvaluator):
    """BTCUSD StrategyEvaluator targeting 14:00-17:00 UTC (7.0-7.9% Cost-to-ATR)."""

    def __init__(self) -> None:
        super().__init__(BTCUSD_QUANT_SPEC)
