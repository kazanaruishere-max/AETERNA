"""Runtime tri-loop and virtual tracker orchestration service.

Module: engine.runtime.runtime_service
Responsibility: Orchestrates FastTickLoopA, AnalysisLoopB, VirtualSignalTracker,
                and SignalOnlyDashboard in an isolated zero-risk signal-only lifecycle.
Owner: aeterna-lead
Tier: Tier A
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

from engine.analysis_engine.python.types import CandleDict
from engine.execution.pipeline import ExecutionCandidate
from engine.models import BlockedReason, InstrumentContext, SignalObservationRecord
from engine.runtime.chart_snapshot import render_ohlc_png
from engine.runtime.dashboard import (
    CopyTradeSignalCard,
    ObservationCard,
    PremiumCopyTradePublisher,
    SignalOnlyDashboard,
)
from engine.shared.cost_model import (
    IntradayFlatSchedule,
    is_at_or_after_intraday_flat_open,
)

logger = logging.getLogger("aeterna.runtime.runtime_service")


@dataclass(frozen=True)
class RouterCandidate:
    """Immutable candidate signal submitted to global multi-instrument arbitration."""

    instrument_id: str
    venue_symbol: str
    projected_margin_utilization: float
    spread_cost_to_atr: float
    h4_regime_confidence: float
    strategy_id: str

    def __post_init__(self) -> None:
        """Validate non-empty string identities and finite numeric metrics."""
        for field_name, value in (
            ("instrument_id", self.instrument_id),
            ("venue_symbol", self.venue_symbol),
            ("strategy_id", self.strategy_id),
        ):
            if not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")

        for field_name, num in (
            ("projected_margin_utilization", self.projected_margin_utilization),
            ("spread_cost_to_atr", self.spread_cost_to_atr),
        ):
            if isinstance(num, bool) or not math.isfinite(num) or num < 0.0:
                raise ValueError(f"{field_name} must be a finite number >= 0")

        if (
            isinstance(self.h4_regime_confidence, bool)
            or not math.isfinite(self.h4_regime_confidence)
            or self.h4_regime_confidence < 0.0
        ):
            raise ValueError("h4_regime_confidence must be a finite number >= 0")


@dataclass(frozen=True)
class RouterBlocked:
    """Immutable record of a candidate rejected during arbitration."""

    candidate: RouterCandidate
    reason: BlockedReason


@dataclass(frozen=True)
class RouterDecision:
    """Immutable deterministic arbitration outcome for one evaluation cycle."""

    winner: RouterCandidate | None
    blocked: tuple[RouterBlocked, ...]


def _candidate_rank_key(
    candidate: RouterCandidate,
) -> tuple[float, float, float, str, str, str]:
    """Return ADR-027 deterministic sort key invariant to candidate input order."""
    return (
        candidate.projected_margin_utilization,
        candidate.spread_cost_to_atr,
        -candidate.h4_regime_confidence,
        candidate.instrument_id,
        candidate.strategy_id,
        candidate.venue_symbol,
    )


def route_candidates(
    candidates: Sequence[RouterCandidate],
    active_positions: int,
) -> RouterDecision:
    """Select at most one winning candidate deterministically per ADR-027."""
    if isinstance(active_positions, bool) or active_positions < 0:
        raise ValueError("active_positions must be a non-negative integer")

    if not candidates:
        return RouterDecision(winner=None, blocked=())

    ranked = tuple(sorted(candidates, key=_candidate_rank_key))
    if active_positions >= 1:
        blocked = tuple(
            RouterBlocked(candidate=candidate, reason="max_concurrent_exceeded")
            for candidate in ranked
        )
        return RouterDecision(winner=None, blocked=blocked)

    winner = ranked[0]
    losers = tuple(
        RouterBlocked(candidate=candidate, reason="arbitration_lost")
        for candidate in ranked[1:]
    )
    return RouterDecision(winner=winner, blocked=losers)


class RuntimeService:
    """Orchestrates runtime tri-loop, virtual signal tracker, and observation publishing."""

    def __init__(
        self,
        loop_a: Any,
        loop_b: Any,
        virtual_tracker: Any,
        dashboard: SignalOnlyDashboard,
        db_manager: Any,
        symbol: str | None = None,
        publish_interval_seconds: float = 5.0,
        chart_candle_provider: Callable[[int], list[CandleDict]] | None = None,
        position_manager: Any | None = None,
        execution_enabled: bool = False,
        instrument: InstrumentContext | None = None,
        execution_pipeline: Any | None = None,
        premium_publisher: PremiumCopyTradePublisher | None = None,
        ledger_provider: Callable[[], Any] | None = None,
        cost_config_path: Path | None = None,
        spread_provider: Callable[[], float | None] | None = None,
        confidence_provider: Callable[[str], float | None] | None = None,
    ) -> None:
        if instrument is not None:
            resolved_symbol = instrument.venue_symbol
        elif symbol is not None and symbol.strip():
            resolved_symbol = symbol.strip()
        else:
            raise ValueError("instrument or symbol is required")
        self.loop_a = loop_a
        self.loop_b = loop_b
        self.virtual_tracker = virtual_tracker
        self.dashboard = dashboard
        self.db_manager = db_manager
        self.instrument: InstrumentContext | None = instrument
        self.symbol: str = resolved_symbol
        self.publish_interval_seconds = float(publish_interval_seconds)
        self.chart_candle_provider = chart_candle_provider
        self.position_manager = position_manager
        self.execution_enabled = bool(execution_enabled)
        self.execution_pipeline = execution_pipeline
        self.premium_publisher = premium_publisher
        self.ledger_provider = ledger_provider
        self.cost_config_path = cost_config_path
        self.spread_provider = spread_provider
        self.confidence_provider = confidence_provider
        self._published_signal_ids: set[str] = set()
        logger.info(
            "POSITION_MANAGER_WIRING=%s",
            "ENABLED" if self.execution_enabled else "DISABLED",
        )

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        """Run all loops and publisher concurrently under an asyncio.TaskGroup."""
        logger.info("RuntimeService starting for symbol=%s", self.symbol)
        m15_event = getattr(self.loop_a, "m15_event", None)
        if m15_event is None:
            m15_event = asyncio.Event()
        pm_m15_event = asyncio.Event()
        extra_events = getattr(self.loop_a, "extra_m15_events", None)
        if isinstance(extra_events, list):
            extra_events.append(pm_m15_event)  # type: ignore[reportUnknownMemberType]
        else:
            pm_m15_event = m15_event

        try:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(self._run_loop_a(stop_event))
                tg.create_task(self._run_loop_b(m15_event, stop_event))
                tg.create_task(self._run_virtual_tracker(stop_event))
                tg.create_task(self._publish_new_observations(stop_event))
                tg.create_task(self._run_position_manager(pm_m15_event, stop_event))
        except* Exception as eg:
            logger.error(
                "RuntimeService TaskGroup cancelled due to exception: %s",
                eg.exceptions,
            )
            raise
        finally:
            logger.info("RuntimeService stopped cleanly for symbol=%s", self.symbol)

    async def _run_loop_a(self, stop_event: asyncio.Event) -> None:
        """Run Loop A and handle lifecycle logging."""
        await self.loop_a.run_forever(stop_event)

    async def _run_loop_b(
        self, m15_event: asyncio.Event, stop_event: asyncio.Event
    ) -> None:
        """Run Loop B and handle lifecycle logging."""
        await self.loop_b.run_forever(m15_event, stop_event)

    async def _run_virtual_tracker(self, stop_event: asyncio.Event) -> None:
        """Run Virtual Signal Tracker and handle lifecycle logging."""
        await self.virtual_tracker.run_forever(stop_event)

    async def sync_open_positions_now(self) -> tuple[int, int]:
        """Synchronize open MT5 positions immediately (startup / post-reconnect)."""
        if not self.execution_enabled or self.position_manager is None:
            return 0, 0
        if not hasattr(self.position_manager, "sync_open_positions"):
            return 0, 0

        bridge = getattr(self.position_manager, "bridge", None)
        client = getattr(bridge, "client", None)
        if client is None:
            client = getattr(self.loop_a, "exness_client", None)
        if client is None or getattr(client, "mt5", None) is None:
            return 0, 0

        mt5 = client.mt5
        if not hasattr(mt5, "positions_get"):
            return 0, 0
        lock = getattr(client, "lock", None)
        try:
            if lock is not None:
                with lock:
                    raw_pos = mt5.positions_get(symbol=self.symbol)
            else:
                raw_pos = mt5.positions_get(symbol=self.symbol)
        except Exception:
            logger.exception(
                "Failed to fetch MT5 positions for immediate sync (symbol=%s)",
                self.symbol,
            )
            return 0, 0

        if not isinstance(raw_pos, (list, tuple)):
            return 0, 0
        res: Any = self.position_manager.sync_open_positions(
            list(cast(list[Any] | tuple[Any, ...], raw_pos)),
            db_manager=self.db_manager,
        )
        if isinstance(res, tuple):
            pair = cast(tuple[Any, Any], res)
            return int(pair[0]), int(pair[1])
        return 0, 0

    async def _run_position_manager(
        self, m15_event: asyncio.Event, stop_event: asyncio.Event
    ) -> None:
        """Run immediate startup sync, then PositionManager evaluation on M15 close."""
        if not self.execution_enabled or self.position_manager is None:
            logger.info("POSITION_MANAGER_WIRING=DISABLED")
            return

        logger.info("POSITION_MANAGER_WIRING=ENABLED")
        rehydrated, untracked = await self.sync_open_positions_now()
        logger.info(
            "STARTUP_POSITION_SYNC symbol=%s rehydrated=%d untracked=%d",
            self.symbol,
            rehydrated,
            untracked,
        )
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(m15_event.wait(), timeout=1.0)
            except TimeoutError:
                if not stop_event.is_set():
                    try:
                        await self.evaluate_intraday_flat_once()
                    except Exception:
                        logger.exception("Error evaluating intraday-flat force-close")
                continue
            m15_event.clear()
            if stop_event.is_set():
                break
            try:
                await self.evaluate_positions_once(bar_closed=True)
            except Exception:
                logger.exception("Error evaluating PositionManager on M15 close")

    def _resolve_live_atr(self, mt5: Any) -> float | None:
        """Compute live ATR14 on closed higher-timeframe bars for BE_TRAIL_1_5 mode."""
        from collections.abc import Iterable, Sized

        if getattr(self.position_manager, "exit_mode", "") != "BE_TRAIL_1_5":
            return None
        if not hasattr(mt5, "copy_rates_from_pos"):
            return None
        from engine.runtime.instrument_registry import resolve_atr_trailing_timeframe

        tf_attr = resolve_atr_trailing_timeframe(
            self.symbol, config_path=self.cost_config_path
        )
        tf = getattr(mt5, tf_attr, None)
        if not isinstance(tf, int):
            return None
        rates = mt5.copy_rates_from_pos(self.symbol, tf, 0, 20)
        if (
            not isinstance(rates, Sized)
            or not isinstance(rates, Iterable)
            or isinstance(rates, (str, bytes))
        ):
            return None
        if len(rates) < 16:
            return None
        closed: list[Any] = list(rates)[:-1]  # type: ignore[reportUnknownArgumentType]
        trs: list[float] = []
        for idx in range(1, len(closed)):
            cur: Any = closed[idx]
            prev: Any = closed[idx - 1]
            h = float(cur["high"])
            l_px = float(cur["low"])
            prev_c = float(prev["close"])
            trs.append(max(h - l_px, abs(h - prev_c), abs(l_px - prev_c)))
        if len(trs) < 14:
            return None
        return sum(trs[-14:]) / 14.0

    async def evaluate_intraday_flat_once(
        self, current_utc: datetime | None = None
    ) -> list[Any]:
        """Run immediate IntradayFlatSchedule force-close without waiting for M15 close."""
        if not self.execution_enabled or self.position_manager is None:
            return []
        due_fn = getattr(self.position_manager, "is_intraday_flat_due", None)
        if not callable(due_fn) or not due_fn(current_utc=current_utc):
            return []

        bridge = getattr(self.position_manager, "bridge", None)
        client = getattr(bridge, "client", None)
        if client is None:
            client = getattr(self.loop_a, "exness_client", None)
        if client is not None and getattr(client, "mt5", None) is not None:
            mt5 = client.mt5
            lock = getattr(client, "lock", None)
            try:
                if hasattr(mt5, "positions_get"):
                    if lock is not None:
                        with lock:
                            raw_pos = mt5.positions_get(symbol=self.symbol)
                    else:
                        raw_pos = mt5.positions_get(symbol=self.symbol)
                    if isinstance(raw_pos, (list, tuple)) and hasattr(
                        self.position_manager, "sync_open_positions"
                    ):
                        self.position_manager.sync_open_positions(
                            list(cast(list[Any] | tuple[Any, ...], raw_pos)),
                            db_manager=self.db_manager,
                        )
            except Exception:
                logger.exception(
                    "Failed to sync MT5 positions before intraday-flat force-close"
                )

        flat_fn = getattr(self.position_manager, "evaluate_intraday_flat_only", None)
        if callable(flat_fn):
            res: Any = flat_fn(current_utc=current_utc)
            return list(cast(list[Any], res)) if isinstance(res, list) else []
        return []

    async def evaluate_positions_once(
        self, bar_closed: bool = True, current_utc: datetime | None = None
    ) -> list[Any]:
        """Evaluate active positions via PositionManager if execution is enabled."""
        if not self.execution_enabled or self.position_manager is None:
            return []

        if not bar_closed:
            logger.debug("Position evaluation skipped: bar not closed")
            return []

        bridge = getattr(self.position_manager, "bridge", None)
        client = getattr(bridge, "client", None)
        if client is None:
            client = getattr(self.loop_a, "exness_client", None)

        tick = None
        symbol_info = None
        current_atr: float | None = None
        mt5_positions: list[Any] | None = None
        if client is not None and getattr(client, "mt5", None) is not None:
            mt5 = client.mt5
            lock = getattr(client, "lock", None)
            try:
                if lock is not None:
                    with lock:
                        tick = mt5.symbol_info_tick(self.symbol)
                        symbol_info = (
                            mt5.symbol_info(self.symbol)
                            if hasattr(mt5, "symbol_info")
                            else None
                        )
                        current_atr = self._resolve_live_atr(mt5)
                        raw_pos = (
                            mt5.positions_get(symbol=self.symbol)
                            if hasattr(mt5, "positions_get")
                            else None
                        )
                        if isinstance(raw_pos, (list, tuple)):
                            mt5_positions = list(raw_pos)  # type: ignore[reportUnknownArgumentType]
                else:
                    tick = mt5.symbol_info_tick(self.symbol)
                    symbol_info = (
                        mt5.symbol_info(self.symbol)
                        if hasattr(mt5, "symbol_info")
                        else None
                    )
                    current_atr = self._resolve_live_atr(mt5)
                    raw_pos = (
                        mt5.positions_get(symbol=self.symbol)
                        if hasattr(mt5, "positions_get")
                        else None
                    )
                    if isinstance(raw_pos, (list, tuple)):
                        mt5_positions = list(raw_pos)  # type: ignore[reportUnknownArgumentType]
            except Exception:
                logger.exception(
                    "Failed to fetch tick or symbol info for PositionManager"
                )

        if mt5_positions is not None and hasattr(
            self.position_manager, "sync_open_positions"
        ):
            self.position_manager.sync_open_positions(
                mt5_positions,
                db_manager=self.db_manager,
            )

        if hasattr(self.position_manager, "evaluate_bar_closed"):
            if current_atr is not None:
                return self.position_manager.evaluate_bar_closed(
                    current_tick=tick,
                    symbol_info=symbol_info,
                    current_atr=current_atr,
                    current_utc=current_utc,
                )
            return self.position_manager.evaluate_bar_closed(
                current_tick=tick,
                symbol_info=symbol_info,
                current_utc=current_utc,
            )

        results: list[Any] = []
        pos_list: list[Any] = []
        positions_fn: Any = getattr(self.position_manager, "get_active_positions", None)
        if callable(positions_fn):
            raw_positions: Any = positions_fn()
            if isinstance(raw_positions, list):
                pos_list = cast(list[Any], raw_positions)
        else:
            pos: Any = getattr(self.position_manager, "active_position", None)
            if pos is not None:
                pos_list = [pos]

        for p in pos_list:
            if hasattr(self.position_manager, "evaluate_trailing_and_scaleout"):
                res = self.position_manager.evaluate_trailing_and_scaleout(
                    p,
                    tick,
                    symbol_info,
                    bar_closed=bar_closed,
                    current_utc=current_utc,
                )
                results.append(res)
        return results

    async def _publish_new_observations(self, stop_event: asyncio.Event) -> None:
        """Poll database for open observations and publish new ones to admin."""
        logger.info(
            "Observation publisher loop started (interval=%.1fs)",
            self.publish_interval_seconds,
        )
        while not stop_event.is_set():
            try:
                await self._poll_and_publish_once()
            except Exception:
                logger.exception("Error while polling or publishing observations")

            try:
                await asyncio.wait_for(
                    stop_event.wait(), timeout=self.publish_interval_seconds
                )
            except TimeoutError:
                continue

    async def _poll_and_publish_once(self) -> None:
        """Fetch open observations and publish un-emitted signals."""
        records = await asyncio.to_thread(
            self.db_manager.get_open_signal_observations, self.symbol
        )
        for record in records:
            if record.signal_id in self._published_signal_ids:
                continue

            card = self._create_card_from_record(record)
            success = self._publish_card_with_optional_chart(card, record.bar_ts)
            if success:
                self._published_signal_ids.add(record.signal_id)
                self._dispatch_optional_downstream(record, card)

    def _dispatch_optional_downstream(
        self, record: SignalObservationRecord, card: ObservationCard
    ) -> None:
        """Dispatch optional Premium Copy-Trade and fail-closed ExecutionPipeline."""
        risk = abs(float(record.entry_px) - float(record.sl_px))
        rr = (
            abs(float(record.tp_px) - float(record.entry_px)) / risk
            if risk > 0.0
            else 0.0
        )
        direction: Literal["BUY", "SELL"] = (
            "BUY" if str(record.order_type).upper() == "BUY" else "SELL"
        )
        if self.premium_publisher is not None:
            self.premium_publisher.publish(
                CopyTradeSignalCard(
                    symbol=record.symbol,
                    direction=direction,
                    entry_price=float(record.entry_px),
                    stop_loss=float(record.sl_px),
                    take_profit=float(record.tp_px),
                    rr_ratio=rr,
                    strategy_id=record.strategy_id,
                    regime=card.regime_bias,
                    timestamp_utc=card.timestamp_utc,
                )
            )
        if (
            self.execution_pipeline is not None
            and self.execution_enabled
            and self.ledger_provider is not None
        ):
            now_utc = datetime.now(UTC)
            pm_sched = getattr(self.position_manager, "intraday_flat_schedule", None)
            pipe_sched = getattr(
                self.execution_pipeline, "intraday_flat_schedule", None
            )
            flat_sched = (
                pm_sched
                if isinstance(pm_sched, IntradayFlatSchedule)
                else (
                    pipe_sched if isinstance(pipe_sched, IntradayFlatSchedule) else None
                )
            )
            if flat_sched is not None and is_at_or_after_intraday_flat_open(
                int(now_utc.timestamp()), flat_sched
            ):
                logger.info(
                    "ENTRY_BLOCKED_INTRADAY_FLAT signal_id=%s symbol=%s utc=%s",
                    record.signal_id,
                    record.symbol,
                    now_utc.isoformat(),
                )
                return
            news_state, spread_state = self._resolve_live_gate_states()
            sm_state: Any = (
                news_state
                if news_state
                in (
                    "NORMAL",
                    "PRE_NEWS_WATCH",
                    "PAUSED",
                    "RECOVERY_CHECK",
                )
                else "PAUSED"
            )
            spread_live = self._resolve_live_spread()
            if spread_live is None:
                logger.warning(
                    "ENTRY_BLOCKED_SPREAD_UNAVAILABLE signal_id=%s symbol=%s",
                    record.signal_id,
                    record.symbol,
                )
                return
            confidence_live = self._resolve_live_confidence(record.signal_id, record)
            if confidence_live is None:
                logger.warning(
                    "ENTRY_BLOCKED_CONFIDENCE_UNAVAILABLE signal_id=%s symbol=%s",
                    record.signal_id,
                    record.symbol,
                )
                return
            cand = ExecutionCandidate(
                signal_id=record.signal_id,
                symbol=record.symbol,
                direction=direction,
                entry_price=float(record.entry_px),
                sl_price=float(record.sl_px),
                tp_price=float(record.tp_px),
                strategy_id=record.strategy_id,
                regime_detected=card.regime_bias,
                confidence_score=confidence_live,
                hypothesis=f"{record.strategy_id} ({card.regime_bias})",
                spread_at_entry=spread_live,
                state_machine_state=sm_state,
            )
            self.execution_pipeline.execute_candidate(
                cand,
                self.ledger_provider(),
                news_state=news_state,
                spread_state=spread_state,
                current_utc=now_utc,
            )

    def _resolve_live_spread(self) -> float | None:
        """Resolve live bid-ask spread in price units; None when quote is unavailable/invalid."""
        if self.spread_provider is not None:
            raw = self.spread_provider()
            if (
                isinstance(raw, (int, float))
                and not isinstance(raw, bool)
                and math.isfinite(float(raw))
                and float(raw) >= 0.0
            ):
                return float(raw)
            return None

        bridge = getattr(self.position_manager, "bridge", None)
        client = getattr(bridge, "client", None)
        if client is None:
            client = getattr(self.loop_a, "exness_client", None)
        mt5 = getattr(client, "mt5", None) if client is not None else None
        if mt5 is None or not hasattr(mt5, "symbol_info_tick"):
            return None
        lock = getattr(client, "lock", None)
        if lock is not None:
            with lock:
                tick = mt5.symbol_info_tick(self.symbol)
        else:
            tick = mt5.symbol_info_tick(self.symbol)
        if tick is None:
            return None
        bid = getattr(tick, "bid", None)
        ask = getattr(tick, "ask", None)
        if (
            not isinstance(bid, (int, float))
            or not isinstance(ask, (int, float))
            or isinstance(bid, bool)
            or isinstance(ask, bool)
        ):
            return None
        bid_f, ask_f = float(bid), float(ask)
        if (
            not (math.isfinite(bid_f) and math.isfinite(ask_f))
            or bid_f <= 0.0
            or ask_f <= 0.0
        ):
            return None
        if ask_f < bid_f:
            return None
        return ask_f - bid_f

    def _resolve_live_confidence(
        self, signal_id: str, record: SignalObservationRecord
    ) -> float | None:
        """Resolve live strategy confidence_score in [0, 1]; None when unavailable/invalid."""
        raw: Any = None
        if self.confidence_provider is not None:
            raw = self.confidence_provider(signal_id)
        else:
            getter = getattr(self.loop_b, "get_signal_confidence", None)
            if callable(getter):
                raw = getter(signal_id)
            if raw is None:
                raw = getattr(record, "confidence_score", None)
        if (
            isinstance(raw, (int, float))
            and not isinstance(raw, bool)
            and math.isfinite(float(raw))
            and 0.0 <= float(raw) <= 1.0
        ):
            return float(raw)
        return None

    def _resolve_live_gate_states(self) -> tuple[str, str]:
        """Resolve live (news_state, spread_state) fail-closed from state machine."""
        sm = getattr(self.loop_b, "state_machine", None)
        if sm is None:
            sm = getattr(self.loop_a, "state_machine", None)
        if sm is None:
            return ("UNKNOWN", "UNKNOWN")
        raw_state = getattr(sm, "state", None)
        sm_state = str(raw_state).strip() if raw_state is not None else "UNKNOWN"
        if sm_state != "NORMAL":
            return (sm_state or "UNKNOWN", sm_state or "UNKNOWN")
        z_score = getattr(sm, "z_score", None)
        z_pause = getattr(sm, "z_threshold_pause", 3.0)
        if (
            isinstance(z_score, (int, float))
            and not isinstance(z_score, bool)
            and math.isfinite(float(z_score))
            and isinstance(z_pause, (int, float))
            and float(z_score) >= float(z_pause)
        ):
            return ("NORMAL", "SPIKE")
        return ("NORMAL", "NORMAL")

    def _publish_card_with_optional_chart(
        self, card: ObservationCard, bar_ts: int
    ) -> bool:
        """Publish observation card with rendered OHLC chart if available, else text."""
        candles: list[CandleDict] = []
        if self.chart_candle_provider is not None:
            try:
                candles = self.chart_candle_provider(bar_ts) or []
            except Exception:
                logger.exception("chart_candle_provider failed for bar_ts=%d", bar_ts)
                candles = []

        if not candles:
            logger.info("CHART_UNAVAILABLE=FALLBACK_TEXT")
            return self.dashboard.publish(card)

        try:
            png_bytes = render_ohlc_png(
                candles,
                zone_low=card.zone_low,
                zone_high=card.zone_high,
                invalidation_level=card.invalidation_level,
                symbol=card.symbol,
            )
            return self.dashboard.publish_with_chart(card, png_bytes)
        except Exception:
            logger.exception("Chart rendering failed; falling back to text")
            logger.info("CHART_UNAVAILABLE=FALLBACK_TEXT")
            return self.dashboard.publish(card)

    def _create_card_from_record(self, record: Any) -> ObservationCard:
        """Map a SignalObservationRecord into an admin ObservationCard."""
        dt = datetime.fromtimestamp(record.bar_ts, tz=UTC)
        timestamp_str = dt.strftime("%Y-%m-%d %H:%M:%S UTC")

        regime = "UNKNOWN"
        if hasattr(record, "regime") and record.regime:
            regime = str(record.regime)

        return ObservationCard(
            timestamp_utc=timestamp_str,
            symbol=record.symbol,
            regime_bias=regime,
            zone_low=record.entry_px,
            zone_high=record.entry_px,
            invalidation_level=record.sl_px,
            liquidity_state="NORMAL",
            blackout_window=None,
            sample_count=len(self._published_signal_ids) + 1,
            data_tag="internal_virtual_journal",
        )
