"""Unit & integration tests for Task Packet #4: PositionManager multi-asset fixes, ExecutionPipeline auto-record, Telegram 2-tier, and MQL5 EA sync."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from engine.execution.broker_bridge import OrderExecutionResult
from engine.execution.pipeline import ExecutionCandidate, ExecutionPipeline
from engine.execution.position_manager import PositionManager, PositionState
from engine.risk_gate.adapter_contract import AdapterContract
from engine.risk_gate.universal_sizer import LedgerSnapshot
from engine.runtime.dashboard import CopyTradeSignalCard, PremiumCopyTradePublisher
from engine.shared.db.database import DatabaseManager


def _make_adapter() -> AdapterContract:
    return AdapterContract(
        instrument_id="XAUUSD",
        venue_symbol="XAUUSDm",
        contract_size=Decimal(100),
        tick_size=Decimal("0.01"),
        tick_value=Decimal(1),
        min_lot=Decimal("0.01"),
        lot_step=Decimal("0.01"),
        max_lot=Decimal(100),
        session_verified=True,
        cost_model_complete=True,
    )


def _make_ledger() -> LedgerSnapshot:
    return LedgerSnapshot(
        equity_usd=Decimal(50000),
        day_open_equity_usd=Decimal(50000),
        realized_loss_usd_today=Decimal(0),
        active_positions=0,
        trades_today=0,
    )


def _make_candidate() -> ExecutionCandidate:
    return ExecutionCandidate(
        signal_id="SIG-001",
        symbol="XAUUSDm",
        direction="BUY",
        entry_price=2600.0,
        sl_price=2590.0,
        tp_price=2625.0,
        strategy_id="xauusd_h4_donchian20_bo_2_5r",
        regime_detected="TRENDING_BULLISH",
        confidence_score=75.0,
        hypothesis="H4 Donchian breakout",
        spread_at_entry=0.34,
    )


def test_position_manager_eurusd_be_offset_and_h4_time_invalidation() -> None:
    bridge = MagicMock()
    pm_eur = PositionManager(
        bridge=bridge,
        price_digits=5,
        min_lot=0.01,
        lot_step=0.01,
        pip_size=0.0001,
        time_invalidation_bars=0,  # H4 Swing: disabled
    )
    pos = PositionState(
        ticket=101,
        position_identifier=101,
        symbol="EURUSDm",
        direction="BUY",
        open_price=1.08500,
        current_lot=0.80,
        initial_sl=1.08200,
        current_sl=1.08200,
        tp=1.09200,
        initial_r_pts=0.00300,
        spread_at_entry_usd=0.00005,
        elapsed_bars_m15=120,
    )
    be_sl = pm_eur.calculate_break_even_sl(pos)
    # 0.00005 + 2*0.0001 = 0.00025 (2.5 pips, NOT 0.20 = 2000 pips!)
    assert be_sl == pytest.approx(1.08525)
    assert pm_eur.is_position_time_invalidated(pos) is False
    assert PositionManager.is_time_invalidated(8, max_bars=8) is True


def test_execution_pipeline_signal_only_watchdog_gate_and_sqlite_autorecord(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(str(tmp_path / "exec.db"))
    db.init_db()
    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO model_registry (
                model_version, training_date_utc, data_range,
                hyperparameters, backtest_metrics, status
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "deterministic-quant-v1",
                "2026-12-16T00:00:00Z",
                "2020-2026",
                "{}",
                "{}",
                "active",
            ),
        )

    bridge = MagicMock()
    pm = PositionManager(bridge=bridge)
    cand = _make_candidate()
    ledger = _make_ledger()

    # 1. Fail-closed in SIGNAL_ONLY mode
    pipe_off = ExecutionPipeline(
        adapter=_make_adapter(),
        bridge=bridge,
        position_manager=pm,
        db_manager=db,
        execution_enabled=False,
    )
    out_off = pipe_off.execute_candidate(cand, ledger)
    assert out_off.executed is False
    assert out_off.reason == "signal_only_mode"
    bridge.send_market_order.assert_not_called()

    # 2. Watchdog rejection blocks execution
    pipe_wd_block = ExecutionPipeline(
        adapter=_make_adapter(),
        bridge=bridge,
        position_manager=pm,
        db_manager=db,
        execution_enabled=True,
        watchdog_validator=lambda _p: {
            "allowed": False,
            "reason": "daily_loss_exceeded",
        },
    )
    out_wd = pipe_wd_block.execute_candidate(cand, ledger)
    assert out_wd.executed is False
    assert out_wd.reason == "watchdog_rejected:daily_loss_exceeded"
    bridge.send_market_order.assert_not_called()

    # 3. Valid execution tracks position and auto-records to SQLite trades
    bridge.send_market_order.return_value = OrderExecutionResult(
        success=True,
        order_ticket=777001,
        executed_price=2600.1,
        sl_price=2590.0,
        tp_price=2625.0,
    )
    pipe_on = ExecutionPipeline(
        adapter=_make_adapter(),
        bridge=bridge,
        position_manager=pm,
        db_manager=db,
        execution_enabled=True,
        watchdog_validator=lambda _p: {"allowed": True, "reason": "ok"},
    )
    out_ok = pipe_on.execute_candidate(cand, ledger)
    assert out_ok.executed is True
    assert out_ok.ticket == 777001
    assert out_ok.trade_id == "MT5-777001"
    assert len(pm.get_active_positions()) == 1
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT trade_id, pair, direction, lot_size FROM trades WHERE trade_id='MT5-777001'"
        ).fetchone()
        assert row is not None
        assert row["pair"] == "XAUUSDm"
        assert row["direction"] == "LONG"


def test_premium_copytrade_publisher_tos_and_gating() -> None:
    sent: list[dict[str, Any]] = []

    class _Client:
        def send(self, payload: dict[str, Any]) -> bool:
            sent.append(payload)
            return True

        def send_photo(self, chat_id: int, photo: bytes, caption: str) -> bool:
            return True

    card = CopyTradeSignalCard(
        symbol="XAUUSDm",
        direction="BUY",
        entry_price=2600.0,
        stop_loss=2590.0,
        take_profit=2625.0,
        rr_ratio=2.5,
        strategy_id="xauusd_h4_donchian20_bo_2_5r",
        regime="TRENDING_BULLISH",
        timestamp_utc="2026-12-16T12:00:00Z",
    )
    pub_off = PremiumCopyTradePublisher(
        client=_Client(), premium_chat_id=12345, copytrade_enabled=False
    )
    assert pub_off.publish(card) is False
    assert sent == []

    pub_on = PremiumCopyTradePublisher(
        client=_Client(), premium_chat_id=12345, copytrade_enabled=True
    )
    assert pub_on.publish(card) is True
    assert len(sent) == 1
    assert "ToS:" in sent[0]["text"]
    assert "PREMIUM COPY-TRADE" in sent[0]["text"]


def test_mql5_dual_track_ea_headers_synced() -> None:
    cal = Path("ea/AeternaEA/Include/CalendarFilter.mqh").read_text(encoding="utf-8")
    inv = Path("ea/AeternaEA/Include/Invariants.mqh").read_text(encoding="utf-8")
    pub_ea = Path("ea/AeternaEA/AeternaEA.mq5").read_text(encoding="utf-8")
    int_ea = Path("ea/AeternaInternalEA/AeternaInternalEA.mq5").read_text(
        encoding="utf-8"
    )
    assert "IsInThe5ersNewsWindow" in cal
    assert "LoadFromMql5Calendar" in cal
    assert "THE5ERS_NEWS_BUFFER_SEC" in inv
    assert "TIME_INVALIDATION_H4_BARS" in inv
    assert "LoadFromMql5Calendar" in pub_ea
    assert "IsInThe5ersNewsWindow" in pub_ea
    assert "aeterna_signal_queue.json" in int_ea
    assert "IsInThe5ersNewsWindow" in int_ea


@pytest.mark.asyncio
async def test_record_close_and_runtime_service_downstream_wiring(
    tmp_path: Path,
) -> None:
    from engine.models import SignalObservationRecord
    from engine.runtime.runtime_service import RuntimeService

    db = DatabaseManager(str(tmp_path / "exec_close.db"))
    db.init_db()
    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO model_registry (
                model_version, training_date_utc, data_range,
                hyperparameters, backtest_metrics, status
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "deterministic-quant-v1",
                "2026-12-16T00:00:00Z",
                "2020-2026",
                "{}",
                "{}",
                "active",
            ),
        )

    bridge = MagicMock()
    bridge.send_market_order.return_value = OrderExecutionResult(
        success=True,
        order_ticket=888001,
        executed_price=2600.0,
        sl_price=2590.0,
        tp_price=2625.0,
    )
    pm = PositionManager(bridge=bridge)
    pipe = ExecutionPipeline(
        adapter=_make_adapter(),
        bridge=bridge,
        position_manager=pm,
        db_manager=db,
        execution_enabled=True,
        watchdog_validator=lambda _p: {"allowed": True, "reason": "ok"},
    )
    prem_msgs: list[dict[str, Any]] = []

    class _PremClient:
        def send(self, payload: dict[str, Any]) -> bool:
            prem_msgs.append(payload)
            return True

        def send_photo(self, chat_id: int, photo: bytes, caption: str) -> bool:
            return True

    prem_pub = PremiumCopyTradePublisher(
        client=_PremClient(), premium_chat_id=999, copytrade_enabled=True
    )
    dash = MagicMock()
    dash.publish.return_value = True

    obs = SignalObservationRecord(
        signal_id="SIG-RS-001",
        symbol="XAUUSDm",
        bar_ts=1_700_000_000,
        strategy_id="xauusd_h4_donchian20_bo_2_5r",
        order_type="BUY",
        state="OPEN",
        entry_px=2600.0,
        sl_px=2590.0,
        tp_px=2625.0,
        lot_virtual=0.01,
    )
    db.insert_signal_observation(obs)

    from types import SimpleNamespace

    svc = RuntimeService(
        loop_a=MagicMock(),
        loop_b=MagicMock(
            state_machine=SimpleNamespace(
                state="NORMAL", z_score=0.0, z_threshold_pause=3.0
            )
        ),
        virtual_tracker=MagicMock(),
        dashboard=dash,
        db_manager=db,
        symbol="XAUUSDm",
        execution_enabled=True,
        execution_pipeline=pipe,
        premium_publisher=prem_pub,
        ledger_provider=_make_ledger,
        spread_provider=lambda: 0.34,
        confidence_provider=lambda _sig_id: 0.80,
    )
    await svc._poll_and_publish_once()  # pyright: ignore[reportPrivateUsage]
    assert len(prem_msgs) == 1
    assert "PREMIUM COPY-TRADE" in prem_msgs[0]["text"]
    assert len(pm.get_active_positions()) == 1

    closed = pipe.recorder.record_close(
        trade_id="MT5-888001",
        exit_price=2625.0,
        pnl_usd=625.0,
        pnl_pips=250.0,
        exit_reason="tp_hit",
    )
    assert closed is True
    assert (
        pipe.recorder.record_close(
            trade_id="MT5-888001",
            exit_price=2625.0,
            pnl_usd=625.0,
            pnl_pips=250.0,
            exit_reason="tp_hit",
        )
        is False
    )
