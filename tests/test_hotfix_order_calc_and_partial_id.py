# pyright: reportPrivateUsage=false
"""Hotfix unit tests: fail-closed order_calc_profit preflight & broker-scoped partial trade_id."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from engine.execution.broker_bridge import ExnessBrokerBridge, OrderExecutionResult
from engine.execution.pipeline import ExecutionCandidate, ExecutionPipeline
from engine.execution.position_manager import PositionManager, PositionState
from engine.models import TradeRecord
from engine.risk_gate.adapter_contract import AdapterContract
from engine.risk_gate.universal_sizer import LedgerSnapshot
from engine.shared.db.database import DatabaseManager, format_trade_id


def _mk_db(tmp_path: Path) -> DatabaseManager:
    db = DatabaseManager(tmp_path / "hotfix.db")
    db.init_db()
    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO model_registry (
                model_version, training_date_utc, data_range, hyperparameters,
                backtest_metrics, status
            ) VALUES ('deterministic-quant-v1', '2026-12-23T00:00:00Z', '2020-2026', '{}', '{}', 'active')
            """
        )
    return db


def _mk_live_bridge(
    order_calc_return: float | None,
    symbol_info: SimpleNamespace,
) -> MagicMock:
    bridge = MagicMock(spec=ExnessBrokerBridge)

    class _FakeLock:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *_args: object) -> None:
            return None

    def _symbol_info(_sym: str) -> SimpleNamespace:
        return symbol_info

    def _order_calc_profit(*_args: object) -> float | None:
        return order_calc_return

    fake_mt5 = SimpleNamespace(
        ORDER_TYPE_BUY=0,
        ORDER_TYPE_SELL=1,
        symbol_info=_symbol_info,
        order_calc_profit=_order_calc_profit,
    )
    bridge.client = SimpleNamespace(connected=True, lock=_FakeLock(), mt5=fake_mt5)
    bridge.send_market_order.return_value = OrderExecutionResult(
        success=True,
        order_ticket=5555,
        executed_price=3580.0,
        sl_price=3574.0,
        tp_price=3598.0,
    )
    return bridge


def test_xauusd_fundingpips_tick_value_anomaly_blocks_15_lot_oversize(
    tmp_path: Path,
) -> None:
    """FundingPips-Trial XAUUSD (tv=0.01 vs MT5 -$600/lot on $6 SL) MUST block fail-closed."""
    db = _mk_db(tmp_path)
    xau_info = SimpleNamespace(
        name="XAUUSD",
        trade_contract_size=100.0,
        trade_tick_size=0.01,
        trade_tick_value=0.01,  # corrupted 100x-too-low broker metadata
        trade_tick_value_loss=0.01,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=50.0,
        point=0.01,
        digits=2,
    )
    bridge = _mk_live_bridge(order_calc_return=-600.0, symbol_info=xau_info)
    pm = PositionManager(bridge=bridge, db_manager=db)
    pipe = ExecutionPipeline(
        adapter=AdapterContract(
            instrument_id="XAUUSD",
            venue_symbol="XAUUSD",
            contract_size=Decimal(100),
            tick_size=Decimal("0.01"),
            tick_value=Decimal("0.01"),
            min_lot=Decimal("0.01"),
            lot_step=Decimal("0.01"),
            max_lot=Decimal(50),
            risk_cap_pct=Decimal("0.0018"),  # $90 risk on $50k equity
            session_verified=True,
            cost_model_complete=True,
        ),
        bridge=bridge,
        position_manager=pm,
        db_manager=db,
        execution_enabled=True,
        watchdog_validator=lambda _p: {"allowed": True},
        use_live_symbol_info=True,
    )
    assert pipe.verify_order_calc_profit is True

    cand = ExecutionCandidate(
        signal_id="SIG-XAU-OVERSIZE",
        symbol="XAUUSD",
        direction="BUY",
        entry_price=3580.0,
        sl_price=3574.0,  # $6.00 SL -> formula gives $6/lot (15.0 lot!), MT5 gives $600/lot
        tp_price=3598.0,
        strategy_id="xauusd_h4_donchian16_be_trail_v1",
        regime_detected="TRENDING",
        confidence_score=0.85,
        hypothesis="oversize guard test",
        spread_at_entry=0.33,
    )
    out = pipe.execute_candidate(
        cand,
        LedgerSnapshot(equity_usd=Decimal(50000), day_open_equity_usd=Decimal(50000)),
        news_state="NORMAL",
        spread_state="NORMAL",
    )
    assert out.executed is False
    assert out.lot_size == 0.0
    assert out.reason.startswith("order_calc_profit_deviation:")
    assert "99.0000pct" in out.reason
    bridge.send_market_order.assert_not_called()


def test_normal_ndx100_and_usdjpy_pass_order_calc_profit_preflight(
    tmp_path: Path,
) -> None:
    db = _mk_db(tmp_path)

    # 1. NDX100 exact parity (0.00% dev)
    ndx_info = SimpleNamespace(
        name="NDX100",
        trade_contract_size=20.0,
        trade_tick_size=0.01,
        trade_tick_value=0.20,
        trade_tick_value_loss=0.20,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=10.0,
        point=0.01,
        digits=2,
    )
    ndx_bridge = _mk_live_bridge(order_calc_return=-700.0, symbol_info=ndx_info)
    ndx_pipe = ExecutionPipeline(
        adapter=AdapterContract(
            instrument_id="NAS100",
            venue_symbol="NDX100",
            contract_size=Decimal(20),
            tick_size=Decimal("0.01"),
            tick_value=Decimal("0.20"),
            min_lot=Decimal("0.01"),
            lot_step=Decimal("0.01"),
            max_lot=Decimal(10),
            risk_cap_pct=Decimal("0.0012"),
            session_verified=True,
            cost_model_complete=True,
        ),
        bridge=ndx_bridge,
        position_manager=PositionManager(bridge=ndx_bridge, db_manager=db),
        db_manager=db,
        execution_enabled=True,
        watchdog_validator=lambda _p: {"allowed": True},
        use_live_symbol_info=True,
    )
    out_ndx = ndx_pipe.execute_candidate(
        ExecutionCandidate(
            signal_id="SIG-NDX-OK",
            symbol="NDX100",
            direction="BUY",
            entry_price=27624.0,
            sl_price=27589.0,  # 35 pts -> $700/lot
            tp_price=27711.5,
            strategy_id="nas100_h1_donchian20_ny_be_trail_v1",
            regime_detected="TRENDING",
            confidence_score=0.80,
            hypothesis="normal ndx",
            spread_at_entry=1.0,
        ),
        LedgerSnapshot(equity_usd=Decimal(50000), day_open_equity_usd=Decimal(50000)),
        news_state="NORMAL",
        spread_state="NORMAL",
    )
    assert out_ndx.executed is True
    assert out_ndx.lot_size == 0.08  # floor(60 / 700, 0.01)

    # 2. USDJPY < 0.01% dev passes cleanly
    jpy_info = SimpleNamespace(
        name="USDJPY",
        trade_contract_size=100000.0,
        trade_tick_size=0.001,
        trade_tick_value=0.617585,
        trade_tick_value_loss=0.617589,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=10.0,
        point=0.001,
        digits=3,
    )
    jpy_bridge = _mk_live_bridge(order_calc_return=-154.40, symbol_info=jpy_info)
    jpy_bridge.send_market_order.return_value = OrderExecutionResult(
        success=True,
        order_ticket=5556,
        executed_price=161.92,
        sl_price=161.67,
        tp_price=162.67,
    )
    jpy_pipe = ExecutionPipeline(
        adapter=AdapterContract(
            instrument_id="USDJPY",
            venue_symbol="USDJPY",
            contract_size=Decimal(100000),
            tick_size=Decimal("0.001"),
            tick_value=Decimal("0.617589"),
            min_lot=Decimal("0.01"),
            lot_step=Decimal("0.01"),
            max_lot=Decimal(10),
            risk_cap_pct=Decimal("0.0015"),
            session_verified=True,
            cost_model_complete=True,
        ),
        bridge=jpy_bridge,
        position_manager=PositionManager(bridge=jpy_bridge, db_manager=db),
        db_manager=db,
        execution_enabled=True,
        watchdog_validator=lambda _p: {"allowed": True},
        use_live_symbol_info=True,
    )
    out_jpy = jpy_pipe.execute_candidate(
        ExecutionCandidate(
            signal_id="SIG-JPY-OK",
            symbol="USDJPY",
            direction="BUY",
            entry_price=161.92,
            sl_price=161.67,  # 0.25 -> $154.397 vs $154.40 (-0.0018%)
            tp_price=162.67,
            strategy_id="usdjpy_h4_tsmom_be_trail_v1",
            regime_detected="TRENDING",
            confidence_score=0.80,
            hypothesis="normal jpy",
            spread_at_entry=0.001,
        ),
        LedgerSnapshot(equity_usd=Decimal(50000), day_open_equity_usd=Decimal(50000)),
        news_state="NORMAL",
        spread_state="NORMAL",
    )
    assert out_jpy.executed is True
    assert out_jpy.lot_size == 0.48  # floor(75 / 154.397, 0.01)


def test_order_calc_profit_none_or_zero_rejected_fail_closed(tmp_path: Path) -> None:
    db = _mk_db(tmp_path)
    ndx_info = SimpleNamespace(
        name="NDX100",
        trade_contract_size=20.0,
        trade_tick_size=0.01,
        trade_tick_value=0.20,
        trade_tick_value_loss=0.20,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=10.0,
        point=0.01,
        digits=2,
    )
    for bad_ret in (None, 0.0, 100.0, float("nan"), float("inf")):
        bridge = _mk_live_bridge(order_calc_return=bad_ret, symbol_info=ndx_info)
        pipe = ExecutionPipeline(
            adapter=AdapterContract(
                instrument_id="NAS100",
                venue_symbol="NDX100",
                contract_size=Decimal(20),
                tick_size=Decimal("0.01"),
                tick_value=Decimal("0.20"),
                min_lot=Decimal("0.01"),
                lot_step=Decimal("0.01"),
                max_lot=Decimal(10),
                risk_cap_pct=Decimal("0.0012"),
                session_verified=True,
                cost_model_complete=True,
            ),
            bridge=bridge,
            position_manager=PositionManager(bridge=bridge, db_manager=db),
            db_manager=db,
            execution_enabled=True,
            watchdog_validator=lambda _p: {"allowed": True},
            use_live_symbol_info=True,
        )
        out = pipe.execute_candidate(
            ExecutionCandidate(
                signal_id=f"SIG-BAD-{bad_ret}",
                symbol="NDX100",
                direction="BUY",
                entry_price=27624.0,
                sl_price=27589.0,
                tp_price=27711.5,
                strategy_id="nas100_h1_donchian20_ny_be_trail_v1",
                regime_detected="TRENDING",
                confidence_score=0.80,
                hypothesis="bad calc",
                spread_at_entry=1.0,
            ),
            LedgerSnapshot(
                equity_usd=Decimal(50000), day_open_equity_usd=Decimal(50000)
            ),
            news_state="NORMAL",
            spread_state="NORMAL",
        )
        assert out.executed is False
        assert out.reason.startswith("order_calc_profit_rejected:")
        bridge.send_market_order.assert_not_called()


def test_position_manager_partial_closed_and_lookup_broker_scoped(
    tmp_path: Path,
) -> None:
    db = _mk_db(tmp_path)
    fp_id = format_trade_id(
        999, broker_server="FundingPips-Trial", account_login=123456
    )
    ex_id = format_trade_id(999, broker_server="Exness-MT5Trial8", account_login=654321)
    assert fp_id == "fundingpips-trial-123456-999"
    assert ex_id == "exness-mt5trial8-654321-999"

    for tid, srv, login, init_sl, spread in (
        (fp_id, "FundingPips-Trial", 123456, 3570.0, 0.33),
        (ex_id, "Exness-MT5Trial8", 654321, 3560.0, 0.25),
        ("MT5-888", None, None, 3550.0, 0.20),
    ):
        db.insert_trade(
            TradeRecord(
                trade_id=tid,
                timestamp_entry_utc="2026-12-23T10:00:00Z",
                pair="XAUUSD",
                direction="LONG",
                data_tag="forward_test",
                state_machine_state="NORMAL",
                regime_detected="TRENDING",
                strategy_selected="xau_h4",
                confidence_score=75.0,
                hypothesis="isolation test",
                entry_price=3580.0,
                sl=init_sl,
                initial_sl=init_sl,
                tp=3610.0,
                lot_size=0.04,
                spread_at_entry=spread,
                model_version_id="v1.0.0-rulebased",
                broker_server=srv,
                account_login=login,
            )
        )

    pm_fp = PositionManager(
        bridge=MagicMock(spec=ExnessBrokerBridge),
        db_manager=db,
        broker_server="FundingPips-Trial",
        account_login=123456,
    )
    pos_fp = PositionState(
        ticket=999,
        position_identifier=999,
        symbol="XAUUSD",
        direction="BUY",
        open_price=3580.0,
        current_lot=0.04,
        initial_sl=3570.0,
        current_sl=3570.0,
        tp=3610.0,
        initial_r_pts=10.0,
        spread_at_entry_usd=0.33,
        account_login=123456,
        broker_server="FundingPips-Trial",
    )
    pm_fp._persist_partial_closed(pos_fp)

    fp_row = db.get_trade_by_id(fp_id)
    ex_row = db.get_trade_by_id(ex_id)
    assert fp_row is not None and fp_row["partial_closed"] == 1
    assert ex_row is not None and ex_row["partial_closed"] == 0  # untouched!

    # Lookup returns FundingPips metadata, NOT Exness metadata
    sl_fp, sp_fp, pc_fp = pm_fp._lookup_open_trade_metadata(
        db, 999, 999, broker_server="FundingPips-Trial", account_login=123456
    )
    assert (sl_fp, sp_fp, pc_fp) == (3570.0, 0.33, True)

    sl_ex, sp_ex, pc_ex = pm_fp._lookup_open_trade_metadata(
        db, 999, 999, broker_server="Exness-MT5Trial8", account_login=654321
    )
    assert (sl_ex, sp_ex, pc_ex) == (3560.0, 0.25, False)

    # Legacy MT5-888 (NULL broker/account) still resolves cleanly as fallback
    sl_leg, sp_leg, pc_leg = pm_fp._lookup_open_trade_metadata(
        db, 888, 888, broker_server="FundingPips-Trial", account_login=123456
    )
    assert (sl_leg, sp_leg, pc_leg) == (3550.0, 0.20, False)

    pos_leg = PositionState(
        ticket=888,
        position_identifier=888,
        symbol="XAUUSD",
        direction="BUY",
        open_price=3580.0,
        current_lot=0.04,
        initial_sl=3550.0,
        current_sl=3550.0,
        tp=3610.0,
        initial_r_pts=30.0,
        spread_at_entry_usd=0.20,
        account_login=123456,
        broker_server="FundingPips-Trial",
    )
    pm_fp._persist_partial_closed(pos_leg)
    leg_row = db.get_trade_by_id("MT5-888")
    assert leg_row is not None and leg_row["partial_closed"] == 1

    # Punctuation-only broker_server must NOT collapse into scoped MT5-<id>
    scoped_bad, legacy_bad = PositionManager._candidate_trade_ids(
        777, 777, broker_server="---", account_login=123456
    )
    assert scoped_bad == []
    assert legacy_bad == ["MT5-777"]
