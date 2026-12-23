"""Unit tests for WP-7: Local Non-VPS Reconnect Resilience."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from engine.execution.broker_bridge import ExnessBrokerBridge, PartialCloseResult
from engine.execution.position_manager import (
    DEFAULT_AETERNA_MAGIC_NUMBER,
    PositionManager,
    PositionState,
)
from engine.ingestion.python.exness_client import ExnessClient
from engine.main import connect_with_backoff
from engine.models import BarCursorRecord, TradeRecord
from engine.runtime.bootstrap import ReplayGatedLoopB
from engine.runtime.loop_b import M15_SECONDS, MAX_LAPTOP_GAP_SECONDS, AnalysisLoopB
from engine.runtime.restart_replay import (
    RestartReplayConfig,
    RestartReplayEngine,
    compute_config_hash,
    compute_current_closed_bar,
)
from engine.runtime.runtime_service import RuntimeService
from engine.shared.db.database import DatabaseManager


def _seed_model(db_mgr: DatabaseManager) -> None:
    with db_mgr.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO model_registry (
                model_version, training_date_utc, data_range,
                hyperparameters, backtest_metrics, deployed_at_utc, status
            ) VALUES (
                'deterministic_quant_v1', '2026-12-23T00:00:00Z',
                '2015-2026', '{}', '{}', '2026-12-23T00:00:00Z', 'active'
            )
            """
        )


def test_backoff_delay_is_capped_exponential() -> None:
    """Verify capped exponential backoff progression without overflow."""
    assert (
        ExnessClient.compute_backoff_delay(0, base_seconds=2.0, max_seconds=60.0) == 2.0
    )
    assert (
        ExnessClient.compute_backoff_delay(1, base_seconds=2.0, max_seconds=60.0) == 4.0
    )
    assert (
        ExnessClient.compute_backoff_delay(2, base_seconds=2.0, max_seconds=60.0) == 8.0
    )
    assert (
        ExnessClient.compute_backoff_delay(5, base_seconds=2.0, max_seconds=60.0)
        == 60.0
    )
    assert (
        ExnessClient.compute_backoff_delay(50, base_seconds=2.0, max_seconds=60.0)
        == 60.0
    )


def test_connect_with_backoff_reselects_symbols_and_alerts() -> None:
    """Boot while MT5 offline -> backoff retries -> reconnect -> symbol_select -> alerts."""
    selected: list[tuple[str, bool]] = []
    attempts = {"count": 0}

    class FakeMT5:
        @staticmethod
        def symbol_select(sym: str, enable: bool) -> bool:
            selected.append((sym, enable))
            return True

    fake_exness = ExnessClient(symbol="XAUUSD")
    fake_exness.mt5 = FakeMT5()

    def _connect() -> bool:
        attempts["count"] += 1
        if attempts["count"] < 3:
            fake_exness.connected = False
            return False
        fake_exness.connected = True
        return True

    fake_exness.connect = _connect  # type: ignore[method-assign]

    sent_alerts: list[str] = []

    def _record_send(payload: dict[str, Any]) -> bool:
        sent_alerts.append(str(payload.get("text", "")))
        return True

    fake_bot = MagicMock()
    fake_bot.send.side_effect = _record_send

    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    stop_event = asyncio.Event()
    ok = asyncio.run(
        connect_with_backoff(
            fake_exness,
            stop_event=stop_event,
            bot=fake_bot,
            admin_chat_id=123456,
            active_symbols=("XAUUSD", "NAS100"),
            base_delay=2.0,
            max_delay=10.0,
            sleep_fn=_fake_sleep,
        )
    )

    assert ok is True
    assert attempts["count"] == 3
    assert sleeps == [2.0, 4.0]
    assert selected == [("XAUUSD", True), ("NAS100", True)]
    assert len(sent_alerts) == 2
    assert "DISCONNECTED" in sent_alerts[0]
    assert "RECONNECTED" in sent_alerts[1]


def test_startup_sync_runs_immediately_and_filters_magic_number(
    tmp_path: Path,
) -> None:
    """sync_open_positions runs immediately on startup and ignores foreign magic numbers."""
    db_mgr = DatabaseManager(str(tmp_path / "wp7_magic.db"))
    db_mgr.init_db()
    _seed_model(db_mgr)

    db_mgr.insert_trade(
        TradeRecord(
            trade_id="MT5-50001",
            timestamp_entry_utc="2026-12-23T08:00:00Z",
            pair="XAUUSD",
            direction="LONG",
            data_tag="forward_test",
            state_machine_state="NORMAL",
            regime_detected="BULLISH_TRENDING",
            strategy_selected="xauusd_h4_donchian16_be_trail_v1",
            confidence_score=85.0,
            hypothesis="wp7 magic test",
            entry_price=2750.0,
            sl=2750.5,
            initial_sl=2740.0,
            tp=2780.0,
            lot_size=0.04,
            partial_closed=0,
            spread_at_entry=0.25,
            model_version_id="deterministic_quant_v1",
        )
    )

    positions = [
        SimpleNamespace(
            ticket=50001,
            identifier=50001,
            symbol="XAUUSD",
            type=0,
            price_open=2750.0,
            volume=0.04,
            sl=2750.5,
            tp=2780.0,
            magic=DEFAULT_AETERNA_MAGIC_NUMBER,
            time=1_700_000_000,
        ),
        SimpleNamespace(
            ticket=99991,
            identifier=99991,
            symbol="XAUUSD",
            type=0,
            price_open=2745.0,
            volume=0.10,
            sl=2735.0,
            tp=2790.0,
            magic=0,  # Manual trade — must be ignored
            time=1_700_000_000,
        ),
        SimpleNamespace(
            ticket=99992,
            identifier=99992,
            symbol="XAUUSD",
            type=1,
            price_open=2760.0,
            volume=0.20,
            sl=2770.0,
            tp=2720.0,
            magic=777777,  # Foreign EA — must be ignored
            time=1_700_000_000,
        ),
    ]

    def _positions_get(symbol: str | None = None) -> list[Any]:
        del symbol
        return positions

    fake_mt5 = SimpleNamespace(positions_get=_positions_get)
    fake_client = SimpleNamespace(mt5=fake_mt5, lock=None)
    mock_bridge = MagicMock(spec=ExnessBrokerBridge)
    mock_bridge.client = fake_client

    pm = PositionManager(
        bridge=mock_bridge,
        exit_mode="BE_TRAIL_1_5",
        db_manager=db_mgr,
    )
    svc = RuntimeService(
        loop_a=SimpleNamespace(exness_client=fake_client),
        loop_b=SimpleNamespace(),
        virtual_tracker=SimpleNamespace(),
        dashboard=MagicMock(),
        db_manager=db_mgr,
        symbol="XAUUSD",
        position_manager=pm,
        execution_enabled=True,
    )

    async def _run_briefly() -> None:
        stop_event = asyncio.Event()
        m15_event = asyncio.Event()
        task = asyncio.create_task(
            svc._run_position_manager(m15_event, stop_event)  # pyright: ignore[reportPrivateUsage]
        )
        await asyncio.sleep(0.05)
        stop_event.set()
        await task

    # Never sets m15_event — sync MUST happen immediately at startup
    asyncio.run(_run_briefly())

    active = pm.get_active_positions()
    assert len(active) == 1
    assert active[0].ticket == 50001
    assert active[0].initial_sl == 2740.0
    assert active[0].initial_r_pts == 10.0


def test_restart_restores_initial_sl_and_partial_closed_without_duplicate(
    tmp_path: Path,
) -> None:
    """Persist initial_sl & partial_closed to SQLite; restart skips duplicate partial close."""
    db_mgr = DatabaseManager(str(tmp_path / "wp7_persist.db"))
    db_mgr.init_db()
    # Calling init_db again must remain idempotent
    db_mgr.init_db()
    _seed_model(db_mgr)

    db_mgr.insert_trade(
        TradeRecord(
            trade_id="MT5-60001",
            timestamp_entry_utc="2026-12-23T08:00:00Z",
            pair="XAUUSD",
            direction="LONG",
            data_tag="forward_test",
            state_machine_state="NORMAL",
            regime_detected="BULLISH_TRENDING",
            strategy_selected="xauusd_h4_donchian16_be_trail_v1",
            confidence_score=85.0,
            hypothesis="wp7 persistence test",
            entry_price=2750.0,
            sl=2740.0,
            initial_sl=2740.0,
            tp=2780.0,
            lot_size=0.04,
            partial_closed=0,
            spread_at_entry=0.25,
            model_version_id="deterministic_quant_v1",
        )
    )

    mock_bridge = MagicMock(spec=ExnessBrokerBridge)
    mock_bridge.close_partial_position.return_value = PartialCloseResult(
        success=True,
        closed_ticket=60001,
        new_ticket=60002,
        closed_lot=0.02,
        remaining_lot=0.02,
        executed_price=2761.0,
    )

    pm_before = PositionManager(
        bridge=mock_bridge,
        exit_mode="LEGACY_PARTIAL",
        db_manager=db_mgr,
    )
    pos = PositionState(
        ticket=60001,
        position_identifier=60001,
        symbol="XAUUSD",
        direction="BUY",
        open_price=2750.0,
        current_lot=0.04,
        initial_sl=2740.0,
        current_sl=2750.5,
        tp=2780.0,
        initial_r_pts=10.0,
        spread_at_entry_usd=0.25,
        be_sl_modified=True,
        partial_closed=False,
    )
    pm_before._execute_partial_close(pos)  # pyright: ignore[reportPrivateUsage]

    row = db_mgr.get_trade_by_id("MT5-60001")
    assert row is not None
    assert row["initial_sl"] == 2740.0
    assert row["partial_closed"] == 1

    # Simulate restart with fresh PositionManager instance
    mock_bridge_after = MagicMock(spec=ExnessBrokerBridge)
    pm_after = PositionManager(
        bridge=mock_bridge_after,
        exit_mode="LEGACY_PARTIAL",
        db_manager=db_mgr,
    )
    mt5_pos = SimpleNamespace(
        ticket=60002,
        identifier=60001,
        symbol="XAUUSD",
        type=0,
        price_open=2750.0,
        volume=0.02,
        sl=2750.5,
        tp=2780.0,
        magic=DEFAULT_AETERNA_MAGIC_NUMBER,
        time=1_700_000_000,
    )
    rehydrated, _ = pm_after.sync_open_positions(
        [mt5_pos], db_manager=db_mgr, now_utc_ts=1_700_001_800
    )
    assert rehydrated == 1
    restored = pm_after.get_active_positions()[0]
    assert restored.initial_sl == 2740.0
    assert restored.initial_r_pts == 10.0
    assert restored.partial_closed is True

    # Evaluation must NOT trigger a second partial close
    pm_after.evaluate_trailing_and_scaleout(
        restored,
        current_tick=None,
        symbol_info=None,
    )
    mock_bridge_after.close_partial_position.assert_not_called()


def test_gap_too_large_warns_resets_cursor_and_does_not_block(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Gap >8h (sleep/weekend) warns and resets cursor without blocking Loop B or PM."""
    db_mgr = DatabaseManager(str(tmp_path / "wp7_gap.db"))
    db_mgr.init_db()
    now_utc = int(time.time())
    current_closed = compute_current_closed_bar(now_utc)
    stale_cursor_ts = current_closed - (MAX_LAPTOP_GAP_SECONDS + 4 * M15_SECONDS)
    cfg_hash = compute_config_hash()

    db_mgr.advance_bar_cursor_with_config_hash(
        symbol="XAUUSD",
        timeframe="M15",
        last_closed_bar_ts=stale_cursor_ts,
        config_hash=cfg_hash,
    )

    strategy = MagicMock()
    strategy.evaluate_signals.return_value = []

    def _empty_candles(*_args: Any) -> list[Any]:
        return []

    def _infer_regime(*_args: Any) -> Any:
        return None

    def _validate_window(*_args: Any) -> bool:
        return True

    fake_kronos: Any = SimpleNamespace(
        model_id="test",
        infer_regime=_infer_regime,
        validate_context_window=_validate_window,
    )
    engine = RestartReplayEngine(
        exness_client=SimpleNamespace(lock=None, fetch_recent_candles=_empty_candles),
        db_manager=db_mgr,
        kronos_engine=fake_kronos,
        strategy_evaluator=strategy,
        config=RestartReplayConfig(replay_mode="auto", max_bars=32),
        symbol="XAUUSD",
    )

    with caplog.at_level(logging.WARNING):
        summary = engine.run_recovery(now_utc=now_utc)

    assert summary.status == "GAP_TOO_LARGE"
    assert summary.replayed_count == 0
    assert summary.observations_created == 0
    assert any("GAP_TOO_LARGE_RESET" in rec.message for rec in caplog.records)
    cursor = db_mgr.get_bar_cursor("XAUUSD", "M15")
    assert cursor is not None
    assert cursor.last_closed_bar_ts == current_closed
    strategy.evaluate_signals.assert_not_called()

    # ReplayGatedLoopB must NOT block or set stop_event on GAP_TOO_LARGE
    replay_gate = asyncio.Event()
    stop_event = asyncio.Event()
    fake_replay_engine = SimpleNamespace(
        run_recovery=lambda: summary,
    )
    loop_b = ReplayGatedLoopB(
        exness_client=MagicMock(),
        kronos_engine=MagicMock(),
        strategy_evaluator=strategy,
        state_machine=MagicMock(state="NORMAL"),
        db_manager=db_mgr,
        symbol="XAUUSD",
        replay_engine=fake_replay_engine,  # type: ignore[arg-type]
        replay_gate=replay_gate,
    )

    async def _run_loop_b() -> None:
        m15_event = asyncio.Event()
        task = asyncio.create_task(loop_b.run_forever(m15_event, stop_event))
        await asyncio.sleep(0.05)
        assert not stop_event.is_set()
        assert replay_gate.is_set()
        stop_event.set()
        await task

    asyncio.run(_run_loop_b())


def test_loop_b_runtime_gap_too_large_resets_cursor_without_stale_entry(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """In-process laptop sleep (>8h) resets cursor and skips stale bar evaluation."""
    db_mgr = DatabaseManager(str(tmp_path / "wp7_runtime_gap.db"))
    db_mgr.init_db()
    now_bar = (int(time.time()) // M15_SECONDS) * M15_SECONDS - M15_SECONDS
    old_cursor = now_bar - (MAX_LAPTOP_GAP_SECONDS + 2 * M15_SECONDS)
    db_mgr.advance_bar_cursor(
        BarCursorRecord(
            symbol="XAUUSD",
            timeframe="M15",
            last_closed_bar_ts=old_cursor,
            updated_at_ms=int(time.time() * 1000),
        )
    )

    loop_b = AnalysisLoopB(
        exness_client=MagicMock(),
        kronos_engine=MagicMock(),
        strategy_evaluator=MagicMock(),
        state_machine=MagicMock(state="NORMAL"),
        db_manager=db_mgr,
        symbol="XAUUSD",
        last_closed_bar_ts_provider=lambda: now_bar,
    )
    loop_b.run_once = AsyncMock(return_value=None)  # type: ignore[method-assign]

    async def _run() -> None:
        m15_event = asyncio.Event()
        stop_event = asyncio.Event()
        m15_event.set()
        task = asyncio.create_task(loop_b.run_forever(m15_event, stop_event))
        await asyncio.sleep(0.05)
        stop_event.set()
        await task

    with caplog.at_level(logging.WARNING):
        asyncio.run(_run())

    loop_b.run_once.assert_not_awaited()
    assert any("GAP_TOO_LARGE_RUNTIME" in rec.message for rec in caplog.records)
    updated = db_mgr.get_bar_cursor("XAUUSD", "M15")
    assert updated is not None
    assert updated.last_closed_bar_ts == now_bar
