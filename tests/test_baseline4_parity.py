# pyright: reportMissingTypeStubs=false, reportPrivateUsage=false, reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false, reportArgumentType=false
"""Parity, isolation, risk-profile, DST, server-guard, and telemetry tests for BASELINE_4."""

from __future__ import annotations

import csv
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

from engine.execution.broker_bridge import (
    ExnessBrokerBridge,
    OrderExecutionResult,
    OrderRequest,
)
from engine.execution.pipeline import (
    ExecutionCandidate,
    build_baseline4_execution_pipeline,
)
from engine.execution.position_manager import PositionManager, PositionState
from engine.execution.trial_telemetry import TrialTelemetryWriter
from engine.risk_gate.universal_sizer import LedgerSnapshot
from engine.runtime.instrument_registry import (
    BASELINE4_SLEEVE_IDS,
    resolve_baseline4_bindings,
)
from engine.shared.cost_model import (
    ConfigurationError,
    DDThrottleState,
    convert_mt5_server_epoch_to_utc,
    intraday_flat_cutoff_epoch,
    load_all_baseline4_sleeves,
    load_concurrency_policy,
    load_risk_profile,
    load_sizing_policy,
    step_dd_throttle,
    validate_server_guard,
)
from engine.shared.db.database import DatabaseManager
from instruments.nas100.strategies.vol_comp_exp_h1 import (
    Nas100H1VolCompExpNoTpMh8Strategy,
)
from instruments.usdjpy.strategies.session_momentum_h1 import (
    UsdjpyH1SessionMomentumNoTpEodStrategy,
    compute_london_session_momentum_signals,
)
from instruments.usdjpy.strategies.vol_comp_exp_h4 import (
    UsdjpyH4VolCompExpStrategy,
    compute_vol_comp_exp_signals,
)
from instruments.xauusd.strategies.h4_calibrated import XauusdH4CalibratedStrategy
from instruments.xauusd.strategies.volatility_breakout import SignalType
from scripts.check_baseline4_quantization import run_quantization_check
from scripts.report_trial_fills import analyze_trial_fills

ROOT = Path(__file__).resolve().parents[1]
FP_CONFIG = ROOT / "config" / "cost_models_fundingpips_50k.yaml"
RESEARCH_DIR = ROOT / "data" / "research_falsify_eda_top3"


def _load_csv(name: str) -> list[dict[str, str]]:
    p = RESEARCH_DIR / name
    if not p.is_file():
        pytest.skip(f"Missing research CSV: {p}")
    with p.open("r", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _load_pq(rel: str) -> pd.DataFrame:
    p = ROOT / rel
    if not p.is_file():
        pytest.skip(f"Missing historical parquet: {p}")
    df = pd.read_parquet(p)
    ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "time"
    ts = pd.to_datetime(df[ts_col], utc=True)
    df = (
        df.assign(
            ts_utc=ts,
            timestamp_utc=ts.dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            epoch=(
                (ts - pd.Timestamp("1970-01-01", tz="UTC")) // pd.Timedelta("1s")
            ).astype(np.int64),
        )
        .sort_values("epoch")
        .reset_index(drop=True)
    )
    return df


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


# ---------------------------------------------------------------------------
# 1. Exact 1:1 Signal & Trade Parity vs aeafd4b CSVs
# ---------------------------------------------------------------------------


def test_parity_usdjpy_h4_vol_comp_exp_vs_aeafd4b() -> None:
    from engine.analysis_engine.python.indicators import calculate_atr
    from scripts.calibrate_xau_btc import EPOCH_2020
    from scripts.research_audit_xauusd_h4 import BAR_SECONDS_H4
    from scripts.research_falsify_eda_top3 import (
        load_fp_simple_cost_spec,
        simulate_simple_trades,
    )

    ref_rows = _load_csv("c2_usdjpy_h4_vol_comp_exp_swing10_trades.csv")
    df = _load_pq("data/historical/usdjpym_2016_2026_h4.parquet")
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    o = df["open"].to_numpy(dtype=float)
    ep = df["epoch"].to_numpy(dtype=np.int64)
    atr = calculate_atr(
        df["high"].astype(float), df["low"].astype(float), df["close"].astype(float), 14
    ).to_numpy(dtype=float)

    sigs = compute_vol_comp_exp_signals(
        h, l, c, atr, med_win=100, pct_win=252, pct_q=0.25, breakout_lb=10
    )
    spec = load_fp_simple_cost_spec("USDJPY", commission_usd_per_lot_rt=10.0)
    trades = simulate_simple_trades(
        candidate_name="PROD_PARITY_C2",
        o=o,
        h=h,
        l=l,
        c=c,
        atr=atr,
        epochs=ep,
        signals=sigs,
        spec=spec,
        sl_atr=1.5,
        tp_atr=3.0,
        max_hold_bars=4,
        bar_seconds=BAR_SECONDS_H4,
        hard_intraday_flat=False,
        force_zero_swap=False,
        min_entry_epoch=EPOCH_2020,
    )
    assert len(trades) == len(ref_rows)
    for t, r in zip(trades, ref_rows, strict=True):
        assert t.entry_epoch == int(r["entry_epoch"])
        assert t.exit_epoch == int(r["exit_epoch"])
        assert t.side == r["side"]
        assert abs(t.net_r - float(r["net_r"])) <= 1e-5

    # Also verify live closed_only=True wrapper matches on the first trade's signal bar
    strat = UsdjpyH4VolCompExpStrategy.from_ssot_config(FP_CONFIG)
    sig_bar = trades[0].entry_bar - 1
    window = df.iloc[: sig_bar + 1].copy()
    live_sig = strat.evaluate_signal(window, window, closed_only=True)
    expected_type = SignalType.BUY if trades[0].side == "LONG" else SignalType.SELL
    assert live_sig.signal_type == expected_type
    assert live_sig.tp_price > 0.0
    assert (
        abs(abs(live_sig.entry_price - live_sig.sl_price) - 1.5 * live_sig.atr_value)
        <= 1e-9
    )


def test_parity_usdjpy_h1_session_momentum_notp_eod_vs_aeafd4b() -> None:
    from engine.analysis_engine.python.indicators import calculate_atr
    from scripts.calibrate_xau_btc import EPOCH_2020
    from scripts.research_falsify_eda_top3 import (
        FP_MASTER_FLAT_SCHEDULE,
        load_fp_simple_cost_spec,
        simulate_simple_trades,
    )

    ref_rows = _load_csv("c1_usdjpy_h1_session_momentum_notp_swing10_trades.csv")
    df = _load_pq("data/historical/usdjpym_2016_2026_h1.parquet")
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    o = df["open"].to_numpy(dtype=float)
    ep = df["epoch"].to_numpy(dtype=np.int64)
    atr = calculate_atr(
        df["high"].astype(float), df["low"].astype(float), df["close"].astype(float), 14
    ).to_numpy(dtype=float)

    sigs = compute_london_session_momentum_signals(df, atr, mom_threshold=0.75)
    spec = load_fp_simple_cost_spec("USDJPY", commission_usd_per_lot_rt=10.0)
    trades = simulate_simple_trades(
        candidate_name="PROD_PARITY_C1",
        o=o,
        h=h,
        l=l,
        c=c,
        atr=atr,
        epochs=ep,
        signals=sigs,
        spec=spec,
        sl_atr=1.5,
        tp_atr=None,
        max_hold_bars=None,
        bar_seconds=3600,
        hard_intraday_flat=True,
        flat_schedule=FP_MASTER_FLAT_SCHEDULE,
        force_zero_swap=True,
        min_entry_epoch=EPOCH_2020,
    )
    assert len(trades) == len(ref_rows)
    for t, r in zip(trades, ref_rows, strict=True):
        assert t.entry_epoch == int(r["entry_epoch"])
        assert t.exit_epoch == int(r["exit_epoch"])
        assert t.side == r["side"]
        assert abs(t.net_r - float(r["net_r"])) <= 1e-5

    strat = UsdjpyH1SessionMomentumNoTpEodStrategy.from_ssot_config(FP_CONFIG)
    sig_bar = trades[0].entry_bar - 1
    window = df.iloc[: sig_bar + 1].copy()
    live_sig = strat.evaluate_signal(window, closed_only=True)
    expected_type = SignalType.BUY if trades[0].side == "LONG" else SignalType.SELL
    assert live_sig.signal_type == expected_type
    assert live_sig.tp_price == 0.0
    assert (
        abs(abs(live_sig.entry_price - live_sig.sl_price) - 1.5 * live_sig.atr_value)
        <= 1e-9
    )


def test_parity_ndx100_h1_vol_comp_exp_notp_mh8_vs_aeafd4b() -> None:
    from engine.analysis_engine.python.indicators import calculate_atr
    from scripts.calibrate_xau_btc import EPOCH_2020
    from scripts.research_falsify_eda_top3 import (
        load_fp_simple_cost_spec,
        simulate_simple_trades,
    )

    ref_rows = _load_csv("c3_ndx100_h1_vol_comp_exp_notp_160pts_trades.csv")
    df = _load_pq("data/historical/ustecm_2016_2026_h1.parquet")
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    o = df["open"].to_numpy(dtype=float)
    ep = df["epoch"].to_numpy(dtype=np.int64)
    atr = calculate_atr(
        df["high"].astype(float), df["low"].astype(float), df["close"].astype(float), 14
    ).to_numpy(dtype=float)

    sigs = compute_vol_comp_exp_signals(
        h, l, c, atr, med_win=100, pct_win=252, pct_q=0.25, breakout_lb=10
    )
    spec = load_fp_simple_cost_spec(
        "NAS100",
        commission_usd_per_lot_rt=0.0,
        spread_pts_override=160.0,
        use_fixed_spread_px=True,
    )
    trades = simulate_simple_trades(
        candidate_name="PROD_PARITY_C3",
        o=o,
        h=h,
        l=l,
        c=c,
        atr=atr,
        epochs=ep,
        signals=sigs,
        spec=spec,
        sl_atr=1.5,
        tp_atr=None,
        max_hold_bars=8,
        bar_seconds=3600,
        hard_intraday_flat=False,
        force_zero_swap=False,
        min_entry_epoch=EPOCH_2020,
    )
    assert len(trades) == len(ref_rows)
    for t, r in zip(trades, ref_rows, strict=True):
        assert t.entry_epoch == int(r["entry_epoch"])
        assert t.exit_epoch == int(r["exit_epoch"])
        assert t.side == r["side"]
        assert abs(t.net_r - float(r["net_r"])) <= 1e-5

    strat = Nas100H1VolCompExpNoTpMh8Strategy.from_ssot_config(FP_CONFIG)
    sig_bar = trades[0].entry_bar - 1
    window = df.iloc[: sig_bar + 1].copy()
    live_sig = strat.evaluate_signal(window, closed_only=True)
    expected_type = SignalType.BUY if trades[0].side == "LONG" else SignalType.SELL
    assert live_sig.signal_type == expected_type
    assert live_sig.tp_price == 0.0
    assert live_sig.max_hold_bars == 8


def test_parity_xauusd_h4_anchor_vs_aeafd4b() -> None:
    from scripts.calibrate_xau_btc import precompute_bars
    from scripts.research_audit_xauusd_h4 import _load_fp_xauusd_model
    from scripts.research_falsify_eda_top3 import simulate_xauusd_anchor
    from scripts.walkforward_long_horizon import RATES_CSV, _load_rate_regime_series

    ref_rows = _load_csv("xauusd_h4_anchor_gap_adjusted_trades.csv")
    df = _load_pq("data/historical/xauusdm_2015_2026_h4.parquet")
    rate_events = _load_rate_regime_series() if RATES_CSV.exists() else []
    xb = precompute_bars(df, lookbacks=(16,), is_24_7=False, rate_events=rate_events)
    x_up, x_lo = xb.donchian[16]
    xs = np.zeros(len(xb.c), dtype=int)
    for i in range(140, len(xb.c)):
        if np.isfinite(x_up[i]) and xb.c[i] > x_up[i]:
            xs[i] = 1
        elif np.isfinite(x_lo[i]) and xb.c[i] < x_lo[i]:
            xs[i] = -1

    trades = simulate_xauusd_anchor(
        o=xb.o,
        h=xb.h,
        l=xb.l,
        c=xb.c,
        atr=xb.atr,
        epochs=xb.epochs,
        signals=xs,
        model=_load_fp_xauusd_model(commission_usd_per_lot_rt=10.0),
        gap_adjusted_sl=True,
    )
    assert len(trades) == len(ref_rows)
    for t, r in zip(trades, ref_rows, strict=True):
        assert t.entry_epoch == int(r["entry_epoch"])
        assert t.exit_epoch == int(r["exit_epoch"])
        assert t.side == r["side"]
        assert abs(t.net_r - float(r["net_r"])) <= 1e-5

    # Verify untouched production h4_calibrated.py fires same direction on first entry signal bar
    first_entry_ep = trades[0].entry_epoch
    first_entry_idx = int(
        np.searchsorted(df["epoch"].to_numpy(dtype=np.int64), first_entry_ep)
    )
    window = df.iloc[max(0, first_entry_idx - 200) : first_entry_idx].copy()
    live_sig = XauusdH4CalibratedStrategy().evaluate_signal(
        window, window, closed_only=True
    )
    expected_type = SignalType.BUY if trades[0].side == "LONG" else SignalType.SELL
    assert live_sig.signal_type == expected_type


# ---------------------------------------------------------------------------
# 2. Risk Profiles, DD-Throttle, Concurrency & Symbol/Magic SSOT
# ---------------------------------------------------------------------------


def test_baseline4_named_profiles_and_dd_throttle() -> None:
    p_def = load_risk_profile(config_path=FP_CONFIG)
    assert p_def.name == "eval_2step_040"
    assert p_def.dd_throttle_enabled is False
    assert abs(sum(p_def.multipliers.values()) - 4.0) <= 1e-6
    assert abs(p_def.allocations["XAUUSD_H4"] - 0.0050) <= 1e-6
    assert abs(p_def.allocations["USDJPY_H4_VOL_COMP_EXP"] - 0.0050) <= 1e-6
    assert (
        abs(p_def.allocations["USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD"] - 0.00304505)
        <= 1e-6
    )
    assert (
        abs(p_def.allocations["NDX100_H1_VOL_COMP_EXP_NO_TP_MH8"] - 0.00295495) <= 1e-6
    )

    p_035 = load_risk_profile("eval_2step_035", config_path=FP_CONFIG)
    assert abs(p_035.allocations["USDJPY_H4_VOL_COMP_EXP"] - 0.004375) <= 1e-6

    p_m15 = load_risk_profile("master_015", config_path=FP_CONFIG)
    assert abs(p_m15.allocations["XAUUSD_H4"] - 0.001875) <= 1e-6
    assert p_m15.dd_throttle_enabled is False

    p_thr = load_risk_profile("master_018_throttle", config_path=FP_CONFIG)
    assert p_thr.dd_throttle_enabled is True
    assert abs(p_thr.allocations["USDJPY_H4_VOL_COMP_EXP"] - 0.00225) <= 1e-6

    # Causal hysteresis: triggers at >=3.0%, stays 0.5x at 2.0%, recovers strictly <1.5%
    st = DDThrottleState(active=False)
    st, m = step_dd_throttle(st, 0.025, p_thr)
    assert (st.active, m) == (False, 1.0)
    st, m = step_dd_throttle(st, 0.030, p_thr)
    assert (st.active, m) == (True, 0.5)
    st, m = step_dd_throttle(st, 0.020, p_thr)
    assert (st.active, m) == (True, 0.5)
    st, m = step_dd_throttle(st, 0.0149, p_thr)
    assert (st.active, m) == (False, 1.0)

    # Disabled throttle always returns 1.0x
    _, m_off = step_dd_throttle(DDThrottleState(active=True), 0.08, p_def)
    assert m_off == 1.0

    # Unique magic numbers & concurrency policy
    bindings = resolve_baseline4_bindings(cost_config_path=FP_CONFIG)
    assert tuple(b.sleeve_id for b in bindings) == BASELINE4_SLEEVE_IDS
    magics = [b.magic_number for b in bindings]
    assert len(set(magics)) == 4
    conc = load_concurrency_policy(config_path=FP_CONFIG)
    assert conc.max_concurrent_positions == 4
    assert conc.max_positions_per_symbol == 1
    assert conc.max_positions_per_magic == 1
    assert conc.max_positions_for_symbol("USDJPY") == 2
    assert conc.max_positions_for_symbol("XAUUSD") == 1
    sizing = load_sizing_policy(config_path=FP_CONFIG)
    assert sizing.sizing_basis == "static"
    assert sizing.static_equity_usd == 50000.0
    assert sizing.daily_loss_reset_timezone == "America/New_York"
    assert sizing.daily_loss_reset_hour == 17


# ---------------------------------------------------------------------------
# 3. PositionManager (symbol, magic_number) Isolation & EOD Close Safety
# ---------------------------------------------------------------------------


def test_usdjpy_h1_eod_close_never_touches_usdjpy_h4_position() -> None:
    bridge = MagicMock(spec=ExnessBrokerBridge)
    sleeves = load_all_baseline4_sleeves(config_path=FP_CONFIG)
    s_h4 = sleeves["USDJPY_H4_VOL_COMP_EXP"]
    s_h1 = sleeves["USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD"]

    pm_h1 = PositionManager(
        bridge=bridge,
        magic_number=s_h1.magic_number,
        symbol=s_h1.broker_symbol,
        exit_mode=s_h1.exit_policy,
        intraday_flat_schedule=s_h1.intraday_flat,
    )
    pos_h4 = PositionState(
        ticket=1001,
        position_identifier=1001,
        symbol="USDJPY",
        direction="BUY",
        open_price=155.000,
        current_lot=0.10,
        initial_sl=154.500,
        current_sl=154.500,
        tp=156.000,
        initial_r_pts=0.500,
        spread_at_entry_usd=0.002,
        magic_number=s_h4.magic_number,
    )
    pm_h1.track_position(pos_h4)

    # Past Friday EDT cutoff (2024-07-19 20:00 UTC > 19:30 UTC)
    after_cutoff = datetime(2024, 7, 19, 20, 0, tzinfo=UTC)
    closed = pm_h1.evaluate_intraday_flat_only(current_utc=after_cutoff)
    assert closed == []
    bridge.close_partial_position.assert_not_called()

    # Sync also rejects foreign magic_number even on same symbol
    foreign_mt5 = SimpleNamespace(
        ticket=1001,
        identifier=1001,
        symbol="USDJPY",
        magic=s_h4.magic_number,
        type=0,
        price_open=155.0,
        volume=0.10,
        sl=154.5,
        tp=156.0,
        time=1721390400,
    )
    rehyd, _ = pm_h1.sync_open_positions([foreign_mt5])
    assert rehyd == 0

    # Fail-closed: position missing magic attribute MUST NEVER be adopted
    missing_magic_mt5 = SimpleNamespace(
        ticket=1002,
        identifier=1002,
        symbol="USDJPY",
        type=0,
        price_open=155.0,
        volume=0.10,
        sl=154.5,
        tp=156.0,
        time=1721390400,
    )
    rehyd_missing, _ = pm_h1.sync_open_positions([missing_magic_mt5])
    assert rehyd_missing == 0


# ---------------------------------------------------------------------------
# 4. Fail-Closed Server Guard, NO_TP OrderRequest & Telemetry/Quantization
# ---------------------------------------------------------------------------


def test_fail_closed_server_guard_and_no_tp_order_validation(tmp_path: Path) -> None:
    validate_server_guard("FundingPips-Trial", config_path=FP_CONFIG)
    with pytest.raises(ConfigurationError):
        validate_server_guard("Exness-MT5Real", config_path=FP_CONFIG)
    with pytest.raises(ConfigurationError):
        validate_server_guard("", config_path=FP_CONFIG)

    # Default allow_no_tp=False still rejects tp=0
    with pytest.raises(ValueError, match="Naked orders"):
        OrderRequest(
            symbol="USDJPY",
            direction="BUY",
            lot_size=0.10,
            entry_price=155.0,
            sl_price=154.5,
            tp_price=0.0,
        )
    # allow_no_tp=True accepts tp=0 ONLY with valid server-side SL
    ok = OrderRequest(
        symbol="USDJPY",
        direction="BUY",
        lot_size=0.10,
        entry_price=155.0,
        sl_price=154.5,
        tp_price=0.0,
        allow_no_tp=True,
        magic_number=202622,
    )
    assert ok.magic_number == 202622
    with pytest.raises(ValueError, match="SL"):
        OrderRequest(
            symbol="USDJPY",
            direction="BUY",
            lot_size=0.10,
            entry_price=155.0,
            sl_price=0.0,
            tp_price=0.0,
            allow_no_tp=True,
        )

    # Full pipeline propagates magic_number to watchdog + broker + DB + telemetry JSONL
    db = _mk_db(tmp_path / "b4_pipe.db")
    bridge = MagicMock(spec=ExnessBrokerBridge)
    bridge.send_market_order.return_value = OrderExecutionResult(
        success=True,
        order_ticket=77001,
        executed_price=155.005,
        sl_price=154.5,
        tp_price=0.0,
    )
    captured_wd: dict[str, object] = {}

    def _wd(payload: dict[str, object]) -> dict[str, object]:
        captured_wd.update(payload)
        return {"allowed": True, "reason": "OK"}

    pm = PositionManager(
        bridge=bridge,
        magic_number=202622,
        symbol="USDJPY",
        exit_mode="NO_TP_EOD_FLAT",
        db_manager=db,
    )
    # Calling build_baseline4_execution_pipeline with server_name=None MUST fail closed.
    with pytest.raises(ConfigurationError):
        build_baseline4_execution_pipeline(
            "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD",
            bridge=bridge,
            position_manager=pm,
            db_manager=db,
            execution_enabled=False,
            cost_config_path=FP_CONFIG,
        )

    tw = TrialTelemetryWriter(risk_profile="eval_2step_040", output_dir=tmp_path)
    pipe = build_baseline4_execution_pipeline(
        "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD",
        bridge=bridge,
        position_manager=pm,
        db_manager=db,
        execution_enabled=True,
        watchdog_validator=_wd,
        cost_config_path=FP_CONFIG,
        telemetry_writer=tw,
        server_name="FundingPips-Trial",
        use_live_symbol_info=True,
        symbol_info_provider=lambda _s: SimpleNamespace(
            name="USDJPY",
            trade_contract_size=100000.0,
            trade_tick_size=0.001,
            trade_tick_value=0.618,
            trade_tick_value_loss=0.618,
            volume_min=0.01,
            volume_step=0.01,
            volume_max=20.0,
            point=0.001,
            digits=3,
            currency_profit="JPY",
        ),
        order_calc_profit_provider=lambda _s, _d, _e, _sl, _lot: Decimal("322.58"),
    )
    out = pipe.execute_candidate(
        ExecutionCandidate(
            signal_id="SIG-B4-1",
            symbol="USDJPY",
            direction="BUY",
            entry_price=155.0,
            sl_price=154.5,
            tp_price=0.0,
            strategy_id="usdjpy_h1_session_momentum_notp_eod_v1",
            regime_detected="TRENDING",
            confidence_score=0.80,
            hypothesis="test",
            spread_at_entry=0.002,
            magic_number=202622,
            sleeve_id="USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD",
        ),
        LedgerSnapshot(
            equity_usd=Decimal(50000),
            day_open_equity_usd=Decimal(50000),
            active_positions=1,
            trades_today=0,
        ),
        current_utc=datetime(2024, 7, 16, 9, 0, tzinfo=UTC),
    )
    assert out.executed is True
    assert captured_wd["magic_number"] == 202622
    assert tw.path.is_file()
    line = tw.path.read_text(encoding="utf-8").strip()
    assert '"sizing_method": "mt5_order_calc_profit"' in line
    assert '"magic_number": 202622' in line

    # Exit-side telemetry hook appends complete exit record (exit_px, slippage, comm, swap, net_r, close_reason)
    assert out.trade_id is not None
    closed_ok = pipe.recorder.record_close(
        trade_id=out.trade_id,
        exit_price=155.505,
        pnl_usd=100.0,
        pnl_pips=50.0,
        exit_reason="pre_rollover_force",
        intended_exit_price=155.510,
        spread_at_exit=0.003,
        commission_usd=1.50,
        swap_usd=-0.25,
        net_r=0.985,
        sleeve_id="USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD",
        magic_number=202622,
    )
    assert closed_ok is True
    lines = tw.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert '"close_reason": "pre_rollover_force"' in lines[1]
    assert '"commission_usd": 1.5' in lines[1]
    assert '"swap_usd": -0.25' in lines[1]
    assert '"net_r": 0.985' in lines[1]
    assert '"slippage_bps_exit":' in lines[1]
    assert '"spread_bps_exit":' in lines[1]


def test_iana_dst_live_conversion_and_friday_early_close() -> None:
    # Summer EDT: NY 08:00 (12:00 UTC) encoded on FundingPips server as 15:00 (+7h from NY)
    summer_srv = int(datetime(2024, 7, 15, 15, 0, tzinfo=UTC).timestamp())
    assert convert_mt5_server_epoch_to_utc(summer_srv) == datetime(
        2024, 7, 15, 12, 0, tzinfo=UTC
    )

    # Winter EST: NY 08:00 (13:00 UTC) encoded on FundingPips server as 15:00 (+7h from NY)
    winter_srv = int(datetime(2024, 1, 15, 15, 0, tzinfo=UTC).timestamp())
    assert convert_mt5_server_epoch_to_utc(winter_srv) == datetime(
        2024, 1, 15, 13, 0, tzinfo=UTC
    )

    # EU/US mismatch week (+8h shift when extra_hour=1): NY 08:00 (12:00 UTC) -> server 16:00
    mismatch_srv = int(datetime(2024, 3, 18, 16, 0, tzinfo=UTC).timestamp())
    assert convert_mt5_server_epoch_to_utc(mismatch_srv, extra_hour=1) == datetime(
        2024, 3, 18, 12, 0, tzinfo=UTC
    )

    # Intraday flat: MUST be 16:30 America/New_York (20:30 UTC EDT / 21:30 UTC EST), Fri -60m = 15:30 NY
    from zoneinfo import ZoneInfo

    ny_tz = ZoneInfo("America/New_York")
    sleeves = load_all_baseline4_sleeves(config_path=FP_CONFIG)
    sched = sleeves["USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD"].intraday_flat
    assert sched is not None
    mon_summer = int(datetime(2024, 7, 15, 12, 0, tzinfo=UTC).timestamp())
    mon_winter = int(datetime(2024, 1, 15, 12, 0, tzinfo=UTC).timestamp())
    fri_summer = int(datetime(2024, 7, 19, 12, 0, tzinfo=UTC).timestamp())
    fri_winter = int(datetime(2024, 1, 19, 12, 0, tzinfo=UTC).timestamp())

    dt_ms = datetime.fromtimestamp(
        intraday_flat_cutoff_epoch(mon_summer, sched), tz=UTC
    )
    dt_mw = datetime.fromtimestamp(
        intraday_flat_cutoff_epoch(mon_winter, sched), tz=UTC
    )
    dt_fs = datetime.fromtimestamp(
        intraday_flat_cutoff_epoch(fri_summer, sched), tz=UTC
    )
    dt_fw = datetime.fromtimestamp(
        intraday_flat_cutoff_epoch(fri_winter, sched), tz=UTC
    )

    assert dt_ms.strftime("%H:%M") == "20:30"
    assert dt_ms.astimezone(ny_tz).strftime("%H:%M") == "16:30"
    assert dt_mw.strftime("%H:%M") == "21:30"
    assert dt_mw.astimezone(ny_tz).strftime("%H:%M") == "16:30"
    assert dt_fs.strftime("%H:%M") == "19:30"
    assert dt_fs.astimezone(ny_tz).strftime("%H:%M") == "15:30"
    assert dt_fw.strftime("%H:%M") == "20:30"
    assert dt_fw.astimezone(ny_tz).strftime("%H:%M") == "15:30"


def test_report_trial_fills_kill_slippage_check_in_memory() -> None:
    # Synthetic records strictly in memory (zero files created under data/)
    records = [
        {
            "sleeve_id": "XAUUSD_H4",
            "symbol": "XAUUSD",
            "slippage_bps_entry": 0.70,  # > 1.5 * 0.38 = 0.57 bps -> TRIGGER
            "spread_bps_entry": 0.90,
            "lot_quantization_skip": False,
        },
        {
            "sleeve_id": "USDJPY_H4_VOL_COMP_EXP",
            "symbol": "USDJPY",
            "slippage_bps_entry": 0.15,  # <= 1.5 * 0.20 = 0.30 bps -> OK
            "spread_bps_entry": 0.08,
            "lot_quantization_skip": False,
        },
    ]
    rep = analyze_trial_fills(records, config_path=FP_CONFIG)
    assert rep["sleeves"]["XAUUSD_H4"]["kill_slippage_check"] is True
    assert rep["sleeves"]["USDJPY_H4_VOL_COMP_EXP"]["kill_slippage_check"] is False
    assert len(rep["kill_alerts"]) == 1
    assert "KILL_SLIPPAGE_CHECK" in rep["kill_alerts"][0]


def test_quantization_check_runs_for_both_profiles() -> None:
    parquet_path = (
        Path(__file__).resolve().parent.parent
        / "data"
        / "historical"
        / "xauusdm_2015_2026_h4.parquet"
    )
    if not parquet_path.is_file():
        pytest.skip(f"gitignored historical parquet missing in CI: {parquet_path.name}")
    rows = run_quantization_check(
        ("eval_2step_040", "master_015"), config_path=FP_CONFIG
    )
    assert len(rows) == 8
    assert all(r.lot_raw > 0.0 for r in rows)
