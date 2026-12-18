# pyright: reportPrivateUsage=false
"""Unit & integration tests for Task Packet #5: LiveDecayMonitor (2-sigma), RegimePermissionMatrix, and walkforward helpers."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np

from engine.execution.broker_bridge import OrderExecutionResult
from engine.execution.pipeline import ExecutionCandidate, ExecutionPipeline
from engine.execution.position_manager import PositionManager
from engine.monitoring.decay_monitor import (
    DecayBaseline,
    LiveDecayMonitor,
    RegimePermissionMatrix,
)
from engine.risk_gate.adapter_contract import AdapterContract
from engine.risk_gate.universal_sizer import LedgerSnapshot
from engine.shared.db.database import DatabaseManager
from scripts.walkforward_long_horizon import (
    TradeSample,
    _fit_logreg,
    _learn_regime_matrix,
)


def test_live_decay_monitor_thresholds() -> None:
    mon = LiveDecayMonitor(
        DecayBaseline(
            instrument_id="XAUUSD",
            strategy_id="h4_bo",
            mean_r=0.10,
            std_r=1.0,
            min_samples=16,
            window_size=25,
        )
    )
    # Warmup (< 16) -> OK 1.0x even on losses
    for _ in range(15):
        mon.record_trade_r(-1.0)
    dec = mon.evaluate()
    assert dec.action == "OK"
    assert dec.multiplier == 1.0

    # At n=16, se = 1.0/4 = 0.25. All -1.0 -> z = (-1.0 - 0.10)/0.25 = -4.4 <= -2.0 -> PAUSE
    dec_pause = mon.record_trade_r(-1.0)
    assert dec_pause.action == "PAUSE_STRATEGY"
    assert dec_pause.multiplier == 0.0

    # Fresh monitor at -1.5sigma warning: n=16, se=0.25, target mean_live = 0.10 - 1.7*0.25 = -0.325 -> CUT_SIZE
    mon2 = LiveDecayMonitor(
        DecayBaseline(
            instrument_id="XAUUSD",
            strategy_id="h4_bo",
            mean_r=0.10,
            std_r=1.0,
            min_samples=16,
            window_size=25,
        )
    )
    for _ in range(16):
        mon2.record_trade_r(-0.325)
    dec2 = mon2.evaluate()
    assert dec2.action == "CUT_SIZE"
    assert dec2.multiplier == 0.5


def test_regime_matrix_and_pipeline_gating(tmp_path: Path) -> None:
    db = DatabaseManager(str(tmp_path / "decay.db"))
    db.init_db()
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO model_registry (model_version, training_date_utc, data_range, hyperparameters, backtest_metrics, status) "
            "VALUES ('deterministic-quant-v1', '2026-12-16T00:00:00Z', '2020-2026', '{}', '{}', 'active')"
        )

    bridge = MagicMock()
    bridge.send_market_order.return_value = OrderExecutionResult(
        success=True, order_ticket=9001, executed_price=2600.0, sl_price=2590.0, tp_price=2625.0
    )
    pm = PositionManager(bridge=bridge)
    adapter = AdapterContract(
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
    ledger = LedgerSnapshot(
        equity_usd=Decimal(50000),
        day_open_equity_usd=Decimal(50000),
        realized_loss_usd_today=Decimal(0),
        active_positions=0,
        trades_today=0,
    )
    cand = ExecutionCandidate(
        signal_id="SIG-D1",
        symbol="XAUUSDm",
        direction="BUY",
        entry_price=2600.0,
        sl_price=2590.0,
        tp_price=2625.0,
        strategy_id="h4_bo",
        regime_detected="TRENDING_BULLISH",
        confidence_score=75.0,
        hypothesis="H4 breakout",
        spread_at_entry=0.34,
    )

    mat = RegimePermissionMatrix({"LOW_VOL|SIDEWAYS": "BLOCK_0X", "HIGH_VOL|TRENDING": "HALF_SIZE_0_5X"})
    mon = LiveDecayMonitor(DecayBaseline("XAUUSD", "h4_bo", mean_r=0.10, std_r=1.0, min_samples=4, window_size=10))

    pipe = ExecutionPipeline(
        adapter=adapter,
        bridge=bridge,
        position_manager=pm,
        db_manager=db,
        execution_enabled=True,
        watchdog_validator=lambda _p: {"allowed": True, "reason": "ok"},
        decay_monitor=mon,
        regime_matrix=mat,
    )

    # 1. Blocked by regime_matrix
    out_blk = pipe.execute_candidate(cand, ledger, vol_state="LOW_VOL", trend_state="SIDEWAYS")
    assert out_blk.executed is False
    assert out_blk.reason == "regime_blocked:LOW_VOL|SIDEWAYS"

    # 2. Allowed at 0.5x lot in HALF_SIZE_0_5X regime
    out_half = pipe.execute_candidate(cand, ledger, vol_state="HIGH_VOL", trend_state="TRENDING")
    assert out_half.executed is True
    assert out_half.lot_size == 0.12

    # 3. Decay breach pauses strategy
    for _ in range(4):
        mon.record_trade_r(-1.0)
    out_dec = pipe.execute_candidate(cand, ledger, vol_state="HIGH_VOL", trend_state="TRENDING")
    assert out_dec.executed is False
    assert out_dec.reason.startswith("decay_paused:")


def test_walkforward_helpers_learn_matrix_and_logreg() -> None:
    samps = [
        TradeSample(2024, 1_700_000_000 + i * 100, "LOW_VOL", "SIDEWAYS", "RATE_RISING", -0.25, -0.35, (0.2, -0.1, 0.8, 0.1, 0.45))
        for i in range(12)
    ] + [
        TradeSample(2024, 1_700_100_000 + i * 100, "HIGH_VOL", "TRENDING", "RATE_FLAT_CUT", 0.40, 0.30, (0.7, 0.5, 1.3, 0.6, 0.60))
        for i in range(12)
    ]
    mat = _learn_regime_matrix(samps)
    assert mat["LOW_VOL|SIDEWAYS"] == "BLOCK_0X"
    assert mat["HIGH_VOL|TRENDING"] == "ALLOW_1X"

    X = np.asarray([s.features for s in samps], dtype=float)
    y = np.asarray([1.0 if s.net_r_1x > 0 else 0.0 for s in samps], dtype=float)
    w, b = _fit_logreg(X, y)
    assert w.shape == (5,)
    assert np.isfinite(b)
