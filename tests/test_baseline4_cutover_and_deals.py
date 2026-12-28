# pyright: reportPrivateUsage=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportAttributeAccessIssue=false
"""Unit tests for BASELINE_4 main cutover, Kronos bypass, full DEAL_ENTRY_IN+OUT commission, and read-only probe."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from engine.execution.pipeline import TradeReconciliationRecorder
from engine.execution.trial_telemetry import (
    TrialTelemetryWriter,
    aggregate_position_deals,
)
from engine.main import build_baseline4_bundles, resolve_instrument_ids
from engine.models import CandleRecord, TradeRecord
from engine.runtime.bootstrap import _BypassKronosRegimeEngine
from engine.runtime.instrument_registry import BASELINE4_SLEEVE_IDS
from engine.shared.cost_model import ConfigurationError
from engine.shared.db.database import DatabaseManager
from scripts.probe_fp_trial_specs import probe_symbol_specs

ROOT = Path(__file__).resolve().parents[1]
FP_CONFIG = ROOT / "config" / "cost_models_fundingpips_50k.yaml"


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


def test_resolve_baseline4_token_and_fail_closed_server_guard(tmp_path: Path) -> None:
    assert (
        resolve_instrument_ids({"AETERNA_INSTRUMENT_IDS": "BASELINE_4"})
        == BASELINE4_SLEEVE_IDS
    )
    db = _mk_db(tmp_path / "b4_cutover.db")
    client = MagicMock()
    client.connected = True
    client.symbol = "XAUUSD"
    client.lock = MagicMock()
    client.mt5 = SimpleNamespace(symbol_select=lambda _s, _v: True)

    with pytest.raises(ConfigurationError):
        build_baseline4_bundles(
            base_exness_client=client,
            control_bot=MagicMock(),
            admin_chat_id=1,
            db_manager=db,
            calendar_snapshot_path=None,
            server_name="Exness-Real",
            cost_config_path=FP_CONFIG,
            db_path=str(tmp_path / "b4_cutover.db"),
            telemetry_dir=tmp_path,
        )
    with pytest.raises(ConfigurationError):
        build_baseline4_bundles(
            base_exness_client=client,
            control_bot=MagicMock(),
            admin_chat_id=1,
            db_manager=db,
            calendar_snapshot_path=None,
            server_name=None,
            cost_config_path=FP_CONFIG,
            db_path=str(tmp_path / "b4_cutover.db"),
            telemetry_dir=tmp_path,
        )


@pytest.mark.asyncio
async def test_baseline4_bundles_bypass_kronos_with_short_h4_history(
    tmp_path: Path,
) -> None:
    db = _mk_db(tmp_path / "b4_bypass.db")
    client = MagicMock()
    client.connected = True
    client.symbol = "XAUUSD"
    client.lock = MagicMock()
    client.mt5 = SimpleNamespace(symbol_select=lambda _s, _v: True)

    bundles = build_baseline4_bundles(
        base_exness_client=client,
        control_bot=MagicMock(),
        admin_chat_id=1,
        db_manager=db,
        calendar_snapshot_path=None,
        server_name="FundingPips-Trial",
        execution_enabled=False,
        cost_config_path=FP_CONFIG,
        db_path=str(tmp_path / "b4_bypass.db"),
        telemetry_dir=tmp_path,
    )
    assert len(bundles) == 4
    magics = [b.position_manager.magic_number for b in bundles if b.position_manager]
    assert magics == [202611, 202621, 202622, 202623]
    for b in bundles:
        assert b.loop_b.bypass_kronos is True
        assert isinstance(
            b.loop_b.kronos_engine._inner._inner, _BypassKronosRegimeEngine
        )

    # Confirm short H4 history (< 512 bars) passes without ValueError
    base_dt = datetime(2026, 10, 1, 0, 0, tzinfo=UTC)
    short_h4 = [
        CandleRecord(
            pair="USDJPY",
            timeframe="H4",
            timestamp_utc=(base_dt + timedelta(hours=4 * i)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            source="fundingpips_mt5",
            open=155.0,
            high=155.5,
            low=154.5,
            close=155.2,
            tick_volume=100,
        )
        for i in range(50)
    ]
    short_h1 = [
        CandleRecord(
            pair="USDJPY",
            timeframe="H1",
            timestamp_utc=(base_dt + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            source="fundingpips_mt5",
            open=155.0,
            high=155.2,
            low=154.8,
            close=155.1,
            tick_volume=50,
        )
        for i in range(120)
    ]
    b_h1 = bundles[2]  # USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD
    b_h1.loop_b.exness_client = SimpleNamespace(
        lock=MagicMock(),
        fetch_recent_candles=lambda tf, _cnt: short_h1 if tf == "H1" else short_h4,
    )
    bar_ts = int((base_dt + timedelta(hours=110)).timestamp())
    bar_ts -= bar_ts % 900
    h1_ctx, h4_ctx = b_h1.loop_b._fetch_context(bar_ts)
    assert len(h1_ctx) == 100
    assert len(h4_ctx) < 512
    res = b_h1.loop_b.kronos_engine.infer_regime(h4_ctx)
    assert res.temporal_assertion_passed is True


def test_record_close_aggregates_entry_and_exit_commission_and_swap(
    tmp_path: Path,
) -> None:
    db = _mk_db(tmp_path / "deals.db")
    db.insert_trade(
        TradeRecord(
            trade_id="fundingpips-trial-12345-9001",
            timestamp_entry_utc="2026-12-20T09:00:00Z",
            pair="USDJPY",
            direction="LONG",
            data_tag="forward_test",
            state_machine_state="NORMAL",
            regime_detected="TRENDING",
            strategy_selected="usdjpy_h1_session_momentum_notp_eod_v1",
            confidence_score=80.0,
            hypothesis="test",
            entry_price=155.0,
            sl=154.5,
            initial_sl=154.5,
            tp=0.0,
            lot_size=0.50,
            spread_at_entry=0.002,
            model_version_id="deterministic-quant-v1",
            account_login=12345,
            broker_server="FundingPips-Trial",
            trade_mode=0,
            magic_number=202622,
        )
    )
    tw = TrialTelemetryWriter(risk_profile="eval_2step_040", output_dir=tmp_path)
    recorder = TradeReconciliationRecorder(
        db_manager=db,
        telemetry_writer=tw,
        risk_profile_name="eval_2step_040",
        sizing_method="mt5_order_calc_profit",
    )
    fake_mt5 = SimpleNamespace(
        history_deals_get=lambda position: [
            SimpleNamespace(entry=0, profit=0.0, commission=-3.50, swap=0.0, fee=0.0),
            SimpleNamespace(
                entry=1, profit=200.0, commission=-3.50, swap=-1.20, fee=0.0
            ),
        ]
    )
    totals = aggregate_position_deals(
        fake_mt5.history_deals_get(9001), initial_risk_usd=100.0
    )
    assert totals.commission_usd == -7.0
    assert totals.swap_usd == -1.2
    assert totals.total_net_pnl_usd == pytest.approx(191.8)
    assert totals.net_r == pytest.approx(1.918)

    ok = recorder.record_close(
        trade_id="fundingpips-trial-12345-9001",
        exit_price=155.60,
        pnl_usd=200.0,
        pnl_pips=60.0,
        exit_reason="pre_rollover_force",
        position_id=9001,
        mt5_client=fake_mt5,
        initial_risk_usd=100.0,
        sleeve_id="USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD",
        magic_number=202622,
    )
    assert ok is True
    rec = tw.path.read_text(encoding="utf-8").strip()
    assert '"commission_usd": -7.0' in rec
    assert '"swap_usd": -1.2' in rec
    assert '"net_r": 1.918' in rec


def test_probe_fp_trial_specs_read_only_mock() -> None:
    fake_info = SimpleNamespace(
        trade_contract_size=20.0,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=50.0,
        trade_tick_size=0.01,
        trade_stops_level=0,
        trade_freeze_level=0,
        point=0.01,
        swap_long=-7.33,
        swap_short=-1.33,
        swap_mode=5,
    )
    fake_mt5 = SimpleNamespace(
        symbol_info=lambda s: fake_info if s == "NDX100" else None,
        symbol_select=lambda _s, _v: True,
        symbol_info_tick=lambda _s: SimpleNamespace(bid=21000.0, ask=21001.6),
        copy_rates_from_pos=lambda _s, _tf, _p, _n: [1] * 600,
        order_calc_profit=lambda _t, _s, vol, _o, _c: -20.0 * vol,
    )
    assert not hasattr(fake_mt5, "order_send")
    rep = probe_symbol_specs(fake_mt5, ("NDX100", "SPX500"))
    assert rep["NDX100"]["available"] is True
    assert rep["NDX100"]["trade_contract_size"] == 20.0
    assert rep["NDX100"]["h4_bars_available"] == 600
    assert rep["SPX500"]["available"] is False
