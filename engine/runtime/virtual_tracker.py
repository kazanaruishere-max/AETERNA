"""Module: engine.runtime.virtual_tracker
Responsibility: Mark virtual signal observations to market and resolve the
five-layer exit policy deterministically; never sends a broker order.
Owner: aeterna-backtest
Tier: A
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any, Final, Protocol

from engine.ingestion.python.exness_client import ExnessClient
from engine.models import InstrumentContext, SignalObservationRecord
from engine.risk_gate.liquidity import RolloverFilter
from engine.shared.db.database import DatabaseManager

logger = logging.getLogger("aeterna.runtime.virtual_tracker")

MIN_LOT_VIRTUAL, SL_EXIT_NET_R, PARTIAL_NET_R = 0.01, -1.0, 1.0
BE_ARMED_NET_R, BE_FLOOR_R, MIN_RR_RATIO = 1.0, 0.10, 2.0
M15_SECONDS, M15_BARS_TIME_INVALIDATION = 900, 8
OPPOSITE_REGIME: Final[dict[str, str]] = {
    "BUY": "TRENDING_BEARISH",
    "SELL": "TRENDING_BULLISH",
}

ExitPlan = tuple[str, float, str | None]


class SessionPolicy(Protocol):
    """Session boundary policy used by VirtualSignalTracker."""

    def is_rollover_buffer(self, current_utc: datetime) -> bool:
        """Return True when current_utc falls inside a forced-close rollover buffer."""
        ...


class XauusdSessionPolicy:
    """Default XAUUSD / FX session policy delegating to RolloverFilter."""

    def is_rollover_buffer(self, current_utc: datetime) -> bool:
        """Delegate rollover buffer detection to RolloverFilter."""
        return RolloverFilter.is_in_rollover_buffer(current_utc)


class Crypto24x7SessionPolicy:
    """Continuous 24/7 session policy for crypto assets (no daily FX rollover break)."""

    def is_rollover_buffer(self, current_utc: datetime) -> bool:
        """Return False: 24/7 crypto venues have no daily rollover force-close."""
        del current_utc
        return False


class IndexSessionPolicy:
    """Stock Index (NAS100/USTECm) NY-DST rollover buffer policy."""

    def is_rollover_buffer(self, current_utc: datetime) -> bool:
        """Delegate rollover buffer detection to DST-aware RolloverFilter."""
        return RolloverFilter.is_in_rollover_buffer(current_utc)


def session_policy_for_instrument(instrument_id: str) -> SessionPolicy:
    """Resolve SessionPolicy matching the instrument asset class."""
    norm = instrument_id.strip().upper()
    if norm.startswith(("BTC", "ETH")):
        return Crypto24x7SessionPolicy()
    if norm.startswith(("NAS", "USTEC", "SPX", "US500", "US30")):
        return IndexSessionPolicy()
    return XauusdSessionPolicy()


class VirtualSignalTracker:
    """Prices open virtual observations from live bid/ask; no order is sent.

    Realized R is the net R at the closing tick (spread already deducted); only
    BE_ARMED is floored per ADR-017. A min-lot signal cannot be partially
    closed, so its marker persists as PARTIAL_SKIPPED_MIN_LOT before RUNNING.
    """

    def __init__(
        self,
        exness_client: ExnessClient,
        db_manager: DatabaseManager,
        regime_provider: Callable[[], str],
        symbol: str | None = None,
        poll_interval_seconds: float = 2.0,
        tick_timeout_seconds: float = 1.5,
        max_time_invalidation_seconds: int = M15_BARS_TIME_INVALIDATION * M15_SECONDS,
        instrument: InstrumentContext | None = None,
        session_policy: SessionPolicy | None = None,
    ) -> None:
        if poll_interval_seconds <= 0.0 or tick_timeout_seconds <= 0.0:
            raise ValueError("poll interval and tick timeout must be positive")
        if max_time_invalidation_seconds <= 0:
            raise ValueError("max_time_invalidation_seconds must be positive")
        if instrument is not None:
            resolved_symbol = instrument.venue_symbol
        elif symbol is not None and symbol.strip():
            resolved_symbol = symbol.strip()
        else:
            client_symbol = getattr(exness_client, "symbol", None)
            if not isinstance(client_symbol, str) or not client_symbol.strip():
                raise ValueError("instrument, symbol, or client symbol is required")
            resolved_symbol = client_symbol.strip()
        self.exness_client = exness_client
        self.db_manager = db_manager
        self.regime_provider = regime_provider
        self.instrument: InstrumentContext | None = instrument
        self.symbol: str = resolved_symbol
        self.poll_interval_seconds = float(poll_interval_seconds)
        self.tick_timeout_seconds = float(tick_timeout_seconds)
        self.max_time_invalidation_seconds = int(max_time_invalidation_seconds)
        if session_policy is not None:
            resolved_policy: SessionPolicy = session_policy
        elif instrument is not None:
            resolved_policy = session_policy_for_instrument(instrument.instrument_id)
        else:
            resolved_policy = XauusdSessionPolicy()
        self.session_policy: SessionPolicy = resolved_policy

    def mark_to_market(self, signal: SignalObservationRecord, tick: Any) -> bool:
        """Re-price one observation; True only when the row truly changed."""
        risk_distance = abs(signal.entry_px - signal.sl_px)
        if risk_distance <= 0.0:
            logger.error("zero risk distance signal_id=%s", signal.signal_id)
            return False
        if signal.order_type not in OPPOSITE_REGIME:
            logger.error("unknown order_type signal_id=%s", signal.signal_id)
            return False

        net_r = self._net_r(signal, tick, risk_distance)
        now_utc = datetime.fromtimestamp(int(tick.time), tz=UTC)
        plan = self._resolve_exit(signal, net_r, now_utc, risk_distance)
        if plan is None or plan == (
            signal.state,
            signal.r_realized_net,
            signal.exit_reason,
        ):
            return False

        state, r_realized_net, exit_reason = plan
        changed = self.db_manager.update_signal_observation(
            signal.signal_id, state, r_realized_net, exit_reason
        )
        log = logger.info if exit_reason is not None else logger.debug
        log(
            "marked signal_id=%s net_r=%.3f state=%s exit_reason=%s",
            signal.signal_id,
            net_r,
            state,
            exit_reason,
        )
        return changed

    @staticmethod
    def _net_r(
        signal: SignalObservationRecord, tick: Any, risk_distance: float
    ) -> float:
        """Net R from live bid/ask without double-counting spread on SELL.

        entry_px is anchored at Bid close:
        - BUY fills at Ask (entry_px + spread) and closes at Bid -> deduct 1x spread.
        - SELL fills at Bid (entry_px) and closes at Ask -> Ask already embeds 1x spread.
        """
        bid, ask = float(tick.bid), float(tick.ask)
        spread = max(0.0, ask - bid)
        if signal.order_type == "BUY":
            return ((bid - signal.entry_px) - spread) / risk_distance
        return (signal.entry_px - ask) / risk_distance

    def _resolve_exit(
        self,
        signal: SignalObservationRecord,
        net_r: float,
        now_utc: datetime,
        risk_distance: float,
    ) -> ExitPlan | None:
        """Map one mark-to-market into at most one exit-layer transition."""
        if net_r <= SL_EXIT_NET_R:
            return ("CLOSED_SL", net_r, "sl_hit")
        if (
            int(now_utc.timestamp()) - signal.bar_ts
            >= self.max_time_invalidation_seconds
        ):
            return ("CLOSED_TIME", net_r, "time_invalidation")
        if self.session_policy.is_rollover_buffer(now_utc):
            return ("CLOSED_ROLLOVER", net_r, "pre_rollover_force")
        if self.regime_provider() == OPPOSITE_REGIME[signal.order_type]:
            return ("CLOSED_REGIME", net_r, "regime_invalidation")

        rr_actual = abs(signal.tp_px - signal.entry_px) / risk_distance
        if rr_actual >= MIN_RR_RATIO and net_r >= rr_actual:
            return ("CLOSED_TP", net_r, "tp_hit")
        if signal.state == "BE_ARMED":
            if net_r <= BE_FLOOR_R:
                return ("CLOSED_TRAILING", BE_FLOOR_R, "trailing_hit")
            return ("BE_ARMED", max(BE_FLOOR_R, signal.r_realized_net), None)

        # Min-lot virtual signals cannot split 50%, so L3 emits an auditable
        # marker before L2 arms on the next qualifying mark. Non-min virtual
        # lots arm BE directly at +1.0R.
        if net_r >= PARTIAL_NET_R and signal.lot_virtual <= MIN_LOT_VIRTUAL:
            if signal.state == "PARTIAL_SKIPPED_MIN_LOT":
                return ("RUNNING", signal.r_realized_net, None)
            if signal.state == "OPEN":
                return ("PARTIAL_SKIPPED_MIN_LOT", signal.r_realized_net, None)

        if net_r >= BE_ARMED_NET_R:
            return ("BE_ARMED", max(BE_FLOOR_R, signal.r_realized_net), None)
        return None

    def _fetch_latest_tick(self) -> Any:
        """Read the newest tick under the shared MT5 RLock (runs off-loop)."""
        with self.exness_client.lock:
            return self.exness_client.mt5.symbol_info_tick(self.symbol)

    async def _pull_latest_tick(self) -> Any | None:
        """Fetch a tick in a worker thread; None on timeout or MT5 failure."""
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._fetch_latest_tick),
                timeout=self.tick_timeout_seconds,
            )
        except TimeoutError:
            logger.warning(
                "tick timeout after %.2fs symbol=%s; state untouched",
                self.tick_timeout_seconds,
                self.symbol,
            )
        except Exception:
            logger.exception(
                "tick fetch failed symbol=%s; state untouched", self.symbol
            )
        return None

    async def _run_cycle(self) -> None:
        """One cycle; a missing tick never mutates state, rows fail isolated."""
        tick = await self._pull_latest_tick()
        if tick is None:
            return
        for signal in self.db_manager.get_open_signal_observations(self.symbol):
            try:
                self.mark_to_market(signal, tick)
            except Exception:
                logger.exception("mark failed signal_id=%s", signal.signal_id)

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        """Mark to market on a fixed cadence until stop_event is set."""
        logger.info("tracker started symbol=%s", self.symbol)
        while not stop_event.is_set():
            cycle_started = time.monotonic()
            await self._run_cycle()
            remaining = self.poll_interval_seconds - (time.monotonic() - cycle_started)
            if remaining > 0.0:
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=remaining)
        logger.info("tracker stopped symbol=%s", self.symbol)
