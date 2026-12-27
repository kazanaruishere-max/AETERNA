-- ====================================================================
-- AETERNA Quant Project - Canonical SQLite WAL Schema (v1.0)
-- Shared IPC Contract between Python Engine and Go Watchdog Daemon
-- ====================================================================

-- --------------------------------------------------------------------
-- 1. Model Registry
-- Menyimpan metadata model inferensi, parameter, dan status aktivasi.
-- --------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS model_registry (
    model_version TEXT PRIMARY KEY,
    training_date_utc TEXT NOT NULL,
    data_range TEXT NOT NULL,
    hyperparameters TEXT NOT NULL,
    backtest_metrics TEXT NOT NULL,
    forward_test_metrics TEXT,
    deployed_at_utc TEXT,
    status TEXT NOT NULL CHECK (status IN ('candidate', 'active', 'archived', 'rejected'))
);

-- --------------------------------------------------------------------
-- 2. Trades Execution Ledger
-- Audit trail lengkap setiap transaksi yang dieksekusi di broker.
-- --------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS trades (
    trade_id TEXT PRIMARY KEY,
    timestamp_entry_utc TEXT NOT NULL,
    timestamp_exit_utc TEXT,
    pair TEXT NOT NULL DEFAULT 'XAUUSD',
    direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
    data_tag TEXT NOT NULL CHECK (data_tag IN ('training', 'validation', 'forward_test', 'live_production')),
    state_machine_state TEXT NOT NULL CHECK (state_machine_state IN ('NORMAL', 'PRE_NEWS_WATCH', 'PAUSED', 'RECOVERY_CHECK', 'MANUAL_OVERRIDE')),
    regime_detected TEXT NOT NULL,
    strategy_selected TEXT NOT NULL,
    confidence_score REAL NOT NULL CHECK (confidence_score >= 0.0 AND confidence_score <= 100.0),
    hypothesis TEXT NOT NULL,
    entry_price REAL NOT NULL,
    exit_price REAL,
    sl REAL NOT NULL,
    initial_sl REAL,
    tp REAL NOT NULL,
    lot_size REAL NOT NULL CHECK (lot_size >= 0.01),
    partial_closed INTEGER NOT NULL DEFAULT 0 CHECK (partial_closed IN (0, 1)),
    exit_reason TEXT CHECK (exit_reason IS NULL OR exit_reason IN (
        'sl_hit', 'tp_hit', 'trailing_hit', 'partial_close', 
        'time_invalidation', 'regime_invalidation', 'pre_rollover_force', 'manual_emergency'
    )),
    pnl_usd REAL,
    pnl_pips REAL,
    spread_at_entry REAL NOT NULL,
    slippage_realized REAL,
    model_version_id TEXT NOT NULL,
    account_login INTEGER,
    broker_server TEXT,
    trade_mode INTEGER,
    magic_number INTEGER,
    FOREIGN KEY (model_version_id) REFERENCES model_registry(model_version) ON UPDATE CASCADE ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_trades_timestamp ON trades(timestamp_entry_utc);
CREATE INDEX IF NOT EXISTS idx_trades_tag ON trades(data_tag);
CREATE INDEX IF NOT EXISTS idx_trades_account ON trades(broker_server, account_login);

-- --------------------------------------------------------------------
-- 3. Blocked Signals Audit
-- Rekaman seluruh sinyal yang dibatalkan oleh risk gate atau news filter.
-- --------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS blocked_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp_utc TEXT NOT NULL,
    pair TEXT NOT NULL DEFAULT 'XAUUSD',
    direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
    strategy_selected TEXT NOT NULL,
    reason_blocked TEXT NOT NULL CHECK (reason_blocked IN (
        'risk_gate_daily_loss', 'risk_gate_max_dd', 
        'state_machine_paused', 'state_machine_pre_news', 
        'low_liquidity_extreme', 'max_concurrent_exceeded',
        'stale_signal_expired', 'arbitration_lost'
    )),
    confidence_at_time REAL NOT NULL,
    would_be_entry_price REAL NOT NULL,
    current_spread REAL NOT NULL,
    details TEXT,
    origin TEXT NOT NULL DEFAULT 'LIVE' CHECK (origin IN ('LIVE', 'REPLAY')),
    replay_id TEXT
);

CREATE INDEX IF NOT EXISTS idx_blocked_signals_timestamp ON blocked_signals(timestamp_utc);
CREATE UNIQUE INDEX IF NOT EXISTS idx_blocked_signals_dedup
ON blocked_signals(pair, timestamp_utc, strategy_selected, reason_blocked, origin);

-- --------------------------------------------------------------------
-- 4. Market Candles
-- Wadah time-series M1/M15/H1/H4 dengan Composite Primary Key per source.
-- --------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS market_candles (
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

CREATE INDEX IF NOT EXISTS idx_candles_lookup ON market_candles(pair, timeframe, source, timestamp_utc DESC);

-- --------------------------------------------------------------------
-- 5. System State IPC Singleton
-- Tabel 1-baris penampung state machine real-time untuk Go Watchdog & Python.
-- --------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS system_state (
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

-- --------------------------------------------------------------------
-- 5b. Instrument State (Per-Instrument Spread/Session State)
-- Global risk ledger remains system_state; spread state is keyed per
-- (instrument_id, venue_id) so multi-asset loops cannot overwrite each other.
-- --------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS instrument_state (
    instrument_id TEXT NOT NULL,
    venue_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('NORMAL', 'PRE_NEWS_WATCH', 'PAUSED', 'RECOVERY_CHECK', 'MANUAL_OVERRIDE')),
    current_spread REAL NOT NULL,
    spread_baseline REAL NOT NULL,
    spread_z_score REAL NOT NULL,
    last_updated_utc TEXT NOT NULL,
    PRIMARY KEY (instrument_id, venue_id)
) STRICT;

-- --------------------------------------------------------------------
-- 6. Bar Cursors (Tracking Penutupan Bar & Anti-Duplikasi Evaluasi)
-- --------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS bar_cursors (
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    last_closed_bar_ts INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    config_hash TEXT,
    PRIMARY KEY (symbol, timeframe)
) STRICT;

-- --------------------------------------------------------------------
-- 7. Signal Observations (Virtual Position & Forward-Test Tracker)
-- --------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS signal_observations (
    signal_id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    bar_ts INTEGER NOT NULL,
    strategy_id TEXT NOT NULL,
    order_type TEXT NOT NULL,
    state TEXT NOT NULL,
    entry_px REAL NOT NULL,
    sl_px REAL NOT NULL,
    tp_px REAL NOT NULL,
    lot_virtual REAL NOT NULL,
    partial_skipped_min_lot INTEGER DEFAULT 0,
    r_realized_net REAL DEFAULT 0.0,
    exit_reason TEXT,
    regime TEXT,
    origin TEXT NOT NULL DEFAULT 'LIVE' CHECK (origin IN ('LIVE', 'REPLAY')),
    replay_id TEXT,
    UNIQUE (symbol, bar_ts, strategy_id)
) STRICT;

-- --------------------------------------------------------------------
-- 8. News Telemetry (Audit Mikrostruktur Dampak Berita)
-- --------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS news_telemetry (
    event_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    release_ts INTEGER NOT NULL,
    actual_val REAL,
    consensus_val REAL,
    peak_spread_pts REAL NOT NULL,
    max_z_score REAL NOT NULL,
    range_1m REAL,
    range_5m REAL,
    range_15m REAL,
    range_60m REAL,
    PRIMARY KEY (event_id, symbol, release_ts)
) STRICT;

-- --------------------------------------------------------------------
-- 9. Replay Runs (Audit Trail Eksekusi Restart Gap Replay)
-- --------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS replay_runs (
    replay_id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    last_cursor_ts INTEGER NOT NULL,
    first_missed_bar_ts INTEGER NOT NULL,
    last_missed_bar_ts INTEGER NOT NULL,
    missed_count INTEGER NOT NULL,
    started_at_utc TEXT NOT NULL,
    finished_at_utc TEXT,
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'RUNNING', 'COMPLETED', 'BLOCKED', 'INTERRUPTED')),
    replay_mode TEXT NOT NULL CHECK (replay_mode IN ('STRATEGY_ONLY', 'NEWS_BLOCK_ONLY')),
    config_hash TEXT NOT NULL,
    strategy_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    observations_created INTEGER NOT NULL DEFAULT 0,
    blocked_created INTEGER NOT NULL DEFAULT 0,
    error_text TEXT
) STRICT;
