// Package main
// Module: watchdog.baseline4_quota_test
// Responsibility: Unit tests for BASELINE_4 per-magic_number & per-symbol override quotas and SSOT YAML loading.
// Owner: aeterna-risk
// Tier: A

package main

import (
	"context"
	"database/sql"
	"path/filepath"
	"testing"
	"time"
)

func seedBaseline4TestDB(t *testing.T, withMagicCol bool) (*ReadOnlyDB, string) {
	t.Helper()
	dbPath := filepath.Join(t.TempDir(), "b4_watchdog.db")
	rw, err := sql.Open("sqlite", dbPath)
	if err != nil {
		t.Fatalf("open sqlite: %v", err)
	}
	defer rw.Close()

	magicDDL := ""
	if withMagicCol {
		magicDDL = ", magic_number INTEGER"
	}
	stmts := []string{
		`PRAGMA journal_mode=WAL`,
		`PRAGMA busy_timeout=5000`,
		`CREATE TABLE system_state (
			id INTEGER PRIMARY KEY,
			state TEXT NOT NULL,
			current_spread REAL NOT NULL,
			spread_baseline REAL NOT NULL,
			spread_z_score REAL NOT NULL,
			active_positions_count INTEGER NOT NULL,
			equity_usd REAL NOT NULL,
			daily_pnl_usd REAL NOT NULL,
			trades_today_count INTEGER NOT NULL,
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
		)`,
		`CREATE TABLE trades (
			trade_id TEXT PRIMARY KEY,
			timestamp_entry_utc TEXT NOT NULL,
			timestamp_exit_utc TEXT,
			pair TEXT NOT NULL,
			pnl_usd REAL,
			account_login INTEGER,
			broker_server TEXT` + magicDDL + `
		)`,
		`INSERT INTO system_state (
			id, state, current_spread, spread_baseline, spread_z_score,
			active_positions_count, equity_usd, daily_pnl_usd, trades_today_count,
			last_updated_utc, account_login, broker_server, trade_mode,
			initial_balance_usd, peak_equity_usd, day_open_balance_usd, day_open_equity_usd,
			day_open_utc, last_heartbeat_utc
		) VALUES (
			1, 'NORMAL', 0.1, 0.1, 0.0,
			0, 50000.0, 0.0, 0,
			'2026-07-16T09:00:00Z', 12345, 'FundingPips-Trial', 0,
			50000.0, 50000.0, 50000.0, 50000.0,
			'2026-07-15T21:00:00Z', '2026-07-16T09:00:00Z'
		)`,
	}
	for _, s := range stmts {
		if _, err := rw.Exec(s); err != nil {
			t.Fatalf("exec ddl: %v", err)
		}
	}
	ro, err := OpenReadOnly(dbPath)
	if err != nil {
		t.Fatalf("open ro: %v", err)
	}
	t.Cleanup(func() { _ = ro.Close() })
	return ro, dbPath
}

func TestBaseline4WatchdogSSOTYAMLLoadAndUSDJPYOverride(t *testing.T) {
	cfg := DefaultConfig()
	if err := cfg.LoadSSOTYAML("../../config/cost_models_fundingpips_50k.yaml"); err != nil {
		t.Fatalf("LoadSSOTYAML failed: %v", err)
	}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("Validate failed: %v", err)
	}
	if cfg.MaxConcurrentPositions != 4 {
		t.Fatalf("expected MaxConcurrentPositions=4, got %d", cfg.MaxConcurrentPositions)
	}
	if cfg.MaxPositionsPerSymbol != 1 {
		t.Fatalf("expected MaxPositionsPerSymbol=1, got %d", cfg.MaxPositionsPerSymbol)
	}
	if cfg.MaxPositionsPerMagic != 1 {
		t.Fatalf("expected MaxPositionsPerMagic=1, got %d", cfg.MaxPositionsPerMagic)
	}
	if cfg.MaxPositionsForSymbol("USDJPY") != 2 {
		t.Fatalf("expected USDJPY override=2, got %d", cfg.MaxPositionsForSymbol("USDJPY"))
	}
	if cfg.MaxPositionsForSymbol("XAUUSD") != 1 {
		t.Fatalf("expected XAUUSD default=1, got %d", cfg.MaxPositionsForSymbol("XAUUSD"))
	}
	if cfg.RiskPerTradeLimitPct != 0.005 {
		t.Fatalf("global RiskPerTradeLimitPct MUST stay locked at 0.005, got %f", cfg.RiskPerTradeLimitPct)
	}
	expectedCaps := map[int64]float64{
		0:      cfg.RiskLimitEpsilon,
		202611: 0.0050 + 1e-7,
		202621: 0.0050 + 1e-7,
		202622: 0.003045 + 1e-7,
		202623: 0.002955 + 1e-7,
	}
	for magic, wantCap := range expectedCaps {
		gotCap := cfg.RiskLimitEpsilonForMagic(magic)
		if gotCap > 0.0050+2e-7 {
			t.Fatalf("magic %d cap %f exceeds 0.50%% ceiling", magic, gotCap)
		}
		if gotCap < wantCap-1e-9 || gotCap > wantCap+1e-9 {
			t.Fatalf("magic %d expected cap %f, got %f", magic, wantCap, gotCap)
		}
	}
}

func TestBaseline4PerMagicRiskLimitLock(t *testing.T) {
	ro, _ := seedBaseline4TestDB(t, true)
	cfg := DefaultConfig()
	if err := cfg.LoadSSOTYAML("../../config/cost_models_fundingpips_50k.yaml"); err != nil {
		t.Fatalf("LoadSSOTYAML failed: %v", err)
	}
	gate := NewRiskGate(cfg, ro)
	gate.SetNowFunc(func() time.Time { return time.Date(2026, 7, 16, 9, 5, 0, 0, time.UTC) })
	ctx := context.Background()

	// riskUSD = (0.5 / 0.001) * 0.65 * 1.0 = $325 on $50,000 => 0.65% (> 0.50% ceiling for ALL magics)
	for _, m := range []int64{0, 202611, 202621, 202622, 202623} {
		respBlocked, err := gate.ValidateOrder(ctx, &OrderRequest{
			Pair: "USDJPY", Direction: "BUY", LotSize: 1.0, EntryPrice: 155.0, SLPrice: 154.5,
			AccountEquity: 50000, ContractSize: 100000, TickSize: 0.001, TickValue: 0.65, MagicNumber: m,
		})
		if err != nil || respBlocked.Allowed || respBlocked.Reason != "risk_limit_exceeded" {
			t.Fatalf("expected magic %d rejected at 0.65%% (risk_limit_exceeded), got allowed=%v reason=%s err=%v", m, respBlocked.Allowed, respBlocked.Reason, err)
		}
	}

	// riskUSD = (0.4 / 0.001) * 0.60 * 1.0 = $240 on $50,000 => 0.48% (<= 0.50% for 202621, > 0.3045%/0.2955% for 202622/202623)
	respAllowed, err := gate.ValidateOrder(ctx, &OrderRequest{
		Pair: "USDJPY", Direction: "BUY", LotSize: 1.0, EntryPrice: 155.0, SLPrice: 154.6,
		AccountEquity: 50000, ContractSize: 100000, TickSize: 0.001, TickValue: 0.60, MagicNumber: 202621,
	})
	if err != nil || !respAllowed.Allowed {
		t.Fatalf("expected magic 202621 allowed at 0.48%%, got allowed=%v reason=%s err=%v", respAllowed.Allowed, respAllowed.Reason, err)
	}
	for _, m := range []int64{202622, 202623} {
		respBlocked, err := gate.ValidateOrder(ctx, &OrderRequest{
			Pair: "USDJPY", Direction: "BUY", LotSize: 1.0, EntryPrice: 155.0, SLPrice: 154.6,
			AccountEquity: 50000, ContractSize: 100000, TickSize: 0.001, TickValue: 0.60, MagicNumber: m,
		})
		if err != nil || respBlocked.Allowed || respBlocked.Reason != "risk_limit_exceeded" {
			t.Fatalf("expected magic %d rejected at 0.48%% (risk_limit_exceeded), got allowed=%v reason=%s err=%v", m, respBlocked.Allowed, respBlocked.Reason, err)
		}
	}
}

func TestBaseline4MagicAndSymbolOverrideEnforcement(t *testing.T) {
	ro, dbPath := seedBaseline4TestDB(t, true)
	cfg := DefaultConfig()
	cfg.MaxConcurrentPositions = 4
	cfg.MaxPositionsPerSymbol = 1
	cfg.MaxPositionsPerMagic = 1
	cfg.MaxPositionsPerSymbolOverrides = map[string]int{"USDJPY": 2}
	cfg.RiskPerTradeLimitPct = 0.005
	cfg.RiskLimitEpsilon = 0.0050001
	cfg.RiskPerTradeMagicOverrides = map[int64]float64{202621: 0.006844}

	gate := NewRiskGate(cfg, ro)
	gate.SetNowFunc(func() time.Time { return time.Date(2026, 7, 16, 9, 5, 0, 0, time.UTC) })
	ctx := context.Background()

	// Insert USDJPY_H4 (magic=202621) via separate WAL writer and close before RO checks.
	execSQL := func(q string) {
		t.Helper()
		rw, err := sql.Open("sqlite", dbPath+"?_pragma=busy_timeout(5000)")
		if err != nil {
			t.Fatalf("open rw: %v", err)
		}
		if _, err := rw.Exec(q); err != nil {
			_ = rw.Close()
			t.Fatalf("exec %q: %v", q, err)
		}
		_ = rw.Close()
	}
	execSQL(`INSERT INTO trades (trade_id, timestamp_entry_utc, pair, account_login, broker_server, magic_number) VALUES ('T1','2026-07-16T08:00:00Z','USDJPY',12345,'FundingPips-Trial',202621)`)
	execSQL(`UPDATE system_state SET active_positions_count = 1 WHERE id = 1`)

	// 1. USDJPY_H1 (magic=202622) MUST be allowed alongside USDJPY_H4
	respH1, err := gate.ValidateOrder(ctx, &OrderRequest{
		Pair: "USDJPY", Direction: "BUY", LotSize: 0.10, EntryPrice: 155.0, SLPrice: 154.5,
		AccountEquity: 50000, ContractSize: 100000, TickSize: 0.001, TickValue: 0.618, MagicNumber: 202622,
	})
	if err != nil || !respH1.Allowed {
		t.Fatalf("expected USDJPY_H1 allowed, got allowed=%v reason=%s err=%v", respH1.Allowed, respH1.Reason, err)
	}

	// 2. Second USDJPY_H4 with SAME magic=202621 MUST be blocked by max_per_magic_exceeded
	respDup, err := gate.ValidateOrder(ctx, &OrderRequest{
		Pair: "USDJPY", Direction: "BUY", LotSize: 0.10, EntryPrice: 155.0, SLPrice: 154.5,
		AccountEquity: 50000, ContractSize: 100000, TickSize: 0.001, TickValue: 0.618, MagicNumber: 202621,
	})
	if err != nil || respDup.Allowed || respDup.Reason != "max_per_magic_exceeded" {
		t.Fatalf("expected max_per_magic_exceeded, got allowed=%v reason=%s err=%v", respDup.Allowed, respDup.Reason, err)
	}

	// 3. Insert USDJPY_H1 (magic=202622) -> 3rd USDJPY with different magic MUST hit max_per_symbol_exceeded
	execSQL(`INSERT INTO trades (trade_id, timestamp_entry_utc, pair, account_login, broker_server, magic_number) VALUES ('T2','2026-07-16T09:00:00Z','USDJPY',12345,'FundingPips-Trial',202622)`)
	execSQL(`UPDATE system_state SET active_positions_count = 2 WHERE id = 1`)
	resp3, err := gate.ValidateOrder(ctx, &OrderRequest{
		Pair: "USDJPY", Direction: "BUY", LotSize: 0.10, EntryPrice: 155.0, SLPrice: 154.5,
		AccountEquity: 50000, ContractSize: 100000, TickSize: 0.001, TickValue: 0.618, MagicNumber: 202699,
	})
	if err != nil || resp3.Allowed || resp3.Reason != "max_per_symbol_exceeded" {
		t.Fatalf("expected max_per_symbol_exceeded on 3rd USDJPY, got allowed=%v reason=%s err=%v", resp3.Allowed, resp3.Reason, err)
	}
}

func TestBaseline4LegacyDBWithoutMagicColumn(t *testing.T) {
	ro, _ := seedBaseline4TestDB(t, false)
	cnt, err := ro.GetOpenPositionsCountByMagic(context.Background(), 202621)
	if err != nil || cnt != 0 {
		t.Fatalf("expected graceful (0, nil) on legacy DB without magic_number, got (%d, %v)", cnt, err)
	}
}
