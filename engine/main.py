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
from decimal import Decimal
from pathlib import Path
from typing import Any

from engine.execution.broker_bridge import ExnessBrokerBridge
from engine.execution.emergency_handler import EmergencyHandler
from engine.ingestion.python.exness_client import ExnessClient
from engine.monitoring.reporter import DailyMetricsReporter
from engine.risk_gate.universal_sizer import LedgerSnapshot
from engine.runtime.bootstrap import build_runtime_bundle
from engine.runtime.dashboard import PremiumCopyTradePublisher
from engine.runtime.instrument_registry import resolve_instrument_binding
from engine.security.acl import lock_application_storage
from engine.security.dpapi import (
    DEFAULT_SECRETS_PATH,
    load_trading_secrets_with_source,
)
from engine.security.log_sanitizer import LogSanitizer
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
        day_open_equity_usd
        if day_open_equity_usd is not None
        else equity - daily_pnl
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
        account_info = mt5.account_info() if mt5 is not None and hasattr(mt5, "account_info") else None
        positions = (
            list(mt5.positions_get() or [])
            if mt5 is not None and hasattr(mt5, "positions_get")
            else []
        )
        state = db_manager.get_system_state()
        daily_pnl = Decimal(str(state.daily_pnl_usd)) if state is not None else Decimal(0)
        return build_ledger_snapshot(
            account_info,
            positions,
            trades_today=int(state.trades_today_count) if state is not None else 0,
            realized_loss_usd_today=max(Decimal(0), -daily_pnl),
        )

    return _provider


async def run_trading_loop(
    exness: ExnessClient,
    bot: TelegramControlBot | None,
    stop_event: asyncio.Event,
    store: InMemoryEphemeralStore | None = None,
) -> None:
    """Telegram polling loop — runs concurrently with RuntimeService."""
    logger.info("AETERNA Quant Telegram polling loop active.")

    while not stop_event.is_set():
        try:
            if store is not None:
                store.sweep_expired()

            # 1. Poll Telegram updates if bot is configured
            if bot is not None:
                updates = await bot.poll_once(timeout=1, limit=10)
                for update in updates:
                    bot.dispatch_update(update)

            # 2. Check MT5 connection health
            if not exness.connected:
                logger.warning("MT5 connection offline, attempting reconnect...")
                exness.connect()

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

    # 2. Resolve instrument binding from config/env, then initialize MT5 Client
    try:
        instrument_binding = resolve_instrument_binding()
    except ValueError as exc:
        logger.error("Instrument resolution failed (NO_ENTRY): %s", exc)
        return 1

    instrument_context = instrument_binding.context
    logger.info(
        "INSTRUMENT_BINDING instrument_id=%s venue_symbol=%s strategy_id=%s runtime_ready=%s",
        instrument_context.instrument_id,
        instrument_context.venue_symbol,
        instrument_context.strategy_id,
        instrument_binding.runtime_ready,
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

    logger.info("Attempting connection to MetaTrader 5 terminal...")
    if not exness.connect():
        logger.warning(
            "Could not connect to live MT5 terminal directly (ensure MT5 is running). Operating in standby mode."
        )

    # 3. Lock storage ACLs, initialize DB + PID file, and setup Telegram Bot Control Panel
    try:
        lock_application_storage()
    except OSError as exc:
        logger.warning("Failed to apply storage ACL lock: %s", exc)

    db_manager = DatabaseManager("data/trading.db")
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
            logger.info("Telegram polling disabled for secondary worker (AETERNA_TELEGRAM_POLLING=false)")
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
    else:
        logger.info("MODE=SIGNAL_ONLY LIVE_ORDER=DISABLED")

    # 6. Build RuntimeBundle — only if MT5 is connected
    calendar_snapshot_path = resolve_calendar_snapshot_path()
    runtime_bundle = None
    if control_bot is not None and tg_admin_id:
        if exness.connected:
            premium_pub = (
                PremiumCopyTradePublisher(
                    client=control_bot,
                    premium_chat_id=premium_chat_id,
                    copytrade_enabled=copytrade_enabled,
                )
                if copytrade_enabled and premium_chat_id > 0
                else None
            )
            runtime_bundle = build_runtime_bundle(
                exness_client=exness,
                control_bot=control_bot,
                admin_chat_id=tg_admin_id,
                calendar_snapshot_path=calendar_snapshot_path,
                strategy_evaluator=instrument_binding.evaluator_factory(),
                instrument=instrument_context,
                execution_enabled=execution_enabled,
                premium_publisher=premium_pub,
                ledger_provider=make_ledger_provider(exness, db_manager),
            )
            logger.info(
                "RuntimeBundle built for symbol=%s",
                instrument_context.venue_symbol,
            )
        else:
            logger.warning(
                "RUNTIME_STANDBY=MT5_OFFLINE — RuntimeService not started. "
                "Telegram Control Panel remains active."
            )

    try:
        if runtime_bundle is not None:
            # 7. Run RuntimeService (+ Telegram polling on primary worker) concurrently
            async with asyncio.TaskGroup() as tg:
                tg.create_task(
                    runtime_bundle.runtime.run_forever(stop_event),
                    name="runtime-service",
                )
                if telegram_polling_enabled:
                    tg.create_task(
                        run_trading_loop(exness, control_bot, stop_event, store=store),
                        name="telegram-polling",
                    )
        else:
            await run_trading_loop(exness, control_bot, stop_event, store=store)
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
