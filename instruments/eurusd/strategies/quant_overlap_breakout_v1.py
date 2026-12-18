"""EURUSD Quant-aligned overlap breakout >= 2.2R strategy (13:00-15:00 UTC)."""

from __future__ import annotations

from engine.analysis_engine.python.adaptive_strategy import (
    CharacterAdaptiveEvaluator,
    InstrumentAdaptiveSpec,
)

EURUSD_QUANT_SPEC = InstrumentAdaptiveSpec(
    instrument_id="EURUSD",
    strategy_id="eurusd_quant_overlap_breakout_v1",
    active_hours_utc=(13, 14, 15),
    mode="session_breakout",
    donchian_period=16,
    sl_atr_mult=1.5,
    rr_target=2.2,
    max_hold_bars=32,
    adx_threshold=20.0,
)


class EurusdQuantOverlapBreakoutEvaluator(CharacterAdaptiveEvaluator):
    """EURUSD StrategyEvaluator focused on low-cost 13:00-15:00 UTC overlap."""

    def __init__(self) -> None:
        super().__init__(EURUSD_QUANT_SPEC)
