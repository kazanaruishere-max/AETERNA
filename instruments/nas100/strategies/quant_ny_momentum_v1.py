"""NAS100 Quant-aligned NY open momentum >= 2.5R strategy (14:00-16:00 UTC)."""

from __future__ import annotations

from engine.analysis_engine.python.adaptive_strategy import (
    CharacterAdaptiveEvaluator,
    InstrumentAdaptiveSpec,
)

NAS100_QUANT_SPEC = InstrumentAdaptiveSpec(
    instrument_id="NAS100",
    strategy_id="nas100_quant_ny_momentum_v1",
    active_hours_utc=(14, 15, 16),
    mode="pullback_continuation",
    ema_fast=20,
    ema_slow=50,
    sl_atr_mult=1.5,
    rr_target=2.5,
    max_hold_bars=48,
    adx_threshold=20.0,
)


class Nas100QuantNyMomentumEvaluator(CharacterAdaptiveEvaluator):
    """NAS100 StrategyEvaluator leveraging high NY MFE/MAE expansion (4.10-4.40)."""

    def __init__(self) -> None:
        super().__init__(NAS100_QUANT_SPEC)
