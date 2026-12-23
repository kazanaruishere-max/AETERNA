# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
"""Tests for Task Packet #9: Portfolio DD, Runtime Wiring, & Probability-Scaled Sizing."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

from engine.execution.broker_bridge import OrderExecutionResult
from engine.execution.pipeline import (
    ExecutionCandidate,
    build_calibrated_execution_pipeline,
    probability_to_multiplier,
)
from engine.execution.position_manager import PositionManager
from engine.risk_gate.universal_sizer import LedgerSnapshot
from engine.runtime.instrument_registry import (
    load_calibrated_runtime_risk_profile,
    resolve_instrument_binding,
)
from engine.shared.db.database import DatabaseManager
from instruments.nas100.strategies.ny_donchian_h1 import Nas100H1NyDonchianStrategy
from instruments.xauusd.strategies.h4_calibrated import XauusdH4CalibratedStrategy
from scripts.simulate_portfolio_xau_nas import simulate_portfolio_mc


def test_portfolio_mc_passes_funded_guardrails_on_diversified_streams() -> None:
    rng = np.random.default_rng(42)
    dx = rng.choice([-1.0, 2.5], size=600, p=[0.58, 0.42])
    dn = rng.choice([-1.0, 2.0], size=600, p=[0.58, 0.42])
    mc = simulate_portfolio_mc(
        dx, dn, risk_xau_pct=0.25, risk_nas_pct=0.15, n_boot=400, seed=42
    )
    assert mc["p95_max_dd_pct"] < 6.0
    assert mc["p99_daily_loss_pct"] < 2.0


def test_calibrated_strategies_emit_signals_without_lookahead() -> None:
    n = 40
    ts_xau = pd.date_range("2025-01-01 00:00", periods=n, freq="4h", tz="UTC")
    px_xau = np.linspace(2600.0, 2700.0, n)
    px_xau[-2] = 2750.0  # Closed bar breakout
    df_xau = pd.DataFrame(
        {
            "timestamp_utc": ts_xau,
            "open": px_xau - 2,
            "high": px_xau + 4,
            "low": px_xau - 4,
            "close": px_xau,
        }
    )
    sig_xau = XauusdH4CalibratedStrategy().evaluate_signal(df_xau)
    assert sig_xau.signal_type.value == "BUY"
    assert sig_xau.exit_mode == "BE_TRAIL_1_5"

    ts_nas = pd.date_range("2025-01-02 00:00", periods=n, freq="1h", tz="UTC")
    # Force bar -2 to land at 15:00 UTC (inside 13..20 NY window)
    ts_nas = ts_nas + pd.Timedelta(hours=15 - int(ts_nas.hour[-2]))
    px_nas = np.linspace(21000.0, 21400.0, n)
    px_nas[-2] = 21600.0
    df_nas = pd.DataFrame(
        {
            "timestamp_utc": ts_nas,
            "open": px_nas - 10,
            "high": px_nas + 25,
            "low": px_nas - 20,
            "close": px_nas,
        }
    )
    sig_nas = Nas100H1NyDonchianStrategy().evaluate_signal(df_nas)
    assert sig_nas.signal_type.value == "BUY"
    assert sig_nas.exit_mode == "BE_TRAIL_1_5"


def test_registry_and_probability_scaled_lot_sizing(tmp_path: Path) -> None:
    assert resolve_instrument_binding("XAUUSD").runtime_ready is True
    assert resolve_instrument_binding("NAS100").runtime_ready is True
    assert resolve_instrument_binding("EURUSD").runtime_ready is False
    assert resolve_instrument_binding("BTCUSD").runtime_ready is True
    assert resolve_instrument_binding("USDJPY").runtime_ready is True

    with pytest.raises(ValueError, match="NO_ENTRY"):
        load_calibrated_runtime_risk_profile("EURUSD")

    assert probability_to_multiplier(0.45) == Decimal(0)
    assert probability_to_multiplier(0.55) == Decimal("0.25")
    assert probability_to_multiplier(0.65) == Decimal("0.5")
    assert probability_to_multiplier(0.80) == Decimal(1)

    db = DatabaseManager(str(tmp_path / "t9.db"))
    db.init_db()
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO model_registry (model_version, training_date_utc, data_range, hyperparameters, backtest_metrics, status) "
            "VALUES ('deterministic-quant-v1', '2026-12-18T00:00:00Z', '2015-2026', '{}', '{}', 'active')"
        )
    ledger = LedgerSnapshot(
        equity_usd=Decimal(50000),
        day_open_equity_usd=Decimal(50000),
    )

    lots: list[float] = []
    for idx, conf in enumerate((0.55, 0.65, 0.85)):
        bridge = MagicMock()
        bridge.send_market_order.return_value = OrderExecutionResult(
            success=True,
            order_ticket=101 + idx,
            executed_price=2650.0,
            sl_price=2635.0,
            tp_price=2695.0,
        )
        pm = PositionManager(bridge=bridge)
        pipe = build_calibrated_execution_pipeline(
            "XAUUSD",
            bridge=bridge,
            position_manager=pm,
            db_manager=db,
            execution_enabled=True,
            watchdog_validator=lambda _p: {"allowed": True, "reason": "ok"},
            use_live_symbol_info=False,
        )
        out = pipe.execute_candidate(
            ExecutionCandidate(
                signal_id=f"sig-{idx}",
                symbol="XAUUSDm",
                direction="BUY",
                entry_price=2650.0,
                sl_price=2635.0,  # $15 SL -> 0.25% of 50k = $125 -> 0.0833 base lot
                tp_price=2695.0,
                strategy_id="xauusd_h4_donchian16_be_trail_v1",
                regime_detected="HIGH_VOL|TRENDING",
                confidence_score=conf,
                hypothesis="calibrated_h4_breakout",
                spread_at_entry=0.34,
            ),
            ledger,
            vol_state="HIGH_VOL",
            trend_state="TRENDING",
        )
        assert out.executed is True
        lots.append(out.lot_size)

    # Higher probability strictly produces larger systematic lot (> 0.01 static)
    # SSOT adjusted_012_cons: XAUUSD risk = 0.18% of $50k = $90 -> $90 / $1500 = 0.06 lot
    assert lots[0] < lots[1] < lots[2]
    assert lots[2] == pytest.approx(0.06)
