"""Position lifecycle evaluator and server-side trailing stop manager.

Enforces:
1. Serial execution pipeline: SL modify to Break-Even strictly precedes Partial Close.
2. Dynamic spread-aware stop level guard: max(trade_stops_level, current_spread) + 50 buffer points.
3. Absolute entry spread break-even offset guaranteeing non-negative Net PnL.
4. Ticket re-anchoring via POSITION_IDENTIFIER post-partial close.
5. Cooldown anti-spam and deadband protections against broker rate limiting (Error 10016).
"""

from __future__ import annotations

import dataclasses
import logging
import math
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from engine.execution.broker_bridge import (
    ExnessBrokerBridge,
    ModifyResult,
    OrderDirection,
    PartialCloseResult,
)
from engine.shared.cost_model import (
    IntradayFlatSchedule,
    is_at_or_after_intraday_flat_open,
)
from engine.shared.db.database import format_trade_id

logger = logging.getLogger("aeterna.execution.position_manager")

DEFAULT_AETERNA_MAGIC_NUMBER: int = 202611


@dataclass(frozen=True)
class PositionState:
    """Immutable model representing an active trading position state in memory."""

    ticket: int  # Current active MT5 ticket (mutates post-partial close)
    position_identifier: (
        int  # Permanent unique MT5 position identifier (POSITION_IDENTIFIER)
    )
    symbol: str
    direction: OrderDirection
    open_price: float
    current_lot: float  # Active remaining volume
    initial_sl: float
    current_sl: float
    tp: float
    initial_r_pts: float  # |open_price - initial_sl|
    spread_at_entry_usd: float  # Entry spread cost in USD for absolute BE offset
    be_sl_modified: bool = False  # Layer 2 capital protection flag
    partial_closed: bool = False  # Layer 3 take-profit flag
    last_modify_time_mono: float = 0.0  # Monotonic timestamp of last modification
    elapsed_bars_m15: int = 0  # Number of closed M15 bars elapsed since entry
    account_login: int | None = None  # Broker account login for scoped trade_id
    broker_server: str | None = None  # Broker server name for scoped trade_id
    magic_number: int = DEFAULT_AETERNA_MAGIC_NUMBER  # Per-sleeve isolation identifier

    def with_break_even_sl(self, new_sl: float, timestamp_mono: float) -> PositionState:
        """Return new state after successful SL break-even or trailing modification."""
        return PositionState(
            ticket=self.ticket,
            position_identifier=self.position_identifier,
            symbol=self.symbol,
            direction=self.direction,
            open_price=self.open_price,
            current_lot=self.current_lot,
            initial_sl=self.initial_sl,
            current_sl=new_sl,
            tp=self.tp,
            initial_r_pts=self.initial_r_pts,
            spread_at_entry_usd=self.spread_at_entry_usd,
            be_sl_modified=True,
            partial_closed=self.partial_closed,
            last_modify_time_mono=timestamp_mono,
            elapsed_bars_m15=self.elapsed_bars_m15,
            account_login=self.account_login,
            broker_server=self.broker_server,
            magic_number=self.magic_number,
        )

    def with_partial_close(
        self, new_ticket: int, remaining_lot: float
    ) -> PositionState:
        """Return new state after successful partial close and ticket re-anchoring."""
        return PositionState(
            ticket=new_ticket,
            position_identifier=self.position_identifier,
            symbol=self.symbol,
            direction=self.direction,
            open_price=self.open_price,
            current_lot=remaining_lot,
            initial_sl=self.initial_sl,
            current_sl=self.current_sl,
            tp=self.tp,
            initial_r_pts=self.initial_r_pts,
            spread_at_entry_usd=self.spread_at_entry_usd,
            be_sl_modified=self.be_sl_modified,
            partial_closed=True,
            last_modify_time_mono=self.last_modify_time_mono,
            elapsed_bars_m15=self.elapsed_bars_m15,
            account_login=self.account_login,
            broker_server=self.broker_server,
            magic_number=self.magic_number,
        )

    def with_elapsed_bar(self, count: int = 1) -> PositionState:
        """Return new state with incremented elapsed M15 bar count."""
        return PositionState(
            ticket=self.ticket,
            position_identifier=self.position_identifier,
            symbol=self.symbol,
            direction=self.direction,
            open_price=self.open_price,
            current_lot=self.current_lot,
            initial_sl=self.initial_sl,
            current_sl=self.current_sl,
            tp=self.tp,
            initial_r_pts=self.initial_r_pts,
            spread_at_entry_usd=self.spread_at_entry_usd,
            be_sl_modified=self.be_sl_modified,
            partial_closed=self.partial_closed,
            last_modify_time_mono=self.last_modify_time_mono,
            elapsed_bars_m15=self.elapsed_bars_m15 + count,
            account_login=self.account_login,
            broker_server=self.broker_server,
            magic_number=self.magic_number,
        )


class PositionManager:
    """Manages active position lifecycle, server-side trailing stop, and scale-out."""

    def __init__(
        self,
        bridge: ExnessBrokerBridge,
        stops_level_buffer_pts: float = 50.0,
        cooldown_seconds: float = 2.0,
        slippage_cushion_usd: float = 0.20,
        deadband_usd: float = 0.20,
        be_trigger_r: float = 1.0,
        trailing_ratchet_r: float = 2.0,
        active_position: PositionState | None = None,
        price_digits: int = 2,
        min_lot: float = 0.01,
        lot_step: float = 0.01,
        pip_size: float = 0.1,
        time_invalidation_bars: int = 8,
        exit_mode: str = "LEGACY_PARTIAL",
        trail_atr_mult: float = 1.5,
        news_filter: Any | None = None,
        news_exit_guard_minutes: int = 10,
        intraday_flat_schedule: IntradayFlatSchedule | None = None,
        magic_number: int = DEFAULT_AETERNA_MAGIC_NUMBER,
        db_manager: Any | None = None,
        broker_server: str | None = None,
        account_login: int | None = None,
        symbol: str | None = None,
    ) -> None:
        self.bridge = bridge
        self.stops_level_buffer_pts = stops_level_buffer_pts
        self.cooldown_seconds = cooldown_seconds
        self.slippage_cushion_usd = slippage_cushion_usd
        self.deadband_usd = deadband_usd
        self.be_trigger_r = float(be_trigger_r)
        self.trailing_ratchet_r = float(trailing_ratchet_r)
        self.price_digits = int(price_digits)
        self.min_lot = float(min_lot)
        self.lot_step = float(lot_step)
        self.pip_size = float(pip_size)
        self.time_invalidation_bars = int(time_invalidation_bars)
        self.exit_mode = str(exit_mode).strip().upper()
        self.trail_atr_mult = float(trail_atr_mult)
        self.news_filter = news_filter
        self.news_exit_guard_minutes = int(news_exit_guard_minutes)
        self.intraday_flat_schedule = intraday_flat_schedule
        self.magic_number = int(magic_number)
        self.symbol = symbol.strip().upper() if symbol and symbol.strip() else None
        self.db_manager = db_manager
        self.broker_server = broker_server
        self.account_login = account_login
        self.active_position = active_position
        self.active_positions: dict[int, PositionState] = {}
        if active_position is not None:
            self.active_positions[active_position.ticket] = active_position

    def _owns_position(self, pos: PositionState) -> bool:
        """Strict `(symbol, magic_number)` ownership check so sleeves never touch foreign positions."""
        if int(pos.magic_number) != self.magic_number:
            return False
        return self.symbol is None or pos.symbol.strip().upper() == self.symbol

    @staticmethod
    def _normalize_utc(current_utc: datetime | None) -> datetime:
        if current_utc is None:
            return datetime.now(UTC)
        if current_utc.tzinfo is None:
            return current_utc.replace(tzinfo=UTC)
        return current_utc.astimezone(UTC)

    def is_intraday_flat_due(self, current_utc: datetime | None = None) -> bool:
        """Return True when current UTC is at or after the configured IntradayFlatSchedule cutoff."""
        if self.intraday_flat_schedule is None:
            return False
        eval_utc = self._normalize_utc(current_utc)
        return is_at_or_after_intraday_flat_open(
            int(eval_utc.timestamp()), self.intraday_flat_schedule
        )

    def is_in_news_exit_guard(self, current_utc: datetime | None = None) -> bool:
        """Return True when inside ±news_exit_guard_minutes of a high-impact news event.

        Conservatively defers ALL non-emergency client-side modifications (BE move,
        trailing stop, partial close, time-invalidation) — including positions opened
        >= 5h earlier — so client requests never collide with FundingPips' ±5m Master
        news rule. Emergency FORCE_CLOSE_ALL and mandatory pre-rollover/weekend
        IntradayFlatSchedule force-closes bypass this guard and are never blocked.
        Residual risk: broker-side SL/TP remain active on the MT5 server.
        """
        if self.news_filter is None or self.news_exit_guard_minutes < 0:
            return False
        eval_utc = self._normalize_utc(current_utc)
        fn = getattr(self.news_filter, "is_in_exit_guard_window", None)
        if callable(fn):
            return bool(fn(eval_utc, guard_minutes=self.news_exit_guard_minutes))
        return False

    @staticmethod
    def resolve_exit_profile(strategy_id: str) -> tuple[str, float, int]:
        """Resolve (exit_mode, trail_atr_mult, time_invalidation_bars) by strategy_id.

        Prefers SSOT venue profiles via ``resolve_exit_profile_from_config``; falls back
        to legacy strategy mapping only for backward compatibility with existing callers.
        """
        profiles: dict[str, tuple[str, float, int]] = {
            "xauusd_h4_donchian16_be_trail_v1": ("BE_TRAIL_1_5", 1.5, 192),
            "nas100_h1_donchian20_ny_be_trail_v1": ("BE_TRAIL_1_5", 1.5, 144),
        }
        return profiles.get(strategy_id.strip(), ("LEGACY_PARTIAL", 1.5, 8))

    @staticmethod
    def resolve_exit_profile_from_config(
        venue_symbol: str,
        *,
        config_path: Any | None = None,
    ) -> tuple[str, float, int]:
        """Resolve (exit_policy, trail_atr_mult, time_invalidation_bars) from SSOT YAML.

        Fail-fast: raises ``ConfigurationError`` when symbol or required fields are absent.
        """
        from engine.shared.cost_model import load_cost_model

        prof = load_cost_model(venue_symbol, config_path=config_path).execution_profile
        return (prof.exit_policy, prof.trail_atr_mult, prof.time_invalidation_bars)

    @staticmethod
    def resolve_intraday_flat_schedule_from_config(
        venue_symbol: str,
        *,
        config_path: Any | None = None,
    ) -> IntradayFlatSchedule | None:
        """Resolve optional IntradayFlatSchedule from active venue SSOT YAML."""
        from engine.shared.cost_model import load_cost_model

        return load_cost_model(
            venue_symbol, config_path=config_path
        ).execution_profile.intraday_flat

    def track_position(self, pos: PositionState) -> None:
        """Register or update an active position in memory."""
        self.active_position = pos
        self.active_positions[pos.ticket] = pos

    def untrack_position(self, ticket: int) -> PositionState | None:
        """Remove a position from active tracking."""
        if self.active_position is not None and self.active_position.ticket == ticket:
            self.active_position = None
        return self.active_positions.pop(ticket, None)

    def get_active_positions(self) -> list[PositionState]:
        """Return all tracked active positions."""
        if self.active_positions:
            return list(self.active_positions.values())
        if self.active_position is not None:
            return [self.active_position]
        return []

    @staticmethod
    def _candidate_trade_ids(
        ticket: int,
        position_identifier: int,
        *,
        broker_server: str | None = None,
        account_login: int | None = None,
    ) -> tuple[list[str], list[str]]:
        """Return ``(scoped_ids, legacy_ids)`` with broker/account isolation.

        Legacy ``MT5-<id>`` rows are only matched when ``broker_server IS NULL`` and
        ``account_login IS NULL`` so two brokers/accounts sharing a ticket never collide.
        """
        raw_nums: list[int] = [int(position_identifier)]
        if int(ticket) != int(position_identifier):
            raw_nums.append(int(ticket))

        scoped: list[str] = []
        if broker_server and broker_server.strip() and account_login is not None:
            for num in raw_nums:
                tid = format_trade_id(
                    num,
                    broker_server=broker_server,
                    account_login=account_login,
                )
                # Guard against punctuation-only broker_server collapsing to legacy MT5-<id>
                if tid != f"MT5-{num}" and tid not in scoped:
                    scoped.append(tid)
        legacy = [f"MT5-{num}" for num in raw_nums]
        return scoped, legacy

    @staticmethod
    def _lookup_open_trade_metadata(
        db_manager: Any | None,
        ticket: int,
        position_identifier: int,
        *,
        broker_server: str | None = None,
        account_login: int | None = None,
    ) -> tuple[float | None, float | None, bool]:
        """Fetch (initial_sl, spread_at_entry, partial_closed) from SQLite `trades` (broker-scoped)."""
        if db_manager is None or not hasattr(db_manager, "get_connection"):
            return None, None, False
        scoped_ids, legacy_ids = PositionManager._candidate_trade_ids(
            ticket,
            position_identifier,
            broker_server=broker_server,
            account_login=account_login,
        )
        with db_manager.get_connection() as conn:
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(trades);").fetchall()
            }
            init_sl_expr = (
                "initial_sl" if "initial_sl" in cols else "NULL AS initial_sl"
            )
            partial_expr = (
                "partial_closed" if "partial_closed" in cols else "0 AS partial_closed"
            )
            row = None
            has_scope_cols = "broker_server" in cols and "account_login" in cols
            for tid in scoped_ids:
                row = conn.execute(
                    f"SELECT {init_sl_expr}, sl, spread_at_entry, {partial_expr} "
                    "FROM trades WHERE trade_id = ? LIMIT 1",
                    (tid,),
                ).fetchone()
                if row is not None:
                    break
            if row is None:
                null_scope_guard = (
                    " AND broker_server IS NULL AND account_login IS NULL"
                    if has_scope_cols
                    else ""
                )
                for tid in legacy_ids:
                    row = conn.execute(
                        f"SELECT {init_sl_expr}, sl, spread_at_entry, {partial_expr} "
                        f"FROM trades WHERE trade_id = ?{null_scope_guard} LIMIT 1",
                        (tid,),
                    ).fetchone()
                    if row is not None:
                        break
        if row is None:
            return None, None, False
        raw_initial_sl = (
            row["initial_sl"] if row["initial_sl"] is not None else row["sl"]
        )
        sl_val = float(raw_initial_sl) if raw_initial_sl is not None else None
        spread_val = (
            float(row["spread_at_entry"])
            if row["spread_at_entry"] is not None
            else None
        )
        partial_val = bool(int(row["partial_closed"] or 0))
        return sl_val, spread_val, partial_val

    def _persist_partial_closed(self, pos: PositionState) -> None:
        """Persist partial_closed=1 to SQLite trades ledger using broker-scoped trade_id."""
        db_mgr = self.db_manager
        if db_mgr is None:
            return
        if pos.broker_server is not None or pos.account_login is not None:
            eff_server = pos.broker_server
            eff_login = pos.account_login
        else:
            eff_server = self.broker_server
            eff_login = self.account_login
        scoped_ids, legacy_ids = self._candidate_trade_ids(
            pos.ticket,
            pos.position_identifier,
            broker_server=eff_server,
            account_login=eff_login,
        )
        # Prefer broker-scoped IDs first; only fall back to legacy MT5-<id> rows that
        # have NULL broker_server/account_login so we never mutate another account's ticket.
        if hasattr(db_mgr, "get_connection"):
            with db_mgr.get_connection() as conn:
                cols = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(trades);").fetchall()
                }
                for tid in scoped_ids:
                    cur = conn.execute(
                        "UPDATE trades SET partial_closed = 1 WHERE trade_id = ?",
                        (tid,),
                    )
                    if cur.rowcount > 0:
                        return
                null_scope_guard = (
                    " AND broker_server IS NULL AND account_login IS NULL"
                    if ("broker_server" in cols and "account_login" in cols)
                    else ""
                )
                for tid in legacy_ids:
                    cur = conn.execute(
                        f"UPDATE trades SET partial_closed = 1 WHERE trade_id = ?{null_scope_guard}",
                        (tid,),
                    )
                    if cur.rowcount > 0:
                        return
            return
        if hasattr(db_mgr, "update_trade_partial_closed"):
            for tid in (*scoped_ids, *legacy_ids):
                if db_mgr.update_trade_partial_closed(tid, True):
                    return

    def sync_open_positions(
        self,
        mt5_positions: Iterable[Any] | None,
        *,
        db_manager: Any | None = None,
        now_utc_ts: float | None = None,
        magic_number: int | None = None,
        broker_server: str | None = None,
        account_login: int | None = None,
    ) -> tuple[int, int]:
        """Rehydrate missing open MT5 positions matching magic_number and untrack closed ones."""
        if mt5_positions is None:
            return 0, 0

        eff_db = db_manager if db_manager is not None else self.db_manager
        target_magic = self.magic_number if magic_number is None else int(magic_number)
        eff_server = broker_server if broker_server is not None else self.broker_server
        eff_login = account_login if account_login is not None else self.account_login

        live_list: list[Any] = []
        ignored_foreign = 0
        for mpos in mt5_positions:
            raw_magic = getattr(mpos, "magic", None)
            # Fail-closed: never adopt a position lacking an explicit integer magic_number.
            if raw_magic is None or isinstance(raw_magic, bool):
                ignored_foreign += 1
                continue
            try:
                pos_magic = int(raw_magic)
            except (TypeError, ValueError):
                ignored_foreign += 1
                continue
            if pos_magic != target_magic:
                ignored_foreign += 1
                continue
            if self.symbol is not None:
                raw_sym = str(getattr(mpos, "symbol", "") or "").strip().upper()
                if not raw_sym or raw_sym != self.symbol:
                    ignored_foreign += 1
                    continue
            live_list.append(mpos)

        if ignored_foreign:
            logger.info(
                "PositionManager sync ignored %d foreign position(s) (expected symbol=%s magic=%d)",
                ignored_foreign,
                self.symbol or "*",
                target_magic,
            )

        live_tickets: set[int] = set()
        live_identifiers: set[int] = set()
        for mpos in live_list:
            t_id = int(mpos.ticket)
            p_id = int(getattr(mpos, "identifier", t_id) or t_id)
            live_tickets.add(t_id)
            live_identifiers.add(p_id)

        untracked_count = 0
        for tracked in list(self.get_active_positions()):
            if (
                tracked.ticket not in live_tickets
                and tracked.position_identifier not in live_identifiers
            ):
                self.untrack_position(tracked.ticket)
                untracked_count += 1

        now_ts = time.time() if now_utc_ts is None else float(now_utc_ts)
        tracked_tickets = {p.ticket for p in self.get_active_positions()}
        tracked_ids = {p.position_identifier for p in self.get_active_positions()}
        rehydrated_count = 0

        for mpos in live_list:
            ticket = int(mpos.ticket)
            pos_id = int(getattr(mpos, "identifier", ticket) or ticket)
            if ticket in tracked_tickets or pos_id in tracked_ids:
                continue

            direction: OrderDirection = (
                "BUY" if int(getattr(mpos, "type", 0)) == 0 else "SELL"
            )
            open_px = float(mpos.price_open)
            cur_lot = float(mpos.volume)
            cur_sl = float(getattr(mpos, "sl", 0.0) or 0.0)
            tp_px = float(getattr(mpos, "tp", 0.0) or 0.0)

            db_sl, db_spread, db_partial_closed = self._lookup_open_trade_metadata(
                eff_db,
                ticket,
                pos_id,
                broker_server=eff_server,
                account_login=eff_login,
            )
            if db_sl is not None and db_sl > 0.0:
                initial_sl = db_sl
            elif (direction == "BUY" and 0.0 < cur_sl < open_px) or (
                direction == "SELL" and cur_sl > open_px
            ):
                initial_sl = cur_sl
            elif tp_px > 0.0:
                r_est = abs(tp_px - open_px) / 3.0
                initial_sl = open_px - r_est if direction == "BUY" else open_px + r_est
            else:
                continue

            initial_r_pts = abs(open_px - initial_sl)
            if initial_r_pts <= 0.0 or cur_lot <= 0.0:
                continue

            be_active = (
                (cur_sl >= open_px and cur_sl > 0.0)
                if direction == "BUY"
                else (0.0 < cur_sl <= open_px)
            )
            open_time_s = float(getattr(mpos, "time", now_ts) or now_ts)
            elapsed_m15 = max(0, int((now_ts - open_time_s) // 900.0))
            spread_usd = (
                db_spread
                if db_spread is not None and db_spread >= 0.0
                else self.pip_size
            )

            self.track_position(
                PositionState(
                    ticket=ticket,
                    position_identifier=pos_id,
                    symbol=str(getattr(mpos, "symbol", "")),
                    direction=direction,
                    open_price=open_px,
                    current_lot=cur_lot,
                    initial_sl=initial_sl,
                    current_sl=cur_sl,
                    tp=tp_px,
                    initial_r_pts=initial_r_pts,
                    spread_at_entry_usd=spread_usd,
                    be_sl_modified=be_active,
                    partial_closed=db_partial_closed,
                    elapsed_bars_m15=elapsed_m15,
                    account_login=eff_login,
                    broker_server=eff_server,
                    magic_number=target_magic,
                )
            )
            rehydrated_count += 1

        if rehydrated_count or untracked_count:
            logger.info(
                "PositionManager sync complete: rehydrated=%d untracked=%d",
                rehydrated_count,
                untracked_count,
            )
        return rehydrated_count, untracked_count

    def evaluate_bar_closed(
        self,
        current_tick: Any,
        symbol_info: Any,
        now_mono: float | None = None,
        current_atr: float | None = None,
        current_utc: datetime | None = None,
    ) -> list[tuple[PositionState, ModifyResult | None, PartialCloseResult | None]]:
        """Evaluate active positions on M15 close with bar_closed=True (exactly once per closed bar)."""
        results: list[
            tuple[PositionState, ModifyResult | None, PartialCloseResult | None]
        ] = []
        positions = self.get_active_positions()
        for pos in positions:
            res_pos, mod_res, close_res = self.evaluate_trailing_and_scaleout(
                pos=pos,
                current_tick=current_tick,
                symbol_info=symbol_info,
                now_mono=now_mono,
                bar_closed=True,
                current_atr=current_atr,
                current_utc=current_utc,
            )
            if res_pos.current_lot <= 0.0:
                self.untrack_position(pos.ticket)
            elif res_pos.ticket != pos.ticket:
                self.untrack_position(pos.ticket)
                self.track_position(res_pos)
            else:
                self.track_position(res_pos)
            results.append((res_pos, mod_res, close_res))
        return results

    def calculate_break_even_sl(self, pos: PositionState) -> float:
        """Calculate break-even SL using entry spread and pip-scaled slippage cushion."""
        cushion = (
            self.slippage_cushion_usd
            if self.pip_size >= 0.01
            else min(self.slippage_cushion_usd, 2.0 * self.pip_size)
        )
        be_offset_price = pos.spread_at_entry_usd + cushion
        if pos.direction == "BUY":
            return round(pos.open_price + be_offset_price, self.price_digits)
        return round(pos.open_price - be_offset_price, self.price_digits)

    def calculate_min_stop_distance_usd(
        self, current_tick: Any, symbol_info: Any
    ) -> float:
        """Calculate spread/stops/freeze-aware minimum stop distance to prevent broker rejections."""
        stops_level_pts = float(getattr(symbol_info, "trade_stops_level", 0.0) or 0.0)
        freeze_level_pts = float(getattr(symbol_info, "trade_freeze_level", 0.0) or 0.0)
        point_size = float(getattr(symbol_info, "point", 0.01))
        current_spread_pts = (
            float(current_tick.ask) - float(current_tick.bid)
        ) / point_size
        min_stop_distance_pts = (
            max(stops_level_pts, freeze_level_pts, current_spread_pts)
            + self.stops_level_buffer_pts
        )
        return min_stop_distance_pts * point_size

    @staticmethod
    def resolve_partial_close_lot(
        current_lot: float,
        min_lot: float = 0.01,
        lot_step: float = 0.01,
    ) -> tuple[float, float]:
        """Calculate 50% partial close volume and remaining volume using instrument lot_step."""
        from decimal import ROUND_FLOOR, Decimal

        if current_lot <= min_lot or lot_step <= 0.0:
            step_dec_fb = Decimal(str(lot_step)) if lot_step > 0.0 else Decimal("0.01")
            exp_fb = step_dec_fb.normalize().as_tuple().exponent
            digits_fb = -exp_fb if isinstance(exp_fb, int) and exp_fb < 0 else 0
            return 0.0, round(current_lot, digits_fb)

        cur_dec = Decimal(f"{current_lot:.12g}")
        min_dec = Decimal(f"{min_lot:.12g}")
        step_dec = Decimal(f"{lot_step:.12g}")
        exp = step_dec.normalize().as_tuple().exponent
        digits = -exp if isinstance(exp, int) and exp < 0 else 0

        raw_close = cur_dec * Decimal("0.5")
        steps = (raw_close / step_dec).to_integral_value(rounding=ROUND_FLOOR)
        close_dec = steps * step_dec
        if close_dec < min_dec:
            return 0.0, round(float(cur_dec), digits)
        rem_dec = cur_dec - close_dec
        return round(float(close_dec), digits), round(float(rem_dec), digits)

    def _execute_partial_close(
        self, pos: PositionState
    ) -> tuple[PositionState, PartialCloseResult]:
        """Execute 50% partial close deal and re-anchor new ticket via POSITION_IDENTIFIER."""
        close_lot, expected_rem_lot = self.resolve_partial_close_lot(
            pos.current_lot, min_lot=self.min_lot, lot_step=self.lot_step
        )
        close_res = self.bridge.close_partial_position(
            ticket=pos.ticket,
            position_identifier=pos.position_identifier,
            symbol=pos.symbol,
            direction=pos.direction,
            close_lot=close_lot,
        )
        if close_res.success:
            new_ticket = (
                close_res.new_ticket if close_res.new_ticket is not None else pos.ticket
            )
            rem_lot = (
                close_res.remaining_lot
                if close_res.remaining_lot > 0.0
                else expected_rem_lot
            )
            pos = pos.with_partial_close(new_ticket=new_ticket, remaining_lot=rem_lot)
            self._persist_partial_closed(pos)
        else:
            logger.warning(
                "Partial close deal failed for ticket %s: %s",
                pos.ticket,
                close_res.error_message,
            )
        return pos, close_res

    def _evaluate_break_even_and_scaleout(
        self,
        pos: PositionState,
        current_tick: Any,
        symbol_info: Any,
        now: float,
    ) -> tuple[PositionState, ModifyResult | None, PartialCloseResult | None]:
        """Evaluate serial pipeline: move SL to BE first, then execute partial close."""
        bid = float(current_tick.bid)
        ask = float(current_tick.ask)
        trigger_dist = pos.initial_r_pts * self.be_trigger_r
        trigger_reached = (
            (bid >= (pos.open_price + trigger_dist))
            if pos.direction == "BUY"
            else (ask <= (pos.open_price - trigger_dist))
        )
        if not trigger_reached:
            return pos, None, None

        target_sl = self.calculate_break_even_sl(pos)
        min_stop_usd = self.calculate_min_stop_distance_usd(current_tick, symbol_info)
        market_dist = (bid - target_sl) if pos.direction == "BUY" else (target_sl - ask)
        if (
            market_dist < min_stop_usd
            or abs(target_sl - pos.current_sl) < self.deadband_usd
        ):
            return pos, None, None
        if (now - pos.last_modify_time_mono) < self.cooldown_seconds:
            return pos, None, None

        mod_res = self.bridge.modify_position_sltp(
            ticket=pos.ticket, symbol=pos.symbol, new_sl=target_sl, new_tp=pos.tp
        )
        if not mod_res.success:
            logger.warning(
                "BE SL modify failed for %s: withholding partial close", pos.ticket
            )
            return dataclasses.replace(pos, last_modify_time_mono=now), mod_res, None

        pos = pos.with_break_even_sl(target_sl, now)
        if self.exit_mode == "BE_TRAIL_1_5":
            return pos, mod_res, None
        if pos.current_lot <= self.min_lot:
            logger.info(
                "Partial close skipped for %s: lot <= min_lot %.2f (SKIPPED_MIN_LOT)",
                pos.ticket,
                self.min_lot,
            )
            return pos, mod_res, None

        pos, close_res = self._execute_partial_close(pos)
        return pos, mod_res, close_res

    def _evaluate_trailing_stop(
        self,
        pos: PositionState,
        current_tick: Any,
        symbol_info: Any,
        now: float,
        current_atr: float | None = None,
    ) -> tuple[PositionState, ModifyResult | None]:
        """Advance SL strictly in profit direction once break-even is active."""
        bid = float(current_tick.bid)
        ask = float(current_tick.ask)
        if self.exit_mode == "BE_TRAIL_1_5":
            if (
                current_atr is not None
                and math.isfinite(current_atr)
                and current_atr > 0.0
            ):
                trail_dist = float(current_atr) * self.trail_atr_mult
            else:
                trail_dist = pos.initial_r_pts
        else:
            trail_dist = pos.initial_r_pts

        if pos.direction == "BUY":
            proposed_sl = round(bid - trail_dist, self.price_digits)
            if (
                proposed_sl <= pos.current_sl
                or (proposed_sl - pos.current_sl) < self.deadband_usd
            ):
                return pos, None
            market_dist = bid - proposed_sl
        else:
            proposed_sl = round(ask + trail_dist, self.price_digits)
            if (
                proposed_sl >= pos.current_sl
                or (pos.current_sl - proposed_sl) < self.deadband_usd
            ):
                return pos, None
            market_dist = proposed_sl - ask

        if (now - pos.last_modify_time_mono) < self.cooldown_seconds:
            return pos, None

        min_stop_usd = self.calculate_min_stop_distance_usd(current_tick, symbol_info)
        if market_dist < min_stop_usd:
            return pos, None

        mod_res = self.bridge.modify_position_sltp(
            ticket=pos.ticket, symbol=pos.symbol, new_sl=proposed_sl, new_tp=pos.tp
        )
        if mod_res.success:
            pos = pos.with_break_even_sl(proposed_sl, now)
        else:
            pos = dataclasses.replace(pos, last_modify_time_mono=now)
        return pos, mod_res

    def on_bar_closed(
        self,
        pos: PositionState,
    ) -> tuple[PositionState, PartialCloseResult | None]:
        """Advance position by one closed M15 bar and evaluate time invalidation."""
        pos = pos.with_elapsed_bar(1)
        return self.evaluate_time_invalidation(pos)

    def evaluate_time_invalidation(
        self,
        pos: PositionState,
        elapsed_bars_m15: int | None = None,
        bar_closed: bool = False,
        current_utc: datetime | None = None,
    ) -> tuple[PositionState, PartialCloseResult | None]:
        """Evaluate Lapis 4 Time Invalidation and liquidate if expired (deferred during news guard)."""
        if not self._owns_position(pos):
            return pos, None
        if bar_closed:
            pos = pos.with_elapsed_bar(1)
        bars = pos.elapsed_bars_m15 if elapsed_bars_m15 is None else elapsed_bars_m15
        if self.is_time_invalidated(bars, max_bars=self.time_invalidation_bars):
            if self.is_in_news_exit_guard(current_utc):
                logger.warning(
                    "NEWS_EXIT_GUARD_DEFER action=TIME_INVALIDATION ticket=%s guard_minutes=%d",
                    pos.ticket,
                    self.news_exit_guard_minutes,
                )
                return pos, None
            logger.info(
                "Lapis 4 Time Invalidation triggered for ticket %s (%d bars M15). Liquidating position.",
                pos.ticket,
                bars,
            )
            close_res = self.bridge.close_partial_position(
                ticket=pos.ticket,
                position_identifier=pos.position_identifier,
                symbol=pos.symbol,
                direction=pos.direction,
                close_lot=pos.current_lot,
            )
            if close_res.success:
                pos = dataclasses.replace(pos, current_lot=0.0)
            return pos, close_res
        return pos, None

    def evaluate_intraday_flat_close(
        self,
        pos: PositionState,
        current_utc: datetime | None = None,
    ) -> tuple[PositionState, PartialCloseResult | None]:
        """Force-close position when IntradayFlatSchedule cutoff is active.

        NEVER deferred by ``is_in_news_exit_guard`` so intraday positions (e.g.
        NDX100) cannot leak past daily rollover or Friday early-close into the weekend.
        """
        if pos.current_lot <= 0.0 or not self.is_intraday_flat_due(current_utc):
            return pos, None
        if not self._owns_position(pos):
            return pos, None
        eval_utc = self._normalize_utc(current_utc)
        news_guard_active = self.is_in_news_exit_guard(eval_utc)
        logger.warning(
            "INTRADAY_FLAT_FORCE_CLOSE ticket=%s symbol=%s lot=%s utc=%s news_guard_bypassed=%s",
            pos.ticket,
            pos.symbol,
            pos.current_lot,
            eval_utc.isoformat(),
            news_guard_active,
        )
        close_res = self.bridge.close_partial_position(
            ticket=pos.ticket,
            position_identifier=pos.position_identifier,
            symbol=pos.symbol,
            direction=pos.direction,
            close_lot=pos.current_lot,
        )
        if close_res.success:
            pos = dataclasses.replace(pos, current_lot=0.0)
        return pos, close_res

    def evaluate_intraday_flat_only(
        self,
        current_utc: datetime | None = None,
    ) -> list[tuple[PositionState, PartialCloseResult]]:
        """Force-close all tracked positions if IntradayFlatSchedule cutoff is active.

        Does NOT increment ``elapsed_bars_m15`` and does NOT wait for M15 bar close.
        """
        if not self.is_intraday_flat_due(current_utc):
            return []
        results: list[tuple[PositionState, PartialCloseResult]] = []
        for pos in list(self.get_active_positions()):
            res_pos, close_res = self.evaluate_intraday_flat_close(
                pos, current_utc=current_utc
            )
            if close_res is None:
                continue
            if res_pos.current_lot <= 0.0:
                self.untrack_position(pos.ticket)
            else:
                self.track_position(res_pos)
            results.append((res_pos, close_res))
        return results

    def evaluate_trailing_and_scaleout(
        self,
        pos: PositionState,
        current_tick: Any,
        symbol_info: Any,
        now_mono: float | None = None,
        elapsed_bars_m15: int | None = None,
        bar_closed: bool = False,
        current_atr: float | None = None,
        current_utc: datetime | None = None,
    ) -> tuple[PositionState, ModifyResult | None, PartialCloseResult | None]:
        """Evaluate active position against intraday-flat cutoff, +1.0R threshold, stop guard, and trailing.

        Mandatory pre-rollover/weekend IntradayFlatSchedule force-close runs FIRST and is
        NEVER blocked by ``is_in_news_exit_guard``. Non-emergency client-side modifications
        (BE move, trailing stop, partial close, time-invalidation) remain deferred inside
        ±news_exit_guard_minutes of a known high-impact news event.
        """
        pos, flat_res = self.evaluate_intraday_flat_close(pos, current_utc=current_utc)
        if flat_res is not None:
            return pos, None, flat_res

        if not self._owns_position(pos):
            return pos, None, None

        pos, time_inv_res = self.evaluate_time_invalidation(
            pos,
            elapsed_bars_m15=elapsed_bars_m15,
            bar_closed=bar_closed,
            current_utc=current_utc,
        )
        if time_inv_res is not None:
            return pos, None, time_inv_res

        # BASELINE_4 fixed/no-TP modes rely on server-side SL/TP + MAX_HOLD or EOD flat only.
        if self.exit_mode in ("NO_TP_EOD_FLAT", "NO_TP_MH8", "FIXED_TP3_MH4", "FIXED"):
            return pos, None, None

        if self.is_in_news_exit_guard(current_utc):
            logger.warning(
                "NEWS_EXIT_GUARD_DEFER action=BE_TRAIL_PARTIAL ticket=%s guard_minutes=%d",
                pos.ticket,
                self.news_exit_guard_minutes,
            )
            return pos, None, None

        if current_tick is None or symbol_info is None:
            return pos, None, None

        now = time.monotonic() if now_mono is None else float(now_mono)

        if not pos.be_sl_modified:
            return self._evaluate_break_even_and_scaleout(
                pos, current_tick, symbol_info, now
            )

        if (
            self.exit_mode != "BE_TRAIL_1_5"
            and not pos.partial_closed
            and pos.current_lot > self.min_lot
        ):
            pos, close_res = self._execute_partial_close(pos)
            return pos, None, close_res

        pos, mod_res = self._evaluate_trailing_stop(
            pos, current_tick, symbol_info, now, current_atr=current_atr
        )
        return pos, mod_res, None

    @staticmethod
    def is_time_invalidated(
        elapsed_bars_m15: int,
        current_r: float = 0.0,
        max_bars: int = 8,
    ) -> bool:
        """Lapis 4 Time Invalidation: force close after max_bars (<=0 disables for H4 swing)."""
        del current_r
        if max_bars <= 0:
            return False
        return elapsed_bars_m15 >= max_bars

    def is_position_time_invalidated(
        self, pos: PositionState, current_r: float = 0.0
    ) -> bool:
        """Evaluate instance-configured time invalidation horizon for a tracked position."""
        return self.is_time_invalidated(
            pos.elapsed_bars_m15,
            current_r=current_r,
            max_bars=self.time_invalidation_bars,
        )

    @staticmethod
    def is_rollover_window(dt_utc: datetime) -> bool:
        """Lapis 5 Pre-Rollover Force Close: DST-aware 15 mins before daily break."""
        from engine.risk_gate.liquidity import RolloverFilter

        return RolloverFilter.is_in_rollover_buffer(dt_utc)

    @staticmethod
    def is_regime_invalidated(direction: OrderDirection, current_regime: str) -> bool:
        """Lapis 5 Regime Invalidation: emergency exit if H4 macro trend flips contrary."""
        norm = str(current_regime).strip().upper()
        if direction == "BUY" and norm in ("BEARISH_TRENDING", "TRENDING_BEARISH"):
            return True
        return bool(
            direction == "SELL" and norm in ("BULLISH_TRENDING", "TRENDING_BULLISH")
        )
