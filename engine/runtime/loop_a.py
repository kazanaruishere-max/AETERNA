"""Module: engine.runtime.loop_a
Responsibility: Fast-tick (2s) MT5 bid/ask polling, real-time spread guard,
instrument_state IPC persistence, and M15 bar-close signalling for Loop B.
Owner: aeterna-runtime
Tier: A
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from engine.ingestion.python.exness_client import ExnessClient
from engine.models import InstrumentContext, SystemStateRecord
from engine.shared.db.database import DatabaseManager, InstrumentStateRecord
from engine.state_machine.state_machine import NewsStateMachine

logger = logging.getLogger("aeterna.runtime.loop_a")

M15_SECONDS = 900
PIP_MULTIPLIER = 10.0
TICK_FETCH_TIMEOUT_SECONDS = 1.5
FUNDINGPIPS_RESET_TZ = "America/New_York"
FUNDINGPIPS_RESET_HOUR = 17
FUNDINGPIPS_RESET_MINUTE = 0
MAX_PORTFOLIO_SLEEVES = 4


def trading_day_start_utc(
    now_utc: datetime,
    tz_name: str = FUNDINGPIPS_RESET_TZ,
    reset_hour: int = FUNDINGPIPS_RESET_HOUR,
    reset_minute: int = FUNDINGPIPS_RESET_MINUTE,
) -> datetime:
    """Return the UTC start of the FundingPips trading day containing ``now_utc``.

    Mirrors Go Watchdog ``TradingDayStartUTC``: 17:00 America/New_York
    (22:00 UTC winter / 21:00 UTC summer).
    """
    utc_dt = (
        now_utc.replace(tzinfo=UTC)
        if now_utc.tzinfo is None
        else now_utc.astimezone(UTC)
    )
    loc = ZoneInfo(tz_name)
    local_now = utc_dt.astimezone(loc)
    boundary_today = datetime(
        local_now.year,
        local_now.month,
        local_now.day,
        reset_hour,
        reset_minute,
        0,
        0,
        tzinfo=loc,
    )
    if local_now >= boundary_today:
        return boundary_today.astimezone(UTC)
    prev_date = local_now.date() - timedelta(days=1)
    boundary_prev = datetime(
        prev_date.year,
        prev_date.month,
        prev_date.day,
        reset_hour,
        reset_minute,
        0,
        0,
        tzinfo=loc,
    )
    return boundary_prev.astimezone(UTC)


_ISO_UTC_PREFIX_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?$"
)


def _parse_iso_utc(raw: str) -> datetime | None:
    """Parse an ISO-8601 timestamp string into timezone-aware UTC, logging invalid values."""
    text = raw.strip()
    if not text or not _ISO_UTC_PREFIX_RE.match(text):
        if text:
            logger.warning("Invalid day_open_utc timestamp format: %r", raw)
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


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

    def _read_live_account_and_positions(self) -> tuple[Any | None, list[Any] | None]:
        """Read live MT5 account_info and positions_get safely under RLock."""
        mt5 = getattr(self.exness_client, "mt5", None)
        if mt5 is None:
            return None, None
        acc: Any | None = None
        positions: list[Any] | None = None
        with self.exness_client.lock:
            if hasattr(mt5, "account_info"):
                try:
                    acc = mt5.account_info()
                except Exception:
                    logger.exception(
                        "Failed to read MT5 account_info for system_state sync"
                    )
            if hasattr(mt5, "positions_get"):
                try:
                    raw_pos = mt5.positions_get()
                    if raw_pos is not None:
                        positions = list(raw_pos)
                except Exception:
                    logger.exception(
                        "Failed to read MT5 positions_get for system_state sync"
                    )
        return acc, positions

    def _sync_system_state_snapshot(
        self, _spread_pips: float, tick_utc: datetime
    ) -> None:
        """Sync live MT5 equity, PnL, account isolation, peak/day-open, and wall-clock heartbeat."""
        existing: Any = self.db_manager.get_system_state()
        now_wall_utc = datetime.now(UTC)
        now_date_utc = now_wall_utc.strftime("%Y-%m-%d")
        acc, live_positions = self._read_live_account_and_positions()

        acct_login = (
            getattr(acc, "login", None)
            if acc is not None and getattr(acc, "login", None) is not None
            else getattr(existing, "account_login", None)
            if existing is not None
            else getattr(self.exness_client, "login", None)
        )
        broker_server = (
            str(getattr(acc, "server", "")).strip()
            if acc is not None and getattr(acc, "server", None)
            else getattr(existing, "broker_server", None)
            if existing is not None
            else getattr(self.exness_client, "server", None)
        )
        trade_mode = (
            getattr(acc, "trade_mode", None)
            if acc is not None and getattr(acc, "trade_mode", None) is not None
            else getattr(existing, "trade_mode", None)
            if existing is not None
            else getattr(self.exness_client, "expected_trade_mode", None)
        )

        # Avoid MagicMock leaks into SQLite numeric columns during unit tests.
        def _real_float(val: Any) -> float | None:
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
            return None

        def _real_int(val: Any) -> int | None:
            if isinstance(val, int) and not isinstance(val, bool):
                return int(val)
            return None

        acct_login_int = _real_int(acct_login)
        trade_mode_int = _real_int(trade_mode)
        srv_str = (
            broker_server if isinstance(broker_server, str) and broker_server else None
        )

        existing_eq = _real_float(getattr(existing, "equity_usd", None)) or 0.0
        live_eq = _real_float(getattr(acc, "equity", None)) if acc is not None else None
        equity_usd = live_eq if (live_eq is not None and live_eq > 0.0) else existing_eq

        live_balance = (
            _real_float(getattr(acc, "balance", None)) if acc is not None else None
        )
        existing_init_bal = _real_float(getattr(existing, "initial_balance_usd", None))
        initial_balance_usd = (
            existing_init_bal
            if existing_init_bal is not None and existing_init_bal > 0.0
            else live_balance
        )

        existing_peak = _real_float(getattr(existing, "peak_equity_usd", None)) or 0.0
        peak_equity_usd = (
            max(existing_peak, equity_usd)
            if equity_usd > 0.0
            else (existing_peak or None)
        )

        current_day_start = trading_day_start_utc(now_wall_utc)
        floating_pnl = (
            _real_float(getattr(acc, "profit", None)) if acc is not None else 0.0
        )
        trades_today = _real_int(getattr(existing, "trades_today_count", 0)) or 0
        closed_pnl_today = 0.0
        get_summary_since = getattr(
            self.db_manager, "get_trades_summary_since_utc", None
        )
        get_summary = getattr(self.db_manager, "get_trades_summary_for_utc_date", None)
        if callable(get_summary_since):
            try:
                summary_res = get_summary_since(
                    current_day_start,
                    account_login=acct_login_int,
                    broker_server=srv_str,
                )
                if isinstance(summary_res, tuple):
                    summary_tuple = cast(tuple[Any, ...], summary_res)
                    if len(summary_tuple) == 2:
                        trades_today = max(0, min(5, int(summary_tuple[0])))
                        closed_pnl_today = float(summary_tuple[1])
            except Exception:
                logger.exception(
                    "Failed to read FundingPips-day trades summary for system_state sync"
                )
        elif callable(get_summary):
            try:
                summary_res = get_summary(
                    now_date_utc,
                    account_login=acct_login_int,
                    broker_server=srv_str,
                )
                if isinstance(summary_res, tuple):
                    summary_tuple = cast(tuple[Any, ...], summary_res)
                    if len(summary_tuple) == 2:
                        trades_today = max(0, min(5, int(summary_tuple[0])))
                        closed_pnl_today = float(summary_tuple[1])
            except Exception:
                logger.exception(
                    "Failed to read daily trades summary for system_state sync"
                )

        daily_pnl_usd = (
            closed_pnl_today + (floating_pnl or 0.0)
            if acc is not None
            else (_real_float(getattr(existing, "daily_pnl_usd", 0.0)) or 0.0)
        )

        existing_day_open_utc = (
            getattr(existing, "day_open_utc", None) if existing is not None else None
        )
        existing_day_open_eq = _real_float(
            getattr(existing, "day_open_equity_usd", None)
        )
        existing_day_open_bal = _real_float(
            getattr(existing, "day_open_balance_usd", None)
        )
        existing_day_start = (
            trading_day_start_utc(parsed)
            if isinstance(existing_day_open_utc, str)
            and (parsed := _parse_iso_utc(existing_day_open_utc)) is not None
            else None
        )
        if (
            existing_day_start != current_day_start
            or existing_day_open_eq is None
            or existing_day_open_eq <= 0.0
        ):
            day_open_utc = current_day_start.isoformat()
            day_open_equity_usd = (
                equity_usd - daily_pnl_usd if equity_usd > 0.0 else existing_day_open_eq
            )
            day_open_balance_usd = (
                live_balance - closed_pnl_today
                if (live_balance is not None and live_balance > 0.0)
                else existing_day_open_bal
            )
        else:
            day_open_utc = existing_day_open_utc
            day_open_equity_usd = existing_day_open_eq
            if existing_day_open_bal is None or existing_day_open_bal <= 0.0:
                day_open_balance_usd = (
                    live_balance - closed_pnl_today
                    if (live_balance is not None and live_balance > 0.0)
                    else existing_day_open_bal
                )
            else:
                day_open_balance_usd = existing_day_open_bal

        open_count = _real_int(getattr(existing, "active_positions_count", 0)) or 0
        if live_positions is not None:
            open_count = len(live_positions)
            if open_count > MAX_PORTFOLIO_SLEEVES:
                logger.critical(
                    "Live MT5 positions (%d) exceed %d-sleeve quota; recording actual count",
                    open_count,
                    MAX_PORTFOLIO_SLEEVES,
                )
        else:
            get_open = getattr(self.db_manager, "get_open_trades", None)
            if callable(get_open):
                try:
                    open_rows = get_open()
                    if isinstance(open_rows, list):
                        open_count = len(cast(list[Any], open_rows))
                except Exception:
                    logger.exception(
                        "Failed to count open trades for system_state sync"
                    )

        self.db_manager.set_system_state(
            SystemStateRecord(
                # Singleton system_state stays neutral on per-instrument spread/session state;
                # per-instrument PAUSED/PRE_NEWS_WATCH lives in instrument_state.
                state=getattr(existing, "state", "NORMAL")
                if existing is not None
                else "NORMAL",
                current_spread=float(getattr(existing, "current_spread", 0.0) or 0.0)
                if existing is not None
                else 0.0,
                spread_baseline=float(getattr(existing, "spread_baseline", 0.0) or 0.0)
                if existing is not None
                else 0.0,
                spread_z_score=float(getattr(existing, "spread_z_score", 0.0) or 0.0)
                if existing is not None
                else 0.0,
                active_positions_count=open_count,
                equity_usd=equity_usd,
                daily_pnl_usd=daily_pnl_usd,
                trades_today_count=trades_today,
                last_news_event=getattr(existing, "last_news_event", None)
                if existing is not None
                else None,
                last_updated_utc=tick_utc.isoformat(),
                id=1,
                account_login=acct_login_int,
                broker_server=srv_str,
                trade_mode=trade_mode_int,
                initial_balance_usd=initial_balance_usd,
                peak_equity_usd=peak_equity_usd,
                day_open_balance_usd=day_open_balance_usd,
                day_open_equity_usd=day_open_equity_usd,
                day_open_utc=day_open_utc,
                last_heartbeat_utc=now_wall_utc.isoformat(),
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
