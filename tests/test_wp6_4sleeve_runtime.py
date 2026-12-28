# pyright: reportMissingTypeStubs=false, reportPrivateUsage=false, reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""WP-6 verification tests: 4-sleeve production strategy & multi-instrument runtime."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from engine.analysis_engine.python.indicators import calculate_atr
from engine.analysis_engine.python.types import CandleDict, ModelInferenceResult
from engine.execution.pipeline import ExecutionPipeline
from engine.execution.position_manager import PositionManager
from engine.main import (
    DEFAULT_FOUR_SLEEVE_IDS,
    build_multi_instrument_bundles,
    main_async,
    resolve_instrument_ids,
)
from engine.models import CandleRecord, SignalObservationRecord
from engine.risk_gate.adapter_contract import (
    AdapterContractError,
    build_adapter_contract_from_mt5_symbol_info,
)
from engine.runtime.bootstrap import DataFrameStrategyAdapter
from engine.runtime.instrument_registry import (
    _FailClosedPlaceholderEvaluator,
    load_calibrated_runtime_risk_profile,
    resolve_instrument_binding,
)
from engine.runtime.loop_b import AnalysisLoopB
from engine.runtime.runtime_service import RuntimeService
from engine.shared.cost_model import ConfigurationError, load_portfolio_risk_allocations
from engine.shared.db.database import DatabaseManager
from instruments.btcusd.strategies.squeeze_expansion_h4 import (
    BtcusdH4SqueezeExpansionStrategy,
    compute_btc_squeeze_signals,
)
from instruments.usdjpy.strategies.tsmom_h4 import (
    UsdjpyH4TsmomStrategy,
    compute_arch06_signals,
)
from instruments.xauusd.strategies.h4_calibrated import CalibratedSignal
from instruments.xauusd.strategies.volatility_breakout import SignalType

ROOT = Path(__file__).resolve().parents[1]
FUNDINGPIPS_YAML = ROOT / "config" / "cost_models_fundingpips_50k.yaml"
USDJPY_PARQUET = ROOT / "data" / "historical" / "usdjpym_2016_2026_h4.parquet"
BTC_PARQUET = ROOT / "data" / "historical" / "btcusdt_binance_2017_2026_h4.parquet"


def _mk_db(tmp_path: Path, name: str) -> DatabaseManager:
    db = DatabaseManager(str(tmp_path / name))
    db.init_db()
    return db


def _iso_utc(epoch_s: int) -> str:
    return datetime.fromtimestamp(epoch_s, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mk_candle_records(
    symbol: str,
    timeframe: str,
    last_open_ts: int,
    step_s: int,
    count: int,
    base_px: float,
) -> list[CandleRecord]:
    timestamps = [last_open_ts - step_s * off for off in range(count - 1, -1, -1)]
    timestamps.append(last_open_ts + step_s)  # forming bar (must be excluded)
    return [
        CandleRecord(
            pair=symbol,
            timeframe=timeframe,  # type: ignore[arg-type]
            timestamp_utc=_iso_utc(ts),
            source="exness_mt5",
            open=base_px,
            high=base_px + 2.0,
            low=base_px - 2.0,
            close=base_px + 1.0,
            tick_volume=100,
        )
        for ts in timestamps
    ]


class _FakeKronos:
    def infer_regime(self, context_candles: list[CandleDict]) -> ModelInferenceResult:
        return ModelInferenceResult(
            model_id="test",
            timestamp_utc="2024-07-16T15:00:00Z",
            regime="TRENDING_BULLISH",
            confidence=0.85,
            probabilities={"TRENDING_BULLISH": 0.85},
            context_candles_count=len(context_candles),
            temporal_assertion_passed=True,
        )

    def validate_context_window(self, candles: list[CandleDict]) -> bool:
        return len(candles) == 512


# ---------------------------------------------------------------------------
# 1. Strategy Signal Parity (USDJPY ARCH06_LS_BE_TRAIL & BTCUSD H4 Squeeze)
# ---------------------------------------------------------------------------


def test_usdjpy_arch06_signal_parity_zero_drift() -> None:
    from scripts.falsify_usdjpy_h4 import _build_arch06_signals, _load_bars

    if USDJPY_PARQUET.exists():
        bars = _load_bars(USDJPY_PARQUET)
        c_arr, atr_arr = bars.c, bars.atr
        ref_sig = _build_arch06_signals(
            bars, mom_lb=120, z_thresh=0.5, vol_pct_floor=0.25, long_only=False
        )
    else:
        rng = np.random.default_rng(7)
        c_arr = 140.0 + np.cumsum(rng.normal(0.0, 0.35, size=500))
        h_s = pd.Series(c_arr + 0.3)
        l_s = pd.Series(c_arr - 0.3)
        c_s = pd.Series(c_arr)
        atr_arr = calculate_atr(h_s, l_s, c_s, period=14).to_numpy(dtype=float)
        from scripts.falsify_usdjpy_h4 import BarData

        dummy_bars = BarData(
            o=c_arr,
            h=c_arr + 0.3,
            l=c_arr - 0.3,
            c=c_arr,
            atr=atr_arr,
            epochs=np.arange(len(c_arr), dtype=np.int64) * 14400,
        )
        ref_sig = _build_arch06_signals(
            dummy_bars, mom_lb=120, z_thresh=0.5, vol_pct_floor=0.25, long_only=False
        )

    prod_sig = compute_arch06_signals(
        c_arr, atr_arr, mom_lb=120, z_thresh=0.5, vol_pct_floor=0.25, long_only=False
    )
    assert np.array_equal(ref_sig, prod_sig)

    nz = np.where(prod_sig != 0)[0]
    assert len(nz) > 0
    target_i = int(nz[0])
    if USDJPY_PARQUET.exists():
        df_full = pd.read_parquet(USDJPY_PARQUET)
        ts_col = "timestamp_utc" if "timestamp_utc" in df_full.columns else "ts"
        df_full = (
            df_full.assign(_ts=pd.to_datetime(df_full[ts_col], utc=True))
            .sort_values("_ts")
            .drop_duplicates(subset=["_ts"])
            .reset_index(drop=True)
        )
        # Window ends at target_i + 1 so closed bar index -2 equals target_i
        df_win = df_full.iloc[: target_i + 2].copy()
    else:
        df_win = pd.DataFrame(
            {
                "open": c_arr[: target_i + 2],
                "high": c_arr[: target_i + 2] + 0.3,
                "low": c_arr[: target_i + 2] - 0.3,
                "close": c_arr[: target_i + 2],
            }
        )
    strat = UsdjpyH4TsmomStrategy()
    sig = strat.evaluate_signal(df_win, df_win)
    expected_dir = SignalType.BUY if prod_sig[target_i] > 0 else SignalType.SELL
    assert sig.signal_type == expected_dir
    assert sig.exit_mode == "BE_TRAIL_1_5"
    assert sig.trail_atr_mult == 1.5
    assert sig.max_hold_bars == 48
    assert sig.stop_loss == sig.sl_price
    assert sig.take_profit == sig.tp_price

    # Closed-only contract evaluates idx = -1 (zero 4h bar lag vs Loop B closed-only windows)
    df_closed = df_win.iloc[:-1].copy()
    sig_closed = strat.evaluate_signal(df_closed, df_closed, closed_only=True)
    assert sig_closed.signal_type == expected_dir

    # Short h4_df must fail closed instead of silently falling back to primary_df
    assert (
        strat.evaluate_signal(df_win, df_win.iloc[:10]).signal_type
        == SignalType.NO_SIGNAL
    )


def test_btcusd_squeeze_signal_parity_zero_drift() -> None:
    from scripts.research_btcusd_alpha import precompute_btc_bars

    if BTC_PARQUET.exists():
        df_raw = pd.read_parquet(BTC_PARQUET).iloc[-800:].reset_index(drop=True)
    else:
        rng = np.random.default_rng(11)
        ts = pd.date_range("2024-01-01", periods=500, freq="4h", tz="UTC")
        closes = 50000.0 + np.cumsum(rng.normal(0.0, 250.0, size=500))
        df_raw = pd.DataFrame(
            {
                "timestamp_utc": ts,
                "open": closes - 50.0,
                "high": closes + 200.0,
                "low": closes - 200.0,
                "close": closes,
            }
        )

    bb = precompute_btc_bars(df_raw, dc_periods=(16,), ema_periods=(20,))
    b_up, b_lo = bb.donchian[16]
    b_e20 = bb.emas[20]
    ref_sig = np.zeros(len(bb.c), dtype=int)
    for i in range(140, len(bb.c)):
        if (
            np.isfinite(bb.atr[i])
            and bb.atr[i] > 0.0
            and np.isfinite(bb.adx[i])
            and np.isfinite(bb.ema_slow[i])
            and float(bb.hurst[i]) > 0.50
            and bool(np.nanmin(bb.atr_pct_rank[i - 6 : i + 1]) <= 0.35)
        ):
            if (
                np.isfinite(b_up[i])
                and bb.c[i] > b_up[i]
                and float(b_e20[i]) > float(bb.ema_slow[i])
            ):
                ref_sig[i] = 1
            elif (
                np.isfinite(b_lo[i])
                and bb.c[i] < b_lo[i]
                and float(b_e20[i]) < float(bb.ema_slow[i])
            ):
                ref_sig[i] = -1

    prod_sig, _atr, _adx, _hurst = compute_btc_squeeze_signals(bb.h, bb.l, bb.c)
    assert np.array_equal(ref_sig, prod_sig)

    nz = np.where(prod_sig != 0)[0]
    if len(nz) > 0:
        target_i = int(nz[0])
        df_win = df_raw.iloc[: target_i + 2].copy()
        sig = BtcusdH4SqueezeExpansionStrategy().evaluate_signal(df_win, df_win)
        expected_dir = SignalType.BUY if prod_sig[target_i] > 0 else SignalType.SELL
        assert sig.signal_type == expected_dir
        assert sig.exit_mode == "FIXED"
        assert sig.trail_atr_mult == 0.0
        assert sig.max_hold_bars == 36
        assert sig.stop_loss == sig.sl_price
        assert sig.take_profit == sig.tp_price
        df_closed = df_win.iloc[:-1].copy()
        assert (
            BtcusdH4SqueezeExpansionStrategy()
            .evaluate_signal(df_closed, df_closed, closed_only=True)
            .signal_type
            == expected_dir
        )
        assert (
            BtcusdH4SqueezeExpansionStrategy()
            .evaluate_signal(df_win, df_win.iloc[:10])
            .signal_type
            == SignalType.NO_SIGNAL
        )


# ---------------------------------------------------------------------------
# 2. Registry 4-Sleeve & SSOT Allocation adjusted_012_cons
# ---------------------------------------------------------------------------


def test_registry_4sleeve_fundingpips_symbols_and_ssot_allocations(
    tmp_path: Path,
) -> None:
    expected_syms = {
        "XAUUSD": "XAUUSD",
        "NAS100": "NDX100",
        "BTCUSD": "BTCUSD",
        "USDJPY": "USDJPY",
    }
    expected_weights = {
        "XAUUSD": Decimal("0.0018"),
        "NAS100": Decimal("0.0012"),
        "BTCUSD": Decimal("0.0015"),
        "USDJPY": Decimal("0.0015"),
    }
    alloc = load_portfolio_risk_allocations(
        "adjusted_012_cons", config_path=FUNDINGPIPS_YAML
    )
    assert {k: Decimal(str(v)) for k, v in alloc.items()} == expected_weights

    for inst_id, fp_sym in expected_syms.items():
        binding = resolve_instrument_binding(inst_id, cost_config_path=FUNDINGPIPS_YAML)
        assert binding.runtime_ready is True
        assert binding.context.venue_symbol == fp_sym
        evaluator = binding.evaluator_factory()
        assert not isinstance(evaluator, _FailClosedPlaceholderEvaluator)
        assert isinstance(evaluator, DataFrameStrategyAdapter)
        prof = load_calibrated_runtime_risk_profile(
            inst_id,
            cost_config_path=FUNDINGPIPS_YAML,
            allocation_profile="adjusted_012_cons",
        )
        assert prof.risk_cap_pct == expected_weights[inst_id]

    assert resolve_instrument_binding("NAS100").primary_timeframe == "H1"
    assert resolve_instrument_binding("EURUSD").runtime_ready is False

    bad_yaml = tmp_path / "missing_alloc.yaml"
    bad_yaml.write_text("instruments: {}\n", encoding="utf-8")
    with pytest.raises(ConfigurationError):
        load_portfolio_risk_allocations(config_path=bad_yaml)

    nan_yaml = tmp_path / "nan_alloc.yaml"
    nan_yaml.write_text(
        "portfolio_allocations:\n  active_profile: p\n  p:\n    XAUUSD: .nan\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError):
        load_portfolio_risk_allocations(config_path=nan_yaml)


# ---------------------------------------------------------------------------
# 3. Loop B Causal H1 Feed + IntradayFlatSchedule + Confidence Tracking
# ---------------------------------------------------------------------------


def test_loop_b_h1_feed_causal_dedup_and_intraday_flat(tmp_path: Path) -> None:
    db = _mk_db(tmp_path, "loopb_h1.db")
    # 2024-07-16 14:45 UTC (closes at 15:00 -> last closed H1 is 14:00, forming H1 is 15:00)
    bar_ts_1445 = int(datetime(2024, 7, 16, 14, 45, tzinfo=UTC).timestamp())
    bar_ts_1500 = int(datetime(2024, 7, 16, 15, 0, tzinfo=UTC).timestamp())
    h1_closed_1400 = int(datetime(2024, 7, 16, 14, 0, tzinfo=UTC).timestamp())
    h4_closed_0800 = int(datetime(2024, 7, 16, 8, 0, tzinfo=UTC).timestamp())

    h1_recs = _mk_candle_records("NDX100", "H1", h1_closed_1400, 3600, 100, 20000.0)
    h4_recs = _mk_candle_records("NDX100", "H4", h4_closed_0800, 14400, 512, 20000.0)

    fetched_tfs: list[str] = []
    client = MagicMock()
    client.lock = MagicMock()
    client.lock.__enter__ = MagicMock(return_value=None)
    client.lock.__exit__ = MagicMock(return_value=False)

    def _fetch(tf: str, _count: int) -> list[CandleRecord]:
        fetched_tfs.append(tf)
        return h1_recs if tf == "H1" else h4_recs

    client.fetch_recent_candles.side_effect = _fetch

    eval_calls: list[tuple[str, str]] = []

    class _RecordingEval:
        def evaluate_signals(
            self, primary: list[CandleDict], h4: list[CandleDict], **_kw: object
        ) -> list[CalibratedSignal]:
            eval_calls.append((primary[-1]["timestamp_utc"], h4[-1]["timestamp_utc"]))
            return [
                CalibratedSignal(
                    signal_type=SignalType.BUY,
                    entry_price=20000.0,
                    sl_price=19950.0,
                    tp_price=20125.0,
                    confidence_score=0.81,
                    atr_value=25.0,
                    strategy_id="nas100_h1_donchian20_ny_be_trail_v1",
                )
            ]

    sm = SimpleNamespace(state="NORMAL")
    sched = PositionManager.resolve_intraday_flat_schedule_from_config(
        "NDX100", config_path=FUNDINGPIPS_YAML
    )
    loop_b = AnalysisLoopB(
        exness_client=client,
        kronos_engine=_FakeKronos(),  # type: ignore[arg-type]
        strategy_evaluator=_RecordingEval(),  # type: ignore[arg-type]
        state_machine=sm,  # type: ignore[arg-type]
        db_manager=db,
        symbol="NDX100",
        primary_timeframe="H1",
        bar_lookback_h1=100,
        intraday_flat_schedule=sched,
    )

    obs1 = asyncio.run(loop_b.run_once(bar_ts_1445))
    assert obs1 is not None
    assert "H1" in fetched_tfs and "M15" not in fetched_tfs
    # Forming H1 bar (15:00) strictly excluded!
    assert eval_calls == [(_iso_utc(h1_closed_1400), _iso_utc(h4_closed_0800))]
    assert loop_b.get_signal_confidence(obs1.signal_id) == pytest.approx(0.81)

    # Next M15 tick (15:00 -> closes 15:15) still has same closed H1 bar (14:00) -> deduped
    obs2 = asyncio.run(loop_b.run_once(bar_ts_1500))
    assert obs2 is None
    assert len(eval_calls) == 1

    # IntradayFlatSchedule Friday EDT cutoff (19:45 UTC) still blocks
    fri_cutoff = int(datetime(2024, 7, 19, 19, 45, tzinfo=UTC).timestamp())
    obs3 = asyncio.run(loop_b.run_once(fri_cutoff))
    assert obs3 is None
    assert len(eval_calls) == 1


# ---------------------------------------------------------------------------
# 4. RuntimeService Live Spread & Confidence (No 0.0 / 0.70 Hardcodes)
# ---------------------------------------------------------------------------


def test_runtime_service_fails_closed_without_live_spread_or_confidence() -> None:
    obs = SignalObservationRecord(
        signal_id="SIG-WP6-1",
        symbol="XAUUSD",
        bar_ts=1_700_000_000,
        strategy_id="xauusd_h4_donchian16_be_trail_v1",
        order_type="BUY",
        state="OPEN",
        entry_px=2650.0,
        sl_px=2635.0,
        tp_px=2695.0,
        lot_virtual=0.01,
    )
    card = SimpleNamespace(regime_bias="TRENDING")

    # Missing quote/spread -> fail-closed (no fake spread_at_entry=0.0)
    pipe1 = MagicMock()
    svc_no_spread = RuntimeService(
        loop_a=SimpleNamespace(state_machine=None, exness_client=None),
        loop_b=SimpleNamespace(
            state_machine=SimpleNamespace(
                state="NORMAL", z_score=0.5, z_threshold_pause=3.0
            )
        ),
        virtual_tracker=MagicMock(),
        dashboard=MagicMock(),
        db_manager=MagicMock(),
        symbol="XAUUSD",
        execution_enabled=True,
        execution_pipeline=pipe1,
        ledger_provider=lambda: object(),
        confidence_provider=lambda _sid: 0.78,
    )
    svc_no_spread._dispatch_optional_downstream(obs, card)  # type: ignore[arg-type]
    pipe1.execute_candidate.assert_not_called()

    # Missing confidence -> fail-closed (no fake confidence_score=0.70)
    pipe2 = MagicMock()
    svc_no_conf = RuntimeService(
        loop_a=SimpleNamespace(state_machine=None, exness_client=None),
        loop_b=SimpleNamespace(
            state_machine=SimpleNamespace(
                state="NORMAL", z_score=0.5, z_threshold_pause=3.0
            )
        ),
        virtual_tracker=MagicMock(),
        dashboard=MagicMock(),
        db_manager=MagicMock(),
        symbol="XAUUSD",
        execution_enabled=True,
        execution_pipeline=pipe2,
        ledger_provider=lambda: object(),
        spread_provider=lambda: 0.35,
    )
    svc_no_conf._dispatch_optional_downstream(obs, card)  # type: ignore[arg-type]
    pipe2.execute_candidate.assert_not_called()

    # Both live values present -> exact live values forwarded
    pipe3 = MagicMock()
    tick = SimpleNamespace(bid=2650.00, ask=2650.42)

    def _get_tick(_sym: str) -> SimpleNamespace:
        return tick

    def _get_conf(_sid: str) -> float:
        return 0.83

    mt5 = SimpleNamespace(symbol_info_tick=_get_tick)
    client = SimpleNamespace(mt5=mt5, lock=None)
    svc_live = RuntimeService(
        loop_a=SimpleNamespace(state_machine=None, exness_client=client),
        loop_b=SimpleNamespace(
            state_machine=SimpleNamespace(
                state="NORMAL", z_score=0.5, z_threshold_pause=3.0
            ),
            get_signal_confidence=_get_conf,
        ),
        virtual_tracker=MagicMock(),
        dashboard=MagicMock(),
        db_manager=MagicMock(),
        symbol="XAUUSD",
        execution_enabled=True,
        execution_pipeline=pipe3,
        ledger_provider=lambda: object(),
    )
    svc_live._dispatch_optional_downstream(obs, card)  # type: ignore[arg-type]
    pipe3.execute_candidate.assert_called_once()
    cand = pipe3.execute_candidate.call_args.args[0]
    assert cand.spread_at_entry == pytest.approx(0.42)
    assert cand.confidence_score == pytest.approx(0.83)


# ---------------------------------------------------------------------------
# 5. main.py 4-Sleeve Orchestration & Canary Default ExecutionPipeline
# ---------------------------------------------------------------------------


def test_main_4sleeve_bundles_wired_with_canary_pipeline(tmp_path: Path) -> None:
    assert (
        resolve_instrument_ids({"AETERNA_INSTRUMENT_IDS": "ALL"})
        == DEFAULT_FOUR_SLEEVE_IDS
    )
    assert (
        resolve_instrument_ids(
            {"AETERNA_INSTRUMENT_IDS": "XAUUSD, NAS100, BTCUSD, USDJPY, XAUUSD"}
        )
        == DEFAULT_FOUR_SLEEVE_IDS
    )

    db = _mk_db(tmp_path, "fp_4sleeve.db")
    base_client = MagicMock()
    base_client.symbol = "XAUUSD"
    base_client.connected = True
    base_client.lock = MagicMock()

    bundles = build_multi_instrument_bundles(
        instrument_ids=DEFAULT_FOUR_SLEEVE_IDS,
        base_exness_client=base_client,
        control_bot=MagicMock(),
        admin_chat_id=123456,
        db_manager=db,
        calendar_snapshot_path=None,
        execution_enabled=False,
        cost_config_path=FUNDINGPIPS_YAML,
        db_path=str(tmp_path / "fp_4sleeve.db"),
        allocation_profile="adjusted_012_cons",
    )
    assert [b.instrument.venue_symbol for b in bundles if b.instrument] == [
        "XAUUSD",
        "NDX100",
        "BTCUSD",
        "USDJPY",
    ]
    for b in bundles:
        pipe = b.runtime.execution_pipeline
        assert isinstance(pipe, ExecutionPipeline)
        assert pipe.execution_enabled is False
        assert b.execution_enabled is False

    ndx_bundle = next(
        b for b in bundles if b.instrument and b.instrument.venue_symbol == "NDX100"
    )
    assert ndx_bundle.loop_b.primary_timeframe == "H1"
    assert ndx_bundle.loop_b.dedup_timeframe == "H1"
    assert ndx_bundle.loop_b.intraday_flat_schedule is not None
    selected_syms = [
        call.args[0] for call in base_client.mt5.symbol_select.call_args_list
    ]
    assert selected_syms == ["XAUUSD", "NDX100", "BTCUSD", "USDJPY"]


@pytest.mark.asyncio
async def test_main_async_wires_non_none_execution_pipeline_canary_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AETERNA_EXECUTION_ENABLED", raising=False)
    monkeypatch.delenv("AETERNA_INSTRUMENT_IDS", raising=False)
    monkeypatch.setenv("AETERNA_COST_MODELS_PATH", str(FUNDINGPIPS_YAML))
    monkeypatch.setenv("AETERNA_ALLOCATION_PROFILE", "adjusted_012_cons")

    dummy_creds = {
        "telegram_bot_token": "tok",
        "telegram_admin_id": 123456,
        "mt5_login": 1,
        "mt5_password": "pw",
        "mt5_server": "FundingPips-Trial",
    }
    mock_bundle = MagicMock()
    mock_bundle.instrument = SimpleNamespace(venue_symbol="XAUUSD")
    mock_bundle.runtime.run_forever = AsyncMock()
    mock_exness = MagicMock()
    mock_exness.connected = True
    mock_exness.connect.return_value = True
    mock_bot = MagicMock()
    mock_bot.send_initial_dashboard.return_value = True

    with (
        patch(
            "engine.main.load_trading_secrets_with_source",
            return_value=(dummy_creds, "ENV"),
        ),
        patch("engine.main.ExnessClient", return_value=mock_exness),
        patch("engine.main.TelegramControlBot", return_value=mock_bot),
        patch("engine.main.build_runtime_bundle", return_value=mock_bundle) as mock_bld,
        patch("engine.main.run_trading_loop", new_callable=AsyncMock),
    ):
        rc = await main_async()

    assert rc == 0
    pipe = mock_bld.call_args.kwargs.get("execution_pipeline")
    assert isinstance(pipe, ExecutionPipeline)
    assert pipe.execution_enabled is False


# ---------------------------------------------------------------------------
# 6. adapter_contract.py trade_tick_value_loss Hardening (USDJPY)
# ---------------------------------------------------------------------------


def test_adapter_contract_uses_trade_tick_value_loss_for_usdjpy() -> None:
    sym_loss_higher = SimpleNamespace(
        name="USDJPY",
        trade_contract_size=100000.0,
        trade_tick_size=0.001,
        trade_tick_value=0.618,
        trade_tick_value_loss=0.652,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
        point=0.001,
        digits=3,
    )
    c1 = build_adapter_contract_from_mt5_symbol_info(
        sym_loss_higher,
        instrument_id="USDJPY",
        venue_symbol="USDJPY",
        risk_cap_pct=Decimal("0.0015"),
    )
    assert not isinstance(c1, AdapterContractError)
    assert c1.tick_value == Decimal("0.652")

    sym_profit_higher = SimpleNamespace(
        name="USDJPY",
        trade_contract_size=100000.0,
        trade_tick_size=0.001,
        trade_tick_value=0.660,
        trade_tick_value_loss=0.618,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
        point=0.001,
        digits=3,
    )
    c2 = build_adapter_contract_from_mt5_symbol_info(
        sym_profit_higher,
        instrument_id="USDJPY",
        venue_symbol="USDJPY",
        risk_cap_pct=Decimal("0.0015"),
    )
    assert not isinstance(c2, AdapterContractError)
    assert c2.tick_value == Decimal("0.660")

    sym_loss_zero = SimpleNamespace(
        name="USDJPY",
        trade_contract_size=100000.0,
        trade_tick_size=0.001,
        trade_tick_value=0.618,
        trade_tick_value_loss=0.0,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
        point=0.001,
        digits=3,
    )
    c3 = build_adapter_contract_from_mt5_symbol_info(
        sym_loss_zero,
        instrument_id="USDJPY",
        venue_symbol="USDJPY",
        risk_cap_pct=Decimal("0.0015"),
    )
    assert not isinstance(c3, AdapterContractError)
    assert c3.tick_value == Decimal("0.618")

    sym_both_zero = SimpleNamespace(
        name="USDJPY",
        trade_contract_size=100000.0,
        trade_tick_size=0.001,
        trade_tick_value=0.0,
        trade_tick_value_loss=0.0,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
        point=0.001,
        digits=3,
    )
    assert isinstance(
        build_adapter_contract_from_mt5_symbol_info(
            sym_both_zero,
            instrument_id="USDJPY",
            venue_symbol="USDJPY",
            risk_cap_pct=Decimal("0.0015"),
        ),
        AdapterContractError,
    )
