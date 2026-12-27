// Package main
// Module: watchdog.db
// Responsibility: SQLite WAL 100% pure read-only connection and isolation queries.
// Owner: aeterna-risk
// Tier: A

package main

import (
	"context"
	"database/sql"
	"fmt"
	"log"
	"net/url"
	"path/filepath"
	"strings"
	"time"

	_ "modernc.org/sqlite"
)

// SystemState represents the singleton row in SQLite IPC system_state table.
type SystemState struct {
	ID                   int64           `json:"id"`
	State                string          `json:"state"`
	CurrentSpread        float64         `json:"current_spread"`
	SpreadBaseline       float64         `json:"spread_baseline"`
	SpreadZScore         float64         `json:"spread_z_score"`
	ActivePositionsCount int             `json:"active_positions_count"`
	EquityUSD            float64         `json:"equity_usd"`
	DailyPnLUSD          float64         `json:"daily_pnl_usd"`
	TradesTodayCount     int             `json:"trades_today_count"`
	LastNewsEvent        sql.NullString  `json:"last_news_event"`
	LastUpdatedUTC       string          `json:"last_updated_utc"`
	AccountLogin         sql.NullInt64   `json:"account_login"`
	BrokerServer         sql.NullString  `json:"broker_server"`
	TradeMode            sql.NullInt64   `json:"trade_mode"`
	InitialBalanceUSD    sql.NullFloat64 `json:"initial_balance_usd"`
	PeakEquityUSD        sql.NullFloat64 `json:"peak_equity_usd"`
	DayOpenBalanceUSD    sql.NullFloat64 `json:"day_open_balance_usd"`
	DayOpenEquityUSD     sql.NullFloat64 `json:"day_open_equity_usd"`
	DayOpenUTC           sql.NullString  `json:"day_open_utc"`
	LastHeartbeatUTC     sql.NullString  `json:"last_heartbeat_utc"`
}

// DatabaseReader abstracts read-only access to SQLite for gate and monitors.
type DatabaseReader interface {
	GetSystemState(ctx context.Context) (*SystemState, error)
	GetOpenPositionsCount(ctx context.Context) (int, error)
	GetOpenSymbols(ctx context.Context) ([]string, error)
	GetOpenPositionsCountBySymbol(ctx context.Context, symbol string, canonical func(string) string) (int, error)
	GetOpenPositionsCountByMagic(ctx context.Context, magicNumber int64) (int, error)
	GetTradesCountToday(ctx context.Context, datePrefixUTC string) (int, error)
	GetTradesCountSinceUTC(ctx context.Context, startUTC time.Time) (int, error)
	GetDailyLossUSD(ctx context.Context, datePrefixUTC string) (float64, error)
	GetDailyLossSinceUTC(ctx context.Context, startUTC time.Time) (float64, error)
	ExecWriteTest(ctx context.Context) error
	Close() error
}

// ReadOnlyDB wraps a pure read-only SQLite connection.
type ReadOnlyDB struct {
	db *sql.DB
}

// buildReadOnlyDSN constructs a URL-escaped SQLite read-only DSN (resolves relative paths
// via filepath.Abs and handles spaces in paths so Windows SQLite URI open never fails).
func buildReadOnlyDSN(dbPath string) (string, error) {
	trimmed := strings.TrimSpace(dbPath)
	if trimmed == "" {
		return "", fmt.Errorf("sqlite db path is empty")
	}
	absPath, err := filepath.Abs(trimmed)
	if err != nil {
		return "", fmt.Errorf("resolve absolute sqlite db path %q: %w", dbPath, err)
	}
	cleanPath := filepath.ToSlash(filepath.Clean(absPath))
	u := &url.URL{
		Scheme: "file",
		Path:   cleanPath,
	}
	if len(cleanPath) >= 2 && cleanPath[1] == ':' {
		u.Path = "/" + cleanPath
	}
	u.RawQuery = "mode=ro&_pragma=busy_timeout(5000)&_pragma=query_only(true)"
	return u.String(), nil
}

// OpenReadOnly opens a SQLite connection strictly configured with mode=ro and query_only=true.
func OpenReadOnly(dbPath string) (*ReadOnlyDB, error) {
	dsn, err := buildReadOnlyDSN(dbPath)
	if err != nil {
		return nil, err
	}
	db, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, fmt.Errorf("open sqlite read-only: %w", err)
	}

	db.SetMaxOpenConns(1)
	db.SetMaxIdleConns(1)
	db.SetConnMaxLifetime(0)

	if err := db.Ping(); err != nil {
		if closeErr := db.Close(); closeErr != nil {
			log.Printf("[ERROR] Failed to close database after ping failure: %v", closeErr)
		}
		return nil, fmt.Errorf("ping sqlite read-only: %w", err)
	}

	return &ReadOnlyDB{db: db}, nil
}

// GetSystemState retrieves the single state row with ID = 1 including WP-2 persisted risk columns.
func (r *ReadOnlyDB) GetSystemState(ctx context.Context) (*SystemState, error) {
	query := `SELECT id, state, current_spread, spread_baseline, spread_z_score,
		active_positions_count, equity_usd, daily_pnl_usd, trades_today_count,
		last_news_event, last_updated_utc,
		account_login, broker_server, trade_mode,
		initial_balance_usd, peak_equity_usd, day_open_balance_usd, day_open_equity_usd,
		day_open_utc, last_heartbeat_utc
		FROM system_state WHERE id = 1`

	row := r.db.QueryRowContext(ctx, query)
	var s SystemState
	err := row.Scan(
		&s.ID,
		&s.State,
		&s.CurrentSpread,
		&s.SpreadBaseline,
		&s.SpreadZScore,
		&s.ActivePositionsCount,
		&s.EquityUSD,
		&s.DailyPnLUSD,
		&s.TradesTodayCount,
		&s.LastNewsEvent,
		&s.LastUpdatedUTC,
		&s.AccountLogin,
		&s.BrokerServer,
		&s.TradeMode,
		&s.InitialBalanceUSD,
		&s.PeakEquityUSD,
		&s.DayOpenBalanceUSD,
		&s.DayOpenEquityUSD,
		&s.DayOpenUTC,
		&s.LastHeartbeatUTC,
	)
	if err != nil {
		return nil, fmt.Errorf("query system_state: %w", err)
	}
	return &s, nil
}

// activeAccountScope returns optional (broker_server, account_login) filter from system_state.
// When system_state has NULL account columns (legacy/single-account tests), returns empty filter.
func (r *ReadOnlyDB) activeAccountScope(ctx context.Context) (string, []any, error) {
	var login sql.NullInt64
	var server sql.NullString
	err := r.db.QueryRowContext(ctx, `SELECT account_login, broker_server FROM system_state WHERE id = 1`).Scan(&login, &server)
	if err != nil {
		return "", nil, fmt.Errorf("query active account scope: %w", err)
	}
	var clauses []string
	var args []any
	if login.Valid {
		clauses = append(clauses, "account_login = ?")
		args = append(args, login.Int64)
	}
	if server.Valid && strings.TrimSpace(server.String) != "" {
		clauses = append(clauses, "broker_server = ?")
		args = append(args, strings.TrimSpace(server.String))
	}
	if len(clauses) == 0 {
		return "", nil, nil
	}
	return " AND " + strings.Join(clauses, " AND "), args, nil
}

// GetOpenPositionsCount returns count of trades currently without an exit timestamp.
func (r *ReadOnlyDB) GetOpenPositionsCount(ctx context.Context) (int, error) {
	scopeSQL, scopeArgs, err := r.activeAccountScope(ctx)
	if err != nil {
		return 0, err
	}
	query := `SELECT COUNT(*) FROM trades WHERE (timestamp_exit_utc IS NULL OR timestamp_exit_utc = '')` + scopeSQL
	var count int
	if err := r.db.QueryRowContext(ctx, query, scopeArgs...).Scan(&count); err != nil {
		return 0, fmt.Errorf("query open positions count: %w", err)
	}
	return count, nil
}

// GetOpenSymbols returns the list of pair strings for currently open trades (scoped to active account if set).
func (r *ReadOnlyDB) GetOpenSymbols(ctx context.Context) ([]string, error) {
	scopeSQL, scopeArgs, err := r.activeAccountScope(ctx)
	if err != nil {
		return nil, err
	}
	query := `SELECT pair FROM trades WHERE (timestamp_exit_utc IS NULL OR timestamp_exit_utc = '')` + scopeSQL
	rows, err := r.db.QueryContext(ctx, query, scopeArgs...)
	if err != nil {
		return nil, fmt.Errorf("query open symbols: %w", err)
	}
	defer rows.Close()

	var symbols []string
	for rows.Next() {
		var sym string
		if err := rows.Scan(&sym); err != nil {
			return nil, fmt.Errorf("scan open symbol: %w", err)
		}
		symbols = append(symbols, sym)
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("iterate open symbols: %w", err)
	}
	return symbols, nil
}

// GetOpenPositionsCountBySymbol counts open positions matching symbol after canonicalization.
func (r *ReadOnlyDB) GetOpenPositionsCountBySymbol(ctx context.Context, symbol string, canonical func(string) string) (int, error) {
	norm := func(s string) string {
		if canonical != nil {
			return canonical(s)
		}
		return strings.ToUpper(strings.TrimSpace(s))
	}
	target := norm(symbol)
	if target == "" {
		return 0, nil
	}
	symbols, err := r.GetOpenSymbols(ctx)
	if err != nil {
		return 0, err
	}
	count := 0
	for _, s := range symbols {
		if norm(s) == target {
			count++
		}
	}
	return count, nil
}

// GetOpenPositionsCountByMagic counts open positions matching magic_number (scoped to active account).
// Gracefully handles pre-migration SQLite tables lacking the magic_number column by returning 0.
func (r *ReadOnlyDB) GetOpenPositionsCountByMagic(ctx context.Context, magicNumber int64) (int, error) {
	if magicNumber <= 0 {
		return 0, nil
	}
	hasCol := false
	cols, err := r.db.QueryContext(ctx, `PRAGMA table_info(trades)`)
	if err != nil {
		return 0, fmt.Errorf("inspect trades schema: %w", err)
	}
	for cols.Next() {
		var cid int
		var name, colType string
		var notNull, pk int
		var dflt sql.NullString
		if scanErr := cols.Scan(&cid, &name, &colType, &notNull, &dflt, &pk); scanErr != nil {
			_ = cols.Close()
			return 0, fmt.Errorf("scan trades schema: %w", scanErr)
		}
		if strings.EqualFold(name, "magic_number") {
			hasCol = true
			break
		}
	}
	if err := cols.Err(); err != nil {
		_ = cols.Close()
		return 0, fmt.Errorf("iterate trades schema: %w", err)
	}
	// Release single DB connection (MaxOpenConns=1) before calling activeAccountScope.
	if err := cols.Close(); err != nil {
		return 0, fmt.Errorf("close trades schema cursor: %w", err)
	}
	if !hasCol {
		return 0, nil
	}
	scopeSQL, scopeArgs, err := r.activeAccountScope(ctx)
	if err != nil {
		return 0, err
	}
	query := `SELECT COUNT(*) FROM trades WHERE (timestamp_exit_utc IS NULL OR timestamp_exit_utc = '') AND magic_number = ?` + scopeSQL
	args := append([]any{magicNumber}, scopeArgs...)
	var count int
	if err := r.db.QueryRowContext(ctx, query, args...).Scan(&count); err != nil {
		return 0, fmt.Errorf("query open positions count for magic %d: %w", magicNumber, err)
	}
	return count, nil
}

// GetTradesCountToday returns count of all trades entered on a given UTC date (YYYY-MM-DD).
func (r *ReadOnlyDB) GetTradesCountToday(ctx context.Context, datePrefixUTC string) (int, error) {
	scopeSQL, scopeArgs, err := r.activeAccountScope(ctx)
	if err != nil {
		return 0, err
	}
	query := `SELECT COUNT(*) FROM trades WHERE substr(timestamp_entry_utc, 1, 10) = ?` + scopeSQL
	args := append([]any{datePrefixUTC}, scopeArgs...)
	var count int
	if err := r.db.QueryRowContext(ctx, query, args...).Scan(&count); err != nil {
		return 0, fmt.Errorf("query trades count today: %w", err)
	}
	return count, nil
}

// GetTradesCountSinceUTC returns count of all trades entered at or after startUTC.
// Parses timestamps in Go to stay immune to mixed ISO-8601 formats ('Z' vs '+00:00' vs fractional seconds).
func (r *ReadOnlyDB) GetTradesCountSinceUTC(ctx context.Context, startUTC time.Time) (int, error) {
	scopeSQL, scopeArgs, err := r.activeAccountScope(ctx)
	if err != nil {
		return 0, err
	}
	dateFloor := startUTC.UTC().Add(-24 * time.Hour).Format("2006-01-02")
	query := `SELECT timestamp_entry_utc FROM trades WHERE substr(timestamp_entry_utc, 1, 10) >= ?` + scopeSQL
	args := append([]any{dateFloor}, scopeArgs...)
	rows, err := r.db.QueryContext(ctx, query, args...)
	if err != nil {
		return 0, fmt.Errorf("query trades since %s: %w", startUTC.UTC().Format(time.RFC3339), err)
	}
	defer rows.Close()

	count := 0
	for rows.Next() {
		var raw string
		if err := rows.Scan(&raw); err != nil {
			return 0, fmt.Errorf("scan trade entry timestamp: %w", err)
		}
		ts, err := parseTimestampUTC(raw)
		if err != nil {
			log.Printf("[WARN] Skipping unparseable trade entry timestamp %q: %v", raw, err)
			continue
		}
		if !ts.Before(startUTC.UTC()) {
			count++
		}
	}
	if err := rows.Err(); err != nil {
		return 0, fmt.Errorf("iterate trades since: %w", err)
	}
	return count, nil
}

// GetDailyLossUSD calculates accumulated realized loss for trades closed on datePrefixUTC.
func (r *ReadOnlyDB) GetDailyLossUSD(ctx context.Context, datePrefixUTC string) (float64, error) {
	scopeSQL, scopeArgs, err := r.activeAccountScope(ctx)
	if err != nil {
		return 0.0, err
	}
	query := `SELECT COALESCE(SUM(CASE WHEN pnl_usd < 0 THEN ABS(pnl_usd) ELSE 0.0 END), 0.0)
		FROM trades
		WHERE timestamp_exit_utc IS NOT NULL
		  AND timestamp_exit_utc != ''
		  AND substr(timestamp_exit_utc, 1, 10) = ?` + scopeSQL
	args := append([]any{datePrefixUTC}, scopeArgs...)
	var loss float64
	if err := r.db.QueryRowContext(ctx, query, args...).Scan(&loss); err != nil {
		return 0.0, fmt.Errorf("query daily loss: %w", err)
	}
	return loss, nil
}

// GetDailyLossSinceUTC calculates net realized daily loss for trades closed at or after startUTC.
// Uses net PnL sum (clamped to >= 0 loss) and Go-side timestamp parsing for mixed ISO-8601 formats.
func (r *ReadOnlyDB) GetDailyLossSinceUTC(ctx context.Context, startUTC time.Time) (float64, error) {
	scopeSQL, scopeArgs, err := r.activeAccountScope(ctx)
	if err != nil {
		return 0.0, err
	}
	dateFloor := startUTC.UTC().Add(-24 * time.Hour).Format("2006-01-02")
	query := `SELECT timestamp_exit_utc, COALESCE(pnl_usd, 0.0)
		FROM trades
		WHERE timestamp_exit_utc IS NOT NULL
		  AND timestamp_exit_utc != ''
		  AND substr(timestamp_exit_utc, 1, 10) >= ?` + scopeSQL
	args := append([]any{dateFloor}, scopeArgs...)
	rows, err := r.db.QueryContext(ctx, query, args...)
	if err != nil {
		return 0.0, fmt.Errorf("query daily loss since %s: %w", startUTC.UTC().Format(time.RFC3339), err)
	}
	defer rows.Close()

	netPnL := 0.0
	for rows.Next() {
		var rawExit string
		var pnl float64
		if err := rows.Scan(&rawExit, &pnl); err != nil {
			return 0.0, fmt.Errorf("scan trade exit row: %w", err)
		}
		ts, err := parseTimestampUTC(rawExit)
		if err != nil {
			log.Printf("[WARN] Skipping unparseable trade exit timestamp %q: %v", rawExit, err)
			continue
		}
		if !ts.Before(startUTC.UTC()) {
			netPnL += pnl
		}
	}
	if err := rows.Err(); err != nil {
		return 0.0, fmt.Errorf("iterate daily loss rows: %w", err)
	}
	if netPnL < 0.0 {
		return -netPnL, nil
	}
	return 0.0, nil
}

// ExecWriteTest attempts a write operation to verify strict read-only enforcement.
func (r *ReadOnlyDB) ExecWriteTest(ctx context.Context) error {
	query := `UPDATE system_state SET equity_usd = 99999.0 WHERE id = 1`
	_, err := r.db.ExecContext(ctx, query)
	return err
}

// Close gracefully releases the database connection handle.
func (r *ReadOnlyDB) Close() error {
	return r.db.Close()
}
