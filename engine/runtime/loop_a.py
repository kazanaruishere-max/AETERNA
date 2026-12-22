"""Module: engine.runtime.loop_a
Responsibility: Fast-tick (2s) MT5 bid/ask polling, real-time spread guard,
instrument_state IPC persistence, and M15 bar-close signalling for Loop B.
Owner: aeterna-runtime
Tier: A
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any, cast

from engine.ingestion.python.exness_client import ExnessClient
from engine.models import InstrumentContext, SystemStateRecord
from engine.shared.db.database import DatabaseManager, InstrumentStateRecord
from engine.state_machine.state_machine import NewsStateMachine

logger = logging.getLogger("aeterna.runtime.loop_a")

M15_SECONDS = 900
PIP_MULTIPLIER = 10.0
TICK_FETCH_TIMEOUT_SECONDS = 1.5


class FastTickLoopA:
    """Polls MT5 tick data every 2 seconds and guards real-time spread risk."""

    def __init__(
        self,
        exness_client: ExnessClient,
        state_machine: NewsStateMachine,
        db_manager: DatabaseManager,
        m15_event: asyncio.Event,
        symbol: str | None = None,
        poll_interval_seconds: float = 2.0,
        instrument: InstrumentContext | None = None,
    ) -> None:
        if poll_interval_seconds <= 0.0:
            raise ValueError(
                f"poll_interval_seconds must be positive, got {poll_interval_seconds}"
            )

        if instrument is not None:
            resolved_symbol = instrument.venue_symbol
            pip_multiplier = 1.0 / instrument.pip_size
        elif symbol is not None and symbol.strip():
            resolved_symbol = symbol
            pip_multiplier = PIP_MULTIPLIER
        else:
            raise ValueError("Either instrument or symbol must be provided")

        self.exness_client = exness_client
        self.state_machine = state_machine
        self.db_manager = db_manager
        self.m15_event = m15_event
        self.extra_m15_events: list[asyncio.Event] = []
        self.instrument: InstrumentContext | None = instrument
        self.symbol: str = resolved_symbol
        self.pip_multiplier: float = pip_multiplier
        self.poll_interval_seconds = float(poll_interval_seconds)
        self.last_bar_m15_ts: int | None = None
        self.last_closed_bar_ts: int | None = None

    def _fetch_latest_tick(self) -> Any:
        """Read the newest tick under the shared MT5 RLock (runs off-loop)."""
        with self.exness_client.lock:
            return self.exness_client.mt5.symbol_info_tick(self.symbol)

    async def _pull_latest_tick(self) -> Any | None:
        """Fetch a tick in a worker thread; None on timeout or MT5 failure."""
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._fetch_latest_tick),
                timeout=TICK_FETCH_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "MT5 tick fetch timed out after %.1fs for %s; skipping cycle",
                TICK_FETCH_TIMEOUT_SECONDS,
                self.symbol,
            )
        except Exception:
            logger.exception(
                "MT5 tick fetch failed for %s; skipping cycle", self.symbol
            )
        return None

    async def _poll_and_guard(self) -> None:
        """Run one full tick cycle: guard, persist, and M15 close detection."""
        tick = await self._pull_latest_tick()
        if tick is None:
            return

        tick_utc = datetime.fromtimestamp(int(tick.time), tz=UTC)
        spread_pips = round(
            (float(tick.ask) - float(tick.bid)) * self.pip_multiplier, 2
        )
        self.state_machine.update(current_utc=tick_utc, current_spread_pips=spread_pips)
        self._sync_system_state_snapshot(spread_pips, tick_utc)
        self._persist_instrument_state(spread_pips, tick_utc)
        self._signal_m15_close(int(tick.time))

    def _sync_system_state_snapshot(self, _spread_pips: float, tick_utc: datetime) -> None:
        """Keep singleton system_state (id=1) neutral on spread/state while syncing open count & heartbeat."""
        existing: Any = self.db_manager.get_system_state()
        open_count = int(getattr(existing, "active_positions_count", 0) or 0) if existing is not None else 0
        get_open = getattr(self.db_manager, "get_open_trades", None)
        if callable(get_open):
            try:
                open_rows = get_open()
                if isinstance(open_rows, list):
                    open_count = len(cast(list[Any], open_rows))
            except Exception:
                logger.exception("Failed to count open trades for system_state sync")
        self.db_manager.set_system_state(
            SystemStateRecord(
                state=getattr(existing, "state", "NORMAL") if existing is not None else "NORMAL",
                current_spread=float(getattr(existing, "current_spread", 0.0) or 0.0) if existing is not None else 0.0,
                spread_baseline=float(getattr(existing, "spread_baseline", 0.0) or 0.0) if existing is not None else 0.0,
                spread_z_score=float(getattr(existing, "spread_z_score", 0.0) or 0.0) if existing is not None else 0.0,
                active_positions_count=open_count,
                equity_usd=float(getattr(existing, "equity_usd", 0.0) or 0.0) if existing is not None else 0.0,
                daily_pnl_usd=float(getattr(existing, "daily_pnl_usd", 0.0) or 0.0) if existing is not None else 0.0,
                trades_today_count=int(getattr(existing, "trades_today_count", 0) or 0) if existing is not None else 0,
                last_news_event=getattr(existing, "last_news_event", None) if existing is not None else None,
                last_updated_utc=tick_utc.isoformat(),
                id=1,
            )
        )

    def _persist_instrument_state(self, spread_pips: float, tick_utc: datetime) -> None:
        """Persist spread/session state under explicit instrument identity."""
        if self.instrument is not None:
            instrument_id = self.instrument.instrument_id
            venue_id = self.instrument.venue_id
        else:
            instrument_id = self.symbol
            venue_id = "exness_standard_mt5_local"
        baseline = self.state_machine.baseline
        z_score = self.state_machine.z_score
        self.db_manager.set_instrument_state(
            InstrumentStateRecord(
                instrument_id=instrument_id,
                venue_id=venue_id,
                state=self.state_machine.state,
                current_spread=spread_pips,
                spread_baseline=baseline if baseline is not None else spread_pips,
                spread_z_score=z_score if z_score is not None else 0.0,
                last_updated_utc=tick_utc.isoformat(),
            )
        )

    def _signal_m15_close(self, tick_time_seconds: int) -> None:
        """Set m15_event once per new M15 bar so Loop B runs on bar close."""
        bar_m15_ts = (tick_time_seconds // M15_SECONDS) * M15_SECONDS
        if self.last_bar_m15_ts is not None and bar_m15_ts > self.last_bar_m15_ts:
            self.last_closed_bar_ts = self.last_bar_m15_ts
            logger.info("M15 bar closed at %d; waking Loop B", self.last_bar_m15_ts)
            self.m15_event.set()
            for extra_ev in self.extra_m15_events:
                extra_ev.set()
        self.last_bar_m15_ts = bar_m15_ts

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        """Poll on a fixed cadence until stop_event is set."""
        logger.info(
            "Loop A started (symbol=%s, interval=%.2fs)",
            self.symbol,
            self.poll_interval_seconds,
        )
        while not stop_event.is_set():
            cycle_started = time.monotonic()
            await self._poll_and_guard()
            remaining = self.poll_interval_seconds - (time.monotonic() - cycle_started)
            if remaining > 0.0:
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=remaining)
        logger.info("Loop A stopped (symbol=%s)", self.symbol)
