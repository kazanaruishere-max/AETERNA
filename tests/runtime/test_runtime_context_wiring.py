"""Unit tests for tracker/service InstrumentContext wiring (TASK-ASSET-02B).

Scope: identity resolution, client-symbol fallback, precedence, fail-closed
missing identity, and absence of hardcoded XAUUSDm constructor defaults.
Owner: aeterna-verifier
Tier: A
"""

from __future__ import annotations

import inspect
from typing import Any
from unittest.mock import MagicMock

import pytest

from engine.models import InstrumentContext
from engine.runtime.runtime_service import RuntimeService
from engine.runtime.virtual_tracker import VirtualSignalTracker


def _context(
    *,
    instrument_id: str = "NAS100",
    venue_symbol: str = "USTECm",
) -> InstrumentContext:
    """Build a deterministic venue-backed context fixture."""
    return InstrumentContext(
        instrument_id=instrument_id,
        venue_id="exness_standard_mt5_local",
        venue_symbol=venue_symbol,
        display_name=f"{instrument_id} Test Contract",
        strategy_id="volatility_breakout_v1",
        contract_size=1.0,
        tick_size=0.01,
        tick_value=0.01,
        min_lot=0.05,
        lot_step=0.01,
        pip_size=0.1,
        config_hash=f"sha256:{instrument_id.lower()}_{venue_symbol.lower()}",
    )


def _tracker_deps() -> tuple[MagicMock, MagicMock, Any]:
    """Build offline tracker dependencies."""
    client = MagicMock()
    client.symbol = "CLIENT_SYMBOL"
    db = MagicMock()
    regime_provider = lambda: "TRENDING_BULLISH"
    return client, db, regime_provider


def _service_deps() -> tuple[MagicMock, MagicMock, MagicMock, MagicMock, MagicMock]:
    """Build offline service dependencies."""
    return MagicMock(), MagicMock(), MagicMock(), MagicMock(), MagicMock()


def test_tracker_context_resolves_symbol() -> None:
    """Tracker derives symbol from instrument.venue_symbol."""
    ctx = _context()
    client, db, regime_provider = _tracker_deps()
    tracker = VirtualSignalTracker(
        client, db, regime_provider=regime_provider, instrument=ctx
    )

    assert tracker.instrument == ctx
    assert tracker.symbol == "USTECm"


def test_tracker_uses_client_symbol_fallback() -> None:
    """Legacy tracker callers derive identity from exness_client.symbol."""
    client, db, regime_provider = _tracker_deps()
    tracker = VirtualSignalTracker(client, db, regime_provider=regime_provider)

    assert tracker.instrument is None
    assert tracker.symbol == "CLIENT_SYMBOL"


def test_service_context_resolves_symbol() -> None:
    """Service derives symbol from instrument.venue_symbol."""
    ctx = _context()
    loop_a, loop_b, tracker, dashboard, db = _service_deps()
    service = RuntimeService(
        loop_a=loop_a,
        loop_b=loop_b,
        virtual_tracker=tracker,
        dashboard=dashboard,
        db_manager=db,
        instrument=ctx,
    )

    assert service.instrument == ctx
    assert service.symbol == "USTECm"


def test_instrument_precedes_symbol() -> None:
    """InstrumentContext wins when both identity sources are supplied."""
    ctx = _context()
    client, db, regime_provider = _tracker_deps()
    loop_a, loop_b, tracker, dashboard, service_db = _service_deps()

    track = VirtualSignalTracker(
        client,
        db,
        regime_provider=regime_provider,
        symbol="IGNORED_TRACKER",
        instrument=ctx,
    )
    service = RuntimeService(
        loop_a=loop_a,
        loop_b=loop_b,
        virtual_tracker=tracker,
        dashboard=dashboard,
        db_manager=service_db,
        symbol="IGNORED_SERVICE",
        instrument=ctx,
    )

    assert track.symbol == "USTECm"
    assert service.symbol == "USTECm"


def test_identity_source_required() -> None:
    """Missing or blank identity fails closed."""
    client, db, regime_provider = _tracker_deps()
    client.symbol = ""
    loop_a, loop_b, tracker, dashboard, service_db = _service_deps()

    with pytest.raises(ValueError, match="instrument, symbol, or client symbol"):
        VirtualSignalTracker(client, db, regime_provider=regime_provider)

    with pytest.raises(ValueError, match="instrument or symbol"):
        RuntimeService(
            loop_a=loop_a,
            loop_b=loop_b,
            virtual_tracker=tracker,
            dashboard=dashboard,
            db_manager=service_db,
        )

    with pytest.raises(ValueError, match="instrument or symbol"):
        RuntimeService(
            loop_a=loop_a,
            loop_b=loop_b,
            virtual_tracker=tracker,
            dashboard=dashboard,
            db_manager=service_db,
            symbol="   ",
        )


def test_no_default_symbol_in_constructors() -> None:
    """Neither constructor defaults identity to XAUUSDm."""
    tracker_sig = inspect.signature(VirtualSignalTracker.__init__).parameters
    service_sig = inspect.signature(RuntimeService.__init__).parameters

    assert tracker_sig["symbol"].default is None
    assert tracker_sig["instrument"].default is None
    assert service_sig["symbol"].default is None
    assert service_sig["instrument"].default is None
