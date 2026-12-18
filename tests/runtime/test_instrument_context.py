"""Unit tests for the immutable InstrumentContext contract (REQ-ASSET-001).

Responsibility: Verify per-instrument identity validation, positive finite
contract specifications, frozen immutability, and absence of default values.
Owner: aeterna-verifier
Tier: B
"""

from __future__ import annotations

from dataclasses import MISSING, FrozenInstanceError, fields
from typing import Any

import pytest

from engine.models import InstrumentContext


def _xauusd_kwargs() -> dict[str, Any]:
    """Return valid XAUUSD InstrumentContext constructor arguments."""
    return {
        "instrument_id": "XAUUSD",
        "venue_id": "exness_standard_mt5_local",
        "venue_symbol": "XAUUSDm",
        "display_name": "Gold vs US Dollar",
        "strategy_id": "volatility_breakout_v1",
        "contract_size": 100.0,
        "tick_size": 0.01,
        "tick_value": 1.0,
        "min_lot": 0.01,
        "lot_step": 0.01,
        "pip_size": 0.1,
        "config_hash": "sha256:xauusd_v1_contract",
    }


def _nas100_kwargs() -> dict[str, Any]:
    """Return valid NAS100 InstrumentContext constructor arguments."""
    return {
        "instrument_id": "NAS100",
        "venue_id": "exness_standard_mt5_local",
        "venue_symbol": "USTECm",
        "display_name": "US Tech 100 Index",
        "strategy_id": "volatility_breakout_v1",
        "contract_size": 1.0,
        "tick_size": 0.01,
        "tick_value": 0.01,
        "min_lot": 0.05,
        "lot_step": 0.01,
        "pip_size": 0.1,
        "config_hash": "sha256:nas100_ustecm_contract",
    }


def test_valid_xauusd_context() -> None:
    """Valid XAUUSD context preserves all explicit fields."""
    ctx = InstrumentContext(**_xauusd_kwargs())

    assert ctx.instrument_id == "XAUUSD"
    assert ctx.venue_id == "exness_standard_mt5_local"
    assert ctx.venue_symbol == "XAUUSDm"
    assert ctx.display_name == "Gold vs US Dollar"
    assert ctx.strategy_id == "volatility_breakout_v1"
    assert ctx.contract_size == 100.0
    assert ctx.tick_size == 0.01
    assert ctx.tick_value == 1.0
    assert ctx.min_lot == 0.01
    assert ctx.lot_step == 0.01
    assert ctx.pip_size == 0.1
    assert ctx.config_hash == "sha256:xauusd_v1_contract"


def test_valid_nas100_ustecm_context() -> None:
    """Valid NAS100 context uses explicit venue_symbol USTECm without defaults."""
    ctx = InstrumentContext(**_nas100_kwargs())

    assert ctx.instrument_id == "NAS100"
    assert ctx.venue_symbol == "USTECm"
    assert ctx.contract_size == 1.0
    assert ctx.min_lot == 0.05
    assert ctx.pip_size == 0.1


@pytest.mark.parametrize(
    "field_name",
    [
        "instrument_id",
        "venue_id",
        "venue_symbol",
        "display_name",
        "strategy_id",
        "config_hash",
    ],
)
@pytest.mark.parametrize("bad_value", ["", "   ", "\t\n"])
def test_rejects_empty_identity(field_name: str, bad_value: str) -> None:
    """Empty or whitespace-only string identity fields raise ValueError."""
    kwargs = _xauusd_kwargs()
    kwargs[field_name] = bad_value

    with pytest.raises(ValueError, match=field_name):
        InstrumentContext(**kwargs)


@pytest.mark.parametrize(
    "field_name",
    [
        "contract_size",
        "tick_size",
        "tick_value",
        "min_lot",
        "lot_step",
        "pip_size",
    ],
)
@pytest.mark.parametrize(
    "bad_value",
    [0.0, 0, -0.01, -1.0, float("nan"), float("inf"), float("-inf"), True, False],
)
def test_rejects_non_positive_specs(field_name: str, bad_value: float) -> None:
    """Non-positive, non-finite, or boolean numeric specs raise ValueError."""
    kwargs = _xauusd_kwargs()
    kwargs[field_name] = bad_value

    with pytest.raises(ValueError, match=field_name):
        InstrumentContext(**kwargs)


def test_context_is_immutable() -> None:
    """Frozen dataclass rejects attribute mutation."""
    ctx = InstrumentContext(**_xauusd_kwargs())
    mutable_ctx: Any = ctx

    with pytest.raises(FrozenInstanceError):
        mutable_ctx.venue_symbol = "USTECm"


def test_no_default_identity_values() -> None:
    """All InstrumentContext fields must be required with no defaults."""
    for field_info in fields(InstrumentContext):
        assert field_info.default is MISSING, f"{field_info.name} has a default"
        assert field_info.default_factory is MISSING, (
            f"{field_info.name} has a default_factory"
        )

    ctor: Any = InstrumentContext
    with pytest.raises(TypeError):
        ctor()
