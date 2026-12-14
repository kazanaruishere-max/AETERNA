"""Config- and spec-driven instrument runtime binding registry.

Module: engine.runtime.instrument_registry
Responsibility: Resolve an explicit instrument_id (or environment selection) into an
    immutable InstrumentContext and StrategyEvaluator factory without hardcoding
    instrument bindings inside engine.main.
Owner: aeterna-architect
Tier: Tier A
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from engine.analysis_engine.python.interfaces import StrategyEvaluator
from engine.analysis_engine.python.types import CandleDict
from engine.models import InstrumentContext
from engine.runtime.bootstrap import DataFrameStrategyAdapter

DEFAULT_INSTRUMENT_ID = "XAUUSD"
INSTRUMENT_ENV_VAR = "AETERNA_INSTRUMENT_ID"


@dataclass(frozen=True)
class InstrumentRuntimeBinding:
    """Immutable binding pairing an InstrumentContext with its evaluator factory."""

    context: InstrumentContext
    evaluator_factory: Callable[[], StrategyEvaluator]
    runtime_ready: bool
    binding_note: str


class _FailClosedPlaceholderEvaluator:
    """Fail-closed placeholder evaluator for unverified instrument specs (NO_ENTRY)."""

    def __init__(self, instrument_id: str) -> None:
        self._instrument_id = instrument_id

    def evaluate_signals(
        self,
        m15_candles: list[CandleDict],
        h4_candles: list[CandleDict],
        macro: Any = None,
        sentiment: Any = None,
    ) -> list[Any]:
        """Return empty signals (fail-closed NO_ENTRY; no performance claim)."""
        return []


def _build_xauusd_evaluator() -> StrategyEvaluator:
    """Construct the XAUUSD strategy evaluator lazily to avoid eager coupling."""
    from instruments.xauusd.strategies.volatility_breakout import (
        VolatilityBreakoutStrategy,
    )

    return DataFrameStrategyAdapter(VolatilityBreakoutStrategy())  # type: ignore[return-value]


def _build_eurusd_placeholder_evaluator() -> StrategyEvaluator:
    """Construct a fail-closed EURUSD placeholder evaluator for factory tests."""
    return _FailClosedPlaceholderEvaluator("EURUSD")  # type: ignore[return-value]


def _build_nas100_placeholder_evaluator() -> StrategyEvaluator:
    """Construct a fail-closed NAS100 placeholder evaluator (NO_ENTRY)."""
    return _FailClosedPlaceholderEvaluator("NAS100")  # type: ignore[return-value]


def _build_btcusd_placeholder_evaluator() -> StrategyEvaluator:
    """Construct a fail-closed BTCUSD placeholder evaluator (NO_ENTRY)."""
    return _FailClosedPlaceholderEvaluator("BTCUSD")  # type: ignore[return-value]


_XAUUSD_CONTEXT = InstrumentContext(
    instrument_id="XAUUSD",
    venue_id="exness_standard_mt5_local",
    venue_symbol="XAUUSDm",
    display_name="Gold vs US Dollar",
    strategy_id="volatility_breakout_v1",
    contract_size=100.0,
    tick_size=0.001,
    tick_value=0.1,
    min_lot=0.01,
    lot_step=0.01,
    pip_size=0.1,
    config_hash="sha256:xauusd_v1_contract",
)

_NAS100_CONTEXT = InstrumentContext(
    instrument_id="NAS100",
    venue_id="exness_standard_mt5_local",
    venue_symbol="USTECm",
    display_name="US Tech 100 Index",
    strategy_id="nas100_placeholder_fail_closed_v1",
    contract_size=1.0,
    tick_size=0.01,
    tick_value=0.01,
    min_lot=0.05,
    lot_step=0.01,
    pip_size=0.1,
    config_hash="sha256:nas100_ustecm_placeholder",
)

_BTCUSD_CONTEXT = InstrumentContext(
    instrument_id="BTCUSD",
    venue_id="exness_standard_mt5_local",
    venue_symbol="BTCUSDm",
    display_name="Bitcoin vs US Dollar",
    strategy_id="btcusd_placeholder_fail_closed_v1",
    contract_size=1.0,
    tick_size=0.01,
    tick_value=0.01,
    min_lot=0.01,
    lot_step=0.01,
    pip_size=0.01,
    config_hash="sha256:btcusd_btcusdm_placeholder",
)

_EURUSD_CONTEXT = InstrumentContext(
    instrument_id="EURUSD",
    venue_id="exness_standard_mt5_local",
    venue_symbol="EURUSDm",
    display_name="Euro vs US Dollar",
    strategy_id="eurusd_placeholder_fail_closed_v1",
    contract_size=100000.0,
    tick_size=0.00001,
    tick_value=1.0,
    min_lot=0.01,
    lot_step=0.01,
    pip_size=0.0001,
    config_hash="sha256:eurusd_v1_placeholder",
)

_DEFAULT_REGISTRY: dict[str, InstrumentRuntimeBinding] = {
    "XAUUSD": InstrumentRuntimeBinding(
        context=_XAUUSD_CONTEXT,
        evaluator_factory=_build_xauusd_evaluator,
        runtime_ready=True,
        binding_note="PARITY: XAUUSD VolatilityBreakoutStrategy v1",
    ),
    "NAS100": InstrumentRuntimeBinding(
        context=_NAS100_CONTEXT,
        evaluator_factory=_build_nas100_placeholder_evaluator,
        runtime_ready=False,
        binding_note=(
            "HYPOTHESIS_ONLY: fail-closed NAS100 placeholder; spec/prereq incomplete"
        ),
    ),
    "EURUSD": InstrumentRuntimeBinding(
        context=_EURUSD_CONTEXT,
        evaluator_factory=_build_eurusd_placeholder_evaluator,
        runtime_ready=False,
        binding_note=(
            "HYPOTHESIS_ONLY: fail-closed EURUSD placeholder; field evidence pending"
        ),
    ),
    "BTCUSD": InstrumentRuntimeBinding(
        context=_BTCUSD_CONTEXT,
        evaluator_factory=_build_btcusd_placeholder_evaluator,
        runtime_ready=False,
        binding_note=(
            "HYPOTHESIS_ONLY: fail-closed BTCUSDm placeholder; character/S1 pending"
        ),
    ),
}


def resolve_instrument_id(
    env_vars: Mapping[str, str] | None = None,
) -> str:
    """Resolve instrument_id from environment mapping with XAUUSD default parity."""
    raw = (
        env_vars.get(INSTRUMENT_ENV_VAR)
        if env_vars is not None
        else os.getenv(INSTRUMENT_ENV_VAR)
    )
    if raw is not None and raw.strip():
        return raw.strip()
    return DEFAULT_INSTRUMENT_ID


def resolve_instrument_binding(
    instrument_id: str | None = None,
    *,
    registry: Mapping[str, InstrumentRuntimeBinding] | None = None,
    env_vars: Mapping[str, str] | None = None,
) -> InstrumentRuntimeBinding:
    """Resolve an exact instrument_id to its InstrumentRuntimeBinding or fail closed."""
    if instrument_id is None:
        effective_id = resolve_instrument_id(env_vars=env_vars)
    else:
        effective_id = instrument_id.strip()
        if not effective_id:
            raise ValueError("instrument_id must be a non-empty string (NO_ENTRY)")

    active_registry = _DEFAULT_REGISTRY if registry is None else registry
    binding = active_registry.get(effective_id)
    if binding is None:
        raise ValueError(f"Unsupported instrument_id: {effective_id!r} (NO_ENTRY)")
    return binding
