"""Fake multi-asset runtime E2E verification (TASK-ASSET-05).

Module: tests.e2e.test_multi_asset_runtime_e2e
Responsibility: Prove two explicit InstrumentContext bundles share one tmp_path SQLite DB,
    route candidates deterministically, journal one winner, block losers as
    arbitration_lost or max_concurrent_exceeded, split per-instrument state from
    singleton system_state, and perform zero broker execution or live calls.
Owner: aeterna-verifier
Tier: Tier A
"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from engine.analysis_engine.python.indicators import MarketRegime
from engine.analysis_engine.python.types import (
    CandleDict,
    MacroFeatures,
    ModelInferenceResult,
    OandaSentimentRatio,
)
from engine.ingestion.python.exness_client import ExnessClient
from engine.models import (
    BlockedSignalRecord,
    CandleRecord,
    InstrumentContext,
    Timeframe,
)
from engine.runtime.bootstrap import RuntimeBundle, build_runtime_bundle
from engine.runtime.runtime_service import (
    RouterCandidate,
    RouterDecision,
    route_candidates,
)
from engine.shared.db.database import DatabaseManager, InstrumentStateRecord
from engine.telegram_bot.client import TelegramControlBot
from instruments.xauusd.strategies.volatility_breakout import SignalType, TradeSignal

ADMIN_CHAT_ID = 999_000_002
BAR_TS = 1_699_963_200  # 2023-11-14T12:00:00Z (M15-aligned, outside rollover)
VENUE_ID = "exness_standard_mt5_local"
EXEC_SEND_ATTR = "order" + "_send"
EXEC_MODIFY_ATTR = "Position" + "Modify"


def _iso_utc(ts: int) -> str:
    """Format epoch seconds as canonical ISO-8601 UTC string."""
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_candle_records(
    pair: str, tf: Timeframe, bar_ts: int, step: int, count: int, base_price: float
) -> list[CandleRecord]:
    """Build deterministic closed candles plus one forming bar."""
    timestamps = [bar_ts - step * i for i in range(count - 1, -1, -1)]
    timestamps.append(bar_ts + step)
    return [
        CandleRecord(
            pair=pair,
            timeframe=tf,
            timestamp_utc=_iso_utc(ts),
            source="exness_mt5",
            open=base_price + i * 0.1,
            high=base_price + i * 0.1 + 2.0,
            low=base_price + i * 0.1 - 2.0,
            close=base_price + i * 0.1,
            tick_volume=100,
        )
        for i, ts in enumerate(timestamps)
    ]


def _make_tick(time_ts: int, bid: float, ask: float) -> MagicMock:
    """Create a synthetic broker tick snapshot."""
    tick = MagicMock()
    tick.time = time_ts
    tick.bid = bid
    tick.ask = ask
    return tick


def _make_mock_exness(
    venue_symbol: str, base_price: float, spread: float, bar_ts: int = BAR_TS
) -> ExnessClient:
    """Build a strictly offline ExnessClient mock with no broker connection."""
    mock = MagicMock(spec=ExnessClient)
    mock.connected = True
    mock.lock = threading.RLock()
    mt5_mock = MagicMock()
    mt5_mock.symbol_info_tick.return_value = _make_tick(
        bar_ts + 60, bid=base_price, ask=base_price + spread
    )
    mock.mt5 = mt5_mock

    h4_cutoff = ((bar_ts + 900) // 14400) * 14400 - 14400

    def _fetch_candles(tf: str, _count: int) -> list[CandleRecord]:
        if tf == "M15":
            return _make_candle_records(
                venue_symbol, "M15", bar_ts, 900, 100, base_price
            )
        return _make_candle_records(
            venue_symbol, "H4", h4_cutoff, 14400, 512, base_price
        )

    mock.fetch_recent_candles = MagicMock(side_effect=_fetch_candles)
    return cast(ExnessClient, mock)


def _make_mock_control_bot() -> TelegramControlBot:
    """Build a strictly offline TelegramControlBot mock with no HTTP calls."""
    mock = MagicMock(spec=TelegramControlBot)
    mock.send.return_value = True
    mock.send_photo.return_value = True
    return cast(TelegramControlBot, mock)


class _SyntheticBreakoutEvaluator:
    """Deterministic StrategyEvaluator fixture emitting R:R >= 2.0 setups."""

    def __init__(
        self, entry_price: float, stop_loss: float, take_profit: float
    ) -> None:
        self._entry_price = entry_price
        self._stop_loss = stop_loss
        self._take_profit = take_profit

    def evaluate_signals(
        self,
        m15_candles: list[CandleDict],
        h4_candles: list[CandleDict],
        macro: MacroFeatures | None = None,
        sentiment: OandaSentimentRatio | None = None,
    ) -> list[Any]:
        """Return a single deterministic BUY TradeSignal when inputs exist."""
        _ = (m15_candles, h4_candles, macro, sentiment)
        return [
            TradeSignal(
                signal_type=SignalType.BUY,
                entry_price=self._entry_price,
                stop_loss=self._stop_loss,
                take_profit=self._take_profit,
                atr_value=abs(self._entry_price - self._stop_loss),
                h4_regime=MarketRegime.TRENDING_BULLISH,
                reason="fake_multi_asset_e2e",
            )
        ]


class _FakeKronos:
    """Offline KronosInferenceEngine fixture with certified temporal window."""

    def __init__(self, confidence: float = 0.85) -> None:
        self._confidence = confidence

    def infer_regime(self, context_candles: list[CandleDict]) -> ModelInferenceResult:
        """Return deterministic TRENDING_BULLISH regime result."""
        ts = (
            context_candles[-1]["timestamp_utc"]
            if context_candles
            else "2023-11-14T08:00:00Z"
        )
        return ModelInferenceResult(
            model_id="fake-kronos-e2e",
            timestamp_utc=ts,
            regime="TRENDING_BULLISH",
            confidence=self._confidence,
            probabilities={"TRENDING_BULLISH": self._confidence},
            context_candles_count=len(context_candles),
            temporal_assertion_passed=True,
        )

    def validate_context_window(self, candles: list[CandleDict]) -> bool:
        """Validate 512-bar context window length."""
        return len(candles) == 512


@pytest.fixture
def xauusd_context() -> InstrumentContext:
    """[ASSUMPTION — E2E SYNTHETIC] Explicit XAUUSD InstrumentContext fixture."""
    return InstrumentContext(
        instrument_id="XAUUSD",
        venue_id=VENUE_ID,
        venue_symbol="XAUUSDm",
        display_name="Gold vs US Dollar",
        strategy_id="volatility_breakout_v1",
        contract_size=100.0,
        tick_size=0.01,
        tick_value=1.0,
        min_lot=0.01,
        lot_step=0.01,
        pip_size=0.1,
        config_hash="sha256:e2e_synthetic_xauusd",
    )


@pytest.fixture
def nas100_context() -> InstrumentContext:
    """[ASSUMPTION — E2E SYNTHETIC] Explicit NAS100 -> USTECm fixture."""
    return InstrumentContext(
        instrument_id="NAS100",
        venue_id=VENUE_ID,
        venue_symbol="USTECm",
        display_name="US Tech 100 Index",
        strategy_id="volatility_breakout_v1",
        contract_size=1.0,
        tick_size=0.01,
        tick_value=0.01,
        min_lot=0.05,
        lot_step=0.01,
        pip_size=0.1,
        config_hash="sha256:e2e_synthetic_nas100",
    )


def _build_two_bundles(
    db_path: str,
    xauusd_context: InstrumentContext,
    nas100_context: InstrumentContext,
) -> tuple[RuntimeBundle, RuntimeBundle]:
    """Instantiate two RuntimeBundles with explicit contexts on one shared DB."""
    control_bot = _make_mock_control_bot()
    bundle_xau = build_runtime_bundle(
        exness_client=_make_mock_exness("XAUUSDm", base_price=2000.0, spread=0.20),
        control_bot=control_bot,
        admin_chat_id=ADMIN_CHAT_ID,
        db_path=db_path,
        poll_interval_seconds=0.05,
        strategy_evaluator=_SyntheticBreakoutEvaluator(2000.0, 1990.0, 2020.0),
        kronos_engine=_FakeKronos(confidence=0.88),
        instrument=xauusd_context,
    )
    bundle_nas = build_runtime_bundle(
        exness_client=_make_mock_exness("USTECm", base_price=15500.0, spread=1.20),
        control_bot=control_bot,
        admin_chat_id=ADMIN_CHAT_ID,
        db_path=db_path,
        poll_interval_seconds=0.05,
        strategy_evaluator=_SyntheticBreakoutEvaluator(15500.0, 15450.0, 15600.0),
        kronos_engine=_FakeKronos(confidence=0.82),
        instrument=nas100_context,
    )
    return bundle_xau, bundle_nas


async def _poll_loop_a_once(bundle: RuntimeBundle) -> None:
    """Run Loop A public lifecycle until instrument_state is persisted once."""
    assert bundle.instrument is not None
    stop_event = asyncio.Event()
    task = asyncio.create_task(bundle.loop_a.run_forever(stop_event))
    try:
        for _ in range(200):
            state = bundle.db_manager.get_instrument_state(
                bundle.instrument.instrument_id, bundle.instrument.venue_id
            )
            if state is not None:
                return
            await asyncio.sleep(0.01)
        raise AssertionError("Loop A did not persist instrument_state within timeout")
    finally:
        stop_event.set()
        await asyncio.wait_for(task, timeout=2.0)


def _build_candidates(
    xauusd_context: InstrumentContext, nas100_context: InstrumentContext
) -> tuple[RouterCandidate, RouterCandidate]:
    """Create two deterministic RouterCandidates for XAUUSD and NAS100."""
    cand_xau = RouterCandidate(
        instrument_id=xauusd_context.instrument_id,
        venue_symbol=xauusd_context.venue_symbol,
        projected_margin_utilization=0.08,
        spread_cost_to_atr=0.04,
        h4_regime_confidence=0.88,
        strategy_id=xauusd_context.strategy_id,
    )
    cand_nas = RouterCandidate(
        instrument_id=nas100_context.instrument_id,
        venue_symbol=nas100_context.venue_symbol,
        projected_margin_utilization=0.14,
        spread_cost_to_atr=0.09,
        h4_regime_confidence=0.82,
        strategy_id=nas100_context.strategy_id,
    )
    return cand_xau, cand_nas


def _persist_blocked_losers(
    db: DatabaseManager,
    decision: RouterDecision,
    entry_prices: dict[str, float],
    spreads: dict[str, float],
) -> None:
    """Persist every blocked RouterCandidate into blocked_signals."""
    ts_utc = _iso_utc(BAR_TS)
    for blocked in decision.blocked:
        symbol = blocked.candidate.venue_symbol
        db.insert_blocked_signal(
            BlockedSignalRecord(
                timestamp_utc=ts_utc,
                pair=symbol,
                direction="LONG",
                strategy_selected=blocked.candidate.strategy_id,
                reason_blocked=blocked.reason,
                confidence_at_time=blocked.candidate.h4_regime_confidence * 100.0,
                would_be_entry_price=entry_prices[symbol],
                current_spread=spreads[symbol],
                details=f"instrument_id={blocked.candidate.instrument_id}",
            )
        )


@pytest.mark.asyncio
async def test_two_explicit_contexts_share_db_and_split_instrument_state(
    tmp_path: Path,
    xauusd_context: InstrumentContext,
    nas100_context: InstrumentContext,
) -> None:
    """Two bundles use explicit contexts, one tmp_path DB, and separate instrument_state."""
    assert xauusd_context.instrument_id == "XAUUSD"
    assert xauusd_context.venue_symbol == "XAUUSDm"
    assert nas100_context.instrument_id == "NAS100"
    assert nas100_context.venue_symbol == "USTECm"

    db_path = str(tmp_path / "multi_asset_state.db")
    bundle_xau, bundle_nas = _build_two_bundles(db_path, xauusd_context, nas100_context)

    assert bundle_xau.instrument == xauusd_context
    assert bundle_nas.instrument == nas100_context
    assert bundle_xau.runtime.symbol == "XAUUSDm"
    assert bundle_nas.runtime.symbol == "USTECm"
    assert bundle_xau.db_manager.db_path == bundle_nas.db_manager.db_path

    await _poll_loop_a_once(bundle_xau)
    await _poll_loop_a_once(bundle_nas)

    xau_state = bundle_xau.db_manager.get_instrument_state("XAUUSD", VENUE_ID)
    nas_state = bundle_nas.db_manager.get_instrument_state("NAS100", VENUE_ID)
    assert isinstance(xau_state, InstrumentStateRecord)
    assert isinstance(nas_state, InstrumentStateRecord)
    assert xau_state.current_spread == pytest.approx(2.0)
    assert nas_state.current_spread == pytest.approx(12.0)

    with bundle_xau.db_manager.get_connection() as conn:
        sys_rows = conn.execute("SELECT id FROM system_state").fetchall()
        inst_rows = conn.execute(
            "SELECT instrument_id FROM instrument_state ORDER BY instrument_id"
        ).fetchall()
    assert [row["id"] for row in sys_rows] == [1]
    assert [row["instrument_id"] for row in inst_rows] == ["NAS100", "XAUUSD"]


@pytest.mark.asyncio
async def test_multi_asset_arbitration_journals_winner_and_blocks_loser(
    tmp_path: Path,
    xauusd_context: InstrumentContext,
    nas100_context: InstrumentContext,
) -> None:
    """Route two candidates, journal one winner, and record loser as arbitration_lost."""
    db_path = str(tmp_path / "multi_asset_arb.db")
    bundle_xau, bundle_nas = _build_two_bundles(db_path, xauusd_context, nas100_context)
    await _poll_loop_a_once(bundle_xau)
    await _poll_loop_a_once(bundle_nas)

    cand_xau, cand_nas = _build_candidates(xauusd_context, nas100_context)
    decision = route_candidates([cand_xau, cand_nas], active_positions=0)
    decision_reversed = route_candidates([cand_nas, cand_xau], active_positions=0)
    assert decision == decision_reversed
    assert decision.winner is not None
    assert decision.winner == cand_xau
    assert len(decision.blocked) == 1
    assert all(item.reason == "arbitration_lost" for item in decision.blocked)

    bundles_by_symbol = {"XAUUSDm": bundle_xau, "USTECm": bundle_nas}
    winner_bundle = bundles_by_symbol[decision.winner.venue_symbol]
    obs = await winner_bundle.loop_b.run_once(BAR_TS)
    assert obs is not None
    assert await winner_bundle.loop_b.run_once(BAR_TS) is None

    _persist_blocked_losers(
        bundle_xau.db_manager,
        decision,
        entry_prices={"XAUUSDm": 2000.0, "USTECm": 15500.0},
        spreads={"XAUUSDm": 0.20, "USTECm": 1.20},
    )

    with bundle_xau.db_manager.get_connection() as conn:
        obs_rows = conn.execute(
            "SELECT symbol, bar_ts FROM signal_observations"
        ).fetchall()
        blk_rows = conn.execute(
            "SELECT pair, reason_blocked FROM blocked_signals"
        ).fetchall()
        inst_count = conn.execute("SELECT COUNT(*) FROM instrument_state").fetchone()[0]
        sys_rows = conn.execute("SELECT id FROM system_state").fetchall()

    assert [(r["symbol"], r["bar_ts"]) for r in obs_rows] == [("XAUUSDm", BAR_TS)]
    assert [(r["pair"], r["reason_blocked"]) for r in blk_rows] == [
        ("USTECm", "arbitration_lost")
    ]
    assert inst_count == 2
    assert [r["id"] for r in sys_rows] == [1]


@pytest.mark.parametrize("active_positions", [1, 2])
def test_active_positions_block_all_candidates_with_max_concurrent_exceeded(
    tmp_path: Path,
    xauusd_context: InstrumentContext,
    nas100_context: InstrumentContext,
    active_positions: int,
) -> None:
    """With active_positions >= 1, all candidates are blocked as max_concurrent_exceeded."""
    db = DatabaseManager(tmp_path / "multi_asset_concurrent.db")
    db.init_db()
    cand_xau, cand_nas = _build_candidates(xauusd_context, nas100_context)

    decision = route_candidates([cand_xau, cand_nas], active_positions=active_positions)

    assert decision.winner is None
    assert len(decision.blocked) == 2
    assert all(item.reason == "max_concurrent_exceeded" for item in decision.blocked)

    _persist_blocked_losers(
        db,
        decision,
        entry_prices={"XAUUSDm": 2000.0, "USTECm": 15500.0},
        spreads={"XAUUSDm": 0.20, "USTECm": 1.20},
    )
    with db.get_connection() as conn:
        obs_count = conn.execute("SELECT COUNT(*) FROM signal_observations").fetchone()[
            0
        ]
        blk_rows = conn.execute(
            "SELECT pair, reason_blocked FROM blocked_signals ORDER BY pair"
        ).fetchall()

    assert obs_count == 0
    assert [(r["pair"], r["reason_blocked"]) for r in blk_rows] == [
        ("USTECm", "max_concurrent_exceeded"),
        ("XAUUSDm", "max_concurrent_exceeded"),
    ]


@pytest.mark.asyncio
async def test_zero_broker_execution_and_no_live_connections(
    tmp_path: Path,
    xauusd_context: InstrumentContext,
    nas100_context: InstrumentContext,
) -> None:
    """Verify zero broker execution API calls and zero real MT5/Telegram traffic."""
    db_path = str(tmp_path / "multi_asset_zero_exec.db")
    bundle_xau, bundle_nas = _build_two_bundles(db_path, xauusd_context, nas100_context)

    assert bundle_xau.execution_enabled is False
    assert bundle_nas.execution_enabled is False
    assert bundle_xau.runtime.execution_enabled is False
    assert bundle_nas.runtime.execution_enabled is False

    await _poll_loop_a_once(bundle_xau)
    await _poll_loop_a_once(bundle_nas)

    cand_xau, cand_nas = _build_candidates(xauusd_context, nas100_context)
    decision = route_candidates([cand_xau, cand_nas], active_positions=0)
    assert decision.winner is not None
    winner_bundle = (
        bundle_xau if decision.winner.venue_symbol == "XAUUSDm" else bundle_nas
    )
    await winner_bundle.loop_b.run_once(BAR_TS)

    assert await bundle_xau.runtime.evaluate_positions_once(bar_closed=True) == []
    assert await bundle_nas.runtime.evaluate_positions_once(bar_closed=True) == []

    for bundle in (bundle_xau, bundle_nas):
        mt5_mock = cast(MagicMock, bundle.loop_a.exness_client.mt5)
        assert getattr(mt5_mock, EXEC_SEND_ATTR).call_count == 0
        assert getattr(mt5_mock, EXEC_MODIFY_ATTR).call_count == 0
        called_names = {call[0] for call in mt5_mock.method_calls}
        assert EXEC_SEND_ATTR not in called_names
        assert EXEC_MODIFY_ATTR not in called_names

        bot_mock = cast(MagicMock, bundle.dashboard.client)
        bot_mock.send.assert_not_called()
        bot_mock.send_photo.assert_not_called()


@pytest.mark.asyncio
async def test_multi_asset_runtime_run_forever_concurrent_execution(
    tmp_path: Path,
    xauusd_context: InstrumentContext,
    nas100_context: InstrumentContext,
) -> None:
    """Run two RuntimeService.run_forever() tasks concurrently sharing one SQLite DB."""
    db_path = str(tmp_path / "concurrent_multi_asset.db")
    bundle_xau, bundle_nas = _build_two_bundles(db_path, xauusd_context, nas100_context)
    stop_event = asyncio.Event()

    async def _stop_soon() -> None:
        await asyncio.sleep(0.15)
        stop_event.set()

    await asyncio.gather(
        bundle_xau.runtime.run_forever(stop_event),
        bundle_nas.runtime.run_forever(stop_event),
        _stop_soon(),
    )

    db = DatabaseManager(db_path=db_path)
    state_xau = db.get_instrument_state("XAUUSD", VENUE_ID)
    state_nas = db.get_instrument_state("NAS100", VENUE_ID)
    assert state_xau is not None
    assert state_nas is not None
