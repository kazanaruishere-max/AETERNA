"""Seam tests for Loop B signal decoupling and VirtualSignalTracker SessionPolicy."""

from __future__ import annotations

import asyncio
from datetime import datetime
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from engine.analysis_engine.python.types import CandleDict, ModelInferenceResult
from engine.ingestion.python.exness_client import ExnessClient
from engine.models import SignalObservationRecord
from engine.runtime.loop_b import AnalysisLoopB
from engine.runtime.virtual_tracker import VirtualSignalTracker, XauusdSessionPolicy
from engine.shared.db.database import DatabaseManager
from engine.state_machine.state_machine import NewsStateMachine

BAR_TS = 1_700_000_100  # 2023-11-14T22:15:00Z (M15-aligned)
M15_STEP = 900
H4_STEP = 14_400
M15_LOOKBACK = 100
H4_LOOKBACK = 512
_H4_LAST_CLOSED = ((BAR_TS + M15_STEP) // H4_STEP) * H4_STEP - H4_STEP

TRACKER_BAR_TS = 1_699_963_200  # 2023-11-14T12:00:00Z, outside rollover
WINTER_ROLLOVER_TS = 1_699_998_600  # 2023-11-14T21:50:00Z, inside winter rollover


class _LocalDirection(Enum):
    BUY = "BUY"
    SELL = "SELL"
    NO_SIGNAL = "NO_SIGNAL"
    HOLD = "HOLD"


def _rates(bar_ts: int, step: int, count: int) -> list[dict[str, float]]:
    timestamps = [bar_ts - step * offset for offset in range(count - 1, -1, -1)]
    timestamps.append(bar_ts + step)
    return [
        {
            "time": float(ts),
            "open": 2400.0,
            "high": 2402.0,
            "low": 2398.0,
            "close": 2401.0,
            "tick_volume": 120.0,
        }
        for ts in timestamps
    ]


def _mock_mt5() -> MagicMock:
    mt5 = MagicMock()
    mt5.TIMEFRAME_M15 = 15
    mt5.TIMEFRAME_H4 = 4
    m15_data = _rates(BAR_TS, M15_STEP, M15_LOOKBACK)
    h4_data = _rates(_H4_LAST_CLOSED, H4_STEP, H4_LOOKBACK)
    def _copy(_sym: str, tf: int, _start: int, _cnt: int) -> Any:
        return m15_data if tf == mt5.TIMEFRAME_M15 else h4_data

    mt5.copy_rates_from_pos.side_effect = _copy
    return mt5


class _FakeKronos:
    def infer_regime(self, context_candles: list[CandleDict]) -> ModelInferenceResult:
        return ModelInferenceResult(
            model_id="kronos-onnx-test",
            timestamp_utc="2023-11-14T22:15:00Z",
            regime="TRENDING_BULLISH",
            confidence=0.87,
            probabilities={"TRENDING_BULLISH": 0.87},
            context_candles_count=len(context_candles),
            temporal_assertion_passed=True,
        )

    def validate_context_window(self, candles: list[CandleDict]) -> bool:
        return len(candles) == H4_LOOKBACK


class _FakeEvaluator:
    def __init__(self, signals: list[Any]) -> None:
        self._signals = signals
        self.calls = 0

    def evaluate_signals(
        self,
        m15_candles: list[CandleDict],
        h4_candles: list[CandleDict],
        macro: Any | None = None,
        sentiment: Any | None = None,
    ) -> list[Any]:
        self.calls += 1
        return self._signals


def _loop_b(
    tmp_path: Path, signals: list[Any]
) -> tuple[AnalysisLoopB, DatabaseManager, _FakeEvaluator]:
    db = DatabaseManager(tmp_path / "loop_b_seam.db")
    db.init_db()
    client = ExnessClient(symbol="NAS100m")
    client.mt5 = _mock_mt5()
    client.connected = True
    evaluator = _FakeEvaluator(signals)
    loop_b = AnalysisLoopB(
        exness_client=client,
        kronos_engine=_FakeKronos(),
        strategy_evaluator=evaluator,
        state_machine=cast(NewsStateMachine, SimpleNamespace(state="NORMAL")),
        db_manager=db,
        symbol="NAS100m",
    )
    return loop_b, db, evaluator


def _candidate(signal_type: Any, entry: float = 20000.0, sl: float = 19990.0, tp: float = 20025.0) -> Any:
    return SimpleNamespace(
        signal_type=signal_type,
        entry_price=entry,
        stop_loss=sl,
        take_profit=tp,
    )


@pytest.mark.parametrize(
    ("raw_signal_type", "expected_order_type"),
    [
        ("BUY", "BUY"),
        ("SELL", "SELL"),
        (_LocalDirection.BUY, "BUY"),
        (_LocalDirection.SELL, "SELL"),
        (SimpleNamespace(value="BUY"), "BUY"),
        (SimpleNamespace(value="SELL"), "SELL"),
    ],
)
def test_loop_b_accepts_neutral_buy_and_sell_directions(
    tmp_path: Path, raw_signal_type: Any, expected_order_type: str
) -> None:
    """Loop B accepts string and enum-like BUY/SELL without instruments.xauusd."""
    sl = 19990.0 if expected_order_type == "BUY" else 20010.0
    tp = 20025.0 if expected_order_type == "BUY" else 19975.0
    loop_b, db, evaluator = _loop_b(tmp_path, [_candidate(raw_signal_type, sl=sl, tp=tp)])

    obs = asyncio.run(loop_b.run_once(BAR_TS))

    assert evaluator.calls == 1
    assert obs is not None
    assert obs.order_type == expected_order_type
    assert obs.symbol == "NAS100m"
    assert len(db.get_open_signal_observations("NAS100m")) == 1


@pytest.mark.parametrize(
    ("raw_signal_type", "expected_direction"),
    [("BUY", "LONG"), ("SELL", "SHORT")],
)
def test_loop_b_sub_floor_rr_records_blocked_direction(
    tmp_path: Path, raw_signal_type: Any, expected_direction: str
) -> None:
    """Sub-floor directional candidates still record blocked_signals with LONG/SHORT."""
    sl = 19990.0 if raw_signal_type == "BUY" else 20010.0
    tp = 20010.0 if raw_signal_type == "BUY" else 19990.0  # 1:1 R:R < 2.0
    loop_b, db, evaluator = _loop_b(tmp_path, [_candidate(raw_signal_type, sl=sl, tp=tp)])

    obs = asyncio.run(loop_b.run_once(BAR_TS))

    assert evaluator.calls == 1
    assert obs is None
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT direction, reason_blocked FROM blocked_signals"
        ).fetchone()
    assert row is not None
    assert row["direction"] == expected_direction
    assert row["reason_blocked"] == "stale_signal_expired"


@pytest.mark.parametrize(
    "raw_signal_type",
    [
        "NO_SIGNAL",
        _LocalDirection.NO_SIGNAL,
        SimpleNamespace(value="NO_SIGNAL"),
        "HOLD",
        _LocalDirection.HOLD,
        SimpleNamespace(value="UNKNOWN"),
        None,
        123,
    ],
)
def test_loop_b_skips_no_signal_and_unknown_directions(
    tmp_path: Path, raw_signal_type: Any
) -> None:
    """Loop B skips NO_SIGNAL and unknown directions without writing observations."""
    loop_b, db, evaluator = _loop_b(tmp_path, [_candidate(raw_signal_type)])

    obs = asyncio.run(loop_b.run_once(BAR_TS))

    assert evaluator.calls == 1
    assert obs is None
    assert db.get_open_signal_observations("NAS100m") == []
    with db.get_connection() as conn:
        blocked_count = conn.execute("SELECT COUNT(*) FROM blocked_signals").fetchone()[0]
    assert blocked_count == 0


def test_loop_b_has_no_xauusd_import() -> None:
    """Loop B source must not reference instruments.xauusd."""
    loop_b_path = Path(__file__).resolve().parents[2] / "engine" / "runtime" / "loop_b.py"
    source = loop_b_path.read_text(encoding="utf-8")
    assert "instruments.xauusd" not in source


def _tracker_signal(bar_ts: int = TRACKER_BAR_TS) -> SignalObservationRecord:
    return SignalObservationRecord(
        signal_id=f"XAUUSDm:{bar_ts}:BUY",
        symbol="XAUUSDm",
        bar_ts=bar_ts,
        strategy_id="volatility_breakout",
        order_type="BUY",
        state="OPEN",
        entry_px=2750.0,
        sl_px=2748.0,
        tp_px=2754.0,
        lot_virtual=0.01,
    )


def _tracker_with_policy(
    tmp_path: Path, session_policy: Any = None, bar_ts: int = TRACKER_BAR_TS
) -> tuple[VirtualSignalTracker, DatabaseManager, SignalObservationRecord]:
    db = DatabaseManager(tmp_path / "tracker_seam.db")
    db.init_db()
    signal = _tracker_signal(bar_ts=bar_ts)
    assert db.insert_signal_observation(signal)
    client = ExnessClient()
    client.mt5 = MagicMock()
    tracker = VirtualSignalTracker(
        client,
        db,
        regime_provider=lambda: "TRENDING_BULLISH",
        symbol="XAUUSDm",
        session_policy=session_policy,
    )
    return tracker, db, signal


def test_virtual_tracker_uses_injected_session_policy(tmp_path: Path) -> None:
    """Injected SessionPolicy overrides RolloverFilter in both directions."""

    class _AlwaysRollover:
        def is_rollover_buffer(self, current_utc: datetime) -> bool:
            return True

    class _NeverRollover:
        def is_rollover_buffer(self, current_utc: datetime) -> bool:
            return False

    dir_a = tmp_path / "always"
    dir_a.mkdir()
    tracker_a, db_a, sig_a = _tracker_with_policy(dir_a, _AlwaysRollover())
    tick_outside = SimpleNamespace(bid=2750.2, ask=2750.4, time=TRACKER_BAR_TS)
    assert tracker_a.mark_to_market(sig_a, tick_outside) is True
    with db_a.get_connection() as conn:
        row_a = conn.execute(
            "SELECT state, exit_reason FROM signal_observations WHERE signal_id = ?",
            (sig_a.signal_id,),
        ).fetchone()
    assert (row_a["state"], row_a["exit_reason"]) == ("CLOSED_ROLLOVER", "pre_rollover_force")

    dir_b = tmp_path / "never"
    dir_b.mkdir()
    tracker_b, db_b, sig_b = _tracker_with_policy(
        dir_b, _NeverRollover(), bar_ts=WINTER_ROLLOVER_TS - 900
    )
    tick_inside_winter = SimpleNamespace(
        bid=2750.2, ask=2750.4, time=WINTER_ROLLOVER_TS
    )
    assert tracker_b.mark_to_market(sig_b, tick_inside_winter) is False
    with db_b.get_connection() as conn:
        row_b = conn.execute(
            "SELECT state, exit_reason FROM signal_observations WHERE signal_id = ?",
            (sig_b.signal_id,),
        ).fetchone()
    assert (row_b["state"], row_b["exit_reason"]) == ("OPEN", None)


def test_virtual_tracker_default_policy_preserves_xauusd_rollover(
    tmp_path: Path,
) -> None:
    """Default SessionPolicy delegates to RolloverFilter at the winter rollover sample."""
    tracker, db, signal = _tracker_with_policy(
        tmp_path, session_policy=None, bar_ts=WINTER_ROLLOVER_TS - 900
    )
    assert isinstance(tracker.session_policy, XauusdSessionPolicy)

    tick_winter = SimpleNamespace(bid=2750.2, ask=2750.4, time=WINTER_ROLLOVER_TS)
    assert tracker.mark_to_market(signal, tick_winter) is True

    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT state, exit_reason FROM signal_observations WHERE signal_id = ?",
            (signal.signal_id,),
        ).fetchone()
    assert (row["state"], row["exit_reason"]) == ("CLOSED_ROLLOVER", "pre_rollover_force")
