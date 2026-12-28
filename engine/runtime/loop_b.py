"""Module: engine.runtime.loop_b
Responsibility: Evaluate closed M15 bars into deterministic virtual signal
observations gated by the Kronos H4 regime, a strict R:R floor, the news state
machine, and a restart-safe bar cursor. No live order is ever sent.
Owner: aeterna-runtime
Tier: A
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, cast

from engine.analysis_engine.python.interfaces import (
    KronosInferenceEngine,
    StrategyEvaluator,
)
from engine.analysis_engine.python.types import CandleDict, ModelInferenceResult
from engine.ingestion.python.exness_client import ExnessClient
from engine.models import (
    BarCursorRecord,
    BlockedReason,
    BlockedSignalRecord,
    CandleRecord,
    InstrumentContext,
    SignalObservationRecord,
    TradeDirection,
)
from engine.shared.cost_model import (
    IntradayFlatSchedule,
    is_intraday_flat_bar_close,
)
from engine.shared.db.database import DatabaseManager
from engine.state_machine.state_machine import NewsStateMachine

logger = logging.getLogger("aeterna.runtime.loop_b")

M15_SECONDS = 900
H1_SECONDS = 3_600
H4_SECONDS = 14_400
MAX_LAPTOP_GAP_SECONDS = 8 * 3_600
FETCH_TIMEOUT_SECONDS = 1.5


class SignalLike(Protocol):
    """Minimal shape of a strategy candidate consumed by Loop B."""

    signal_type: Any
    entry_price: float
    stop_loss: float
    take_profit: float


class AnalysisLoopB:
    """Turns each closed M15 bar into at most one auditable virtual signal."""

    def __init__(
        self,
        exness_client: ExnessClient,
        kronos_engine: KronosInferenceEngine,
        strategy_evaluator: StrategyEvaluator,
        state_machine: NewsStateMachine,
        db_manager: DatabaseManager,
        symbol: str | None = None,
        bar_lookback_m15: int = 100,
        bar_lookback_h4: int = 512,
        min_rr_ratio: float = 2.0,
        virtual_lot: float = 0.01,
        instrument: InstrumentContext | None = None,
        last_closed_bar_ts_provider: Callable[[], int | None] | None = None,
        intraday_flat_schedule: IntradayFlatSchedule | None = None,
        primary_timeframe: Literal["M15", "H1"] = "M15",
        bar_lookback_h1: int = 100,
        dedup_timeframe: Literal["M15", "H1", "H4"] | None = None,
        allow_no_tp: bool = False,
        bypass_kronos: bool = False,
    ) -> None:
        if bar_lookback_m15 <= 0 or bar_lookback_h4 <= 0 or bar_lookback_h1 <= 0:
            raise ValueError("bar lookbacks must be positive")
        if primary_timeframe not in ("M15", "H1"):
            raise ValueError(
                f"primary_timeframe must be 'M15' or 'H1', got {primary_timeframe!r}"
            )
        if dedup_timeframe is not None and dedup_timeframe not in ("M15", "H1", "H4"):
            raise ValueError(
                f"dedup_timeframe must be 'M15', 'H1', 'H4', or None, got {dedup_timeframe!r}"
            )
        if min_rr_ratio <= 0.0:
            raise ValueError(f"min_rr_ratio must be positive, got {min_rr_ratio}")
        if virtual_lot <= 0.0:
            raise ValueError(f"virtual_lot must be positive, got {virtual_lot}")

        if instrument is not None:
            resolved_symbol = instrument.venue_symbol
        elif symbol is not None and symbol.strip():
            resolved_symbol = symbol
        else:
            raise ValueError("Either instrument or symbol must be provided")

        self.exness_client = exness_client
        self.kronos_engine = kronos_engine
        self.strategy_evaluator = strategy_evaluator
        self.state_machine = state_machine
        self.db_manager = db_manager
        self.instrument: InstrumentContext | None = instrument
        self.symbol: str = resolved_symbol
        self.bar_lookback_m15 = int(bar_lookback_m15)
        self.bar_lookback_h1 = int(bar_lookback_h1)
        self.bar_lookback_h4 = int(bar_lookback_h4)
        self.primary_timeframe: Literal["M15", "H1"] = primary_timeframe
        self.dedup_timeframe: Literal["M15", "H1", "H4"] = (
            dedup_timeframe if dedup_timeframe is not None else primary_timeframe
        )
        self.min_rr_ratio = float(min_rr_ratio)
        self.virtual_lot = float(virtual_lot)
        self.strategy_id = type(strategy_evaluator).__name__
        self.last_closed_bar_ts_provider = last_closed_bar_ts_provider
        self.intraday_flat_schedule = intraday_flat_schedule
        self.allow_no_tp = bool(allow_no_tp)
        self.bypass_kronos = bool(bypass_kronos)
        self._signal_confidence: dict[str, float] = {}

    def get_signal_confidence(self, signal_id: str) -> float | None:
        """Return live strategy confidence_score in [0, 1] recorded for signal_id, if any."""
        return self._signal_confidence.get(signal_id)

    async def run_once(self, bar_ts: int) -> SignalObservationRecord | None:
        """Evaluate one closed M15 bar exactly once; None when gated or duplicate.

        bar_ts is the open-time of the M15 bar that has already closed.
        """
        if bar_ts % M15_SECONDS != 0:
            raise ValueError(f"bar_ts must be an M15 floor, got {bar_ts}")
        if self._is_processed(bar_ts):
            logger.debug(
                "bar skipped symbol=%s bar_ts=%d reason=cursor", self.symbol, bar_ts
            )
            return None

        if self.intraday_flat_schedule is not None and is_intraday_flat_bar_close(
            bar_ts, M15_SECONDS, self.intraday_flat_schedule
        ):
            self._record_blocked(
                bar_ts,
                "low_liquidity_extreme",
                "LONG",
                0.0,
                "intraday_flat_cutoff_active",
            )
            self._advance_cursor(bar_ts)
            return None

        dedup_cutoff: int | None = None
        if self.dedup_timeframe == "H1":
            dedup_cutoff = (
                (bar_ts + M15_SECONDS) // H1_SECONDS
            ) * H1_SECONDS - H1_SECONDS
        elif self.dedup_timeframe == "H4":
            dedup_cutoff = (
                (bar_ts + M15_SECONDS) // H4_SECONDS
            ) * H4_SECONDS - H4_SECONDS

        if dedup_cutoff is not None and self._is_tf_processed(
            self.dedup_timeframe, dedup_cutoff
        ):
            logger.debug(
                "bar skipped symbol=%s bar_ts=%d dedup_tf=%s cutoff=%d reason=tf_cursor",
                self.symbol,
                bar_ts,
                self.dedup_timeframe,
                dedup_cutoff,
            )
            self._advance_cursor(bar_ts)
            return None

        context = await self._load_context(bar_ts)
        if context is None:
            self._advance_cursor(bar_ts)
            return None

        primary_candles, h4_candles = context
        advance_dedup = False
        try:
            regime = self.kronos_engine.infer_regime(h4_candles)
            if not self._regime_gate_passes(bar_ts, regime):
                return None
            advance_dedup = True
            state_gate = self._state_gate()
            if state_gate is not None:
                self._record_blocked(
                    bar_ts, state_gate, "LONG", 0.0, "signal=not_evaluated"
                )
                return None
            observation = self._evaluate(bar_ts, primary_candles, h4_candles)
        finally:
            self._advance_cursor(bar_ts)
            if advance_dedup and dedup_cutoff is not None:
                self._advance_tf_cursor(self.dedup_timeframe, dedup_cutoff)

        if observation is None:
            return None
        if not self.db_manager.insert_signal_observation(observation):
            logger.info("observation duplicate signal_id=%s", observation.signal_id)
            return None
        logger.info(
            "observation stored signal_id=%s order_type=%s",
            observation.signal_id,
            observation.order_type,
        )
        return observation

    async def run_forever(
        self, m15_event: asyncio.Event, stop_event: asyncio.Event
    ) -> None:
        """Evaluate every signaled M15 close until stop_event is set.

        Loop A fires m15_event when a tick enters a new M15 bar whose
        open-time is floor(now/900)*900.  The bar that just closed is
        therefore floor(now/900)*900 - 900, i.e. closed_bar_ts.
        """
        logger.info("Loop B started symbol=%s", self.symbol)
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(m15_event.wait(), timeout=1.0)
            except TimeoutError:
                continue
            m15_event.clear()
            provider_ts = (
                self.last_closed_bar_ts_provider()
                if self.last_closed_bar_ts_provider is not None
                else None
            )
            if provider_ts is not None:
                closed_bar_ts = provider_ts
            else:
                triggered_bar_ts = (int(time.time()) // M15_SECONDS) * M15_SECONDS
                closed_bar_ts = triggered_bar_ts - M15_SECONDS
            if self._is_processed(closed_bar_ts):
                logger.info(
                    "bar skipped symbol=%s bar_ts=%d reason=stale",
                    self.symbol,
                    closed_bar_ts,
                )
                continue
            cursor = self.db_manager.get_bar_cursor(self.symbol, "M15")
            if (
                cursor is not None
                and (closed_bar_ts - cursor.last_closed_bar_ts) > MAX_LAPTOP_GAP_SECONDS
            ):
                gap_s = closed_bar_ts - cursor.last_closed_bar_ts
                logger.warning(
                    "GAP_TOO_LARGE_RUNTIME symbol=%s last_cursor_ts=%d fresh_bar_ts=%d gap_seconds=%d "
                    "— resetting cursor to fresh bar without triggering stale entry",
                    self.symbol,
                    cursor.last_closed_bar_ts,
                    closed_bar_ts,
                    gap_s,
                )
                self._advance_cursor(closed_bar_ts)
                continue
            try:
                await self.run_once(closed_bar_ts)
            except Exception:
                logger.exception(
                    "bar evaluation failed symbol=%s bar_ts=%d",
                    self.symbol,
                    closed_bar_ts,
                )
        logger.info("Loop B stopped symbol=%s", self.symbol)

    async def _load_context(
        self, bar_ts: int
    ) -> tuple[list[CandleDict], list[CandleDict]] | None:
        """Fetch M15/H4 candles off-loop; None when MT5 or validation fails."""
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._fetch_context, bar_ts),
                timeout=FETCH_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "candle fetch timed out symbol=%s bar_ts=%d timeout=%.1fs",
                self.symbol,
                bar_ts,
                FETCH_TIMEOUT_SECONDS,
            )
        except ValueError as exc:
            logger.warning(
                "context rejected symbol=%s bar_ts=%d error=%s",
                self.symbol,
                bar_ts,
                exc,
            )
        except Exception:
            logger.exception(
                "candle fetch failed symbol=%s bar_ts=%d", self.symbol, bar_ts
            )
        return None

    def _fetch_context(self, bar_ts: int) -> tuple[list[CandleDict], list[CandleDict]]:
        """Read primary (M15 or H1) and H4 timeframes under MT5 RLock, excluding forming bars.

        bar_ts is the open-time of the last closed M15 bar.

        M15 cutoff  = bar_ts           (include closed bar, exclude forming)
        H1  cutoff  = last H1 open-time whose bar is fully closed at bar_ts
                    = ((bar_ts + M15_SECONDS) // H1_SECONDS) * H1_SECONDS
                      - H1_SECONDS
        H4  cutoff  = last H4 open-time whose bar is fully closed at bar_ts
                    = ((bar_ts + M15_SECONDS) // H4_SECONDS) * H4_SECONDS
                      - H4_SECONDS
        """
        h4_cutoff = ((bar_ts + M15_SECONDS) // H4_SECONDS) * H4_SECONDS - H4_SECONDS
        if self.primary_timeframe == "H1":
            primary_cutoff = (
                (bar_ts + M15_SECONDS) // H1_SECONDS
            ) * H1_SECONDS - H1_SECONDS
            primary_lookback = self.bar_lookback_h1
        else:
            primary_cutoff = bar_ts
            primary_lookback = self.bar_lookback_m15

        # Request one extra bar: the exchange always returns the forming bar too.
        with self.exness_client.lock:
            primary_records = self.exness_client.fetch_recent_candles(
                self.primary_timeframe, primary_lookback + 1
            )
            h4_records = self.exness_client.fetch_recent_candles(
                "H4", self.bar_lookback_h4 + 1
            )

        primary_cutoff_str = _iso_utc(primary_cutoff)
        h4_cutoff_str = _iso_utc(h4_cutoff)

        primary_candles = [
            _to_candle_dict(candle)
            for candle in primary_records
            if candle.timestamp_utc <= primary_cutoff_str
        ][-primary_lookback:]
        h4_candles = [
            _to_candle_dict(candle)
            for candle in h4_records
            if candle.timestamp_utc <= h4_cutoff_str
        ][-self.bar_lookback_h4 :]

        if len(primary_candles) < primary_lookback:
            raise ValueError(
                f"insufficient {self.primary_timeframe} candles: "
                f"{len(primary_candles)} < {primary_lookback}"
            )
        if not self.bypass_kronos and len(h4_candles) != self.bar_lookback_h4:
            raise ValueError(
                f"H4 window must be exactly {self.bar_lookback_h4}, got {len(h4_candles)}"
            )
        return primary_candles, h4_candles

    def _regime_gate_passes(self, bar_ts: int, regime: ModelInferenceResult) -> bool:
        """Kronos must certify its own context window before any evaluation."""
        if not regime.temporal_assertion_passed:
            logger.warning(
                "regime gate failed symbol=%s bar_ts=%d reason=temporal_assertion",
                self.symbol,
                bar_ts,
            )
            return False
        logger.info(
            "regime gate symbol=%s bar_ts=%d regime=%s confidence=%.3f",
            self.symbol,
            bar_ts,
            regime.regime,
            regime.confidence,
        )
        return True

    def _state_gate(self) -> BlockedReason | None:
        """Map the news state machine to the blocking audit reason, if any."""
        state = self.state_machine.state
        if state in ("PAUSED", "RECOVERY_CHECK"):
            return "state_machine_paused"
        if state == "PRE_NEWS_WATCH":
            return "state_machine_pre_news"
        if state != "NORMAL":
            return "state_machine_paused"
        return None

    def _evaluate(
        self, bar_ts: int, m15_candles: list[CandleDict], h4_candles: list[CandleDict]
    ) -> SignalObservationRecord | None:
        """Keep the first directional candidate that clears the R:R floor."""
        signals = cast(
            list[SignalLike],
            self.strategy_evaluator.evaluate_signals(m15_candles, h4_candles),
        )
        for signal in signals:
            order_type = _extract_order_type(signal.signal_type)
            if order_type is None:
                continue
            if signal.stop_loss <= 0.0:
                continue
            if not self.allow_no_tp and signal.take_profit <= 0.0:
                continue
            if not (self.allow_no_tp and signal.take_profit <= 0.0):
                risk = abs(signal.entry_price - signal.stop_loss)
                reward = abs(signal.take_profit - signal.entry_price)
                rr_ratio = reward / risk if risk > 0.0 else 0.0
                if rr_ratio < self.min_rr_ratio:
                    self._record_blocked(
                        bar_ts,
                        # No dedicated schema reason exists for a sub-floor R:R.
                        "stale_signal_expired",
                        _direction(order_type),
                        signal.entry_price,
                        f"gate=min_rr rr_ratio={rr_ratio:.2f} min_rr={self.min_rr_ratio:.2f}",
                    )
                    continue
            obs = self._build_observation(bar_ts, signal, order_type)
            raw_conf = getattr(signal, "confidence_score", None)
            if (
                isinstance(raw_conf, (int, float))
                and not isinstance(raw_conf, bool)
                and math.isfinite(float(raw_conf))
                and 0.0 <= float(raw_conf) <= 1.0
            ):
                self._signal_confidence[obs.signal_id] = float(raw_conf)
            return obs
        return None

    def _build_observation(
        self,
        bar_ts: int,
        signal: SignalLike,
        order_type: Literal["BUY", "SELL"],
    ) -> SignalObservationRecord:
        """Freeze a candidate into the immutable virtual journal contract."""
        return SignalObservationRecord(
            signal_id=f"{self.symbol}:{bar_ts}:{self.strategy_id}",
            symbol=self.symbol,
            bar_ts=bar_ts,
            strategy_id=self.strategy_id,
            order_type=order_type,
            state="OPEN",
            entry_px=signal.entry_price,
            sl_px=signal.stop_loss,
            tp_px=signal.take_profit,
            lot_virtual=self.virtual_lot,
        )

    def _record_blocked(
        self,
        bar_ts: int,
        reason: BlockedReason,
        direction: TradeDirection,
        entry_px: float,
        details: str,
    ) -> None:
        """Audit a suppressed bar reading per-instrument spread state (never stale singleton)."""
        spread_val = 0.0
        if self.instrument is not None and hasattr(
            self.db_manager, "get_instrument_state"
        ):
            inst_state = self.db_manager.get_instrument_state(
                self.instrument.instrument_id, self.instrument.venue_id
            )
            if inst_state is not None:
                spread_val = inst_state.current_spread
        if spread_val == 0.0:
            state = self.db_manager.get_system_state()
            spread_val = state.current_spread if state is not None else 0.0
        self.db_manager.insert_blocked_signal(
            BlockedSignalRecord(
                timestamp_utc=_iso_utc(bar_ts),
                pair=self.symbol,
                direction=direction,
                strategy_selected=self.strategy_id,
                reason_blocked=reason,
                confidence_at_time=0.0,
                would_be_entry_price=entry_px,
                current_spread=spread_val,
                details=f"bar_ts={bar_ts} {details}",
            )
        )

    def _is_processed(self, bar_ts: int) -> bool:
        """True when this bar (or a newer one) was already consumed."""
        cursor = self.db_manager.get_bar_cursor(self.symbol, "M15")
        return cursor is not None and cursor.last_closed_bar_ts >= bar_ts

    def _is_tf_processed(
        self, timeframe: Literal["M15", "H1", "H4"], closed_bar_ts: int
    ) -> bool:
        """True when this closed timeframe bar (or a newer one) was already evaluated."""
        cursor = self.db_manager.get_bar_cursor(self.symbol, timeframe)
        return cursor is not None and cursor.last_closed_bar_ts >= closed_bar_ts

    def _advance_cursor(self, bar_ts: int) -> None:
        """Persist the restart-safe cursor after every evaluation attempt."""
        self.db_manager.advance_bar_cursor(
            BarCursorRecord(
                symbol=self.symbol,
                timeframe="M15",
                last_closed_bar_ts=bar_ts,
                updated_at_ms=int(time.time() * 1000),
            )
        )

    def _advance_tf_cursor(
        self, timeframe: Literal["M15", "H1", "H4"], closed_bar_ts: int
    ) -> None:
        """Persist the restart-safe higher-timeframe cursor after regime-certified evaluation."""
        self.db_manager.advance_bar_cursor(
            BarCursorRecord(
                symbol=self.symbol,
                timeframe=timeframe,
                last_closed_bar_ts=closed_bar_ts,
                updated_at_ms=int(time.time() * 1000),
            )
        )


def _iso_utc(epoch_seconds: int) -> str:
    """Format epoch seconds as the canonical UTC candle timestamp."""
    return datetime.fromtimestamp(epoch_seconds, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_candle_dict(candle: CandleRecord) -> CandleDict:
    """Adapt a stored candle record to the analysis engine contract."""
    return CandleDict(
        timestamp_utc=candle.timestamp_utc,
        open=candle.open,
        high=candle.high,
        low=candle.low,
        close=candle.close,
        tick_volume=candle.tick_volume,
    )


def _extract_order_type(raw_signal_type: Any) -> Literal["BUY", "SELL"] | None:
    """Normalize a string or enum-like signal_type to BUY/SELL; None otherwise."""
    value = (
        raw_signal_type.value if hasattr(raw_signal_type, "value") else raw_signal_type
    )
    if not isinstance(value, str):
        return None
    if value == "BUY":
        return "BUY"
    if value == "SELL":
        return "SELL"
    return None


def _direction(order_type: Literal["BUY", "SELL"]) -> TradeDirection:
    """Translate a directional order type into the ledger direction vocabulary."""
    return "LONG" if order_type == "BUY" else "SHORT"
