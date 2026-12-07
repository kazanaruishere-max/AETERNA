"""Unit tests for Fast-Tick Loop A.

Validates REQ-ARCH-007 (2s non-blocking tick cadence), REQ-RSK-001
(spread spike forces PAUSED within one cycle), and REQ-RUNTIME-002
(M15 bar-close event signalling), plus graceful MT5 failure handling.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from engine.ingestion.python.exness_client import ExnessClient
from engine.models import InstrumentContext
from engine.runtime.loop_a import M15_SECONDS, FastTickLoopA
from engine.shared.db.database import DatabaseManager
from engine.state_machine.news_filter import NewsCalendarFilter
from engine.state_machine.spread_filter import SpreadFilter
from engine.state_machine.state_machine import NewsStateMachine

# 1_700_000_800 falls inside the M15 bar starting at 1_700_000_100;
# 1_700_001_000 is the exact start of the next M15 bar.
BAR_ONE_TS = 1_700_000_800
BAR_TWO_TS = 1_700_001_000


DEFAULT_VENUE_ID = "exness_standard_mt5_local"
DEFAULT_SYMBOL = "XAUUSDm"


def _tick(bid: float, ask: float, ts: int) -> SimpleNamespace:
    """Build a minimal MT5 tick stand-in."""
    return SimpleNamespace(bid=bid, ask=ask, time=ts)


def _tick_source(*responses: Any) -> Callable[[str], Any]:
    """Return a symbol_info_tick stub yielding responses, then None forever."""
    remaining = list(responses)

    def _next_tick(_symbol: str) -> Any:
        if not remaining:
            return None
        response = remaining.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    return _next_tick


def _build_engine(
    tmp_path: Path,
    *responses: Any,
    warmup_spread: float | None = None,
) -> tuple[FastTickLoopA, DatabaseManager, NewsStateMachine, asyncio.Event]:
    """Wire Loop A against mocked MT5, real state machine, and temp SQLite."""
    mock_mt5 = MagicMock()
    mock_mt5.symbol_info_tick.side_effect = _tick_source(*responses)

    client = ExnessClient(symbol="XAUUSDm")
    client.mt5 = mock_mt5

    db_manager = DatabaseManager(db_path=tmp_path / "loop_a.db")
    db_manager.init_db()

    spread_filter = SpreadFilter(warmup_reads=30)
    if warmup_spread is not None:
        for _ in range(30):
            spread_filter.update(warmup_spread)

    state_machine = NewsStateMachine(
        spread_filter=spread_filter,
        news_filter=NewsCalendarFilter(),
        db_manager=db_manager,
    )
    m15_event = asyncio.Event()
    loop_a = FastTickLoopA(
        exness_client=client,
        state_machine=state_machine,
        db_manager=db_manager,
        m15_event=m15_event,
        symbol=DEFAULT_SYMBOL,
        poll_interval_seconds=0.01,
    )
    return loop_a, db_manager, state_machine, m15_event


def _make_context(
    instrument_id: str,
    venue_symbol: str,
    pip_size: float,
) -> InstrumentContext:
    """Build an explicit InstrumentContext for shared-DB isolation tests."""
    return InstrumentContext(
        instrument_id=instrument_id,
        venue_id=DEFAULT_VENUE_ID,
        venue_symbol=venue_symbol,
        display_name=instrument_id,
        strategy_id="volatility_breakout_v1",
        contract_size=100.0,
        tick_size=0.01,
        tick_value=1.0,
        min_lot=0.01,
        lot_step=0.01,
        pip_size=pip_size,
        config_hash=f"sha256:{instrument_id.lower()}",
    )


def _build_context_loop(
    db_manager: DatabaseManager,
    instrument: InstrumentContext,
    *responses: Any,
    warmup_spread: float | None = None,
) -> FastTickLoopA:
    """Wire a Loop A instance for a specific InstrumentContext on a shared DB."""
    mock_mt5 = MagicMock()
    mock_mt5.symbol_info_tick.side_effect = _tick_source(*responses)
    client = ExnessClient(symbol=instrument.venue_symbol)
    client.mt5 = mock_mt5
    spread_filter = SpreadFilter(warmup_reads=30)
    if warmup_spread is not None:
        for _ in range(30):
            spread_filter.update(warmup_spread)
    state_machine = NewsStateMachine(
        spread_filter=spread_filter,
        news_filter=NewsCalendarFilter(),
        db_manager=db_manager,
    )
    return FastTickLoopA(
        exness_client=client,
        state_machine=state_machine,
        db_manager=db_manager,
        m15_event=asyncio.Event(),
        poll_interval_seconds=0.01,
        instrument=instrument,
    )


async def _run_until(
    loop_a: FastTickLoopA,
    predicate: Callable[[], bool],
) -> None:
    """Run Loop A until predicate holds, then stop and await task completion."""

    async def _poll() -> None:
        while not predicate():
            await asyncio.sleep(0.005)

    stop_event = asyncio.Event()
    task = asyncio.create_task(loop_a.run_forever(stop_event))
    try:
        await asyncio.wait_for(_poll(), timeout=2.0)
    finally:
        stop_event.set()
        await task


@pytest.mark.asyncio
async def test_loop_a_tick_cycle_updates_state_and_database(tmp_path: Path) -> None:
    """One tick bid=2750.0 ask=2750.3 yields 3.0 pips in SM and instrument_state."""
    loop_a, db_manager, state_machine, _ = _build_engine(
        tmp_path, _tick(2750.0, 2750.3, BAR_ONE_TS)
    )

    await _run_until(
        loop_a,
        lambda: (
            db_manager.get_instrument_state(DEFAULT_SYMBOL, DEFAULT_VENUE_ID)
            is not None
        ),
    )

    record = db_manager.get_instrument_state(DEFAULT_SYMBOL, DEFAULT_VENUE_ID)
    assert record is not None
    assert record.instrument_id == DEFAULT_SYMBOL
    assert record.venue_id == DEFAULT_VENUE_ID
    assert record.current_spread == 3.0
    assert state_machine.current_spread == 3.0
    assert record.spread_baseline == 3.0
    assert record.state == state_machine.state == "NORMAL"
    sys_record = db_manager.get_system_state()
    assert sys_record is not None
    assert sys_record.state == "NORMAL"
    assert sys_record.current_spread == 0.0
    assert sys_record.spread_baseline == 0.0
    assert sys_record.spread_z_score == 0.0


@pytest.mark.asyncio
async def test_loop_a_detects_m15_bar_close_and_sets_event(tmp_path: Path) -> None:
    """m15_event stays clear on the first bar and fires on the next bar."""
    loop_a, db_manager, _, m15_event = _build_engine(
        tmp_path, _tick(2750.0, 2750.1, BAR_ONE_TS)
    )

    await _run_until(loop_a, lambda: loop_a.last_bar_m15_ts is not None)

    assert loop_a.last_bar_m15_ts == (BAR_ONE_TS // M15_SECONDS) * M15_SECONDS
    assert not m15_event.is_set()

    loop_a.exness_client.mt5.symbol_info_tick.side_effect = _tick_source(
        _tick(2750.0, 2750.1, BAR_TWO_TS)
    )
    await _run_until(loop_a, m15_event.is_set)

    assert m15_event.is_set()
    assert loop_a.last_bar_m15_ts == BAR_TWO_TS
    assert db_manager.get_instrument_state(DEFAULT_SYMBOL, DEFAULT_VENUE_ID) is not None
    assert db_manager.get_system_state() is not None


@pytest.mark.asyncio
async def test_loop_a_spread_spike_forces_paused_state(tmp_path: Path) -> None:
    """An extreme spread tick (Z >= 3.0) flips instrument_state to PAUSED."""
    loop_a, db_manager, state_machine, _ = _build_engine(
        tmp_path, _tick(2750.0, 2750.9, BAR_ONE_TS), warmup_spread=1.0
    )

    await _run_until(
        loop_a,
        lambda: (
            db_manager.get_instrument_state(DEFAULT_SYMBOL, DEFAULT_VENUE_ID)
            is not None
        ),
    )

    assert state_machine.z_score is not None
    assert state_machine.z_score >= 3.0
    assert state_machine.state == "PAUSED"
    record = db_manager.get_instrument_state(DEFAULT_SYMBOL, DEFAULT_VENUE_ID)
    assert record is not None
    assert record.state == "PAUSED"
    assert record.current_spread == 9.0
    assert record.spread_z_score == state_machine.z_score
    sys_record = db_manager.get_system_state()
    assert sys_record is not None
    assert sys_record.state == "NORMAL"
    assert sys_record.current_spread == 0.0
    assert sys_record.spread_baseline == 0.0
    assert sys_record.spread_z_score == 0.0


@pytest.mark.asyncio
async def test_loop_a_graceful_on_mt5_timeout_or_disconnect(tmp_path: Path) -> None:
    """None tick and TimeoutError are logged and skipped; the next beat survives."""
    loop_a, db_manager, _, _ = _build_engine(
        tmp_path,
        None,
        TimeoutError("symbol_info_tick timeout"),
        _tick(2750.0, 2750.2, BAR_ONE_TS),
    )

    await _run_until(
        loop_a,
        lambda: (
            db_manager.get_instrument_state(DEFAULT_SYMBOL, DEFAULT_VENUE_ID)
            is not None
        ),
    )

    record = db_manager.get_instrument_state(DEFAULT_SYMBOL, DEFAULT_VENUE_ID)
    assert record is not None
    assert record.current_spread == 2.0
    assert loop_a.exness_client.mt5.symbol_info_tick.call_count >= 3
    sys_record = db_manager.get_system_state()
    assert sys_record is not None
    assert sys_record.current_spread == 0.0


@pytest.mark.asyncio
async def test_loop_a_two_context_shared_db_isolation(tmp_path: Path) -> None:
    """XAUUSD PAUSED tick does not contaminate EURUSD NORMAL instrument_state."""
    db_manager = DatabaseManager(db_path=tmp_path / "shared_loop_a.db")
    db_manager.init_db()
    xau_ctx = _make_context("XAUUSD", "XAUUSDm", pip_size=0.1)
    eur_ctx = _make_context("EURUSD", "EURUSDm", pip_size=0.0001)

    eur_loop = _build_context_loop(
        db_manager, eur_ctx, _tick(1.1000, 1.1001, BAR_ONE_TS)
    )
    await _run_until(
        eur_loop,
        lambda: db_manager.get_instrument_state("EURUSD", DEFAULT_VENUE_ID) is not None,
    )

    xau_loop = _build_context_loop(
        db_manager, xau_ctx, _tick(2750.0, 2750.9, BAR_ONE_TS), warmup_spread=1.0
    )
    await _run_until(
        xau_loop,
        lambda: db_manager.get_instrument_state("XAUUSD", DEFAULT_VENUE_ID) is not None,
    )

    eur_record = db_manager.get_instrument_state("EURUSD", DEFAULT_VENUE_ID)
    xau_record = db_manager.get_instrument_state("XAUUSD", DEFAULT_VENUE_ID)
    assert eur_record is not None
    assert xau_record is not None
    assert eur_record.state == "NORMAL"
    assert eur_record.current_spread == 1.0
    assert xau_record.state == "PAUSED"
    assert xau_record.current_spread == 9.0
    sys_record = db_manager.get_system_state()
    assert sys_record is not None
    assert sys_record.state == "NORMAL"
    assert sys_record.current_spread == 0.0
    assert sys_record.spread_baseline == 0.0
    assert sys_record.spread_z_score == 0.0
    with db_manager.get_connection() as conn:
        row_count = conn.execute("SELECT COUNT(*) FROM instrument_state").fetchone()[0]
    assert row_count == 2
