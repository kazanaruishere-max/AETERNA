"""SQLite WAL Database Storage & IPC State Ledger.

Implements the official DDL schema with:
- Canonical DDL loaded directly from root db/schema.sql
- WAL mode, synchronous=NORMAL, busy_timeout=5000
- Foreign keys enforced on every connection
- CHECK constraints on enums and numerical ranges
- Auto-seeding of baseline model ('v1.0.0-rulebased') on first initialization
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from engine.models import (
    BarCursorRecord,
    BlockedSignalRecord,
    CandleRecord,
    CandleSource,
    ModelRegistryRecord,
    NewsTelemetryRecord,
    RecordOrigin,
    ReplayRunRecord,
    ReplayStatus,
    SignalObservationRecord,
    SystemStateRecord,
    Timeframe,
    TradeRecord,
)

CANONICAL_SCHEMA_PATH = Path(__file__).resolve().parents[3] / "db" / "schema.sql"


def format_trade_id(
    ticket: int,
    *,
    broker_server: str | None = None,
    account_login: int | None = None,
) -> str:
    """Build collision-free trade_id across brokers/accounts, preserving legacy MT5-<ticket>."""
    if broker_server and broker_server.strip() and account_login is not None:
        slug = re.sub(r"[^a-z0-9]+", "-", broker_server.strip().lower()).strip("-")
        if slug:
            return f"{slug}-{int(account_login)}-{int(ticket)}"
    return f"MT5-{int(ticket)}"


@dataclass(frozen=True)
class InstrumentStateRecord:
    """Per-instrument spread/session state; global risk stays in system_state."""

    instrument_id: str
    venue_id: str
    state: str
    current_spread: float
    spread_baseline: float
    spread_z_score: float
    last_updated_utc: str


BASELINE_MODEL_SEED = ModelRegistryRecord(
    model_version="v1.0.0-rulebased",
    training_date_utc="2026-10-30T00:00:00Z",
    data_range="historical-baseline",
    hyperparameters=json.dumps({"type": "rule_based_adx_atr", "lookback": 14}),
    backtest_metrics=json.dumps({"status": "baseline_uncalibrated"}),
    status="active",
    deployed_at_utc="2026-10-30T00:00:00Z",
)


def load_canonical_ddl(schema_path: str | Path | None = None) -> str:
    """Read the canonical DDL schema from db/schema.sql."""
    target_path = Path(schema_path) if schema_path else CANONICAL_SCHEMA_PATH
    if not target_path.exists():
        raise FileNotFoundError(f"Canonical schema file not found at: {target_path}")
    return target_path.read_text(encoding="utf-8")


class DatabaseManager:
    """Manages SQLite connections with WAL mode and repository operations."""

    def __init__(
        self,
        db_path: str | Path = "data/trading.db",
        schema_path: str | Path | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.schema_path = Path(schema_path) if schema_path else CANONICAL_SCHEMA_PATH
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def get_connection(self) -> Generator[sqlite3.Connection, None, None]:
        """Provide a connection with WAL mode and foreign keys enforced."""
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            check_same_thread=False,
            isolation_level=None,  # Autocommit mode for explicit transaction control
        )
        conn.row_factory = sqlite3.Row
        try:
            # Durable power-loss-safe PRAGMAs per-connection; WAL mode is set once in init_db().
            conn.execute("PRAGMA synchronous = FULL;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            conn.execute("PRAGMA foreign_keys = ON;")
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _migrate_schema(conn: sqlite3.Connection) -> None:
        """Idempotently migrate existing tables to include restart-gap replay columns/indexes."""
        # 1. signal_observations: origin DEFAULT 'LIVE', replay_id
        table_obs = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='signal_observations';"
        ).fetchone()
        if table_obs is not None:
            cols = {
                row["name"]
                for row in conn.execute(
                    "PRAGMA table_info(signal_observations);"
                ).fetchall()
            }
            if "origin" not in cols:
                conn.execute(
                    "ALTER TABLE signal_observations ADD COLUMN origin TEXT NOT NULL DEFAULT 'LIVE' CHECK (origin IN ('LIVE', 'REPLAY'));"
                )
            if "replay_id" not in cols:
                conn.execute(
                    "ALTER TABLE signal_observations ADD COLUMN replay_id TEXT;"
                )
            if "regime" not in cols:
                conn.execute("ALTER TABLE signal_observations ADD COLUMN regime TEXT;")

        # 2. blocked_signals: origin DEFAULT 'LIVE', replay_id, idx_blocked_signals_dedup
        table_blocked = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='blocked_signals';"
        ).fetchone()
        if table_blocked is not None:
            cols = {
                row["name"]
                for row in conn.execute(
                    "PRAGMA table_info(blocked_signals);"
                ).fetchall()
            }
            if "origin" not in cols:
                conn.execute(
                    "ALTER TABLE blocked_signals ADD COLUMN origin TEXT NOT NULL DEFAULT 'LIVE' CHECK (origin IN ('LIVE', 'REPLAY'));"
                )
            if "replay_id" not in cols:
                conn.execute("ALTER TABLE blocked_signals ADD COLUMN replay_id TEXT;")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_blocked_signals_dedup "
                "ON blocked_signals(pair, timestamp_utc, strategy_selected, reason_blocked, origin);"
            )

        # 3. bar_cursors: config_hash
        table_cursors = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bar_cursors';"
        ).fetchone()
        if table_cursors is not None:
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(bar_cursors);").fetchall()
            }
            if "config_hash" not in cols:
                conn.execute("ALTER TABLE bar_cursors ADD COLUMN config_hash TEXT;")

        # 4. trades: broker/account isolation columns
        table_trades = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trades';"
        ).fetchone()
        if table_trades is not None:
            t_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(trades);").fetchall()
            }
            for col_name, col_def in (
                ("account_login", "INTEGER"),
                ("broker_server", "TEXT"),
                ("trade_mode", "INTEGER"),
                ("initial_sl", "REAL"),
                ("partial_closed", "INTEGER NOT NULL DEFAULT 0"),
                ("magic_number", "INTEGER"),
            ):
                if col_name not in t_cols:
                    conn.execute(f"ALTER TABLE trades ADD COLUMN {col_name} {col_def};")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_trades_account "
                "ON trades(broker_server, account_login);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_trades_magic ON trades(magic_number);"
            )

        # 5. system_state: account isolation + persistent equity & wall-clock heartbeat
        table_state = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='system_state';"
        ).fetchone()
        if table_state is not None:
            s_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(system_state);").fetchall()
            }
            for col_name, col_def in (
                ("account_login", "INTEGER"),
                ("broker_server", "TEXT"),
                ("trade_mode", "INTEGER"),
                ("initial_balance_usd", "REAL"),
                ("peak_equity_usd", "REAL"),
                ("day_open_balance_usd", "REAL"),
                ("day_open_equity_usd", "REAL"),
                ("day_open_utc", "TEXT"),
                ("last_heartbeat_utc", "TEXT"),
            ):
                if col_name not in s_cols:
                    conn.execute(
                        f"ALTER TABLE system_state ADD COLUMN {col_name} {col_def};"
                    )

        # 6. market_candles: widen source CHECK to allow 'fundingpips_mt5'
        candles_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='market_candles';"
        ).fetchone()
        if candles_row is not None and "fundingpips_mt5" not in str(
            candles_row["sql"] or ""
        ):
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    CREATE TABLE market_candles_new (
                        pair TEXT NOT NULL DEFAULT 'XAUUSD',
                        timeframe TEXT NOT NULL CHECK (timeframe IN ('M1', 'M15', 'H1', 'H4')),
                        timestamp_utc TEXT NOT NULL,
                        source TEXT NOT NULL CHECK (source IN ('exness_mt5', 'oanda_v20', 'fundingpips_mt5')),
                        open REAL NOT NULL,
                        high REAL NOT NULL,
                        low REAL NOT NULL,
                        close REAL NOT NULL,
                        tick_volume INTEGER NOT NULL,
                        PRIMARY KEY (pair, timeframe, timestamp_utc, source)
                    );
                    """
                )
                conn.execute(
                    """
                    INSERT INTO market_candles_new (
                        pair, timeframe, timestamp_utc, source, open, high, low, close, tick_volume
                    )
                    SELECT pair, timeframe, timestamp_utc, source, open, high, low, close, tick_volume
                    FROM market_candles;
                    """
                )
                conn.execute("DROP TABLE market_candles;")
                conn.execute("ALTER TABLE market_candles_new RENAME TO market_candles;")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_candles_lookup "
                    "ON market_candles(pair, timeframe, source, timestamp_utc DESC);"
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        # 7. system_state: widen active_positions_count CHECK from IN (0, 1) to >= 0
        # for 4-sleeve portfolio concurrency (idempotent table rebuild).
        state_sql_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='system_state';"
        ).fetchone()
        if state_sql_row is not None and re.search(
            r"active_positions_count[^,]*in\s*\(\s*0\s*,\s*1\s*\)",
            str(state_sql_row["sql"] or ""),
            flags=re.IGNORECASE,
        ):
            conn.execute("PRAGMA foreign_keys = OFF;")
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    CREATE TABLE system_state_new (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        state TEXT NOT NULL CHECK (state IN ('NORMAL', 'PRE_NEWS_WATCH', 'PAUSED', 'RECOVERY_CHECK', 'MANUAL_OVERRIDE')),
                        current_spread REAL NOT NULL,
                        spread_baseline REAL NOT NULL,
                        spread_z_score REAL NOT NULL,
                        active_positions_count INTEGER NOT NULL CHECK (active_positions_count >= 0),
                        equity_usd REAL NOT NULL,
                        daily_pnl_usd REAL NOT NULL,
                        trades_today_count INTEGER NOT NULL CHECK (trades_today_count >= 0 AND trades_today_count <= 5),
                        last_news_event TEXT,
                        last_updated_utc TEXT NOT NULL,
                        account_login INTEGER,
                        broker_server TEXT,
                        trade_mode INTEGER,
                        initial_balance_usd REAL,
                        peak_equity_usd REAL,
                        day_open_balance_usd REAL,
                        day_open_equity_usd REAL,
                        day_open_utc TEXT,
                        last_heartbeat_utc TEXT
                    );
                    """
                )
                conn.execute(
                    """
                    INSERT INTO system_state_new (
                        id, state, current_spread, spread_baseline, spread_z_score,
                        active_positions_count, equity_usd, daily_pnl_usd, trades_today_count,
                        last_news_event, last_updated_utc, account_login, broker_server,
                        trade_mode, initial_balance_usd, peak_equity_usd, day_open_balance_usd,
                        day_open_equity_usd, day_open_utc, last_heartbeat_utc
                    )
                    SELECT
                        id, state, current_spread, spread_baseline, spread_z_score,
                        active_positions_count, equity_usd, daily_pnl_usd, trades_today_count,
                        last_news_event, last_updated_utc, account_login, broker_server,
                        trade_mode, initial_balance_usd, peak_equity_usd, day_open_balance_usd,
                        day_open_equity_usd, day_open_utc, last_heartbeat_utc
                    FROM system_state;
                    """
                )
                conn.execute("DROP TABLE system_state;")
                conn.execute("ALTER TABLE system_state_new RENAME TO system_state;")
                fk_errors = conn.execute("PRAGMA foreign_key_check;").fetchall()
                if fk_errors:
                    raise RuntimeError(
                        f"Foreign key check failed after system_state rebuild: {fk_errors}"
                    )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
            finally:
                conn.execute("PRAGMA foreign_keys = ON;")

    def init_db(self) -> None:
        """Initialize database schema from canonical db/schema.sql and seed baseline model."""
        ddl_script = load_canonical_ddl(self.schema_path)
        with self.get_connection() as conn:
            # Set WAL mode once at initialization to reduce per-connection lock contention.
            conn.execute("PRAGMA journal_mode = WAL;")
            # Pre-DDL migration ensures legacy tables have required columns before index creation
            self._migrate_schema(conn)
            conn.executescript(ddl_script)
            # Post-DDL migration ensures any newly created or existing tables have all columns/indexes
            self._migrate_schema(conn)

            # Auto-seed baseline model if not already present
            cursor = conn.execute(
                "SELECT 1 FROM model_registry WHERE model_version = ?",
                (BASELINE_MODEL_SEED.model_version,),
            )
            if cursor.fetchone() is None:
                conn.execute(
                    """
                    INSERT INTO model_registry (
                        model_version, training_date_utc, data_range,
                        hyperparameters, backtest_metrics, deployed_at_utc, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        BASELINE_MODEL_SEED.model_version,
                        BASELINE_MODEL_SEED.training_date_utc,
                        BASELINE_MODEL_SEED.data_range,
                        BASELINE_MODEL_SEED.hyperparameters,
                        BASELINE_MODEL_SEED.backtest_metrics,
                        BASELINE_MODEL_SEED.deployed_at_utc,
                        BASELINE_MODEL_SEED.status,
                    ),
                )

    def insert_candle(self, candle: CandleRecord) -> None:
        """Insert or replace a single OHLCV market candle."""
        self.insert_candles([candle])

    def insert_candles(self, candles: Sequence[CandleRecord]) -> None:
        """Batch insert market candles using INSERT OR REPLACE on composite PK."""
        if not candles:
            return
        query = """
        INSERT OR REPLACE INTO market_candles (
            pair, timeframe, timestamp_utc, source, open, high, low, close, tick_volume
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        payload = [
            (
                c.pair,
                c.timeframe,
                c.timestamp_utc,
                c.source,
                c.open,
                c.high,
                c.low,
                c.close,
                c.tick_volume,
            )
            for c in candles
        ]
        with self.get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.executemany(query, payload)
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_candles(
        self,
        pair: str,
        timeframe: Timeframe,
        source: CandleSource,
        limit: int = 100,
    ) -> list[CandleRecord]:
        """Retrieve recent candles ordered chronologically."""
        query = """
        SELECT pair, timeframe, timestamp_utc, source, open, high, low, close, tick_volume
        FROM market_candles
        WHERE pair = ? AND timeframe = ? AND source = ?
        ORDER BY timestamp_utc DESC
        LIMIT ?
        """
        with self.get_connection() as conn:
            cursor = conn.execute(query, (pair, timeframe, source, limit))
            rows = cursor.fetchall()
            # Return in chronological order (oldest to newest)
            return [
                CandleRecord(
                    pair=row["pair"],
                    timeframe=row["timeframe"],
                    timestamp_utc=row["timestamp_utc"],
                    source=row["source"],
                    open=row["open"],
                    high=row["high"],
                    low=row["low"],
                    close=row["close"],
                    tick_volume=row["tick_volume"],
                )
                for row in reversed(rows)
            ]

    def insert_trade(self, trade: TradeRecord) -> None:
        """Insert a newly opened trade into the trades ledger."""
        query = """
        INSERT INTO trades (
            trade_id, timestamp_entry_utc, timestamp_exit_utc, pair, direction,
            data_tag, state_machine_state, regime_detected, strategy_selected,
            confidence_score, hypothesis, entry_price, exit_price, sl, initial_sl,
            tp, lot_size, partial_closed, exit_reason, pnl_usd, pnl_pips,
            spread_at_entry, slippage_realized, model_version_id, account_login,
            broker_server, trade_mode, magic_number
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        eff_initial_sl = (
            float(trade.initial_sl) if trade.initial_sl is not None else float(trade.sl)
        )
        with self.get_connection() as conn:
            conn.execute(
                query,
                (
                    trade.trade_id,
                    trade.timestamp_entry_utc,
                    trade.timestamp_exit_utc,
                    trade.pair,
                    trade.direction,
                    trade.data_tag,
                    trade.state_machine_state,
                    trade.regime_detected,
                    trade.strategy_selected,
                    trade.confidence_score,
                    trade.hypothesis,
                    trade.entry_price,
                    trade.exit_price,
                    trade.sl,
                    eff_initial_sl,
                    trade.tp,
                    trade.lot_size,
                    int(bool(trade.partial_closed)),
                    trade.exit_reason,
                    trade.pnl_usd,
                    trade.pnl_pips,
                    trade.spread_at_entry,
                    trade.slippage_realized,
                    trade.model_version_id,
                    trade.account_login,
                    trade.broker_server,
                    trade.trade_mode,
                    trade.magic_number,
                ),
            )

    def update_trade_partial_closed(
        self, trade_id: str, partial_closed: bool = True
    ) -> bool:
        """Persist partial_closed flag for a trade; returns True if a row updated."""
        with self.get_connection() as conn:
            cur = conn.execute(
                "UPDATE trades SET partial_closed = ? WHERE trade_id = ?",
                (1 if partial_closed else 0, trade_id),
            )
            return cur.rowcount > 0

    def get_trade_by_id(self, trade_id: str) -> dict[str, Any] | None:
        """Fetch a single trade row by trade_id."""
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM trades WHERE trade_id = ?", (trade_id,)
            ).fetchone()
            return dict(row) if row is not None else None

    def get_open_trades(
        self,
        *,
        account_login: int | None = None,
        broker_server: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return currently open trades optionally scoped to (broker_server, account_login)."""
        clauses = ["(timestamp_exit_utc IS NULL OR timestamp_exit_utc = '')"]
        params: list[Any] = []
        if account_login is not None:
            clauses.append("account_login = ?")
            params.append(int(account_login))
        if broker_server is not None and broker_server.strip():
            clauses.append("broker_server = ?")
            params.append(broker_server.strip())
        query = f"SELECT * FROM trades WHERE {' AND '.join(clauses)} ORDER BY timestamp_entry_utc ASC"
        with self.get_connection() as conn:
            return [dict(r) for r in conn.execute(query, params).fetchall()]

    def get_trades_summary_for_utc_date(
        self,
        date_prefix_utc: str,
        *,
        account_login: int | None = None,
        broker_server: str | None = None,
    ) -> tuple[int, float]:
        """Return (entries_today, closed_pnl_usd_today) for YYYY-MM-DD UTC prefix."""
        scope_clauses: list[str] = []
        scope_params: list[Any] = []
        if account_login is not None:
            scope_clauses.append("account_login = ?")
            scope_params.append(int(account_login))
        if broker_server is not None and broker_server.strip():
            scope_clauses.append("broker_server = ?")
            scope_params.append(broker_server.strip())
        scope_sql = f" AND {' AND '.join(scope_clauses)}" if scope_clauses else ""
        with self.get_connection() as conn:
            count_row = conn.execute(
                f"SELECT COUNT(*) AS c FROM trades WHERE substr(timestamp_entry_utc, 1, 10) = ?{scope_sql}",
                [date_prefix_utc, *scope_params],
            ).fetchone()
            pnl_row = conn.execute(
                f"SELECT COALESCE(SUM(pnl_usd), 0.0) AS p FROM trades "
                f"WHERE timestamp_exit_utc IS NOT NULL AND substr(timestamp_exit_utc, 1, 10) = ?{scope_sql}",
                [date_prefix_utc, *scope_params],
            ).fetchone()
            return (
                int(count_row["c"]) if count_row is not None else 0,
                float(pnl_row["p"]) if pnl_row is not None else 0.0,
            )

    def get_trades_summary_since_utc(
        self,
        start_utc: Any,
        *,
        account_login: int | None = None,
        broker_server: str | None = None,
    ) -> tuple[int, float]:
        """Return (entries_since, closed_pnl_usd_since) for trades at or after ``start_utc``.

        Parses ISO-8601 timestamps in Python so FundingPips NY 17:00 boundaries
        (21:00 UTC EDT / 22:00 UTC EST) are immune to mixed 'Z' / '+00:00' formatting.
        """
        from datetime import UTC, datetime, timedelta

        if isinstance(start_utc, str):
            raw_s = start_utc.strip()
            if raw_s.endswith("Z"):
                raw_s = raw_s[:-1] + "+00:00"
            cutoff = datetime.fromisoformat(raw_s)
        else:
            cutoff = start_utc
        cutoff_utc = (
            cutoff.replace(tzinfo=UTC)
            if cutoff.tzinfo is None
            else cutoff.astimezone(UTC)
        )
        date_floor = (cutoff_utc - timedelta(days=1)).strftime("%Y-%m-%d")
        scope_clauses: list[str] = []
        scope_params: list[Any] = []
        if account_login is not None:
            scope_clauses.append("account_login = ?")
            scope_params.append(int(account_login))
        if broker_server is not None and broker_server.strip():
            scope_clauses.append("broker_server = ?")
            scope_params.append(broker_server.strip())
        scope_sql = f" AND {' AND '.join(scope_clauses)}" if scope_clauses else ""

        iso_re = re.compile(
            r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?$"
        )

        def _to_utc(val: Any) -> datetime | None:
            if not isinstance(val, str):
                return None
            text = val.strip()
            if not text or not iso_re.match(text):
                return None
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            parsed = datetime.fromisoformat(text)
            return (
                parsed.replace(tzinfo=UTC)
                if parsed.tzinfo is None
                else parsed.astimezone(UTC)
            )

        with self.get_connection() as conn:
            entry_rows = conn.execute(
                f"SELECT timestamp_entry_utc FROM trades WHERE substr(timestamp_entry_utc, 1, 10) >= ?{scope_sql}",
                [date_floor, *scope_params],
            ).fetchall()
            exit_rows = conn.execute(
                f"SELECT timestamp_exit_utc, COALESCE(pnl_usd, 0.0) AS pnl_usd FROM trades "
                f"WHERE timestamp_exit_utc IS NOT NULL AND timestamp_exit_utc != '' "
                f"AND substr(timestamp_exit_utc, 1, 10) >= ?{scope_sql}",
                [date_floor, *scope_params],
            ).fetchall()
        entries_count = sum(
            1
            for r in entry_rows
            if (ts := _to_utc(r["timestamp_entry_utc"])) is not None
            and ts >= cutoff_utc
        )
        closed_pnl = sum(
            float(r["pnl_usd"])
            for r in exit_rows
            if (ts := _to_utc(r["timestamp_exit_utc"])) is not None and ts >= cutoff_utc
        )
        return entries_count, closed_pnl

    def insert_blocked_signal(self, signal: BlockedSignalRecord) -> None:
        """Insert an audit record for a blocked trading signal."""
        query = """
        INSERT INTO blocked_signals (
            timestamp_utc, pair, direction, strategy_selected, reason_blocked,
            confidence_at_time, would_be_entry_price, current_spread, details,
            origin, replay_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        with self.get_connection() as conn:
            conn.execute(
                query,
                (
                    signal.timestamp_utc,
                    signal.pair,
                    signal.direction,
                    signal.strategy_selected,
                    signal.reason_blocked,
                    signal.confidence_at_time,
                    signal.would_be_entry_price,
                    signal.current_spread,
                    signal.details,
                    signal.origin,
                    signal.replay_id,
                ),
            )

    def set_system_state(self, state: SystemStateRecord) -> None:
        """Update or insert the single-row system state record."""
        query = """
        INSERT INTO system_state (
            id, state, current_spread, spread_baseline, spread_z_score,
            active_positions_count, equity_usd, daily_pnl_usd, trades_today_count,
            last_news_event, last_updated_utc, account_login, broker_server,
            trade_mode, initial_balance_usd, peak_equity_usd, day_open_balance_usd,
            day_open_equity_usd, day_open_utc, last_heartbeat_utc
        ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            state = excluded.state,
            current_spread = excluded.current_spread,
            spread_baseline = excluded.spread_baseline,
            spread_z_score = excluded.spread_z_score,
            active_positions_count = excluded.active_positions_count,
            equity_usd = excluded.equity_usd,
            daily_pnl_usd = excluded.daily_pnl_usd,
            trades_today_count = excluded.trades_today_count,
            last_news_event = excluded.last_news_event,
            last_updated_utc = excluded.last_updated_utc,
            account_login = excluded.account_login,
            broker_server = excluded.broker_server,
            trade_mode = excluded.trade_mode,
            initial_balance_usd = excluded.initial_balance_usd,
            peak_equity_usd = excluded.peak_equity_usd,
            day_open_balance_usd = excluded.day_open_balance_usd,
            day_open_equity_usd = excluded.day_open_equity_usd,
            day_open_utc = excluded.day_open_utc,
            last_heartbeat_utc = excluded.last_heartbeat_utc
        """
        with self.get_connection() as conn:
            conn.execute(
                query,
                (
                    state.state,
                    state.current_spread,
                    state.spread_baseline,
                    state.spread_z_score,
                    state.active_positions_count,
                    state.equity_usd,
                    state.daily_pnl_usd,
                    state.trades_today_count,
                    state.last_news_event,
                    state.last_updated_utc,
                    state.account_login,
                    state.broker_server,
                    state.trade_mode,
                    state.initial_balance_usd,
                    state.peak_equity_usd,
                    state.day_open_balance_usd,
                    state.day_open_equity_usd,
                    state.day_open_utc,
                    state.last_heartbeat_utc,
                ),
            )

    def get_system_state(self) -> SystemStateRecord | None:
        """Retrieve the current IPC system state record."""
        query = "SELECT * FROM system_state WHERE id = 1"
        with self.get_connection() as conn:
            cursor = conn.execute(query)
            row = cursor.fetchone()
            if row is None:
                return None
            keys = set(row.keys())
            return SystemStateRecord(
                state=row["state"],
                current_spread=row["current_spread"],
                spread_baseline=row["spread_baseline"],
                spread_z_score=row["spread_z_score"],
                active_positions_count=row["active_positions_count"],
                equity_usd=row["equity_usd"],
                daily_pnl_usd=row["daily_pnl_usd"],
                trades_today_count=row["trades_today_count"],
                last_news_event=row["last_news_event"],
                last_updated_utc=row["last_updated_utc"],
                account_login=row["account_login"] if "account_login" in keys else None,
                broker_server=row["broker_server"] if "broker_server" in keys else None,
                trade_mode=row["trade_mode"] if "trade_mode" in keys else None,
                initial_balance_usd=(
                    row["initial_balance_usd"]
                    if "initial_balance_usd" in keys
                    else None
                ),
                peak_equity_usd=(
                    row["peak_equity_usd"] if "peak_equity_usd" in keys else None
                ),
                day_open_balance_usd=(
                    row["day_open_balance_usd"]
                    if "day_open_balance_usd" in keys
                    else None
                ),
                day_open_equity_usd=(
                    row["day_open_equity_usd"]
                    if "day_open_equity_usd" in keys
                    else None
                ),
                day_open_utc=row["day_open_utc"] if "day_open_utc" in keys else None,
                last_heartbeat_utc=(
                    row["last_heartbeat_utc"] if "last_heartbeat_utc" in keys else None
                ),
            )

    def set_instrument_state(self, state: InstrumentStateRecord) -> None:
        """Upsert per-instrument spread/session state."""
        query = """
        INSERT INTO instrument_state (
            instrument_id, venue_id, state, current_spread,
            spread_baseline, spread_z_score, last_updated_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(instrument_id, venue_id) DO UPDATE SET
            state = excluded.state,
            current_spread = excluded.current_spread,
            spread_baseline = excluded.spread_baseline,
            spread_z_score = excluded.spread_z_score,
            last_updated_utc = excluded.last_updated_utc
        """
        with self.get_connection() as conn:
            conn.execute(
                query,
                (
                    state.instrument_id,
                    state.venue_id,
                    state.state,
                    state.current_spread,
                    state.spread_baseline,
                    state.spread_z_score,
                    state.last_updated_utc,
                ),
            )

    def get_instrument_state(
        self, instrument_id: str, venue_id: str
    ) -> InstrumentStateRecord | None:
        """Retrieve per-instrument spread/session state."""
        query = """
        SELECT instrument_id, venue_id, state, current_spread,
               spread_baseline, spread_z_score, last_updated_utc
        FROM instrument_state
        WHERE instrument_id = ? AND venue_id = ?
        """
        with self.get_connection() as conn:
            cursor = conn.execute(query, (instrument_id, venue_id))
            row = cursor.fetchone()
            if row is None:
                return None
            return InstrumentStateRecord(
                instrument_id=row["instrument_id"],
                venue_id=row["venue_id"],
                state=row["state"],
                current_spread=row["current_spread"],
                spread_baseline=row["spread_baseline"],
                spread_z_score=row["spread_z_score"],
                last_updated_utc=row["last_updated_utc"],
            )

    def get_bar_cursor(self, symbol: str, timeframe: str) -> BarCursorRecord | None:
        """Retrieve the last closed bar cursor for a symbol/timeframe."""
        query = """
        SELECT symbol, timeframe, last_closed_bar_ts, updated_at_ms, config_hash
        FROM bar_cursors
        WHERE symbol = ? AND timeframe = ?
        """
        with self.get_connection() as conn:
            cursor = conn.execute(query, (symbol, timeframe))
            row = cursor.fetchone()
            if row is None:
                return None
            return BarCursorRecord(
                symbol=row["symbol"],
                timeframe=row["timeframe"],
                last_closed_bar_ts=row["last_closed_bar_ts"],
                updated_at_ms=row["updated_at_ms"],
                config_hash=row["config_hash"],
            )

    def advance_bar_cursor(self, cursor: BarCursorRecord) -> None:
        """Upsert bar cursor via INSERT OR REPLACE (restart-safe)."""
        query = """
        INSERT OR REPLACE INTO bar_cursors (
            symbol, timeframe, last_closed_bar_ts, updated_at_ms, config_hash
        ) VALUES (?, ?, ?, ?, ?)
        """
        with self.get_connection() as conn:
            conn.execute(
                query,
                (
                    cursor.symbol,
                    cursor.timeframe,
                    cursor.last_closed_bar_ts,
                    cursor.updated_at_ms,
                    cursor.config_hash,
                ),
            )

    def insert_signal_observation(self, signal: SignalObservationRecord) -> bool:
        """Insert signal observation; returns False on duplicate (symbol, bar_ts, strategy_id)."""
        query = """
        INSERT INTO signal_observations (
            signal_id, symbol, bar_ts, strategy_id, order_type, state,
            entry_px, sl_px, tp_px, lot_virtual,
            partial_skipped_min_lot, r_realized_net, exit_reason,
            origin, replay_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        try:
            with self.get_connection() as conn:
                conn.execute(
                    query,
                    (
                        signal.signal_id,
                        signal.symbol,
                        signal.bar_ts,
                        signal.strategy_id,
                        signal.order_type,
                        signal.state,
                        signal.entry_px,
                        signal.sl_px,
                        signal.tp_px,
                        signal.lot_virtual,
                        signal.partial_skipped_min_lot,
                        signal.r_realized_net,
                        signal.exit_reason,
                        signal.origin,
                        signal.replay_id,
                    ),
                )
        except sqlite3.IntegrityError:
            return False
        return True

    def update_signal_observation(
        self,
        signal_id: str,
        state: str,
        r_realized_net: float = 0.0,
        exit_reason: str | None = None,
    ) -> bool:
        """Update virtual signal state and realized R; returns True if a row changed."""
        query = """
        UPDATE signal_observations
        SET state = ?, r_realized_net = ?, exit_reason = ?
        WHERE signal_id = ?
        """
        with self.get_connection() as conn:
            cursor = conn.execute(
                query,
                (
                    state,
                    r_realized_net,
                    exit_reason,
                    signal_id,
                ),
            )
            changed = cursor.rowcount > 0
        return changed

    @staticmethod
    def _row_to_signal_observation(row: sqlite3.Row) -> SignalObservationRecord:
        """Map a sqlite3.Row to a SignalObservationRecord domain dataclass."""
        return SignalObservationRecord(
            signal_id=row["signal_id"],
            symbol=row["symbol"],
            bar_ts=row["bar_ts"],
            strategy_id=row["strategy_id"],
            order_type=row["order_type"],
            state=row["state"],
            entry_px=row["entry_px"],
            sl_px=row["sl_px"],
            tp_px=row["tp_px"],
            lot_virtual=row["lot_virtual"],
            partial_skipped_min_lot=row["partial_skipped_min_lot"],
            r_realized_net=row["r_realized_net"],
            exit_reason=row["exit_reason"],
            origin=row["origin"],
            replay_id=row["replay_id"],
        )

    @staticmethod
    def _row_to_blocked_signal(row: sqlite3.Row) -> BlockedSignalRecord:
        """Map a sqlite3.Row to a BlockedSignalRecord domain dataclass."""
        return BlockedSignalRecord(
            id=row["id"],
            timestamp_utc=row["timestamp_utc"],
            pair=row["pair"],
            direction=row["direction"],
            strategy_selected=row["strategy_selected"],
            reason_blocked=row["reason_blocked"],
            confidence_at_time=row["confidence_at_time"],
            would_be_entry_price=row["would_be_entry_price"],
            current_spread=row["current_spread"],
            details=row["details"],
            origin=row["origin"],
            replay_id=row["replay_id"],
        )

    @staticmethod
    def _row_to_replay_run(row: sqlite3.Row) -> ReplayRunRecord:
        """Map a sqlite3.Row to a ReplayRunRecord domain dataclass."""
        return ReplayRunRecord(
            replay_id=row["replay_id"],
            symbol=row["symbol"],
            timeframe=row["timeframe"],
            last_cursor_ts=row["last_cursor_ts"],
            first_missed_bar_ts=row["first_missed_bar_ts"],
            last_missed_bar_ts=row["last_missed_bar_ts"],
            missed_count=row["missed_count"],
            started_at_utc=row["started_at_utc"],
            finished_at_utc=row["finished_at_utc"],
            status=row["status"],
            replay_mode=row["replay_mode"],
            config_hash=row["config_hash"],
            strategy_id=row["strategy_id"],
            model_id=row["model_id"],
            observations_created=row["observations_created"],
            blocked_created=row["blocked_created"],
            error_text=row["error_text"],
        )

    def get_open_signal_observations(
        self, symbol: str
    ) -> list[SignalObservationRecord]:
        """Read active virtual observations for a symbol in deterministic order."""
        query = """
        SELECT signal_id, symbol, bar_ts, strategy_id, order_type, state,
               entry_px, sl_px, tp_px, lot_virtual, partial_skipped_min_lot,
               r_realized_net, exit_reason, origin, replay_id
        FROM signal_observations
        WHERE symbol = ? AND state IN (?, ?, ?, ?)
        ORDER BY bar_ts ASC, signal_id ASC
        """
        with self.get_connection() as conn:
            rows = conn.execute(
                query,
                (symbol, "OPEN", "PARTIAL_SKIPPED_MIN_LOT", "RUNNING", "BE_ARMED"),
            ).fetchall()
        return [self._row_to_signal_observation(row) for row in rows]

    def insert_news_telemetry(self, telemetry: NewsTelemetryRecord) -> None:
        """Upsert news telemetry via INSERT OR REPLACE."""
        query = """
        INSERT OR REPLACE INTO news_telemetry (
            event_id, symbol, release_ts, actual_val, consensus_val,
            peak_spread_pts, max_z_score, range_1m, range_5m,
            range_15m, range_60m
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        with self.get_connection() as conn:
            conn.execute(
                query,
                (
                    telemetry.event_id,
                    telemetry.symbol,
                    telemetry.release_ts,
                    telemetry.actual_val,
                    telemetry.consensus_val,
                    telemetry.peak_spread_pts,
                    telemetry.max_z_score,
                    telemetry.range_1m,
                    telemetry.range_5m,
                    telemetry.range_15m,
                    telemetry.range_60m,
                ),
            )

    def create_replay_run(self, record: ReplayRunRecord) -> None:
        """Insert a new replay run tracking record."""
        query = """
        INSERT INTO replay_runs (
            replay_id, symbol, timeframe, last_cursor_ts,
            first_missed_bar_ts, last_missed_bar_ts, missed_count,
            started_at_utc, finished_at_utc, status, replay_mode,
            config_hash, strategy_id, model_id, observations_created,
            blocked_created, error_text
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        with self.get_connection() as conn:
            conn.execute(
                query,
                (
                    record.replay_id,
                    record.symbol,
                    record.timeframe,
                    record.last_cursor_ts,
                    record.first_missed_bar_ts,
                    record.last_missed_bar_ts,
                    record.missed_count,
                    record.started_at_utc,
                    record.finished_at_utc,
                    record.status,
                    record.replay_mode,
                    record.config_hash,
                    record.strategy_id,
                    record.model_id,
                    record.observations_created,
                    record.blocked_created,
                    record.error_text,
                ),
            )

    def get_replay_run(self, replay_id: str) -> ReplayRunRecord | None:
        """Retrieve a replay run by its ID."""
        query = "SELECT * FROM replay_runs WHERE replay_id = ?"
        with self.get_connection() as conn:
            cursor = conn.execute(query, (replay_id,))
            row = cursor.fetchone()
            if row is None:
                return None
            return self._row_to_replay_run(row)

    def update_replay_run_status(
        self,
        replay_id: str,
        status: ReplayStatus,
        finished_at_utc: str | None = None,
        error_text: str | None = None,
        observations_created: int | None = None,
        blocked_created: int | None = None,
    ) -> None:
        """Update replay run status, timestamp, metrics, and error text."""
        clauses = ["status = ?"]
        params: list[object] = [status]

        if finished_at_utc is not None:
            clauses.append("finished_at_utc = ?")
            params.append(finished_at_utc)
        if error_text is not None:
            clauses.append("error_text = ?")
            params.append(error_text)
        if observations_created is not None:
            clauses.append("observations_created = ?")
            params.append(observations_created)
        if blocked_created is not None:
            clauses.append("blocked_created = ?")
            params.append(blocked_created)

        params.append(replay_id)
        query = f"UPDATE replay_runs SET {', '.join(clauses)} WHERE replay_id = ?"
        with self.get_connection() as conn:
            conn.execute(query, params)

    def list_replay_runs_by_status(self, status: ReplayStatus) -> list[ReplayRunRecord]:
        """List replay runs matching a given status in chronological order."""
        query = """
        SELECT * FROM replay_runs
        WHERE status = ?
        ORDER BY started_at_utc ASC, replay_id ASC
        """
        with self.get_connection() as conn:
            rows = conn.execute(query, (status,)).fetchall()
            return [self._row_to_replay_run(r) for r in rows]

    def insert_replay_observation(self, record: SignalObservationRecord) -> bool:
        """Insert a replay observation with origin='REPLAY'; returns False on duplicate."""
        query = """
        INSERT INTO signal_observations (
            signal_id, symbol, bar_ts, strategy_id, order_type, state,
            entry_px, sl_px, tp_px, lot_virtual,
            partial_skipped_min_lot, r_realized_net, exit_reason,
            origin, replay_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        try:
            with self.get_connection() as conn:
                conn.execute(
                    query,
                    (
                        record.signal_id,
                        record.symbol,
                        record.bar_ts,
                        record.strategy_id,
                        record.order_type,
                        record.state,
                        record.entry_px,
                        record.sl_px,
                        record.tp_px,
                        record.lot_virtual,
                        record.partial_skipped_min_lot,
                        record.r_realized_net,
                        record.exit_reason,
                        "REPLAY",
                        record.replay_id,
                    ),
                )
        except sqlite3.IntegrityError:
            return False
        return True

    def insert_replay_blocked_signal(self, record: BlockedSignalRecord) -> bool:
        """Insert a replay blocked signal with origin='REPLAY'; returns False on duplicate."""
        query = """
        INSERT INTO blocked_signals (
            timestamp_utc, pair, direction, strategy_selected, reason_blocked,
            confidence_at_time, would_be_entry_price, current_spread, details,
            origin, replay_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        try:
            with self.get_connection() as conn:
                conn.execute(
                    query,
                    (
                        record.timestamp_utc,
                        record.pair,
                        record.direction,
                        record.strategy_selected,
                        record.reason_blocked,
                        record.confidence_at_time,
                        record.would_be_entry_price,
                        record.current_spread,
                        record.details,
                        "REPLAY",
                        record.replay_id,
                    ),
                )
        except sqlite3.IntegrityError:
            return False
        return True

    def get_observations_by_origin(
        self, origin: RecordOrigin
    ) -> list[SignalObservationRecord]:
        """Retrieve signal observations filtered by origin ('LIVE' or 'REPLAY')."""
        query = """
        SELECT signal_id, symbol, bar_ts, strategy_id, order_type, state,
               entry_px, sl_px, tp_px, lot_virtual, partial_skipped_min_lot,
               r_realized_net, exit_reason, origin, replay_id
        FROM signal_observations
        WHERE origin = ?
        ORDER BY bar_ts ASC, signal_id ASC
        """
        with self.get_connection() as conn:
            rows = conn.execute(query, (origin,)).fetchall()
            return [self._row_to_signal_observation(row) for row in rows]

    def get_blocked_signals_by_origin(
        self, origin: RecordOrigin
    ) -> list[BlockedSignalRecord]:
        """Retrieve blocked signals filtered by origin ('LIVE' or 'REPLAY')."""
        query = """
        SELECT id, timestamp_utc, pair, direction, strategy_selected,
               reason_blocked, confidence_at_time, would_be_entry_price,
               current_spread, details, origin, replay_id
        FROM blocked_signals
        WHERE origin = ?
        ORDER BY timestamp_utc ASC, id ASC
        """
        with self.get_connection() as conn:
            rows = conn.execute(query, (origin,)).fetchall()
            return [self._row_to_blocked_signal(row) for row in rows]

    def advance_bar_cursor_with_config_hash(
        self,
        symbol: str,
        timeframe: Timeframe,
        last_closed_bar_ts: int,
        config_hash: str,
        updated_at_ms: int | None = None,
    ) -> None:
        """Advance bar cursor with config_hash fingerprint."""
        now_ms = updated_at_ms if updated_at_ms is not None else int(time.time() * 1000)
        cursor = BarCursorRecord(
            symbol=symbol,
            timeframe=timeframe,
            last_closed_bar_ts=last_closed_bar_ts,
            updated_at_ms=now_ms,
            config_hash=config_hash,
        )
        self.advance_bar_cursor(cursor)
