# pyright: reportPrivateUsage=false
"""WP-5 unit tests: Venue overlay, dynamic MT5 AdapterContract, dynamic lot validation, and IntradayFlatSchedule live."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from engine.execution.broker_bridge import (
    ExnessBrokerBridge,
    ExnessExecutionError,
    OrderExecutionResult,
    OrderRequest,
    PartialCloseResult,
)
from engine.execution.pipeline import ExecutionCandidate, ExecutionPipeline
from engine.execution.position_manager import PositionManager, PositionState
from engine.ingestion.python.exness_client import ExnessClient
from engine.models import InstrumentContext
from engine.risk_gate.adapter_contract import (
    AdapterContract,
    AdapterContractError,
    build_adapter_contract_from_mt5_symbol_info,
)
from engine.risk_gate.universal_sizer import (
    LedgerSnapshot,
    SizingRequest,
    calculate_lot,
)
from engine.runtime.bootstrap import build_runtime_bundle
from engine.runtime.loop_b import AnalysisLoopB
from engine.runtime.runtime_service import RuntimeService
from engine.shared.cost_model import (
    ConfigurationError,
    IntradayFlatSchedule,
    load_broker_symbol_map,
    load_cost_model,
    resolve_broker_symbol,
)
from engine.shared.db.database import DatabaseManager
from engine.state_machine.news_filter import NewsCalendarFilter

REPO_ROOT = Path(__file__).resolve().parents[1]
FUNDINGPIPS_YAML = REPO_ROOT / "config" / "cost_models_fundingpips_50k.yaml"
EXNESS_YAML = REPO_ROOT / "config" / "cost_models.yaml"


def _mk_symbol_info(
    *,
    name: str,
    contract_size: float | None,
    tick_size: float | None,
    tick_value: float | None,
    volume_min: float | None = 0.01,
    volume_step: float | None = 0.01,
    volume_max: float | None = 100.0,
    digits: int | None = 2,
    point: float | None = 0.01,
    filling_mode: int = 2,
) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        trade_contract_size=contract_size,
        trade_tick_size=tick_size,
        trade_tick_value=tick_value,
        volume_min=volume_min,
        volume_step=volume_step,
        volume_max=volume_max,
        digits=digits,
        point=point,
        filling_mode=filling_mode,
        trade_stops_level=0,
        trade_freeze_level=0,
    )


def _mk_bridge_with_spec(
    symbol: str,
    *,
    volume_min: float | None,
    volume_step: float | None,
    volume_max: float | None = 100.0,
    sym_info_none: bool = False,
) -> tuple[ExnessBrokerBridge, MagicMock]:
    mock_mt5 = MagicMock()
    mock_mt5.TRADE_ACTION_DEAL = 1
    mock_mt5.ORDER_TYPE_BUY = 0
    mock_mt5.ORDER_TYPE_SELL = 1
    mock_mt5.ORDER_FILLING_FOK = 0
    mock_mt5.ORDER_FILLING_IOC = 1
    mock_mt5.SYMBOL_FILLING_IOC = 2
    mock_mt5.TRADE_RETCODE_DONE = 10009
    mock_mt5.symbol_info_tick.return_value = SimpleNamespace(ask=100.2, bid=100.0)
    mock_mt5.symbol_info.return_value = (
        None
        if sym_info_none
        else _mk_symbol_info(
            name=symbol,
            contract_size=20.0,
            tick_size=0.01,
            tick_value=0.20,
            volume_min=volume_min,
            volume_step=volume_step,
            volume_max=volume_max,
        )
    )
    mock_mt5.order_send.return_value = SimpleNamespace(
        retcode=10009, order=555001, price=100.2, comment="ok"
    )
    mock_mt5.positions_get.return_value = ()
    client = ExnessClient(symbol=symbol)
    client.connected = True
    client.mt5 = mock_mt5
    return ExnessBrokerBridge(client), mock_mt5


def _mk_db(tmp_path: Path, name: str = "wp5.db") -> DatabaseManager:
    db = DatabaseManager(str(tmp_path / name))
    db.init_db()
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO model_registry (model_version, training_date_utc, data_range, "
            "hyperparameters, backtest_metrics, status) "
            "VALUES ('deterministic-quant-v1', '2026-12-23T00:00:00Z', '2015-2026', '{}', '{}', 'active')"
        )
    return db


def _nas100_pos(symbol: str = "NDX100") -> PositionState:
    return PositionState(
        ticket=9001,
        position_identifier=9001,
        symbol=symbol,
        direction="BUY",
        open_price=21500.0,
        current_lot=0.10,
        initial_sl=21400.0,
        current_sl=21400.0,
        tp=21700.0,
        initial_r_pts=100.0,
        spread_at_entry_usd=1.0,
        elapsed_bars_m15=0,
    )


def test_fundingpips_overlay_symbol_map_and_intraday_flat_ssot() -> None:
    fp_map = load_broker_symbol_map(FUNDINGPIPS_YAML)
    assert fp_map == {
        "XAUUSD": "XAUUSD",
        "NAS100": "NDX100",
        "BTCUSD": "BTCUSD",
        "USDJPY": "USDJPY",
    }
    assert resolve_broker_symbol("NAS100", config_path=FUNDINGPIPS_YAML) == "NDX100"
    assert resolve_broker_symbol("NAS100", config_path=EXNESS_YAML) == "USTECm"

    with pytest.raises(ConfigurationError):
        resolve_broker_symbol("UNKNOWN_ASSET", config_path=FUNDINGPIPS_YAML)

    # Lookup works by both canonical ID ("NAS100") and broker symbol ("NDX100")
    ndx = load_cost_model("NDX100", config_path=FUNDINGPIPS_YAML)
    nas = load_cost_model("NAS100", config_path=FUNDINGPIPS_YAML)
    assert ndx == nas
    assert ndx.symbol == "NDX100"
    assert ndx.contract_size == 20.0
    assert ndx.execution_profile.intraday_flat == IntradayFlatSchedule(
        timezone="America/New_York",
        weekday_cutoff_edt_hour=20,
        weekday_cutoff_edt_minute=30,
        weekday_cutoff_est_hour=21,
        weekday_cutoff_est_minute=30,
        friday_early_close_minutes=60,
    )

    assert PositionManager.resolve_exit_profile_from_config(
        "NDX100", config_path=FUNDINGPIPS_YAML
    ) == ("BE_TRAIL_1_5", 1.5, 144)
    assert (
        PositionManager.resolve_intraday_flat_schedule_from_config(
            "NDX100", config_path=FUNDINGPIPS_YAML
        )
        == ndx.execution_profile.intraday_flat
    )


def test_dynamic_adapter_contract_ndx100_20x_vs_exness_and_usdjpy() -> None:
    fp_info = _mk_symbol_info(
        name="NDX100",
        contract_size=20.0,
        tick_size=0.01,
        tick_value=0.20,  # 20 * 0.01
    )
    ex_info = _mk_symbol_info(
        name="USTECm",
        contract_size=1.0,
        tick_size=0.01,
        tick_value=0.01,  # 1 * 0.01
    )
    jpy_info = _mk_symbol_info(
        name="USDJPY",
        contract_size=100000.0,
        tick_size=0.001,
        tick_value=0.6185,  # USD-converted live tick_value (~100 JPY / 161.68)
        digits=3,
        point=0.001,
    )

    fp_adapter = build_adapter_contract_from_mt5_symbol_info(
        fp_info,
        instrument_id="NAS100",
        venue_symbol="NDX100",
        risk_cap_pct=Decimal("0.0015"),
    )
    ex_adapter = build_adapter_contract_from_mt5_symbol_info(
        ex_info,
        instrument_id="NAS100",
        venue_symbol="USTECm",
        risk_cap_pct=Decimal("0.0015"),
    )
    jpy_adapter = build_adapter_contract_from_mt5_symbol_info(
        jpy_info,
        instrument_id="USDJPY",
        venue_symbol="USDJPY",
        risk_cap_pct=Decimal("0.0015"),
        min_rr=Decimal("1.5"),
    )

    assert isinstance(fp_adapter, AdapterContract)
    assert isinstance(ex_adapter, AdapterContract)
    assert isinstance(jpy_adapter, AdapterContract)
    assert fp_adapter.contract_size == Decimal("20.0")
    assert ex_adapter.contract_size == Decimal("1.0")
    assert jpy_adapter.tick_value == Decimal("0.6185")

    ledger = LedgerSnapshot(
        equity_usd=Decimal(50000),
        day_open_equity_usd=Decimal(50000),
    )
    fp_dec = calculate_lot(
        SizingRequest(
            adapter=fp_adapter,
            ledger=ledger,
            entry_price=Decimal(27000),
            sl_price=Decimal(26970),  # 30 pt SL -> $600/lot on FP vs $30/lot on Exness
            tp_price=Decimal(27060),
            multiplier=Decimal(1),
            news_state="NORMAL",
            spread_state="NORMAL",
        )
    )
    ex_dec = calculate_lot(
        SizingRequest(
            adapter=ex_adapter,
            ledger=ledger,
            entry_price=Decimal(27000),
            sl_price=Decimal(26970),
            tp_price=Decimal(27060),
            multiplier=Decimal(1),
            news_state="NORMAL",
            spread_state="NORMAL",
        )
    )
    assert fp_dec.allowed and ex_dec.allowed
    assert fp_dec.loss_per_lot_usd == ex_dec.loss_per_lot_usd * Decimal(20)
    assert fp_dec.lot_size == Decimal("0.12")  # $75 / $600 = 0.125 -> floor 0.12
    assert ex_dec.lot_size == Decimal("2.50")  # $75 / $30 = 2.50


@pytest.mark.parametrize(
    ("info_kwargs", "expect_err"),
    [
        ({"trade_tick_value": 0.0}, "invalid_mt5_field:trade_tick_value"),
        ({"trade_tick_value": -1.0}, "invalid_mt5_field:trade_tick_value"),
        ({"trade_tick_value": None}, "invalid_mt5_field:trade_tick_value"),
        ({"trade_contract_size": 0.0}, "invalid_mt5_field:trade_contract_size"),
        ({"trade_tick_size": None}, "invalid_mt5_field:trade_tick_size"),
        ({"volume_min": 0.0}, "invalid_mt5_field:volume_min"),
        ({"volume_step": None}, "invalid_mt5_field:volume_step"),
        ({"volume_max": 0.0}, "invalid_mt5_field:volume_max"),
        ({"digits": None}, "invalid_mt5_field:digits"),
        ({"digits": -1}, "invalid_mt5_field:digits"),
        ({"point": 0.0}, "invalid_mt5_field:point"),
        ({"name": "WRONG_SYM"}, "mt5_symbol_mismatch"),
    ],
)
def test_dynamic_adapter_contract_fails_closed_on_invalid_fields(
    info_kwargs: dict[str, object], expect_err: str
) -> None:
    assert isinstance(
        build_adapter_contract_from_mt5_symbol_info(
            None,
            instrument_id="NAS100",
            venue_symbol="NDX100",
            risk_cap_pct=Decimal("0.0015"),
        ),
        AdapterContractError,
    )

    base: dict[str, object] = {
        "name": "NDX100",
        "trade_contract_size": 20.0,
        "trade_tick_size": 0.01,
        "trade_tick_value": 0.20,
        "volume_min": 0.01,
        "volume_step": 0.01,
        "volume_max": 100.0,
        "digits": 2,
        "point": 0.01,
    }
    base.update(info_kwargs)
    res = build_adapter_contract_from_mt5_symbol_info(
        SimpleNamespace(**base),
        instrument_id="NAS100",
        venue_symbol="NDX100",
        risk_cap_pct=Decimal("0.0015"),
    )
    assert isinstance(res, AdapterContractError)
    assert str(res) == expect_err


def test_execution_pipeline_rejects_missing_live_symbol_info_without_fallback(
    tmp_path: Path,
) -> None:
    db = _mk_db(tmp_path)
    bridge = MagicMock()
    pm = PositionManager(bridge=bridge)
    pipe = ExecutionPipeline(
        adapter=AdapterContract(
            instrument_id="NAS100",
            venue_symbol="NDX100",
            contract_size=Decimal(20),
            tick_size=Decimal("0.01"),
            tick_value=Decimal("0.20"),
            min_lot=Decimal("0.01"),
            lot_step=Decimal("0.01"),
            max_lot=Decimal(100),
            risk_cap_pct=Decimal("0.0015"),
            session_verified=True,
            cost_model_complete=True,
        ),
        bridge=bridge,
        position_manager=pm,
        db_manager=db,
        execution_enabled=True,
        watchdog_validator=lambda _p: {"allowed": True},
        use_live_symbol_info=True,
        symbol_info_provider=lambda _s: _mk_symbol_info(
            name="NDX100",
            contract_size=20.0,
            tick_size=0.01,
            tick_value=0.0,  # invalid live tick_value
        ),
    )
    cand = ExecutionCandidate(
        signal_id="SIG-FAIL",
        symbol="NDX100",
        direction="BUY",
        entry_price=27000.0,
        sl_price=26970.0,
        tp_price=27060.0,
        strategy_id="nas100_h1_donchian20_ny_be_trail_v1",
        regime_detected="TRENDING",
        confidence_score=0.80,
        hypothesis="live fail closed",
        spread_at_entry=1.0,
    )
    out = pipe.execute_candidate(
        cand,
        LedgerSnapshot(equity_usd=Decimal(50000), day_open_equity_usd=Decimal(50000)),
        news_state="NORMAL",
        spread_state="NORMAL",
    )
    assert out.executed is False
    assert out.reason == "adapter_rejected:invalid_mt5_field:trade_tick_value"
    bridge.send_market_order.assert_not_called()


def test_broker_bridge_dynamic_volume_min_and_step_no_001_hardcode() -> None:
    # 1. Sub-0.01 allowed when broker symbol_info reports volume_min=0.001, volume_step=0.001
    bridge_micro, mt5_micro = _mk_bridge_with_spec(
        "BTCUSD", volume_min=0.001, volume_step=0.001, volume_max=10.0
    )
    req_micro = OrderRequest(
        symbol="BTCUSD",
        direction="BUY",
        lot_size=0.005,
        entry_price=100.2,
        sl_price=95.0,
        tp_price=112.0,
    )
    res_micro = bridge_micro.send_market_order(req_micro)
    assert res_micro.success is True
    assert mt5_micro.order_send.call_args[0][0]["volume"] == 0.005

    close_micro = bridge_micro.close_partial_position(1, 1, "BTCUSD", "BUY", 0.005)
    assert close_micro.success is True

    # 2. Larger volume_min=0.1, volume_step=0.1 rejects 0.05 and misaligned 0.15
    bridge_idx, _ = _mk_bridge_with_spec(
        "NDX100", volume_min=0.1, volume_step=0.1, volume_max=50.0
    )
    with pytest.raises(ValueError, match="below volume_min"):
        bridge_idx.send_market_order(
            OrderRequest(
                symbol="NDX100",
                direction="BUY",
                lot_size=0.05,
                entry_price=100.2,
                sl_price=95.0,
                tp_price=112.0,
            )
        )
    with pytest.raises(ValueError, match="not aligned to volume_step"):
        bridge_idx.send_market_order(
            OrderRequest(
                symbol="NDX100",
                direction="BUY",
                lot_size=0.15,
                entry_price=100.2,
                sl_price=95.0,
                tp_price=112.0,
            )
        )
    with pytest.raises(ValueError, match="below volume_min"):
        bridge_idx.close_partial_position(1, 1, "NDX100", "BUY", 0.05)

    # 3. Missing symbol_info fails closed
    bridge_none, _ = _mk_bridge_with_spec(
        "NDX100", volume_min=None, volume_step=None, sym_info_none=True
    )
    with pytest.raises(ExnessExecutionError, match="symbol_info is missing"):
        bridge_none.send_market_order(
            OrderRequest(
                symbol="NDX100",
                direction="BUY",
                lot_size=0.1,
                entry_price=100.2,
                sl_price=95.0,
                tp_price=112.0,
            )
        )


@pytest.mark.parametrize(
    ("dt_utc", "blocked"),
    [
        # Summer EDT Mon-Thu cutoff 20:30 UTC (-15m buffer before Master auto-close)
        (datetime(2024, 7, 16, 20, 29, tzinfo=UTC), False),
        (datetime(2024, 7, 16, 20, 30, tzinfo=UTC), True),
        # Winter EST Mon-Thu cutoff 21:30 UTC (-15m buffer before Master auto-close)
        (datetime(2024, 1, 16, 21, 29, tzinfo=UTC), False),
        (datetime(2024, 1, 16, 21, 30, tzinfo=UTC), True),
        # Friday EDT early close (-60m -> 19:30 UTC)
        (datetime(2024, 7, 19, 19, 29, tzinfo=UTC), False),
        (datetime(2024, 7, 19, 19, 30, tzinfo=UTC), True),
        # Friday EST early close (-60m -> 20:30 UTC)
        (datetime(2024, 1, 19, 20, 29, tzinfo=UTC), False),
        (datetime(2024, 1, 19, 20, 30, tzinfo=UTC), True),
    ],
)
def test_entry_gate_blocks_ndx100_at_dst_and_friday_cutoffs(
    tmp_path: Path, dt_utc: datetime, blocked: bool
) -> None:
    sched = PositionManager.resolve_intraday_flat_schedule_from_config(
        "NDX100", config_path=FUNDINGPIPS_YAML
    )
    assert sched is not None

    db = _mk_db(tmp_path)
    bridge = MagicMock()
    bridge.send_market_order.return_value = OrderExecutionResult(
        success=True,
        order_ticket=1001,
        executed_price=27000.0,
        sl_price=26970.0,
        tp_price=27060.0,
    )
    pm = PositionManager(bridge=bridge, intraday_flat_schedule=sched)
    pipe = ExecutionPipeline(
        adapter=AdapterContract(
            instrument_id="NAS100",
            venue_symbol="NDX100",
            contract_size=Decimal(20),
            tick_size=Decimal("0.01"),
            tick_value=Decimal("0.20"),
            min_lot=Decimal("0.01"),
            lot_step=Decimal("0.01"),
            max_lot=Decimal(100),
            risk_cap_pct=Decimal("0.0015"),
            session_verified=True,
            cost_model_complete=True,
        ),
        bridge=bridge,
        position_manager=pm,
        db_manager=db,
        execution_enabled=True,
        watchdog_validator=lambda _p: {"allowed": True},
        intraday_flat_schedule=sched,
    )
    cand = ExecutionCandidate(
        signal_id="SIG-FLAT",
        symbol="NDX100",
        direction="BUY",
        entry_price=27000.0,
        sl_price=26970.0,
        tp_price=27060.0,
        strategy_id="nas100_h1_donchian20_ny_be_trail_v1",
        regime_detected="TRENDING",
        confidence_score=0.80,
        hypothesis="entry gate test",
        spread_at_entry=1.0,
    )
    out = pipe.execute_candidate(
        cand,
        LedgerSnapshot(equity_usd=Decimal(50000), day_open_equity_usd=Decimal(50000)),
        news_state="NORMAL",
        spread_state="NORMAL",
        current_utc=dt_utc,
    )
    if blocked:
        assert out.executed is False
        assert out.reason == "intraday_flat_cutoff_active"
        bridge.send_market_order.assert_not_called()
    else:
        assert out.executed is True
        bridge.send_market_order.assert_called_once()


def test_loop_b_blocks_evaluation_at_intraday_flat_cutoff(tmp_path: Path) -> None:
    sched = PositionManager.resolve_intraday_flat_schedule_from_config(
        "NDX100", config_path=FUNDINGPIPS_YAML
    )
    db = _mk_db(tmp_path, "loopb.db")
    client = MagicMock()
    kronos = MagicMock()
    evaluator = MagicMock()
    sm = MagicMock()
    sm.state = "NORMAL"
    loop_b = AnalysisLoopB(
        exness_client=client,
        kronos_engine=kronos,
        strategy_evaluator=evaluator,
        state_machine=sm,
        db_manager=db,
        symbol="NDX100",
        intraday_flat_schedule=sched,
    )
    # Friday 2024-07-19 19:45 UTC (exact M15 floor and exact Friday EDT cutoff)
    fri_cutoff_ts = int(datetime(2024, 7, 19, 19, 45, tzinfo=UTC).timestamp())
    obs = asyncio.run(loop_b.run_once(fri_cutoff_ts))
    assert obs is None
    evaluator.evaluate_signals.assert_not_called()
    kronos.infer_regime.assert_not_called()


@pytest.mark.parametrize(
    "cutoff_dt",
    [
        datetime(2024, 7, 16, 20, 45, tzinfo=UTC),  # Tue EDT
        datetime(2024, 1, 16, 21, 45, tzinfo=UTC),  # Tue EST
        datetime(2024, 7, 19, 19, 45, tzinfo=UTC),  # Fri EDT (-60m)
        datetime(2024, 1, 19, 20, 45, tzinfo=UTC),  # Fri EST (-60m)
    ],
)
def test_position_manager_force_closes_at_cutoff_even_during_news_exit_guard(
    cutoff_dt: datetime,
) -> None:
    sched = PositionManager.resolve_intraday_flat_schedule_from_config(
        "NDX100", config_path=FUNDINGPIPS_YAML
    )
    # Schedule high-impact news RIGHT AT the cutoff timestamp so news_exit_guard is ACTIVE
    news_filter = NewsCalendarFilter(events=[cutoff_dt])
    bridge = MagicMock()
    bridge.close_partial_position.return_value = PartialCloseResult(
        success=True,
        closed_ticket=9001,
        new_ticket=None,
        closed_lot=0.10,
        remaining_lot=0.0,
        executed_price=21520.0,
    )
    pm = PositionManager(
        bridge=bridge,
        news_filter=news_filter,
        news_exit_guard_minutes=10,
        intraday_flat_schedule=sched,
    )
    assert pm.is_in_news_exit_guard(cutoff_dt) is True

    pos = _nas100_pos("NDX100")
    res_pos, mod_res, close_res = pm.evaluate_trailing_and_scaleout(
        pos,
        current_tick=SimpleNamespace(bid=21520.0, ask=21521.0),
        symbol_info=SimpleNamespace(
            point=0.01, trade_stops_level=0, trade_freeze_level=0
        ),
        current_utc=cutoff_dt,
    )
    assert mod_res is None
    assert close_res is not None and close_res.success is True
    assert res_pos.current_lot == 0.0
    bridge.close_partial_position.assert_called_once_with(
        ticket=9001,
        position_identifier=9001,
        symbol="NDX100",
        direction="BUY",
        close_lot=0.10,
    )


def test_runtime_service_intraday_flat_poll_closes_without_waiting_for_m15_close() -> (
    None
):
    sched = PositionManager.resolve_intraday_flat_schedule_from_config(
        "NDX100", config_path=FUNDINGPIPS_YAML
    )
    bridge = MagicMock()
    bridge.client = SimpleNamespace(mt5=None)
    bridge.close_partial_position.return_value = PartialCloseResult(
        success=True,
        closed_ticket=9001,
        new_ticket=None,
        closed_lot=0.10,
        remaining_lot=0.0,
        executed_price=21520.0,
    )
    pm = PositionManager(
        bridge=bridge,
        active_position=_nas100_pos("NDX100"),
        intraday_flat_schedule=sched,
    )
    svc = RuntimeService(
        loop_a=SimpleNamespace(state_machine=None),
        loop_b=SimpleNamespace(state_machine=None),
        virtual_tracker=MagicMock(),
        dashboard=MagicMock(),
        db_manager=MagicMock(),
        symbol="NDX100",
        position_manager=pm,
        execution_enabled=True,
    )

    # Before Friday EDT cutoff: no close
    before = asyncio.run(
        svc.evaluate_intraday_flat_once(
            current_utc=datetime(2024, 7, 19, 19, 29, tzinfo=UTC)
        )
    )
    assert before == []
    bridge.close_partial_position.assert_not_called()

    # At Friday EDT cutoff: closes and untracks immediately
    after = asyncio.run(
        svc.evaluate_intraday_flat_once(
            current_utc=datetime(2024, 7, 19, 19, 30, tzinfo=UTC)
        )
    )
    assert len(after) == 1
    assert pm.get_active_positions() == []
    bridge.close_partial_position.assert_called_once()


def test_bootstrap_loads_exit_profile_and_intraday_flat_from_fundingpips_yaml(
    tmp_path: Path,
) -> None:
    ndx_ctx = InstrumentContext(
        instrument_id="NAS100",
        venue_id="fundingpips_50k_mt5",
        venue_symbol="NDX100",
        display_name="Nasdaq 100 (FundingPips)",
        strategy_id="nas100_h1_donchian20_ny_be_trail_v1",
        contract_size=20.0,
        tick_size=0.01,
        tick_value=0.20,
        min_lot=0.01,
        lot_step=0.01,
        pip_size=0.1,
        config_hash="sha256:fp_ndx100_wp5",
    )
    mock_client = MagicMock()
    mock_client.mt5 = None
    bundle = build_runtime_bundle(
        exness_client=mock_client,
        control_bot=MagicMock(),
        admin_chat_id=12345,
        db_path=str(tmp_path / "fp_boot.db"),
        instrument=ndx_ctx,
        strategy_evaluator=MagicMock(),
        kronos_engine=MagicMock(),
        cost_config_path=FUNDINGPIPS_YAML,
    )
    assert bundle.position_manager is not None
    assert bundle.position_manager.exit_mode == "BE_TRAIL_1_5"
    assert bundle.position_manager.trail_atr_mult == 1.5
    assert bundle.position_manager.time_invalidation_bars == 144
    assert bundle.position_manager.intraday_flat_schedule is not None
    assert (
        bundle.loop_b.intraday_flat_schedule
        == bundle.position_manager.intraday_flat_schedule
    )
    assert bundle.runtime.cost_config_path == FUNDINGPIPS_YAML


def test_wp5_audit_edge_cases_and_parity(tmp_path: Path) -> None:
    """Cover specialist-audit edge cases: step-anchor parity, float dust, live override, partial close precision, and caps."""
    from engine.execution.broker_bridge import validate_lot_against_spec
    from engine.execution.pipeline import build_calibrated_execution_pipeline

    # 1. volume_min=0.01 != volume_step=0.05 anchor parity between sizer and broker_bridge
    odd_adapter = AdapterContract(
        instrument_id="TEST",
        venue_symbol="TEST",
        contract_size=Decimal(100),
        tick_size=Decimal("0.01"),
        tick_value=Decimal(1),
        min_lot=Decimal("0.01"),
        lot_step=Decimal("0.05"),
        max_lot=Decimal(10),
        risk_cap_pct=Decimal("0.005"),
        session_verified=True,
        cost_model_complete=True,
    )
    odd_dec = calculate_lot(
        SizingRequest(
            adapter=odd_adapter,
            ledger=LedgerSnapshot(
                equity_usd=Decimal(50000), day_open_equity_usd=Decimal(50000)
            ),
            entry_price=Decimal(100),
            sl_price=Decimal(99),
            tp_price=Decimal(103),
            multiplier=Decimal(1),
            news_state="NORMAL",
            spread_state="NORMAL",
        )
    )
    assert odd_dec.allowed is True
    validate_lot_against_spec(
        odd_dec.lot_size,
        volume_min=Decimal("0.01"),
        volume_step=Decimal("0.05"),
        volume_max=Decimal(10),
    )

    # 2. Float dust (0.1 + 0.2) accepted; NaN/inf/max-exceed/volume_max<min rejected
    validate_lot_against_spec(
        0.1 + 0.2, volume_min=0.01, volume_step=0.01, volume_max=10.0
    )
    with pytest.raises(ValueError, match="exceeds volume_max"):
        validate_lot_against_spec(
            11.0, volume_min=0.01, volume_step=0.01, volume_max=10.0
        )
    with pytest.raises(ValueError, match="positive finite"):
        validate_lot_against_spec(
            float("nan"), volume_min=0.01, volume_step=0.01, volume_max=10.0
        )
    bridge_bad_bounds, _ = _mk_bridge_with_spec(
        "NDX100", volume_min=1.0, volume_step=0.1, volume_max=0.5
    )
    with pytest.raises(ExnessExecutionError, match="volume bounds"):
        bridge_bad_bounds.send_market_order(
            OrderRequest(
                symbol="NDX100",
                direction="BUY",
                lot_size=1.0,
                entry_price=100.2,
                sl_price=95.0,
                tp_price=112.0,
            )
        )
    bridge_none, _ = _mk_bridge_with_spec(
        "NDX100", volume_min=None, volume_step=None, sym_info_none=True
    )
    with pytest.raises(ExnessExecutionError, match="symbol_info is missing"):
        bridge_none.close_partial_position(1, 1, "NDX100", "BUY", 0.1)

    # 3. Sub-0.01 partial close precision (no hardcoded round(..., 2))
    assert PositionManager.resolve_partial_close_lot(
        0.010, min_lot=0.001, lot_step=0.001
    ) == (0.005, 0.005)

    # 4. AdapterContract upper-bound caps & invalid types/bounds
    base_info = _mk_symbol_info(
        name="NDX100", contract_size=20.0, tick_size=0.01, tick_value=0.20
    )
    assert isinstance(
        build_adapter_contract_from_mt5_symbol_info(
            base_info,
            instrument_id="NAS100",
            venue_symbol="NDX100",
            risk_cap_pct=Decimal("0.0015"),
            max_daily_loss_pct=Decimal("0.05"),
        ),
        AdapterContractError,
    )
    assert isinstance(
        build_adapter_contract_from_mt5_symbol_info(
            base_info,
            instrument_id="NAS100",
            venue_symbol="NDX100",
            risk_cap_pct=Decimal("0.0015"),
            max_drawdown_pct=Decimal("0.15"),
        ),
        AdapterContractError,
    )
    assert isinstance(
        build_adapter_contract_from_mt5_symbol_info(
            _mk_symbol_info(
                name="NDX100",
                contract_size=20.0,
                tick_size=0.01,
                tick_value=0.20,
                volume_min=1.0,
                volume_max=0.5,
            ),
            instrument_id="NAS100",
            venue_symbol="NDX100",
            risk_cap_pct=Decimal("0.0015"),
        ),
        AdapterContractError,
    )
    assert isinstance(
        build_adapter_contract_from_mt5_symbol_info(
            _mk_symbol_info(
                name="NDX100",
                contract_size=20.0,
                tick_size=0.01,
                tick_value=0.20,
                digits=True,  # type: ignore[arg-type]
            ),
            instrument_id="NAS100",
            venue_symbol="NDX100",
            risk_cap_pct=Decimal("0.0015"),
        ),
        AdapterContractError,
    )
    assert isinstance(
        build_adapter_contract_from_mt5_symbol_info(
            _mk_symbol_info(
                name="", contract_size=20.0, tick_size=0.01, tick_value=0.20
            ),
            instrument_id="NAS100",
            venue_symbol="NDX100",
            risk_cap_pct=Decimal("0.0015"),
        ),
        AdapterContractError,
    )

    # 5. Mixed-venue fail-closed in build_calibrated_execution_pipeline when use_live_symbol_info=False
    db = _mk_db(tmp_path, "mixed.db")
    with pytest.raises(ValueError, match="Mixed-venue contract mismatch"):
        build_calibrated_execution_pipeline(
            "NAS100",
            bridge=MagicMock(),
            position_manager=PositionManager(bridge=MagicMock()),
            db_manager=db,
            cost_config_path=FUNDINGPIPS_YAML,
            use_live_symbol_info=False,
            allocation_profile="adjusted_012_cons",
        )

    # 6. Happy path: use_live_symbol_info=True overrides stale 1x static adapter to 20x live NDX100
    captured_wd: dict[str, object] = {}

    def _wd_capture(payload: dict[str, object]) -> dict[str, object]:
        captured_wd.update(payload)
        return {"allowed": True}

    bridge_ok = MagicMock()
    bridge_ok.send_market_order.return_value = OrderExecutionResult(
        success=True,
        order_ticket=777,
        executed_price=27000.0,
        sl_price=26970.0,
        tp_price=27060.0,
    )
    pipe_live = ExecutionPipeline(
        adapter=AdapterContract(
            instrument_id="NAS100",
            venue_symbol="NDX100",
            contract_size=Decimal(1),  # stale Exness 1x
            tick_size=Decimal("0.01"),
            tick_value=Decimal("0.01"),  # stale Exness 0.01
            min_lot=Decimal("0.01"),
            lot_step=Decimal("0.01"),
            max_lot=Decimal(100),
            risk_cap_pct=Decimal("0.0015"),
            session_verified=True,
            cost_model_complete=True,
        ),
        bridge=bridge_ok,
        position_manager=PositionManager(bridge=bridge_ok),
        db_manager=db,
        execution_enabled=True,
        watchdog_validator=_wd_capture,
        use_live_symbol_info=True,
        symbol_info_provider=lambda _s: base_info,
    )
    out = pipe_live.execute_candidate(
        ExecutionCandidate(
            signal_id="SIG-LIVE20",
            symbol="NDX100",
            direction="BUY",
            entry_price=27000.0,
            sl_price=26970.0,
            tp_price=27060.0,
            strategy_id="nas100_h1_donchian20_ny_be_trail_v1",
            regime_detected="TRENDING",
            confidence_score=0.80,
            hypothesis="live 20x override",
            spread_at_entry=1.0,
        ),
        LedgerSnapshot(equity_usd=Decimal(50000), day_open_equity_usd=Decimal(50000)),
        news_state="NORMAL",
        spread_state="NORMAL",
    )
    assert out.executed is True
    assert out.lot_size == 0.12  # 20x FundingPips sizing (NOT 2.50 Exness 1x!)
    assert captured_wd["contract_size"] == 20.0
    assert captured_wd["tick_value"] == 0.2

    # 7. LoopB blocks the 19:30 EDT Friday bar (closes AT 19:45 EDT cutoff)
    sched = PositionManager.resolve_intraday_flat_schedule_from_config(
        "NDX100", config_path=FUNDINGPIPS_YAML
    )
    eval_mock = MagicMock()
    kronos_mock = MagicMock()
    loop_b = AnalysisLoopB(
        exness_client=MagicMock(),
        kronos_engine=kronos_mock,
        strategy_evaluator=eval_mock,
        state_machine=SimpleNamespace(state="NORMAL"),  # type: ignore[arg-type]
        db_manager=db,
        symbol="NDX100",
        intraday_flat_schedule=sched,
    )
    fri_1930_ts = int(datetime(2024, 7, 19, 19, 30, tzinfo=UTC).timestamp())
    assert asyncio.run(loop_b.run_once(fri_1930_ts)) is None
    eval_mock.evaluate_signals.assert_not_called()
    kronos_mock.infer_regime.assert_not_called()

    # 8. Failed force-close keeps position tracked (never untracked)
    bridge_fail = MagicMock()
    bridge_fail.close_partial_position.return_value = PartialCloseResult(
        success=False,
        closed_ticket=9001,
        new_ticket=None,
        closed_lot=0.0,
        remaining_lot=0.10,
        executed_price=None,
        error_code=10018,
        error_message="Market closed",
    )
    pm_fail = PositionManager(
        bridge=bridge_fail,
        active_position=_nas100_pos("NDX100"),
        intraday_flat_schedule=sched,
    )
    res_fail = pm_fail.evaluate_intraday_flat_only(
        current_utc=datetime(2024, 7, 19, 19, 45, tzinfo=UTC)
    )
    assert len(res_fail) == 1 and res_fail[0][1].success is False
    assert len(pm_fail.get_active_positions()) == 1

    # 9. Duplicate instrument_id / ambiguous broker_symbol rejected
    bad_yaml = tmp_path / "dup.yaml"
    bad_yaml.write_text(
        "instruments:\n"
        "  A:\n"
        "    instrument_id: DUP\n"
        "    broker_symbol: X\n"
        "  B:\n"
        "    instrument_id: DUP\n"
        "    broker_symbol: X\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="Duplicate instrument_id"):
        load_broker_symbol_map(bad_yaml)
    with pytest.raises(ConfigurationError, match="Ambiguous broker_symbol"):
        load_cost_model("X", config_path=bad_yaml)
