// Package main
// Module: watchdog.parity_test
// Responsibility: Unit tests for FundingPips daily loss basis max(day_open_balance_usd, day_open_equity_usd)
// including floating loss, pre-migration NULL handling, and pre-entry RiskGate enforcement.
// Owner: aeterna-risk
// Tier: A

package main

import (
	"context"
	"database/sql"
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestParityDailyLossMaxOpeningBalanceAndEquity(t *testing.T) {
	dbPath, cleanup := createTestDB(t)
	defer cleanup()

	roDB, err := OpenReadOnly(dbPath)
	if err != nil {
		t.Fatalf("open ro db: %v", err)
	}
	defer roDB.Close()

	nowSummer := time.Date(2026, 7, 15, 16, 0, 0, 0, time.UTC)

	// 1. opening_balance (50500) > opening_equity (50000): 2% of 50500 = 1010 -> eq 49490 breaches!
	tmp1 := t.TempDir()
	cfg1 := DefaultConfig()
	cfg1.DailyLockPath = filepath.Join(tmp1, "DAILY_CIRCUIT_BREAKER.lock")
	cfg1.KillswitchLockPath = filepath.Join(tmp1, "EMERGENCY_KILLSWITCH.lock")
	cb1 := NewCircuitBreaker(cfg1, roDB, &mockProcessManager{})

	stateBalHigher := &SystemState{
		EquityUSD:         49490.0,
		DayOpenBalanceUSD: sql.NullFloat64{Float64: 50500.0, Valid: true},
		DayOpenEquityUSD:  sql.NullFloat64{Float64: 50000.0, Valid: true},
		DayOpenUTC:        sql.NullString{String: "2026-07-14T21:00:00Z", Valid: true},
		DailyPnLUSD:       0.0, // floating drop purely via dailyBase - EquityUSD
	}
	tripped, err := cb1.CheckDailyLossAt(context.Background(), nowSummer, stateBalHigher)
	if err != nil || !tripped {
		t.Fatalf("expected breach against opening_balance=50500, tripped=%v err=%v", tripped, err)
	}
	raw, err := os.ReadFile(cfg1.DailyLockPath)
	if err != nil {
		t.Fatalf("read daily lock: %v", err)
	}
	var payload DailyLockPayload
	if err := json.Unmarshal(raw, &payload); err != nil {
		t.Fatalf("unmarshal payload: %v", err)
	}
	if math.Abs(payload.DailyLossBaseUSD-50500.0) > 1e-6 || math.Abs(payload.DailyLossPct-2.0) > 1e-4 {
		t.Fatalf("unexpected lock payload for bal>eq: %+v", payload)
	}

	// 2. opening_equity (51000) > opening_balance (50000): 2% of 51000 = 1020 -> eq 49980 breaches!
	tmp2 := t.TempDir()
	cfg2 := DefaultConfig()
	cfg2.DailyLockPath = filepath.Join(tmp2, "DAILY_CIRCUIT_BREAKER.lock")
	cfg2.KillswitchLockPath = filepath.Join(tmp2, "EMERGENCY_KILLSWITCH.lock")
	cb2 := NewCircuitBreaker(cfg2, roDB, &mockProcessManager{})

	stateEqHigher := &SystemState{
		EquityUSD:         49980.0,
		DayOpenBalanceUSD: sql.NullFloat64{Float64: 50000.0, Valid: true},
		DayOpenEquityUSD:  sql.NullFloat64{Float64: 51000.0, Valid: true},
		DayOpenUTC:        sql.NullString{String: "2026-07-14T21:00:00Z", Valid: true},
		DailyPnLUSD:       0.0,
	}
	tripped, err = cb2.CheckDailyLossAt(context.Background(), nowSummer, stateEqHigher)
	if err != nil || !tripped {
		t.Fatalf("expected breach against opening_equity=51000, tripped=%v err=%v", tripped, err)
	}
	raw2, _ := os.ReadFile(cfg2.DailyLockPath)
	var payload2 DailyLockPayload
	_ = json.Unmarshal(raw2, &payload2)
	if math.Abs(payload2.DailyLossBaseUSD-51000.0) > 1e-6 {
		t.Fatalf("expected daily_loss_base_usd=51000, got %+v", payload2)
	}

	// 3. Pre-migration NULL day_open_balance_usd falls back cleanly to valid day_open_equity_usd.
	tmp3 := t.TempDir()
	cfg3 := DefaultConfig()
	cfg3.DailyLockPath = filepath.Join(tmp3, "DAILY_CIRCUIT_BREAKER.lock")
	cfg3.KillswitchLockPath = filepath.Join(tmp3, "EMERGENCY_KILLSWITCH.lock")
	cb3 := NewCircuitBreaker(cfg3, roDB, &mockProcessManager{})

	stateNullBal := &SystemState{
		EquityUSD:         48900.0,
		DayOpenBalanceUSD: sql.NullFloat64{Valid: false},
		DayOpenEquityUSD:  sql.NullFloat64{Float64: 50000.0, Valid: true},
		DayOpenUTC:        sql.NullString{String: "2026-07-14T21:00:00Z", Valid: true},
	}
	tripped, err = cb3.CheckDailyLossAt(context.Background(), nowSummer, stateNullBal)
	if err != nil || !tripped {
		t.Fatalf("expected NULL day_open_balance_usd fallback to still breach via equity, tripped=%v err=%v", tripped, err)
	}

	// 4. Explicit corrupted non-positive day_open_balance_usd fails closed with error.
	stateZeroBal := &SystemState{
		EquityUSD:         49500.0,
		DayOpenBalanceUSD: sql.NullFloat64{Float64: 0.0, Valid: true},
		DayOpenEquityUSD:  sql.NullFloat64{Float64: 50000.0, Valid: true},
	}
	if _, err := cb3.CheckDailyLossAt(context.Background(), nowSummer, stateZeroBal); err == nil {
		t.Fatalf("expected fail-closed error for day_open_balance_usd=0.0")
	}
}

func TestParityRiskGateEnforcesMaxBalanceEquityDailyLoss(t *testing.T) {
	dbPath, cleanup := createTestDB(t)
	defer cleanup()

	wdb, err := sql.Open("sqlite", dbPath)
	if err != nil {
		t.Fatalf("open wdb: %v", err)
	}
	_, err = wdb.Exec(`
		UPDATE system_state
		SET initial_balance_usd = 50000.0,
		    day_open_balance_usd = 50500.0,
		    day_open_equity_usd = 50000.0,
		    equity_usd = 49480.0,
		    day_open_utc = '2026-07-14T21:00:00Z'
		WHERE id = 1
	`)
	if err != nil {
		t.Fatalf("update state: %v", err)
	}
	_ = wdb.Close()

	roDB, err := OpenReadOnly(dbPath)
	if err != nil {
		t.Fatalf("open ro db: %v", err)
	}
	defer roDB.Close()

	// Verify ReadOnlyDB.GetSystemState scans day_open_balance_usd.
	st, err := roDB.GetSystemState(context.Background())
	if err != nil {
		t.Fatalf("get state: %v", err)
	}
	if !st.DayOpenBalanceUSD.Valid || st.DayOpenBalanceUSD.Float64 != 50500.0 {
		t.Fatalf("expected day_open_balance_usd=50500, got %+v", st.DayOpenBalanceUSD)
	}

	cfg := DefaultConfig()
	cfg.DailyLockPath = filepath.Join(t.TempDir(), "DAILY_CIRCUIT_BREAKER.lock")
	cfg.KillswitchLockPath = filepath.Join(t.TempDir(), "EMERGENCY_KILLSWITCH.lock")
	gate := NewRiskGate(cfg, roDB)
	gate.SetNowFunc(func() time.Time { return time.Date(2026, 7, 15, 16, 0, 0, 0, time.UTC) })

	resp, err := gate.ValidateOrder(context.Background(), &OrderRequest{
		Pair:          "EURUSD",
		Direction:     "LONG",
		LotSize:       0.1,
		EntryPrice:    1.0700,
		SLPrice:       1.0685,
		AccountEquity: 49480.0,
		ContractSize:  100000.0,
	})
	if err != nil || resp.Allowed || resp.Reason != "daily_loss_limit_exceeded" {
		t.Fatalf("expected daily_loss_limit_exceeded against max(50500,50000), got %+v err=%v", resp, err)
	}
}
