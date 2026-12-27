# pyright: reportPrivateUsage=false
"""Unit & integration tests for FundingPips-Trial pre-demo blockers (4 patches).

Covers:
1. Opt-in `sizing_loss_basis: "mt5_order_calc_profit"` (XAUUSD FundingPips) vs default
   `"formula_crosscheck"`, including fail-closed guards and [0.5x, 2.0x] contract_size sanity.
2. `resolve_db_path()` isolated ledger support (`AETERNA_DB_PATH`).
3. Offline `PositionManager` wiring when `execution_enabled=True`: immediate startup
   `sync_open_positions` filtering `magic=202611` and ignoring foreign positions.
"""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from engine.execution.broker_bridge import ExnessBrokerBridge, OrderExecutionResult
from engine.execution.pipeline import (
    ExecutionCandidate,
    ExecutionPipeline,
    build_calibrated_execution_pipeline,
)
from engine.execution.position_manager import (
    DEFAULT_AETERNA_MAGIC_NUMBER,
    PositionManager,
)
from engine.main import resolve_db_path
from engine.models import TradeRecord
from engine.risk_gate.adapter_contract import AdapterContract, AdapterContractError
from engine.risk_gate.universal_sizer import LedgerSnapshot
from engine.runtime.bootstrap import build_runtime_bundle
from engine.shared.cost_model import ConfigurationError, load_cost_model
from engine.shared.db.database import DatabaseManager, format_trade_id

FP_COST_CONFIG = Path("config/cost_models_fundingpips_50k.yaml")
EXNESS_COST_CONFIG = Path("config/cost_models.yaml")


def _mk_db(db_path: Path) -> DatabaseManager:
    db = DatabaseManager(db_path)
    db.init_db()
    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO model_registry (
                model_version, training_date_utc, data_range, hyperparameters,
                backtest_metrics, status
            ) VALUES ('deterministic-quant-v1', '2026-12-24T00:00:00Z', '2020-2026', '{}', '{}', 'active')
            """
        )
    return db


def _xau_symbol_info(*, tick_value: float = 0.01) -> SimpleNamespace:
    return SimpleNamespace(
        name="XAUUSD",
        trade_contract_size=100.0,
        trade_tick_size=0.01,
        trade_tick_value=tick_value,
        trade_tick_value_loss=tick_value,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=50.0,
        point=0.01,
        digits=2,
        currency_profit="USD",
    )


def _mk_live_bridge(
    *,
    order_calc_return: float | None | Exception,
    symbol_info: SimpleNamespace | None,
    connected: bool = True,
    has_order_calc_profit: bool = True,
) -> MagicMock:
    bridge = MagicMock(spec=ExnessBrokerBridge)

    class _FakeLock:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *_args: object) -> None:
            return None

    def _symbol_info(_sym: str) -> SimpleNamespace | None:
        return symbol_info

    mt5_attrs: dict[str, object] = {
        "ORDER_TYPE_BUY": 0,
        "ORDER_TYPE_SELL": 1,
        "symbol_info": _symbol_info,
    }
    if has_order_calc_profit:

        def _order_calc_profit(*_args: object) -> float | None:
            if isinstance(order_calc_return, Exception):
                raise order_calc_return
            return order_calc_return

        mt5_attrs["order_calc_profit"] = _order_calc_profit

    bridge.client = SimpleNamespace(
        connected=connected,
        lock=_FakeLock(),
        mt5=SimpleNamespace(**mt5_attrs),
    )
    bridge.send_market_order.return_value = OrderExecutionResult(
        success=True,
        order_ticket=90001,
        executed_price=3580.0,
        sl_price=3562.03,
        tp_price=3615.94,
    )
    return bridge


def _xau_adapter(*, tick_value: Decimal = Decimal("0.01")) -> AdapterContract:
    return AdapterContract(
        instrument_id="XAUUSD",
        venue_symbol="XAUUSD",
        contract_size=Decimal(100),
        tick_size=Decimal("0.01"),
        tick_value=tick_value,
        min_lot=Decimal("0.01"),
        lot_step=Decimal("0.01"),
        max_lot=Decimal(50),
        risk_cap_pct=Decimal("0.0018"),  # $90 on $50k equity
        session_verified=True,
        cost_model_complete=True,
    )


def _xau_candidate(*, entry: float, sl: float, tp: float) -> ExecutionCandidate:
    return ExecutionCandidate(
        signal_id="SIG-FP-XAU",
        symbol="XAUUSD",
        direction="BUY",
        entry_price=entry,
        sl_price=sl,
        tp_price=tp,
        strategy_id="xauusd_h4_donchian16_be_trail_v1",
        regime_detected="TRENDING",
        confidence_score=0.85,
        hypothesis="pre-trial fp patch",
        spread_at_entry=0.33,
    )


def test_cost_model_sizing_loss_basis_defaults_and_opt_in() -> None:
    xau_fp = load_cost_model("XAUUSD", config_path=FP_COST_CONFIG)
    assert xau_fp.execution_profile.sizing_loss_basis == "mt5_order_calc_profit"

    for inst in ("NAS100", "BTCUSD", "USDJPY"):
        cm = load_cost_model(inst, config_path=FP_COST_CONFIG)
        assert cm.execution_profile.sizing_loss_basis == "mt5_order_calc_profit"

    xau_exness = load_cost_model("XAUUSD", config_path=EXNESS_COST_CONFIG)
    assert xau_exness.execution_profile.sizing_loss_basis == "formula_crosscheck"


def test_invalid_sizing_loss_basis_fails_fast(tmp_path: Path) -> None:
    bad_yaml = tmp_path / "bad_cost.yaml"
    src = FP_COST_CONFIG.read_text(encoding="utf-8")
    bad_yaml.write_text(
        src.replace(
            'sizing_loss_basis: "mt5_order_calc_profit"',
            'sizing_loss_basis: "guess_mode"',
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="Unsupported sizing_loss_basis"):
        load_cost_model("XAUUSD", config_path=bad_yaml)

    db = _mk_db(tmp_path / "bad.db")
    bridge = _mk_live_bridge(order_calc_return=-1797.0, symbol_info=_xau_symbol_info())
    pm = PositionManager(bridge=bridge, db_manager=db)
    with pytest.raises(ValueError, match="Unsupported sizing_loss_basis"):
        ExecutionPipeline(
            adapter=_xau_adapter(),
            bridge=bridge,
            position_manager=pm,
            db_manager=db,
            execution_enabled=True,
            sizing_loss_basis="bad_mode",
        )
    with pytest.raises(ValueError, match="verify_order_calc_profit=False is forbidden"):
        ExecutionPipeline(
            adapter=_xau_adapter(),
            bridge=bridge,
            position_manager=pm,
            db_manager=db,
            execution_enabled=True,
            sizing_loss_basis="mt5_order_calc_profit",
            verify_order_calc_profit=False,
        )


def test_calibrated_pipeline_propagates_fundingpips_sizing_loss_basis(
    tmp_path: Path,
) -> None:
    db = _mk_db(tmp_path / "cal.db")
    bridge = _mk_live_bridge(order_calc_return=-1797.0, symbol_info=_xau_symbol_info())
    pm = PositionManager(bridge=bridge, db_manager=db)
    xau_pipe = build_calibrated_execution_pipeline(
        "XAUUSD",
        bridge=bridge,
        position_manager=pm,
        db_manager=db,
        execution_enabled=True,
        cost_config_path=FP_COST_CONFIG,
        use_live_symbol_info=True,
        allocation_profile="adjusted_012_cons",
    )
    assert xau_pipe.sizing_loss_basis == "mt5_order_calc_profit"
    assert xau_pipe.verify_order_calc_profit is True

    nas_pipe = build_calibrated_execution_pipeline(
        "NAS100",
        bridge=bridge,
        position_manager=pm,
        db_manager=db,
        execution_enabled=True,
        cost_config_path=FP_COST_CONFIG,
        use_live_symbol_info=True,
        allocation_profile="adjusted_012_cons",
    )
    assert nas_pipe.sizing_loss_basis == "mt5_order_calc_profit"
    assert nas_pipe.verify_order_calc_profit is True


@pytest.mark.parametrize(
    ("entry", "sl", "tp", "mt5_profit", "expected_lot"),
    [
        (3580.0, 3562.03, 3615.94, -1797.0, 0.05),
        (3580.0, 3574.00, 3592.00, -600.0, 0.15),
    ],
)
def test_mt5_order_calc_profit_sizes_xauusd_correctly_and_logs_override(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    entry: float,
    sl: float,
    tp: float,
    mt5_profit: float,
    expected_lot: float,
) -> None:
    db = _mk_db(tmp_path / "override.db")
    bridge = _mk_live_bridge(
        order_calc_return=mt5_profit,
        symbol_info=_xau_symbol_info(tick_value=0.01),
    )
    pm = PositionManager(bridge=bridge, db_manager=db)
    seen_wd_payloads: list[dict[str, object]] = []

    def _wd(payload: dict[str, object]) -> dict[str, object]:
        seen_wd_payloads.append(payload)
        return {"allowed": True, "reason": "ok"}

    pipe = ExecutionPipeline(
        adapter=_xau_adapter(tick_value=Decimal("0.01")),
        bridge=bridge,
        position_manager=pm,
        db_manager=db,
        execution_enabled=True,
        watchdog_validator=_wd,
        use_live_symbol_info=True,
        sizing_loss_basis="mt5_order_calc_profit",
    )
    with caplog.at_level(logging.WARNING, logger="aeterna.execution.pipeline"):
        out = pipe.execute_candidate(
            _xau_candidate(entry=entry, sl=sl, tp=tp),
            LedgerSnapshot(
                equity_usd=Decimal(50000),
                day_open_equity_usd=Decimal(50000),
            ),
            news_state="NORMAL",
            spread_state="NORMAL",
        )
    assert out.executed is True
    assert out.lot_size == expected_lot
    assert any(
        "ORDER_CALC_PROFIT_AUTHORITATIVE_OVERRIDE" in rec.message
        for rec in caplog.records
    )
    assert len(seen_wd_payloads) == 1
    # Watchdog receives the authoritative MT5-derived tick_value (1.0), NOT corrupted 0.01.
    assert seen_wd_payloads[0]["tick_value"] == pytest.approx(1.0)
    bridge.send_market_order.assert_called_once()


def test_mt5_order_calc_profit_fail_closed_on_missing_bad_or_sanity_breach(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = _mk_db(tmp_path / "failclosed.db")
    cand = _xau_candidate(entry=3580.0, sl=3562.03, tp=3615.94)
    ledger = LedgerSnapshot(
        equity_usd=Decimal(50000),
        day_open_equity_usd=Decimal(50000),
    )

    bad_cases: list[tuple[str, dict[str, object], str]] = [
        (
            "none_result",
            {
                "order_calc_return": None,
                "symbol_info": _xau_symbol_info(),
            },
            "order_calc_profit_rejected:",
        ),
        (
            "zero_result",
            {
                "order_calc_return": 0.0,
                "symbol_info": _xau_symbol_info(),
            },
            "order_calc_profit_rejected:",
        ),
        (
            "positive_profit_for_sl",
            {
                "order_calc_return": 1797.0,
                "symbol_info": _xau_symbol_info(),
            },
            "order_calc_profit_rejected:",
        ),
        (
            "nan_result",
            {
                "order_calc_return": float("nan"),
                "symbol_info": _xau_symbol_info(),
            },
            "order_calc_profit_rejected:",
        ),
        (
            "exception_result",
            {
                "order_calc_return": RuntimeError("terminal boom"),
                "symbol_info": _xau_symbol_info(),
            },
            "order_calc_profit_rejected:",
        ),
        (
            "missing_provider_attr",
            {
                "order_calc_return": -1797.0,
                "symbol_info": _xau_symbol_info(),
                "has_order_calc_profit": False,
            },
            "order_calc_profit_rejected:mt5_order_calc_profit_unavailable",
        ),
        (
            "sanity_below_half_contract_est",
            {
                # contract_est = 17.97 * 100 = 1797.0; -500 -> ratio 0.278x < 0.5x
                "order_calc_return": -500.0,
                "symbol_info": _xau_symbol_info(),
            },
            "order_calc_profit_sanity_failed:",
        ),
        (
            "sanity_above_double_contract_est",
            {
                # contract_est = 1797.0; -4000 -> ratio 2.226x > 2.0x
                "order_calc_return": -4000.0,
                "symbol_info": _xau_symbol_info(),
            },
            "order_calc_profit_sanity_failed:",
        ),
    ]

    for label, kwargs, expected_prefix in bad_cases:
        bridge = _mk_live_bridge(**kwargs)  # type: ignore[arg-type]
        pm = PositionManager(bridge=bridge, db_manager=db)
        pipe = ExecutionPipeline(
            adapter=_xau_adapter(),
            bridge=bridge,
            position_manager=pm,
            db_manager=db,
            execution_enabled=True,
            watchdog_validator=lambda _p: {"allowed": True},
            use_live_symbol_info=True,
            sizing_loss_basis="mt5_order_calc_profit",
        )
        with caplog.at_level(logging.CRITICAL, logger="aeterna.execution.pipeline"):
            out = pipe.execute_candidate(
                cand, ledger, news_state="NORMAL", spread_state="NORMAL"
            )
        assert out.executed is False, label
        assert out.lot_size == 0.0, label
        assert out.reason.startswith(expected_prefix), (label, out.reason)
        bridge.send_market_order.assert_not_called()

    # Provider returning AdapterContractError explicitly is also blocked fail-closed.
    err_bridge = _mk_live_bridge(
        order_calc_return=-1797.0, symbol_info=_xau_symbol_info()
    )

    def _forced_err(
        _sym: str,
        _dir: str,
        _entry: Decimal,
        _sl: Decimal,
        _lot: Decimal,
    ) -> Decimal | AdapterContractError:
        return AdapterContractError("forced_err")

    err_pipe = ExecutionPipeline(
        adapter=_xau_adapter(),
        bridge=err_bridge,
        position_manager=PositionManager(bridge=err_bridge, db_manager=db),
        db_manager=db,
        execution_enabled=True,
        watchdog_validator=lambda _p: {"allowed": True},
        use_live_symbol_info=True,
        sizing_loss_basis="mt5_order_calc_profit",
        order_calc_profit_provider=_forced_err,
    )
    out_err = err_pipe.execute_candidate(
        cand, ledger, news_state="NORMAL", spread_state="NORMAL"
    )
    assert out_err.executed is False
    assert out_err.reason == "order_calc_profit_rejected:forced_err"
    err_bridge.send_market_order.assert_not_called()


def test_default_formula_crosscheck_still_blocks_99pct_deviation(
    tmp_path: Path,
) -> None:
    db = _mk_db(tmp_path / "crosscheck.db")
    bridge = _mk_live_bridge(
        order_calc_return=-1797.0,
        symbol_info=_xau_symbol_info(tick_value=0.01),
    )
    pm = PositionManager(bridge=bridge, db_manager=db)
    pipe = ExecutionPipeline(
        adapter=_xau_adapter(tick_value=Decimal("0.01")),
        bridge=bridge,
        position_manager=pm,
        db_manager=db,
        execution_enabled=True,
        watchdog_validator=lambda _p: {"allowed": True},
        use_live_symbol_info=True,
    )
    assert pipe.sizing_loss_basis == "formula_crosscheck"
    out = pipe.execute_candidate(
        _xau_candidate(entry=3580.0, sl=3562.03, tp=3615.94),
        LedgerSnapshot(
            equity_usd=Decimal(50000),
            day_open_equity_usd=Decimal(50000),
        ),
        news_state="NORMAL",
        spread_state="NORMAL",
    )
    assert out.executed is False
    assert out.lot_size == 0.0
    assert out.reason.startswith("order_calc_profit_deviation:")
    assert "99.0000pct" in out.reason
    bridge.send_market_order.assert_not_called()


def test_resolve_db_path_supports_isolated_ledger() -> None:
    assert resolve_db_path({}) == "data/trading.db"
    assert resolve_db_path({"AETERNA_DB_PATH": "   "}) == "data/trading.db"
    assert (
        resolve_db_path({"AETERNA_DB_PATH": "data/trading_fp_trial.db"})
        == "data/trading_fp_trial.db"
    )


@pytest.mark.asyncio
async def test_offline_position_manager_wiring_syncs_and_filters_magic(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "trading_fp_trial.db"
    db = _mk_db(db_path)

    own_ticket = 440011
    foreign_ticket = 990022
    db.insert_trade(
        TradeRecord(
            trade_id=format_trade_id(own_ticket),
            timestamp_entry_utc="2026-12-24T01:00:00Z",
            pair="XAUUSD",
            direction="LONG",
            data_tag="forward_test",
            state_machine_state="NORMAL",
            regime_detected="TRENDING",
            strategy_selected="xauusd_h4_donchian16_be_trail_v1",
            confidence_score=80.0,
            hypothesis="startup sync own magic",
            entry_price=3580.0,
            sl=3562.03,
            initial_sl=3562.03,
            tp=3615.94,
            lot_size=0.05,
            partial_closed=0,
            spread_at_entry=0.33,
            model_version_id="deterministic-quant-v1",
        )
    )

    mt5_positions = [
        SimpleNamespace(
            ticket=own_ticket,
            identifier=own_ticket,
            symbol="XAUUSD",
            type=0,
            price_open=3580.0,
            volume=0.05,
            sl=3562.03,
            tp=3615.94,
            magic=DEFAULT_AETERNA_MAGIC_NUMBER,
        ),
        SimpleNamespace(
            ticket=foreign_ticket,
            identifier=foreign_ticket,
            symbol="XAUUSD",
            type=1,
            price_open=3590.0,
            volume=1.00,
            sl=3610.0,
            tp=3550.0,
            magic=999999,
        ),
    ]

    class _FakeLock:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *_args: object) -> None:
            return None

    def _positions_get(symbol: str | None = None) -> list[SimpleNamespace]:
        return [p for p in mt5_positions if symbol is None or p.symbol == symbol]

    fake_mt5 = SimpleNamespace(positions_get=_positions_get)
    mock_client = MagicMock()
    mock_client.symbol = "XAUUSD"
    mock_client.connected = True
    mock_client.lock = _FakeLock()
    mock_client.mt5 = fake_mt5

    dummy_eval = MagicMock()
    dummy_eval.evaluate_signals.return_value = []

    bundle = build_runtime_bundle(
        exness_client=mock_client,
        control_bot=MagicMock(),
        admin_chat_id=123456,
        db_path=str(db_path),
        symbol="XAUUSD",
        strategy_evaluator=dummy_eval,
        execution_enabled=True,
        cost_config_path=FP_COST_CONFIG,
        chart_candle_provider=None,
    )
    assert bundle.position_manager is not None
    assert bundle.position_manager is bundle.runtime.position_manager
    assert bundle.execution_enabled is True
    assert bundle.position_manager.magic_number == 202611

    stop_event = asyncio.Event()
    m15_event = asyncio.Event()

    async def _stop_soon() -> None:
        await asyncio.sleep(0.05)
        stop_event.set()

    await asyncio.gather(
        bundle.runtime._run_position_manager(m15_event, stop_event),
        _stop_soon(),
    )
    active = bundle.position_manager.get_active_positions()
    assert [p.ticket for p in active] == [own_ticket]
    assert foreign_ticket not in {p.ticket for p in active}
