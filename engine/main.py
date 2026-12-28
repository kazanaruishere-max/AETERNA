"""AETERNA Quant Engine — Production Runtime Entrypoint.

Module: engine.main
Responsibility: Bootstraps the live operational loop:
1. Validates DPAPI encrypted secrets and loads trading credentials.
2. Initializes MetaTrader 5 broker connection via ExnessClient.
3. Launches Telegram Bot Control Panel (/menu) in async task.
4. Builds RuntimeBundle via build_runtime_bundle (signal-only, no live orders).
5. Runs RuntimeService.run_forever and Telegram polling concurrently.
6. Implements clean SIGINT / SIGTERM graceful shutdown.
Owner: aeterna-architect
Tier: Tier A
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from engine.execution.broker_bridge import ExnessBrokerBridge
from engine.execution.emergency_handler import EmergencyHandler
from engine.execution.pipeline import (
    build_baseline4_execution_pipeline,
    build_calibrated_execution_pipeline,
)
from engine.execution.position_manager import PositionManager
from engine.ingestion.python.exness_client import (
    TIMEFRAME_MAP,
    ExnessClient,
    ExnessIngestionError,
)
from engine.models import CandleRecord
from engine.monitoring.reporter import DailyMetricsReporter
from engine.risk_gate.universal_sizer import LedgerSnapshot
from engine.runtime.bootstrap import RuntimeBundle, build_runtime_bundle
from engine.runtime.dashboard import PremiumCopyTradePublisher
from engine.runtime.instrument_registry import (
    BASELINE4_SLEEVE_IDS,
    INSTRUMENT_ENV_VAR,
    InstrumentRuntimeBinding,
    resolve_baseline4_bindings,
    resolve_baseline4_sleeve_binding,
    resolve_instrument_binding,
    resolve_instrument_id,
)
from engine.security.acl import lock_application_storage
from engine.security.dpapi import (
    DEFAULT_SECRETS_PATH,
    load_trading_secrets_with_source,
)
from engine.security.log_sanitizer import LogSanitizer
from engine.shared.cost_model import load_cost_model, resolve_cost_config_path
from engine.shared.db.database import DatabaseManager
from engine.telegram_bot.auth import (
    InMemoryEphemeralStore,
    TelegramAdminAuthenticator,
    TelegramNonceManager,
    TelegramTwoStepController,
)
from engine.telegram_bot.client import TelegramControlBot

# Configure structured, sanitized logging
logger = logging.getLogger("aeterna")


def setup_runtime_logging() -> None:
    """Configure console and file logging with the fast-path LogSanitizer."""
    log_dir = Path("logs")
    log_dir.mkdir(parents=True, exist_ok=True)

    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(logging.INFO)
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    handler.addFilter(LogSanitizer())

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(handler)


DEFAULT_CALENDAR_SNAPSHOT_PATH = "data/calendar_snapshot.json"
DEFAULT_FOUR_SLEEVE_IDS: tuple[str, ...] = ("XAUUSD", "NAS100", "BTCUSD", "USDJPY")
INSTRUMENTS_ENV_VAR = "AETERNA_INSTRUMENT_IDS"
DEFAULT_DB_PATH = "data/trading.db"
DB_PATH_ENV_VAR = "AETERNA_DB_PATH"


def resolve_db_path(env_vars: Mapping[str, str] | None = None) -> str:
    """Resolve isolated SQLite DB path from AETERNA_DB_PATH or default data/trading.db."""
    raw = (
        env_vars.get(DB_PATH_ENV_VAR)
        if env_vars is not None
        else os.getenv(DB_PATH_ENV_VAR)
    )
    if raw is not None and raw.strip():
        return raw.strip()
    return DEFAULT_DB_PATH


def resolve_instrument_ids(
    env_vars: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Resolve one or more instrument IDs from env (supports ALL / 4SLEEVE / CSV)."""
    raw_multi = (
        env_vars.get(INSTRUMENTS_ENV_VAR)
        if env_vars is not None
        else os.getenv(INSTRUMENTS_ENV_VAR)
    )
    if raw_multi is not None and raw_multi.strip():
        token = raw_multi.strip()
        if token.upper() in ("BASELINE_4", "BASELINE4"):
            return BASELINE4_SLEEVE_IDS
        if token.upper() in ("ALL", "4SLEEVE", "FOUR_SLEEVE"):
            return DEFAULT_FOUR_SLEEVE_IDS
        parts = [p.strip() for p in token.split(",")]
        cleaned = tuple(dict.fromkeys(p for p in parts if p))
        if not cleaned:
            raise ValueError(f"{INSTRUMENTS_ENV_VAR} must contain valid instrument IDs")
        return cleaned
    raw_single = (
        env_vars.get(INSTRUMENT_ENV_VAR)
        if env_vars is not None
        else os.getenv(INSTRUMENT_ENV_VAR)
    )
    if raw_single is not None and raw_single.strip():
        return (raw_single.strip(),)
    return (resolve_instrument_id(env_vars=env_vars),)


def _resolve_price_digits_from_tick(tick_size: float) -> int:
    """Derive decimal price precision from instrument tick_size."""
    exp = Decimal(str(tick_size)).normalize().as_tuple().exponent
    return -exp if isinstance(exp, int) and exp < 0 else 0


class _InstrumentClientView:
    """Per-symbol view sharing one connected MT5 terminal session and RLock."""

    def __init__(self, base_client: ExnessClient, symbol: str) -> None:
        self._base = base_client
        self.symbol = symbol

    @property
    def lock(self) -> Any:
        return self._base.lock

    @property
    def mt5(self) -> Any:
        return getattr(self._base, "mt5", None)

    @property
    def connected(self) -> bool:
        return bool(self._base.connected)

    def connect(self) -> bool:
        return bool(self._base.connect())

    def disconnect(self) -> None:
        return None

    def fetch_recent_candles(self, timeframe: str, count: int) -> list[CandleRecord]:
        """Fetch recent OHLCV bars for this sleeve's exact venue symbol."""
        mt5 = self.mt5
        with self.lock:
            if not self.connected or mt5 is None:
                raise ExnessIngestionError("MT5 terminal is not connected.")
            tf_attr = TIMEFRAME_MAP.get(timeframe)  # type: ignore[arg-type]
            if tf_attr is None:
                raise ValueError(f"Unsupported timeframe: {timeframe!r}")
            tf_val = getattr(mt5, tf_attr, None)
            if tf_val is None:
                raise ExnessIngestionError(f"MT5 missing attribute {tf_attr}")
            rates = mt5.copy_rates_from_pos(self.symbol, tf_val, 0, count)
            if rates is None:
                raise ExnessIngestionError(
                    f"copy_rates_from_pos returned None for {self.symbol} {timeframe}"
                )
        out: list[CandleRecord] = []
        for bar in rates:
            ts_str = datetime.fromtimestamp(int(bar["time"]), tz=UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            out.append(
                CandleRecord(
                    pair=self.symbol,
                    timeframe=timeframe,  # type: ignore[arg-type]
                    timestamp_utc=ts_str,
                    source="exness_mt5",
                    open=float(bar["open"]),
                    high=float(bar["high"]),
                    low=float(bar["low"]),
                    close=float(bar["close"]),
                    tick_volume=int(bar["tick_volume"]),
                )
            )
        return out

    def get_current_spread_pips(self, pip_size: float = 0.1) -> float:
        """Fetch live bid/ask spread in pips for this sleeve's exact venue symbol."""
        if pip_size <= 0.0:
            raise ValueError(f"pip_size must be positive, got {pip_size}")
        mt5 = self.mt5
        with self.lock:
            if not self.connected or mt5 is None:
                raise ExnessIngestionError("MT5 terminal is not connected.")
            tick = mt5.symbol_info_tick(self.symbol)
            if tick is None:
                raise ExnessIngestionError(f"Failed to fetch tick for {self.symbol}")
            return round(float(tick.ask - tick.bid) / pip_size, 2)


def _build_position_manager_and_pipeline(
    *,
    binding: InstrumentRuntimeBinding,
    sleeve_client: Any,
    db_manager: DatabaseManager,
    execution_enabled: bool,
    cost_config_path: Path,
    allocation_profile: str | None = None,
) -> tuple[PositionManager, Any]:
    """Construct isolated PositionManager + calibrated ExecutionPipeline for one sleeve."""
    ctx = binding.context
    cost_model = load_cost_model(ctx.instrument_id, config_path=cost_config_path)
    exit_mode, trail_atr_mult, max_hold_m15 = (
        PositionManager.resolve_exit_profile_from_config(
            cost_model.symbol, config_path=cost_config_path
        )
    )
    flat_sched = cost_model.execution_profile.intraday_flat
    bridge = ExnessBrokerBridge(client=sleeve_client)
    pm = PositionManager(
        bridge=bridge,
        price_digits=_resolve_price_digits_from_tick(cost_model.tick_size),
        min_lot=ctx.min_lot,
        lot_step=ctx.lot_step,
        pip_size=ctx.pip_size,
        time_invalidation_bars=max_hold_m15,
        exit_mode=exit_mode,
        trail_atr_mult=trail_atr_mult,
        intraday_flat_schedule=flat_sched,
        db_manager=db_manager,
    )
    pipeline = build_calibrated_execution_pipeline(
        ctx.instrument_id,
        bridge=bridge,
        position_manager=pm,
        db_manager=db_manager,
        execution_enabled=execution_enabled,
        cost_config_path=cost_config_path,
        intraday_flat_schedule=flat_sched,
        use_live_symbol_info=True,
        allocation_profile=allocation_profile,
    )
    return pm, pipeline


def build_baseline4_bundles(
    *,
    base_exness_client: ExnessClient,
    control_bot: TelegramControlBot,
    admin_chat_id: int,
    db_manager: DatabaseManager,
    calendar_snapshot_path: str | None,
    server_name: str | None,
    execution_enabled: bool = False,
    risk_profile_name: str | None = None,
    premium_publisher: PremiumCopyTradePublisher | None = None,
    cost_config_path: Path | str | None = None,
    db_path: str = "data/trading.db",
    telemetry_dir: Path | str | None = None,
) -> list[RuntimeBundle]:
    """Build isolated BASELINE_4 RuntimeBundles with Kronos bypassed and fail-closed guards."""
    from engine.execution.trial_telemetry import (
        DEFAULT_TELEMETRY_DIR,
        TrialTelemetryWriter,
    )
    from engine.shared.cost_model import (
        load_baseline4_sleeve_spec,
        load_cost_model,
        load_risk_profile,
        validate_server_guard,
    )

    effective_cost_path = resolve_cost_config_path(cost_config_path)
    # Fail-closed unconditionally: reject anything outside FundingPips-Trial.
    validate_server_guard(server_name, config_path=effective_cost_path)
    risk_profile = load_risk_profile(risk_profile_name, config_path=effective_cost_path)
    telemetry_writer = TrialTelemetryWriter(
        risk_profile=risk_profile.name,
        output_dir=telemetry_dir
        if telemetry_dir is not None
        else DEFAULT_TELEMETRY_DIR,
    )
    bindings = resolve_baseline4_bindings(cost_config_path=effective_cost_path)
    ledger_provider = make_ledger_provider(base_exness_client, db_manager)
    bundles: list[RuntimeBundle] = []

    for binding in bindings:
        if binding.sleeve_id is None or binding.magic_number is None:
            raise ValueError(f"Invalid BASELINE_4 binding: {binding.binding_note}")
        spec = load_baseline4_sleeve_spec(
            binding.sleeve_id, config_path=effective_cost_path
        )
        cost_model = load_cost_model(
            spec.instrument_id, config_path=effective_cost_path
        )
        venue_sym = binding.context.venue_symbol
        mt5 = getattr(base_exness_client, "mt5", None)
        if mt5 is not None and hasattr(mt5, "symbol_select"):
            lock = getattr(base_exness_client, "lock", None)
            if lock is not None:
                with lock:
                    selected = mt5.symbol_select(venue_sym, True)
            else:
                selected = mt5.symbol_select(venue_sym, True)
            if selected is False:
                raise ValueError(
                    f"MT5 symbol_select failed for {venue_sym!r} ({binding.sleeve_id}) — fail-closed"
                )
        sleeve_client: Any = _InstrumentClientView(base_exness_client, venue_sym)
        bridge = ExnessBrokerBridge(client=sleeve_client)
        pm = PositionManager(
            bridge=bridge,
            price_digits=_resolve_price_digits_from_tick(cost_model.tick_size),
            min_lot=binding.context.min_lot,
            lot_step=binding.context.lot_step,
            pip_size=binding.context.pip_size,
            time_invalidation_bars=cost_model.execution_profile.time_invalidation_bars,
            exit_mode=spec.exit_policy,
            trail_atr_mult=cost_model.execution_profile.trail_atr_mult,
            intraday_flat_schedule=spec.intraday_flat,
            magic_number=binding.magic_number,
            db_manager=db_manager,
            symbol=venue_sym,
        )
        pipeline = build_baseline4_execution_pipeline(
            binding.sleeve_id,
            bridge=bridge,
            position_manager=pm,
            db_manager=db_manager,
            execution_enabled=execution_enabled,
            risk_profile_name=risk_profile.name,
            cost_config_path=effective_cost_path,
            telemetry_writer=telemetry_writer,
            server_name=server_name,
            use_live_symbol_info=True,
        )
        bundle = build_runtime_bundle(
            exness_client=sleeve_client,
            control_bot=control_bot,
            admin_chat_id=admin_chat_id,
            db_path=db_path,
            calendar_snapshot_path=calendar_snapshot_path,
            strategy_evaluator=binding.evaluator_factory(),
            instrument=binding.context,
            position_manager=pm,
            execution_enabled=execution_enabled,
            execution_pipeline=pipeline,
            premium_publisher=premium_publisher,
            ledger_provider=ledger_provider,
            cost_config_path=effective_cost_path,
            primary_timeframe=binding.primary_timeframe,
            dedup_timeframe=binding.dedup_timeframe,
            allow_no_tp=binding.allow_no_tp,
            bypass_kronos=True,
        )
        bundles.append(bundle)
    return bundles


def build_multi_instrument_bundles(
    *,
    instrument_ids: tuple[str, ...],
    base_exness_client: ExnessClient,
    control_bot: TelegramControlBot,
    admin_chat_id: int,
    db_manager: DatabaseManager,
    calendar_snapshot_path: str | None,
    execution_enabled: bool = False,
    premium_publisher: PremiumCopyTradePublisher | None = None,
    cost_config_path: Path | str | None = None,
    db_path: str = "data/trading.db",
    allocation_profile: str | None = None,
) -> list[RuntimeBundle]:
    """Build isolated RuntimeBundles with active ExecutionPipeline for every sleeve."""
    effective_cost_path = resolve_cost_config_path(cost_config_path)
    ledger_provider = make_ledger_provider(base_exness_client, db_manager)
    bundles: list[RuntimeBundle] = []

    for inst_id in instrument_ids:
        binding = resolve_instrument_binding(
            inst_id, cost_config_path=effective_cost_path
        )
        if not binding.runtime_ready:
            raise ValueError(
                f"Instrument {inst_id!r} is fail-closed (runtime_ready=False)"
            )
        venue_sym = binding.context.venue_symbol
        mt5 = getattr(base_exness_client, "mt5", None)
        if mt5 is not None and hasattr(mt5, "symbol_select"):
            lock = getattr(base_exness_client, "lock", None)
            if lock is not None:
                with lock:
                    selected = mt5.symbol_select(venue_sym, True)
            else:
                selected = mt5.symbol_select(venue_sym, True)
            if selected is False:
                raise ValueError(
                    f"MT5 symbol_select failed for {venue_sym!r} ({inst_id}) — fail-closed"
                )
        sleeve_client: Any = (
            base_exness_client
            if len(instrument_ids) == 1
            else _InstrumentClientView(base_exness_client, venue_sym)
        )
        pm, pipeline = _build_position_manager_and_pipeline(
            binding=binding,
            sleeve_client=sleeve_client,
            db_manager=db_manager,
            execution_enabled=execution_enabled,
            cost_config_path=effective_cost_path,
            allocation_profile=allocation_profile,
        )
        bundle = build_runtime_bundle(
            exness_client=sleeve_client,
            control_bot=control_bot,
            admin_chat_id=admin_chat_id,
            db_path=db_path,
            calendar_snapshot_path=calendar_snapshot_path,
            strategy_evaluator=binding.evaluator_factory(),
            instrument=binding.context,
            position_manager=pm,
            execution_enabled=execution_enabled,
            execution_pipeline=pipeline,
            premium_publisher=premium_publisher,
            ledger_provider=ledger_provider,
            cost_config_path=effective_cost_path,
            primary_timeframe=binding.primary_timeframe,
            dedup_timeframe=binding.dedup_timeframe,
        )
        bundles.append(bundle)
    return bundles


def resolve_calendar_snapshot_path(
    env_vars: dict[str, str] | None = None,
) -> str:
    """Resolve economic calendar snapshot path from environment variable with fallback.

    Args:
        env_vars: Optional dictionary for testing; defaults to os.environ.

    Returns:
        str: Absolute or relative path to the calendar snapshot JSON file.
    """
    if env_vars is not None:
        raw = env_vars.get("CALENDAR_SNAPSHOT_PATH")
    else:
        raw = os.getenv("CALENDAR_SNAPSHOT_PATH")
    if raw is not None and raw.strip():
        return raw.strip()
    return DEFAULT_CALENDAR_SNAPSHOT_PATH


def build_ledger_snapshot(
    account_info: Any,
    open_positions: list[Any],
    *,
    trades_today: int = 0,
    realized_loss_usd_today: Decimal = Decimal(0),
    unrealized_loss_usd: Decimal = Decimal(0),
    day_open_equity_usd: Decimal | None = None,
) -> LedgerSnapshot:
    """Build a fail-closed risk ledger from live MT5 account state.

    Positions are counted account-wide (all symbols), matching the absolute
    ``max_concurrent_positions = 1`` invariant shared by every worker.

    ``day_open_equity_usd`` is derived as ``equity - daily_pnl`` when not given;
    ``drawdown_pct`` is expressed as a ``0.0-1.0`` ratio (matching
    ``AdapterContract.max_drawdown_pct = Decimal("0.10")``) and is a conservative
    intraday proxy only - the authoritative peak-equity killswitch lives in the
    Go watchdog, since ``system_state`` does not persist peak equity.
    """
    if account_info is None:
        return LedgerSnapshot(equity_usd=None, day_open_equity_usd=None)
    equity = Decimal(str(getattr(account_info, "equity", 0.0) or 0.0))
    if equity <= Decimal(0):
        # Zero fake equity: the sizer must reject this ledger (`ledger_invalid`).
        return LedgerSnapshot(equity_usd=None, day_open_equity_usd=None)
    daily_pnl = Decimal(str(getattr(account_info, "profit", 0.0) or 0.0))
    day_open = (
        day_open_equity_usd if day_open_equity_usd is not None else equity - daily_pnl
    )
    drawdown_pct = (
        max(Decimal(0), (day_open - equity) / day_open)
        if day_open > Decimal(0)
        else Decimal(0)
    )
    return LedgerSnapshot(
        equity_usd=equity,
        day_open_equity_usd=day_open,
        realized_loss_usd_today=realized_loss_usd_today,
        unrealized_loss_usd=unrealized_loss_usd,
        active_positions=len(open_positions),
        trades_today=trades_today,
        drawdown_pct=drawdown_pct,
    )


def make_ledger_provider(
    exness: ExnessClient,
    db_manager: DatabaseManager,
) -> Any:
    """Return a callable producing a live ``LedgerSnapshot`` for the execution pipeline."""

    def _provider() -> LedgerSnapshot:
        mt5 = getattr(exness, "mt5", None)
        account_info = (
            mt5.account_info()
            if mt5 is not None and hasattr(mt5, "account_info")
            else None
        )
        positions = (
            list(mt5.positions_get() or [])
            if mt5 is not None and hasattr(mt5, "positions_get")
            else []
        )
        state = db_manager.get_system_state()
        daily_pnl = (
            Decimal(str(state.daily_pnl_usd)) if state is not None else Decimal(0)
        )
        return build_ledger_snapshot(
            account_info,
            positions,
            trades_today=int(state.trades_today_count) if state is not None else 0,
            realized_loss_usd_today=max(Decimal(0), -daily_pnl),
        )

    return _provider


def _send_telegram_alert(
    bot: TelegramControlBot | None,
    admin_chat_id: int,
    text: str,
) -> bool:
    """Send operational alert to admin Telegram chat without swallowing failures."""
    if bot is None or admin_chat_id <= 0:
        return False
    try:
        ok = bool(
            bot.send(
                {
                    "method": "sendMessage",
                    "chat_id": admin_chat_id,
                    "text": text,
                }
            )
        )
        if not ok:
            logger.warning("Telegram alert delivery returned False: %s", text)
        return ok
    except Exception as exc:  # noqa: BLE001
        logger.warning("Telegram alert delivery failed: %s", exc)
        return False


def _reselect_active_symbols(
    exness: ExnessClient, active_symbols: tuple[str, ...]
) -> dict[str, bool]:
    """Re-select every active sleeve venue symbol after MT5 connect/reconnect."""
    if not active_symbols:
        return {}
    if hasattr(exness, "ensure_symbols_selected"):
        return exness.ensure_symbols_selected(active_symbols)
    results: dict[str, bool] = {}
    mt5 = getattr(exness, "mt5", None)
    if mt5 is None or not hasattr(mt5, "symbol_select"):
        logger.warning("MT5 missing symbol_select during reconnect re-selection.")
        return {sym: False for sym in active_symbols}
    lock = getattr(exness, "lock", None)
    for sym in active_symbols:
        try:
            if lock is not None:
                with lock:
                    ok = bool(mt5.symbol_select(sym, True))
            else:
                ok = bool(mt5.symbol_select(sym, True))
        except Exception as exc:  # noqa: BLE001
            logger.error("mt5.symbol_select(%r, True) failed: %s", sym, exc)
            ok = False
        if not ok:
            logger.error(
                "mt5.symbol_select(%r, True) returned False after reconnect.", sym
            )
        results[sym] = ok
    return results


async def connect_with_backoff(
    exness: ExnessClient,
    *,
    stop_event: asyncio.Event,
    bot: TelegramControlBot | None = None,
    admin_chat_id: int = 0,
    active_symbols: tuple[str, ...] = (),
    base_delay: float = 2.0,
    max_delay: float = 60.0,
    max_attempts: int | None = None,
    sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> bool:
    """Retry MT5 connection at boot using capped exponential backoff and Telegram alerts."""
    attempt = 0
    alerted_disconnect = False
    while not stop_event.is_set():
        if max_attempts is not None and attempt >= max_attempts:
            return False
        if exness.connect():
            if active_symbols:
                _reselect_active_symbols(exness, active_symbols)
            if alerted_disconnect:
                logger.info(
                    "MT5 reconnected successfully after %d attempt(s).", attempt + 1
                )
                _send_telegram_alert(
                    bot,
                    admin_chat_id,
                    f"[AETERNA MT5 RECONNECTED] Connected after {attempt + 1} attempt(s). "
                    f"Symbols re-selected: {','.join(active_symbols) or exness.symbol}",
                )
            return True

        delay = ExnessClient.compute_backoff_delay(
            attempt, base_seconds=base_delay, max_seconds=max_delay
        )
        if not alerted_disconnect:
            alerted_disconnect = True
            logger.warning(
                "MT5 offline at startup (attempt=%d). Retrying in %.1fs with exponential backoff...",
                attempt + 1,
                delay,
            )
            _send_telegram_alert(
                bot,
                admin_chat_id,
                f"[AETERNA MT5 DISCONNECTED] Terminal offline at startup. "
                f"Retrying with exponential backoff (next in {delay:.0f}s).",
            )
        else:
            logger.warning(
                "MT5 still offline (attempt=%d). Retrying in %.1fs...",
                attempt + 1,
                delay,
            )

        attempt += 1
        if max_attempts is not None and attempt >= max_attempts:
            return False
        try:
            await sleep_fn(delay)
        except asyncio.CancelledError:
            return False
    return False


async def run_trading_loop(
    exness: ExnessClient,
    bot: TelegramControlBot | None,
    stop_event: asyncio.Event,
    store: InMemoryEphemeralStore | None = None,
    *,
    admin_chat_id: int = 0,
    active_symbols: tuple[str, ...] = (),
    on_reconnect: Callable[[], Awaitable[None] | None] | None = None,
    backoff_base_seconds: float = 2.0,
    backoff_max_seconds: float = 60.0,
) -> None:
    """Telegram polling + MT5 reconnect loop with capped exponential backoff and alerts."""
    logger.info("AETERNA Quant Telegram polling loop active.")
    loop = asyncio.get_running_loop()
    reconnect_attempt = 0
    next_reconnect_mono = 0.0
    alerted_disconnect = False

    while not stop_event.is_set():
        try:
            if store is not None:
                store.sweep_expired()

            # 1. Poll Telegram updates if bot is configured
            if bot is not None:
                updates = await bot.poll_once(timeout=1, limit=10)
                for update in updates:
                    bot.dispatch_update(update)

            # 2. Check MT5 connection health with capped exponential backoff
            if not exness.connected:
                now_mono = loop.time()
                if not alerted_disconnect:
                    alerted_disconnect = True
                    _send_telegram_alert(
                        bot,
                        admin_chat_id,
                        "[AETERNA MT5 DISCONNECTED] Connection lost. "
                        "Starting reconnect loop with exponential backoff.",
                    )
                if now_mono >= next_reconnect_mono:
                    logger.warning(
                        "MT5 connection offline (attempt=%d), attempting reconnect...",
                        reconnect_attempt + 1,
                    )
                    if exness.connect():
                        if active_symbols:
                            _reselect_active_symbols(exness, active_symbols)
                        if on_reconnect is not None:
                            cb_res = on_reconnect()
                            if cb_res is not None:
                                await cb_res
                        logger.info(
                            "MT5 reconnected after %d attempt(s); symbols re-selected.",
                            reconnect_attempt + 1,
                        )
                        _send_telegram_alert(
                            bot,
                            admin_chat_id,
                            f"[AETERNA MT5 RECONNECTED] Restored after {reconnect_attempt + 1} attempt(s). "
                            f"Symbols re-selected: {','.join(active_symbols) or exness.symbol}",
                        )
                        reconnect_attempt = 0
                        next_reconnect_mono = 0.0
                        alerted_disconnect = False
                    else:
                        delay = ExnessClient.compute_backoff_delay(
                            reconnect_attempt,
                            base_seconds=backoff_base_seconds,
                            max_seconds=backoff_max_seconds,
                        )
                        reconnect_attempt += 1
                        next_reconnect_mono = now_mono + delay
                        logger.warning(
                            "MT5 reconnect failed (attempt=%d); next retry in %.1fs.",
                            reconnect_attempt,
                            delay,
                        )
            elif alerted_disconnect:
                alerted_disconnect = False
                reconnect_attempt = 0
                next_reconnect_mono = 0.0

            await asyncio.sleep(2.0)
        except asyncio.CancelledError:
            break
        except (RuntimeError, ValueError, OSError) as exc:
            logger.error("Error in trading loop: %s", exc)
            await asyncio.sleep(5.0)


async def main_async() -> int:
    """Async orchestrator setup."""
    setup_runtime_logging()
    print("=" * 80)
    print("AETERNA QUANT ENGINE — INITIALIZING LIVE RUNTIME")
    print("=" * 80)

    # 1. Verify and load credentials (.secrets.enc DPAPI or .env fallback)
    try:
        secrets, cred_source = load_trading_secrets_with_source(DEFAULT_SECRETS_PATH)
        logger.info("CREDENTIAL_SOURCE=%s", cred_source)
        logger.info("Loaded trading credentials into secure memory successfully")
    except FileNotFoundError as exc:
        logger.error(
            "Credentials missing: %s. You can create a .env file (see .env.example) or run: uv run python scripts/setup_secrets.py",
            exc,
        )
        return 1
    except (RuntimeError, ValueError, OSError) as exc:
        logger.error("Failed to load credentials: %s", exc)
        return 1

    # 2. Resolve instrument bindings from config/env, then initialize MT5 Client
    effective_cost_path = resolve_cost_config_path()
    try:
        instrument_ids = resolve_instrument_ids()
        is_baseline4_mode = (
            instrument_ids == BASELINE4_SLEEVE_IDS
            or os.getenv("AETERNA_RUNTIME_MODE", "").strip().upper() == "BASELINE_4"
        )
        instrument_bindings = (
            [
                resolve_baseline4_sleeve_binding(
                    sid, cost_config_path=effective_cost_path
                )
                for sid in BASELINE4_SLEEVE_IDS
            ]
            if is_baseline4_mode
            else [
                resolve_instrument_binding(
                    inst_id, cost_config_path=effective_cost_path
                )
                for inst_id in instrument_ids
            ]
        )
    except ValueError as exc:
        logger.error("Instrument resolution failed (NO_ENTRY): %s", exc)
        return 1

    primary_binding = instrument_bindings[0]
    instrument_context = primary_binding.context
    for binding in instrument_bindings:
        ctx = binding.context
        logger.info(
            "INSTRUMENT_BINDING instrument_id=%s venue_symbol=%s strategy_id=%s primary_tf=%s runtime_ready=%s",
            ctx.instrument_id,
            ctx.venue_symbol,
            ctx.strategy_id,
            binding.primary_timeframe,
            binding.runtime_ready,
        )
    mt5_login = int(secrets.get("mt5_login") or 0)
    mt5_pass = secrets.get("mt5_password")
    mt5_server = str(secrets.get("mt5_server") or "")

    exness = ExnessClient(
        login=mt5_login if mt5_login else None,
        password=mt5_pass if mt5_pass else None,
        server=mt5_server if mt5_server else None,
        symbol=instrument_context.venue_symbol,
    )

    active_venue_symbols = tuple(b.context.venue_symbol for b in instrument_bindings)
    logger.info("Attempting connection to MetaTrader 5 terminal...")
    if not exness.connect():
        logger.warning(
            "MT5 terminal not ready at startup; will retry with exponential backoff after Telegram init."
        )

    # 3. Lock storage ACLs, initialize DB + PID file, and setup Telegram Bot Control Panel
    try:
        lock_application_storage()
    except OSError as exc:
        logger.warning("Failed to apply storage ACL lock: %s", exc)

    db_path = resolve_db_path()
    logger.info("DB_PATH=%s", db_path)
    db_manager = DatabaseManager(db_path)
    db_manager.init_db()

    pid_file_env = os.getenv("AETERNA_PID_FILE", "").strip()
    pid_path = Path(pid_file_env) if pid_file_env else Path("data/python_engine.pid")
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")

    tg_token = secrets.get("telegram_bot_token")
    tg_admin_id = int(secrets.get("telegram_admin_id") or 0)
    control_bot: TelegramControlBot | None = None
    store: InMemoryEphemeralStore | None = None

    telegram_polling_enabled = os.getenv(
        "AETERNA_TELEGRAM_POLLING", "true"
    ).strip().lower() in ("1", "true", "yes")
    if tg_token and tg_admin_id:
        store = InMemoryEphemeralStore()
        auth = TelegramAdminAuthenticator(admin_id=tg_admin_id)
        nonce_mgr = TelegramNonceManager(store=store)
        two_step = TelegramTwoStepController(store=store)
        metrics = DailyMetricsReporter(db_manager=db_manager)
        bridge = ExnessBrokerBridge(client=exness)
        handler = EmergencyHandler(
            bridge=bridge,
            client=exness,
            db_manager=db_manager,
        )

        control_bot = TelegramControlBot(
            token=tg_token,
            authenticator=auth,
            nonce_manager=nonce_mgr,
            two_step=two_step,
            metrics_collector=metrics,
            emergency_handler=handler,
        )
        logger.info(
            "Telegram Control Panel initialized for Administrator ID: %d",
            tg_admin_id,
        )
        # Proactively push the initial Control Panel dashboard only from primary polling worker
        if telegram_polling_enabled:
            logger.info("Sending initial Control Panel dashboard to Admin Telegram...")
            if control_bot.send_initial_dashboard(tg_admin_id):
                logger.info(
                    "Control Panel dashboard delivered to Telegram admin successfully!"
                )
            else:
                logger.warning(
                    "Startup dashboard push failed; open the bot and send /menu. "
                    "Verify the bot token and that this Telegram account has started the bot."
                )
        else:
            logger.info(
                "Telegram polling disabled for secondary worker (AETERNA_TELEGRAM_POLLING=false)"
            )
    else:
        logger.warning(
            "Telegram credentials missing or invalid; Control Panel disabled. "
            "Check TELEGRAM_BOT_TOKEN and numeric TELEGRAM_ADMIN_USER_ID in .env."
        )

    # 4. Graceful Shutdown Handlers
    stop_event = asyncio.Event()

    # Note: On Windows, signal handlers are caught via KeyboardInterrupt in main()
    if sys.platform != "win32":
        loop = asyncio.get_running_loop()

        def signal_handler() -> None:
            logger.info("Shutdown signal received (SIGINT/SIGTERM). Stopping loop...")
            stop_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, signal_handler)

    # 5. Log operational mode — SIGNAL_ONLY by default unless explicit opt-in
    execution_enabled = os.getenv("AETERNA_EXECUTION_ENABLED", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    copytrade_enabled = os.getenv("AETERNA_COPYTRADE_ENABLED", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    premium_chat_id = int(os.getenv("AETERNA_PREMIUM_CHAT_ID", "0") or 0)
    if execution_enabled:
        logger.info("MODE=DEMO_EXECUTION LIVE_ORDER=OPT_IN")
        logger.info("EXECUTION_PIPELINE_MODE=LIVE_OPT_IN")
    else:
        logger.info("MODE=SIGNAL_ONLY LIVE_ORDER=DISABLED")
        logger.info("EXECUTION_PIPELINE_MODE=CANARY_DRY_RUN")

    # 6. Wait for MT5 connection with capped exponential backoff (no standby trap!)
    if not exness.connected:
        connected = await connect_with_backoff(
            exness,
            stop_event=stop_event,
            bot=control_bot,
            admin_chat_id=tg_admin_id,
            active_symbols=active_venue_symbols,
        )
        if not connected:
            logger.warning("Shutdown requested while waiting for MT5 connection.")
            stop_event.set()
            pid_path.unlink(missing_ok=True)
            return 0
    elif active_venue_symbols:
        _reselect_active_symbols(exness, active_venue_symbols)

    # 7. Build isolated RuntimeBundle(s) with ExecutionPipeline wired
    calendar_snapshot_path = resolve_calendar_snapshot_path()
    runtime_bundles: list[RuntimeBundle] = []
    if control_bot is not None and tg_admin_id:
        premium_pub = (
            PremiumCopyTradePublisher(
                client=control_bot,
                premium_chat_id=premium_chat_id,
                copytrade_enabled=copytrade_enabled,
            )
            if copytrade_enabled and premium_chat_id > 0
            else None
        )
        if is_baseline4_mode:
            runtime_bundles = build_baseline4_bundles(
                base_exness_client=exness,
                control_bot=control_bot,
                admin_chat_id=tg_admin_id,
                db_manager=db_manager,
                calendar_snapshot_path=calendar_snapshot_path,
                server_name=mt5_server,
                execution_enabled=execution_enabled,
                risk_profile_name=os.getenv("AETERNA_RISK_PROFILE", "").strip() or None,
                premium_publisher=premium_pub,
                cost_config_path=effective_cost_path,
                db_path=db_path,
            )
        elif len(instrument_bindings) == 1:
            alloc_prof = os.getenv("AETERNA_ALLOCATION_PROFILE", "").strip() or None
            pm, pipeline = _build_position_manager_and_pipeline(
                binding=primary_binding,
                sleeve_client=exness,
                db_manager=db_manager,
                execution_enabled=execution_enabled,
                cost_config_path=effective_cost_path,
                allocation_profile=alloc_prof,
            )
            runtime_bundles.append(
                build_runtime_bundle(
                    exness_client=exness,
                    control_bot=control_bot,
                    admin_chat_id=tg_admin_id,
                    db_path=db_path,
                    calendar_snapshot_path=calendar_snapshot_path,
                    strategy_evaluator=primary_binding.evaluator_factory(),
                    instrument=instrument_context,
                    position_manager=pm,
                    execution_enabled=execution_enabled,
                    execution_pipeline=pipeline,
                    premium_publisher=premium_pub,
                    ledger_provider=make_ledger_provider(exness, db_manager),
                    cost_config_path=effective_cost_path,
                    primary_timeframe=primary_binding.primary_timeframe,
                    dedup_timeframe=primary_binding.dedup_timeframe,
                )
            )
        else:
            runtime_bundles = build_multi_instrument_bundles(
                instrument_ids=instrument_ids,
                base_exness_client=exness,
                control_bot=control_bot,
                admin_chat_id=tg_admin_id,
                db_manager=db_manager,
                calendar_snapshot_path=calendar_snapshot_path,
                execution_enabled=execution_enabled,
                premium_publisher=premium_pub,
                cost_config_path=effective_cost_path,
                db_path=db_path,
                allocation_profile=os.getenv("AETERNA_ALLOCATION_PROFILE", "").strip()
                or None,
            )
        logger.info(
            "RuntimeBundles built count=%d symbols=%s",
            len(runtime_bundles),
            ",".join(active_venue_symbols),
        )

    async def _sync_all_bundles_on_reconnect() -> None:
        for b in runtime_bundles:
            if hasattr(b.runtime, "sync_open_positions_now"):
                await b.runtime.sync_open_positions_now()

    try:
        if runtime_bundles:
            # 8. Run all isolated sleeve RuntimeServices (+ Telegram polling on primary worker)
            async with asyncio.TaskGroup() as tg:
                for bundle in runtime_bundles:
                    sym_label = getattr(bundle, "instrument", None)
                    task_name = (
                        f"runtime-service-{sym_label.venue_symbol}"
                        if sym_label is not None
                        else "runtime-service"
                    )
                    tg.create_task(
                        bundle.runtime.run_forever(stop_event),
                        name=task_name,
                    )
                if telegram_polling_enabled:
                    tg.create_task(
                        run_trading_loop(
                            exness,
                            control_bot,
                            stop_event,
                            store=store,
                            admin_chat_id=tg_admin_id,
                            active_symbols=active_venue_symbols,
                            on_reconnect=_sync_all_bundles_on_reconnect,
                        ),
                        name="telegram-polling",
                    )
        else:
            await run_trading_loop(
                exness,
                control_bot,
                stop_event,
                store=store,
                admin_chat_id=tg_admin_id,
                active_symbols=active_venue_symbols,
                on_reconnect=_sync_all_bundles_on_reconnect,
            )
    finally:
        stop_event.set()
        pid_path.unlink(missing_ok=True)
        logger.info("Disconnecting MT5 terminal and cleaning resources...")
        exness.disconnect()
        logger.info("AETERNA Quant Engine shutdown complete.")

    return 0


def main() -> None:
    """Synchronous entry point."""
    try:
        code = asyncio.run(main_async())
        sys.exit(code)
    except KeyboardInterrupt:
        print("\n[INFO] AETERNA Quant Engine stopped by user.")
        sys.exit(0)


if __name__ == "__main__":
    main()
