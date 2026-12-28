# pyright: reportPrivateUsage=false
"""Deterministic unit tests for FundingPips parity patch (Probe, Daily Base, -15m Flat)."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

from engine.execution.broker_bridge import ExnessBrokerBridge, PartialCloseResult
from engine.execution.emergency_handler import EmergencyHandler
from engine.execution.position_manager import PositionManager, PositionState
from engine.models import SystemStateRecord
from engine.risk_gate.adapter_contract import (
    AdapterContractError,
    build_adapter_contract_from_mt5_symbol_info,
    estimate_loss_per_lot_mt5,
)
from engine.runtime.loop_a import FastTickLoopA
from engine.runtime.loop_b import AnalysisLoopB
from engine.shared.cost_model import (
    intraday_flat_cutoff_epoch,
    is_at_or_after_intraday_flat_open,
    is_intraday_flat_bar_close,
    load_cost_model,
)
from engine.shared.db.database import DatabaseManager
from scripts.compare_exness_vs_prop_4sleeve import (
    _build_prop_cost_models,
    compute_fundingpips_daily_loss_stats,
)
from scripts.probe_prop_specs import (
    _check_order_calc_profit_parity,
    run_prop_probe,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FUNDINGPIPS_YAML = REPO_ROOT / "config" / "cost_models_fundingpips_50k.yaml"
EXNESS_YAML = REPO_ROOT / "config" / "cost_models.yaml"


def test_day_open_balance_idempotent_migration_and_legacy_rebuild(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy_wp3.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE system_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            state TEXT NOT NULL,
            current_spread REAL NOT NULL,
            spread_baseline REAL NOT NULL,
            spread_z_score REAL NOT NULL,
            active_positions_count INTEGER NOT NULL CHECK (active_positions_count IN (0, 1)),
            equity_usd REAL NOT NULL,
            daily_pnl_usd REAL NOT NULL,
            trades_today_count INTEGER NOT NULL,
            last_news_event TEXT,
            last_updated_utc TEXT NOT NULL,
            account_login INTEGER,
            broker_server TEXT,
            trade_mode INTEGER,
            initial_balance_usd REAL,
            peak_equity_usd REAL,
            day_open_equity_usd REAL,
            day_open_utc TEXT,
            last_heartbeat_utc TEXT
        );
        INSERT INTO system_state VALUES (
            1, 'NORMAL', 0.2, 0.2, 0.0, 1, 49800.0, -200.0, 1, NULL,
            '2026-12-22T00:00:00Z', 12345, 'FundingPips-Trial', 0,
            50000.0, 50500.0, 50000.0, '2026-12-21T22:00:00Z', '2026-12-22T00:00:00Z'
        );
        """
    )
    conn.commit()
    conn.close()

    db = DatabaseManager(db_path)
    db.init_db()
    db.init_db()  # idempotent second pass

    st = db.get_system_state()
    assert st is not None
    assert st.day_open_balance_usd is None
    assert st.day_open_equity_usd == 50000.0

    # Round-trip persist day_open_balance_usd cleanly.
    db.set_system_state(
        SystemStateRecord(
            state="NORMAL",
            current_spread=0.2,
            spread_baseline=0.2,
            spread_z_score=0.0,
            active_positions_count=1,
            equity_usd=49800.0,
            daily_pnl_usd=-200.0,
            trades_today_count=1,
            last_updated_utc="2026-12-22T00:05:00Z",
            account_login=12345,
            broker_server="FundingPips-Trial",
            trade_mode=0,
            initial_balance_usd=50000.0,
            peak_equity_usd=50500.0,
            day_open_balance_usd=50250.0,
            day_open_equity_usd=50000.0,
            day_open_utc="2026-12-21T22:00:00Z",
            last_heartbeat_utc="2026-12-22T00:05:00Z",
        )
    )
    st2 = db.get_system_state()
    assert st2 is not None
    assert st2.day_open_balance_usd == 50250.0
    assert st2.day_open_equity_usd == 50000.0


def test_emergency_handler_preserves_day_open_balance_usd(tmp_path: Path) -> None:
    db = DatabaseManager(tmp_path / "emg.db")
    db.init_db()
    db.set_system_state(
        SystemStateRecord(
            state="NORMAL",
            current_spread=0.3,
            spread_baseline=0.2,
            spread_z_score=0.5,
            active_positions_count=2,
            equity_usd=49900.0,
            daily_pnl_usd=-100.0,
            trades_today_count=2,
            last_updated_utc="2026-12-23T10:00:00Z",
            account_login=22222,
            broker_server="FundingPips-Trial",
            trade_mode=0,
            initial_balance_usd=50000.0,
            peak_equity_usd=50400.0,
            day_open_balance_usd=50350.0,
            day_open_equity_usd=50000.0,
            day_open_utc="2026-12-22T22:00:00Z",
            last_heartbeat_utc="2026-12-23T10:00:00Z",
        )
    )
    handler = EmergencyHandler(
        db_manager=db, lockfile_path=tmp_path / "EMERGENCY_KILLSWITCH.lock"
    )
    assert handler.set_system_state_paused() is True
    st_paused = db.get_system_state()
    assert st_paused is not None and st_paused.state == "PAUSED"
    assert st_paused.day_open_balance_usd == 50350.0
    assert st_paused.day_open_equity_usd == 50000.0

    assert handler.set_system_state_normal() is True
    st_norm = db.get_system_state()
    assert st_norm is not None and st_norm.state == "NORMAL"
    assert st_norm.day_open_balance_usd == 50350.0
    assert st_norm.day_open_equity_usd == 50000.0


def test_loop_a_backfills_and_rolls_day_open_balance_usd(tmp_path: Path) -> None:
    db = DatabaseManager(tmp_path / "loopa_bal.db")
    db.init_db()

    class _FakeLock:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *_args: object) -> None:
            return None

    fake_client = SimpleNamespace(
        lock=_FakeLock(),
        login=22222,
        server="FundingPips-Trial",
        expected_trade_mode=0,
        mt5=SimpleNamespace(
            account_info=lambda: SimpleNamespace(
                equity=50100.0,
                balance=50300.0,
                profit=-200.0,
                login=22222,
                server="FundingPips-Trial",
                trade_mode=0,
            ),
            positions_get=list,
        ),
    )
    loop_a = FastTickLoopA(
        exness_client=fake_client,  # type: ignore[arg-type]
        state_machine=SimpleNamespace(state="NORMAL", baseline=0.2, z_score=0.0),  # type: ignore[arg-type]
        db_manager=db,
        m15_event=asyncio.Event(),
        symbol="XAUUSD",
    )
    loop_a._sync_system_state_snapshot(0.3, datetime(2026, 12, 23, 12, 0, tzinfo=UTC))
    st = db.get_system_state()
    assert st is not None
    assert st.day_open_balance_usd == 50300.0
    assert st.day_open_equity_usd == 50300.0

    # Simulate stale pre-migration row (day_open_balance_usd=None, same trading day).
    db.set_system_state(
        SystemStateRecord(
            state="NORMAL",
            current_spread=0.3,
            spread_baseline=0.2,
            spread_z_score=0.0,
            active_positions_count=0,
            equity_usd=50100.0,
            daily_pnl_usd=-200.0,
            trades_today_count=0,
            last_updated_utc=st.last_updated_utc,
            account_login=22222,
            broker_server="FundingPips-Trial",
            trade_mode=0,
            initial_balance_usd=50000.0,
            peak_equity_usd=50300.0,
            day_open_balance_usd=None,
            day_open_equity_usd=50000.0,
            day_open_utc=st.day_open_utc,
            last_heartbeat_utc=st.last_heartbeat_utc,
        )
    )
    loop_a._sync_system_state_snapshot(0.3, datetime(2026, 12, 23, 12, 5, tzinfo=UTC))
    st_backfill = db.get_system_state()
    assert st_backfill is not None
    assert st_backfill.day_open_balance_usd == 50300.0
    assert st_backfill.day_open_equity_usd == 50000.0  # preserved existing equity base


def test_simulator_daily_loss_uses_max_balance_and_equity_and_reports_honestly() -> (
    None
):
    # Trade exits on 2026-07-15 18:00 UTC (summer trading day 2026-07-14T21:00Z -> key 2026-07-14)
    ep_day1 = int(datetime(2026, 7, 15, 18, 0, tzinfo=UTC).timestamp())
    # Trade exits on 2026-07-15 21:05 UTC (after summer reset 21:00 UTC -> key 2026-07-15)
    ep_day2 = int(datetime(2026, 7, 15, 21, 5, tzinfo=UTC).timestamp())

    # Without floating snapshots (or empty dicts) -> honest UNAVAILABLE_TRADE_CLOSE_ONLY
    res_close_only = compute_fundingpips_daily_loss_stats(
        [(ep_day1, -500.0), (ep_day2, -300.0)],
        initial_equity_usd=50_000.0,
        opening_equity_by_day={},
        min_intraday_equity_by_day={},
    )
    assert res_close_only["intraday_floating_status"] == "UNAVAILABLE_TRADE_CLOSE_ONLY"
    assert res_close_only["n_trading_days_with_exits"] == 2
    assert res_close_only["worst_daily_loss_pct"] == pytest.approx(1.0, abs=1e-4)

    # Case A: opening_balance (50000) > opening_equity (49500) -> base = 50000
    res_bal_gt_eq = compute_fundingpips_daily_loss_stats(
        [(ep_day1, -100.0)],
        initial_equity_usd=50_000.0,
        opening_equity_by_day={"2026-07-14": 49_500.0},
        min_intraday_equity_by_day={"2026-07-14": 49_000.0},
    )
    assert res_bal_gt_eq["intraday_floating_status"] == "PROVIDED"
    assert res_bal_gt_eq["worst_day_daily_base_usd"] == 50_000.0
    assert res_bal_gt_eq["worst_daily_loss_pct"] == pytest.approx(2.0, abs=1e-4)

    # Case B: opening_equity (50600) > opening_balance (50000) -> base = 50600
    res_eq_gt_bal = compute_fundingpips_daily_loss_stats(
        [(ep_day1, -100.0)],
        initial_equity_usd=50_000.0,
        opening_equity_by_day={"2026-07-14": 50_600.0},
        min_intraday_equity_by_day={"2026-07-14": 49_588.0},
    )
    assert res_eq_gt_bal["worst_day_daily_base_usd"] == 50_600.0
    assert res_eq_gt_bal["worst_daily_loss_pct"] == pytest.approx(2.0, abs=1e-4)


def test_fundingpips_intraday_flat_minus_15m_buffer_ssot() -> None:
    nas_fp = load_cost_model("NAS100", config_path=FUNDINGPIPS_YAML)
    sched = nas_fp.execution_profile.intraday_flat
    assert sched is not None
    assert (sched.weekday_cutoff_edt_hour, sched.weekday_cutoff_edt_minute) == (20, 30)
    assert (sched.weekday_cutoff_est_hour, sched.weekday_cutoff_est_minute) == (21, 30)
    assert sched.friday_early_close_minutes == 60

    # Summer Wed (EDT): 20:30 UTC
    wed_edt = int(datetime(2026, 7, 15, 14, 0, tzinfo=UTC).timestamp())
    assert intraday_flat_cutoff_epoch(wed_edt, sched) == int(
        datetime(2026, 7, 15, 20, 30, tzinfo=UTC).timestamp()
    )
    assert (
        is_at_or_after_intraday_flat_open(
            int(datetime(2026, 7, 15, 20, 29, tzinfo=UTC).timestamp()), sched
        )
        is False
    )
    assert (
        is_at_or_after_intraday_flat_open(
            int(datetime(2026, 7, 15, 20, 30, tzinfo=UTC).timestamp()), sched
        )
        is True
    )

    # Winter Wed (EST): 21:30 UTC
    wed_est = int(datetime(2026, 1, 14, 14, 0, tzinfo=UTC).timestamp())
    assert intraday_flat_cutoff_epoch(wed_est, sched) == int(
        datetime(2026, 1, 14, 21, 30, tzinfo=UTC).timestamp()
    )

    # Friday EDT: 19:30 UTC; Friday EST: 20:30 UTC
    fri_edt = int(datetime(2026, 7, 17, 14, 0, tzinfo=UTC).timestamp())
    assert intraday_flat_cutoff_epoch(fri_edt, sched) == int(
        datetime(2026, 7, 17, 19, 30, tzinfo=UTC).timestamp()
    )
    fri_est = int(datetime(2026, 1, 16, 14, 0, tzinfo=UTC).timestamp())
    assert intraday_flat_cutoff_epoch(fri_est, sched) == int(
        datetime(2026, 1, 16, 20, 30, tzinfo=UTC).timestamp()
    )
    assert (
        is_intraday_flat_bar_close(
            int(datetime(2026, 7, 17, 19, 15, tzinfo=UTC).timestamp()), 900, sched
        )
        is True
    )

    # Comparator MUST read intraday_flat from prop YAML (20:30/21:30), NOT Exness YAML (20:45/21:45).
    prop_doc = yaml.safe_load(FUNDINGPIPS_YAML.read_text(encoding="utf-8"))
    models = _build_prop_cost_models(prop_doc, EXNESS_YAML)
    nas_flat = models["USTECm"].execution_profile.intraday_flat
    assert nas_flat is not None
    assert (nas_flat.weekday_cutoff_edt_hour, nas_flat.weekday_cutoff_edt_minute) == (
        20,
        30,
    )
    assert (nas_flat.weekday_cutoff_est_hour, nas_flat.weekday_cutoff_est_minute) == (
        21,
        30,
    )


def test_loop_b_and_position_manager_enforce_new_cutoffs_bypassing_news_guard(
    tmp_path: Path,
) -> None:
    nas_fp = load_cost_model("NAS100", config_path=FUNDINGPIPS_YAML)
    sched = nas_fp.execution_profile.intraday_flat
    assert sched is not None

    # 1. LoopB blocks M15 bar closing at Friday 19:30 EDT (bar open 19:15 UTC)
    db = DatabaseManager(tmp_path / "loopb_flat.db")
    db.init_db()
    loop_b = AnalysisLoopB(
        exness_client=MagicMock(),
        kronos_engine=MagicMock(),
        strategy_evaluator=MagicMock(),
        state_machine=SimpleNamespace(state="NORMAL"),  # type: ignore[arg-type]
        db_manager=db,
        symbol="NDX100",
        intraday_flat_schedule=sched,
    )
    bar_fri_1915_edt = int(datetime(2026, 7, 17, 19, 15, tzinfo=UTC).timestamp())
    res = asyncio.run(loop_b.run_once(bar_fri_1915_edt))
    assert res is None
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT reason_blocked, details FROM blocked_signals LIMIT 1"
        ).fetchone()
    assert row is not None
    assert "intraday_flat_cutoff_active" in str(row["details"])

    # 2. PositionManager force-closes at 20:30 EDT and 20:30 EST Friday even when news guard is active
    bridge = MagicMock(spec=ExnessBrokerBridge)
    bridge.close_partial_position.return_value = PartialCloseResult(
        success=True,
        closed_ticket=701,
        new_ticket=None,
        closed_lot=0.1,
        remaining_lot=0.0,
        executed_price=27500.0,
    )

    def _always_in_guard(*_args: object, **_kwargs: object) -> bool:
        return True

    news_filter = SimpleNamespace(is_in_exit_guard_window=_always_in_guard)
    pm = PositionManager(
        bridge=bridge,
        intraday_flat_schedule=sched,
        news_filter=news_filter,
        news_exit_guard_minutes=10,
    )
    pos = PositionState(
        ticket=701,
        position_identifier=701,
        symbol="NDX100",
        direction="BUY",
        open_price=27400.0,
        current_lot=0.1,
        initial_sl=27350.0,
        current_sl=27350.0,
        tp=27550.0,
        initial_r_pts=50.0,
        spread_at_entry_usd=1.0,
    )
    # 19:29 Friday EDT -> not due
    _, c_before = pm.evaluate_intraday_flat_close(
        pos, current_utc=datetime(2026, 7, 17, 19, 29, tzinfo=UTC)
    )
    assert c_before is None
    # 19:30 Friday EDT -> force-closed despite active news guard
    closed_pos, c_at = pm.evaluate_intraday_flat_close(
        pos, current_utc=datetime(2026, 7, 17, 19, 30, tzinfo=UTC)
    )
    assert c_at is not None and c_at.success is True
    assert closed_pos.current_lot == 0.0
    # 20:30 Friday EST -> force-closed despite active news guard
    closed_pos_est, c_est = pm.evaluate_intraday_flat_close(
        pos, current_utc=datetime(2026, 1, 16, 20, 30, tzinfo=UTC)
    )
    assert c_est is not None and c_est.success is True
    assert closed_pos_est.current_lot == 0.0


def test_order_calc_profit_parity_usdjpy_ndx100_xau_and_fail_closed() -> None:
    class _FakeCalcMT5:
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1

        def __init__(self, values: dict[tuple[int, str], float | None]) -> None:
            self._values = values

        def order_calc_profit(
            self,
            action: int,
            symbol: str,
            volume: float,
            price_open: float,
            price_close: float,
        ) -> float | None:
            del volume, price_open, price_close
            return self._values[(action, symbol)]

    # USDJPY match within 0.002%
    jpy_mt5 = _FakeCalcMT5({(0, "USDJPY"): -154.40, (1, "USDJPY"): -154.40})
    jpy_res = _check_order_calc_profit_parity(
        jpy_mt5,
        "USDJPY",
        {
            "broker_symbol": "USDJPY",
            "ref_bid": 161.92,
            "ref_ask": 161.921,
            "tick_size": 0.001,
            "tick_value": 0.617585,
            "trade_tick_value_loss": 0.617589,
            "digits": 3,
        },
    )
    assert jpy_res["status"] == "OK"
    assert jpy_res["deviation_gt_1pct"] is False

    # NDX100 contract_size=20 exact parity
    ndx_info = SimpleNamespace(
        name="NDX100",
        trade_contract_size=20.0,
        trade_tick_size=0.01,
        trade_tick_value=0.2,
        trade_tick_value_loss=0.2,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=10.0,
        point=0.01,
        digits=2,
    )
    ndx_adapter = build_adapter_contract_from_mt5_symbol_info(
        ndx_info,
        instrument_id="NAS100",
        venue_symbol="NDX100",
        risk_cap_pct=Decimal("0.0012"),
    )
    assert not isinstance(ndx_adapter, AdapterContractError)
    ndx_mt5 = _FakeCalcMT5({(0, "NDX100"): -700.0, (1, "NDX100"): -700.0})
    ndx_res = _check_order_calc_profit_parity(
        ndx_mt5,
        "NAS100",
        {
            "broker_symbol": "NDX100",
            "ref_bid": 27623.39,
            "ref_ask": 27624.39,
            "tick_size": 0.01,
            "tick_value": 0.2,
            "trade_tick_value_loss": 0.2,
            "digits": 2,
        },
    )
    assert ndx_res["status"] == "OK"
    assert ndx_res["max_abs_deviation_pct"] == 0.0

    # FundingPips-Trial XAUUSD 100x tick_value anomaly MUST be flagged DEVIATION_GT_1PCT
    xau_mt5 = _FakeCalcMT5({(0, "XAUUSD"): -600.0, (1, "XAUUSD"): -600.0})
    xau_res = _check_order_calc_profit_parity(
        xau_mt5,
        "XAUUSD",
        {
            "broker_symbol": "XAUUSD",
            "ref_bid": 3579.72,
            "ref_ask": 3579.93,
            "tick_size": 0.01,
            "tick_value": 0.01,
            "trade_tick_value_loss": 0.01,
            "digits": 2,
        },
    )
    assert xau_res["status"] == "DEVIATION_GT_1PCT"
    assert xau_res["deviation_gt_1pct"] is True
    assert xau_res["max_abs_deviation_pct"] == 99.0

    # Fail-closed when order_calc_profit returns None / 0 / positive on SL
    for bad_val in (None, 0.0, 25.0):
        bad_mt5 = _FakeCalcMT5({(0, "USDJPY"): bad_val})
        err = estimate_loss_per_lot_mt5(
            bad_mt5,
            venue_symbol="USDJPY",
            direction="BUY",
            entry_price=Decimal("161.92"),
            sl_price=Decimal("161.67"),
        )
        assert isinstance(err, AdapterContractError)

    # Infinity input must fail closed before calling MT5
    inf_err = estimate_loss_per_lot_mt5(
        jpy_mt5,
        venue_symbol="USDJPY",
        direction="BUY",
        entry_price=Decimal("Infinity"),
        sl_price=Decimal("161.67"),
    )
    assert isinstance(inf_err, AdapterContractError)

    # Parity check returning ERROR on both directions must NOT report status=OK
    err_mt5 = _FakeCalcMT5({(0, "USDJPY"): None, (1, "USDJPY"): 0.0})
    err_res = _check_order_calc_profit_parity(
        err_mt5,
        "USDJPY",
        {
            "broker_symbol": "USDJPY",
            "ref_bid": 161.92,
            "ref_ask": 161.921,
            "tick_size": 0.001,
            "tick_value": 0.617585,
            "trade_tick_value_loss": 0.617589,
            "digits": 3,
        },
    )
    assert err_res["status"] == "ERROR"


def test_get_trades_summary_since_utc_excludes_prior_ny_day_same_utc_date(
    tmp_path: Path,
) -> None:
    from engine.models import TradeRecord

    db = DatabaseManager(tmp_path / "ny_rollover.db")
    db.init_db()
    # Trade closed at 15:00 UTC (BEFORE summer NY 17:00 reset at 21:00 UTC)
    db.insert_trade(
        TradeRecord(
            trade_id="fp-22222-1",
            timestamp_entry_utc="2026-07-15T10:00:00Z",
            timestamp_exit_utc="2026-07-15T15:00:00Z",
            pair="XAUUSD",
            direction="LONG",
            data_tag="forward_test",
            state_machine_state="NORMAL",
            regime_detected="TRENDING",
            strategy_selected="xau_h4",
            confidence_score=70.0,
            hypothesis="before reset",
            entry_price=3500.0,
            exit_price=3490.0,
            sl=3490.0,
            tp=3530.0,
            lot_size=0.01,
            exit_reason="sl_hit",
            pnl_usd=-100.0,
            spread_at_entry=0.3,
            model_version_id="v1.0.0-rulebased",
            account_login=22222,
            broker_server="FundingPips-Trial",
            trade_mode=0,
        )
    )
    # Trade closed at 21:30 UTC (AFTER summer NY 17:00 reset at 21:00 UTC)
    db.insert_trade(
        TradeRecord(
            trade_id="fp-22222-2",
            timestamp_entry_utc="2026-07-15T21:05:00Z",
            timestamp_exit_utc="2026-07-15T21:30:00Z",
            pair="BTCUSD",
            direction="LONG",
            data_tag="forward_test",
            state_machine_state="NORMAL",
            regime_detected="TRENDING",
            strategy_selected="btc_h4",
            confidence_score=70.0,
            hypothesis="after reset",
            entry_price=47000.0,
            exit_price=47200.0,
            sl=46500.0,
            tp=48500.0,
            lot_size=0.01,
            exit_reason="manual_emergency",
            pnl_usd=25.0,
            spread_at_entry=4.0,
            model_version_id="v1.0.0-rulebased",
            account_login=22222,
            broker_server="FundingPips-Trial",
            trade_mode=0,
        )
    )
    cnt, pnl = db.get_trades_summary_since_utc(
        datetime(2026, 7, 15, 21, 0, tzinfo=UTC),
        account_login=22222,
        broker_server="FundingPips-Trial",
    )
    assert cnt == 1
    assert pnl == pytest.approx(25.0)


def test_probe_preserves_btcusd_verified_trial_fill_and_isolates_fx_candidates(
    tmp_path: Path,
) -> None:
    prop_yaml = tmp_path / "cost_models_fundingpips_50k.yaml"
    prop_yaml.write_text(FUNDINGPIPS_YAML.read_text(encoding="utf-8"), encoding="utf-8")

    class _FakeMT5Six:
        COPY_TICKS_INFO = 1
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1

        def __init__(self) -> None:
            self._syms: dict[str, Any] = {
                "XAUUSD": SimpleNamespace(
                    digits=2,
                    point=0.01,
                    trade_tick_size=0.01,
                    trade_tick_value=0.01,
                    trade_tick_value_loss=0.01,
                    trade_contract_size=100.0,
                    volume_min=0.01,
                    volume_step=0.01,
                    volume_max=5.0,
                    trade_stops_level=0,
                    currency_profit="USD",
                    bid=3580.0,
                    ask=3580.33,
                    spread=33,
                    swap_mode=1,
                    swap_long=-67.986,
                    swap_short=25.026,
                    swap_rollover3days=3,
                ),
                "NDX100": SimpleNamespace(
                    digits=2,
                    point=0.01,
                    trade_tick_size=0.01,
                    trade_tick_value=0.2,
                    trade_tick_value_loss=0.2,
                    trade_contract_size=20.0,
                    volume_min=0.01,
                    volume_step=0.01,
                    volume_max=10.0,
                    trade_stops_level=0,
                    currency_profit="USD",
                    bid=27600.0,
                    ask=27601.0,
                    spread=100,
                    swap_mode=5,
                    swap_long=-7.33,
                    swap_short=-1.33,
                    swap_rollover3days=5,
                ),
                "BTCUSD": SimpleNamespace(
                    digits=2,
                    point=0.01,
                    trade_tick_size=0.01,
                    trade_tick_value=0.01,
                    trade_tick_value_loss=0.01,
                    trade_contract_size=1.0,
                    volume_min=0.01,
                    volume_step=0.01,
                    volume_max=1.0,
                    trade_stops_level=5,
                    currency_profit="USD",
                    bid=46641.05,
                    ask=46661.05,
                    spread=2000,
                    swap_mode=5,
                    swap_long=-40.1,
                    swap_short=10.1,
                    swap_rollover3days=5,
                ),
                "USDJPY": SimpleNamespace(
                    digits=3,
                    point=0.001,
                    trade_tick_size=0.001,
                    trade_tick_value=0.6175,
                    trade_tick_value_loss=0.6176,
                    trade_contract_size=100000.0,
                    volume_min=0.01,
                    volume_step=0.01,
                    volume_max=10.0,
                    trade_stops_level=0,
                    currency_profit="JPY",
                    bid=161.92,
                    ask=161.921,
                    spread=1,
                    swap_mode=1,
                    swap_long=4.542,
                    swap_short=-18.868,
                    swap_rollover3days=3,
                ),
                "EURUSD": SimpleNamespace(
                    digits=5,
                    point=1e-5,
                    trade_tick_size=1e-5,
                    trade_tick_value=1.0,
                    trade_tick_value_loss=1.0,
                    trade_contract_size=100000.0,
                    volume_min=0.01,
                    volume_step=0.01,
                    volume_max=20.0,
                    trade_stops_level=0,
                    currency_profit="USD",
                    bid=1.06691,
                    ask=1.06692,
                    spread=1,
                    swap_mode=1,
                    swap_long=-8.191,
                    swap_short=3.857,
                    swap_rollover3days=3,
                ),
                "GBPUSD": SimpleNamespace(
                    digits=5,
                    point=1e-5,
                    trade_tick_size=1e-5,
                    trade_tick_value=1.0,
                    trade_tick_value_loss=1.0,
                    trade_contract_size=100000.0,
                    volume_min=0.01,
                    volume_step=0.01,
                    volume_max=20.0,
                    trade_stops_level=0,
                    currency_profit="USD",
                    bid=1.27412,
                    ask=1.27413,
                    spread=2,
                    swap_mode=1,
                    swap_long=-2.872,
                    swap_short=-1.38,
                    swap_rollover3days=3,
                ),
            }

        def initialize(self) -> bool:
            return True

        def shutdown(self) -> None:
            return None

        def last_error(self) -> tuple[int, str]:
            return (0, "OK")

        def account_info(self) -> SimpleNamespace:
            return SimpleNamespace(
                company="FundingPips Corp",
                server="FundingPips-Trial",
                currency="USD",
                balance=50000.0,
                equity=50000.0,
                trade_mode=0,
            )

        def symbol_info(self, symbol: str) -> Any:
            return self._syms.get(symbol)

        def symbol_select(self, symbol: str, enable: bool) -> bool:
            del enable
            return symbol in self._syms

        def symbol_info_tick(self, symbol: str) -> SimpleNamespace:
            s = self._syms[symbol]
            return SimpleNamespace(bid=s.bid, ask=s.ask)

        def copy_ticks_from(
            self, symbol: str, date_from: Any, count: int, flags: int
        ) -> list[dict[str, float]]:
            del date_from, count, flags
            s = self._syms[symbol]
            return [{"bid": s.bid, "ask": s.ask}]

        def order_calc_profit(
            self,
            action: int,
            symbol: str,
            volume: float,
            price_open: float,
            price_close: float,
        ) -> float:
            del action
            s = self._syms[symbol]
            dist = abs(price_open - price_close)
            if symbol == "XAUUSD":
                return -dist * 100.0 * volume
            if symbol == "USDJPY":
                return -(dist / 0.001) * 0.6176 * volume
            return -(dist / s.trade_tick_size) * s.trade_tick_value * volume

    res = run_prop_probe(
        broker_id="fundingpips",
        prop_yaml=prop_yaml,
        include_candidates=True,
        mt5_module=_FakeMT5Six(),
        now_utc=datetime(2026, 12, 23, 16, 10, tzinfo=UTC),
    )
    assert res["order_calc_profit_parity"]["XAUUSD"]["status"] == "DEVIATION_GT_1PCT"
    assert "EURUSD" in res["cost_to_sl_diagnostics"]
    assert "GBPUSD" in res["cost_to_sl_diagnostics"]

    updated = yaml.safe_load(prop_yaml.read_text(encoding="utf-8"))
    # Verified BTCUSD trial fill and manual account/rule metadata MUST stay preserved
    btc = updated["instruments"]["BTCUSD"]
    assert btc["commission_status"] == "VERIFIED_TRIAL_FILL"
    assert btc["commission_bps_rt"] == 4.0
    assert "21707246" in btc["commission_evidence"]
    assert updated["instruments"]["XAUUSD"]["slippage_bps"] == 0.38
    assert updated["probe_status"] == "VERIFIED_MT5_AND_RULES_SLIPPAGE_ASSUMPTION"
    assert "Master Swing" in updated["account_type"]

    # EURUSD & GBPUSD must live ONLY under candidate_research_instruments
    assert "EURUSD" not in updated["instruments"]
    assert "GBPUSD" not in updated["instruments"]
    assert "EURUSD" not in updated["portfolio_allocations"]["adjusted_012_cons"]
    assert "GBPUSD" not in updated["portfolio_allocations"]["adjusted_012_cons"]
    assert (
        updated["candidate_research_instruments"]["EURUSD"]["status"]
        == "CANDIDATE_RESEARCH"
    )
    assert (
        updated["candidate_research_instruments"]["GBPUSD"]["status"]
        == "CANDIDATE_RESEARCH"
    )
