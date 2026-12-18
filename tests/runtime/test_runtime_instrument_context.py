"""Unit tests for the Loop A / Loop B InstrumentContext seam (TASK-ASSET-02).

Scope: identity resolution, precedence, pip multiplier derivation, missing
identity rejection, and absence of hardcoded XAUUSDm constructor defaults.
Owner: aeterna-verifier
Tier: A
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from engine.models import InstrumentContext
from engine.runtime.loop_a import PIP_MULTIPLIER, FastTickLoopA
from engine.runtime.loop_b import AnalysisLoopB

BAR_TS = 1_700_000_100


def _context(
    *,
    instrument_id: str = "NAS100",
    venue_symbol: str = "USTECm",
    pip_size: float = 0.1,
    min_lot: float = 0.05,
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
        min_lot=min_lot,
        lot_step=0.01,
        pip_size=pip_size,
        config_hash=f"sha256:{instrument_id.lower()}_{venue_symbol.lower()}",
    )


def _loop_a_deps(
    bid: float, ask: float
) -> tuple[MagicMock, MagicMock, MagicMock, asyncio.Event]:
    """Build offline Loop A dependencies."""
    client = MagicMock()
    client.mt5.symbol_info_tick.return_value = SimpleNamespace(
        bid=bid, ask=ask, time=BAR_TS
    )
    state_machine = MagicMock()
    state_machine.baseline = 0.0
    state_machine.z_score = 0.0
    state_machine.state = "NORMAL"
    db = MagicMock()
    db.get_system_state.return_value = SimpleNamespace(
        active_positions_count=0,
        equity_usd=0.0,
        daily_pnl_usd=0.0,
        trades_today_count=0,
        last_news_event=None,
    )
    return client, state_machine, db, asyncio.Event()


def _loop_b_deps() -> tuple[MagicMock, MagicMock, MagicMock, MagicMock, MagicMock]:
    """Build offline Loop B dependencies."""
    return MagicMock(), MagicMock(), MagicMock(), MagicMock(), MagicMock()


@pytest.mark.asyncio
async def test_loop_a_context_resolves_symbol_and_spread() -> None:
    """Loop A polls venue_symbol and derives spread pips from pip_size."""
    ctx = _context()
    client, state_machine, db, event = _loop_a_deps(26601.30, 26602.42)
    loop = FastTickLoopA(
        exness_client=client,
        state_machine=state_machine,
        db_manager=db,
        m15_event=event,
        instrument=ctx,
    )

    assert loop.instrument == ctx
    assert loop.symbol == "USTECm"
    assert loop.pip_multiplier == pytest.approx(10.0)

    await loop._poll_and_guard()

    client.mt5.symbol_info_tick.assert_called_once_with("USTECm")
    kwargs = state_machine.update.call_args.kwargs
    assert kwargs["current_spread_pips"] == pytest.approx(11.2)


@pytest.mark.asyncio
async def test_loop_a_legacy_symbol_keeps_pip_multiplier() -> None:
    """Legacy symbol-only path remains compatible with PIP_MULTIPLIER."""
    client, state_machine, db, event = _loop_a_deps(2750.0, 2750.3)
    loop = FastTickLoopA(
        exness_client=client,
        state_machine=state_machine,
        db_manager=db,
        m15_event=event,
        symbol="LEGACY_GOLD",
    )

    assert loop.instrument is None
    assert loop.symbol == "LEGACY_GOLD"
    assert loop.pip_multiplier == PIP_MULTIPLIER

    await loop._poll_and_guard()
    kwargs = state_machine.update.call_args.kwargs
    assert kwargs["current_spread_pips"] == pytest.approx(3.0)


def test_loop_b_context_resolves_symbol() -> None:
    """Loop B derives journal identity from InstrumentContext."""
    ctx = _context()
    client, kronos, evaluator, state_machine, db = _loop_b_deps()
    loop = AnalysisLoopB(
        exness_client=client,
        kronos_engine=kronos,
        strategy_evaluator=evaluator,
        state_machine=state_machine,
        db_manager=db,
        instrument=ctx,
    )

    assert loop.instrument == ctx
    assert loop.symbol == "USTECm"


def test_instrument_precedes_legacy_symbol() -> None:
    """InstrumentContext wins if both identity sources are supplied."""
    ctx = _context()
    client_a, sm_a, db_a, event = _loop_a_deps(1.1000, 1.1003)
    client_b, kronos, evaluator, sm_b, db_b = _loop_b_deps()

    loop_a = FastTickLoopA(
        exness_client=client_a,
        state_machine=sm_a,
        db_manager=db_a,
        m15_event=event,
        symbol="IGNORED_SYMBOL",
        instrument=ctx,
    )
    loop_b = AnalysisLoopB(
        exness_client=client_b,
        kronos_engine=kronos,
        strategy_evaluator=evaluator,
        state_machine=sm_b,
        db_manager=db_b,
        symbol="IGNORED_SYMBOL",
        instrument=ctx,
    )

    assert loop_a.symbol == "USTECm"
    assert loop_a.pip_multiplier == pytest.approx(10.0)
    assert loop_b.symbol == "USTECm"


def test_identity_source_required() -> None:
    """Constructors fail closed when identity is missing or blank."""
    client_a, sm_a, db_a, event = _loop_a_deps(1.0, 1.1)
    client_b, kronos, evaluator, sm_b, db_b = _loop_b_deps()

    with pytest.raises(ValueError, match="instrument or symbol"):
        FastTickLoopA(
            exness_client=client_a,
            state_machine=sm_a,
            db_manager=db_a,
            m15_event=event,
        )
    with pytest.raises(ValueError, match="instrument or symbol"):
        AnalysisLoopB(
            exness_client=client_b,
            kronos_engine=kronos,
            strategy_evaluator=evaluator,
            state_machine=sm_b,
            db_manager=db_b,
        )
    with pytest.raises(ValueError, match="instrument or symbol"):
        FastTickLoopA(
            exness_client=client_a,
            state_machine=sm_a,
            db_manager=db_a,
            m15_event=event,
            symbol="   ",
        )


def test_no_default_symbol_in_constructors() -> None:
    """Neither constructor defaults identity to XAUUSDm."""
    sig_a = inspect.signature(FastTickLoopA.__init__).parameters
    sig_b = inspect.signature(AnalysisLoopB.__init__).parameters

    assert sig_a["symbol"].default is None
    assert sig_a["instrument"].default is None
    assert sig_b["symbol"].default is None
    assert sig_b["instrument"].default is None
