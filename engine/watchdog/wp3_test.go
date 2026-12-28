// Package main
// Module: watchdog.wp3_test
// Responsibility: WP-3 deterministic unit tests for FundingPips DST reset, auto-unlock,
// persisted static max DD, emergency close coordination signal, laptop-safe deadman switch,
// 4-sleeve concurrency quota, and SSOT YAML config loading.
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
	"strings"
	"testing"
	"time"
)

func TestWP3TradingDayResetDSTWinterAndSummer(t *testing.T) {
	// Winter (EST = UTC-5): 17:00 NY == 22:00 UTC
	beforeWinter := time.Date(2026, 1, 15, 21, 59, 59, 0, time.UTC)
	gotBeforeW, err := TradingDayStartUTC(beforeWinter, "America/New_York", 17, 0)
	if err != nil {
		t.Fatalf("winter before err: %v", err)
	}
	wantBeforeW := time.Date(2026, 1, 14, 22, 0, 0, 0, time.UTC)
	if !gotBeforeW.Equal(wantBeforeW) {
		t.Fatalf("winter before: got %s, want %s", gotBeforeW, wantBeforeW)
	}

	atWinter := time.Date(2026, 1, 15, 22, 0, 0, 0, time.UTC)
	gotAtW, err := TradingDayStartUTC(atWinter, "America/New_York", 17, 0)
	if err != nil {
		t.Fatalf("winter at err: %v", err)
	}
	if !gotAtW.Equal(atWinter) {
		t.Fatalf("winter at: got %s, want %s", gotAtW, atWinter)
	}

	// Summer (EDT = UTC-4): 17:00 NY == 21:00 UTC
	beforeSummer := time.Date(2026, 7, 15, 20, 59, 59, 0, time.UTC)
	gotBeforeS, err := TradingDayStartUTC(beforeSummer, "America/New_York", 17, 0)
	if err != nil {
		t.Fatalf("summer before err: %v", err)
	}
	wantBeforeS := time.Date(2026, 7, 14, 21, 0, 0, 0, time.UTC)
	if !gotBeforeS.Equal(wantBeforeS) {
		t.Fatalf("summer before: got %s, want %s", gotBeforeS, wantBeforeS)
	}

	atSummer := time.Date(2026, 7, 15, 21, 0, 0, 0, time.UTC)
	gotAtS, err := TradingDayStartUTC(atSummer, "America/New_York", 17, 0)
	if err != nil {
		t.Fatalf("summer at err: %v", err)
	}
	if !gotAtS.Equal(atSummer) {
		t.Fatalf("summer at: got %s, want %s", gotAtS, atSummer)
	}

	// Spring-forward (2026-03-08 -> EDT): 17:00 NY == 21:00 UTC
	springAfter := time.Date(2026, 3, 8, 21, 0, 0, 0, time.UTC)
	gotSpring, err := TradingDayStartUTC(springAfter, "America/New_York", 17, 0)
	if err != nil {
		t.Fatalf("spring err: %v", err)
	}
	if !gotSpring.Equal(springAfter) {
		t.Fatalf("spring forward: got %s, want %s", gotSpring, springAfter)
	}

	// Fall-back (2026-11-01 -> EST): 21:30 UTC is still previous day, 22:00 UTC starts new day
	fallBefore := time.Date(2026, 11, 1, 21, 30, 0, 0, time.UTC)
	gotFallBefore, err := TradingDayStartUTC(fallBefore, "America/New_York", 17, 0)
	if err != nil {
		t.Fatalf("fall err: %v", err)
	}
	wantFallPrev := time.Date(2026, 10, 31, 21, 0, 0, 0, time.UTC)
	if !gotFallBefore.Equal(wantFallPrev) {
		t.Fatalf("fall before: got %s, want %s", gotFallBefore, wantFallPrev)
	}
}

func TestWP3AutoUnlockDailyLockRespectsDSTAndNeverUnlocksStaticDD(t *testing.T) {
	dbPath, cleanup := createTestDB(t)
	defer cleanup()

	roDB, err := OpenReadOnly(dbPath)
	if err != nil {
		t.Fatalf("open ro db: %v", err)
	}
	defer roDB.Close()

	tmpDir := t.TempDir()
	cfg := DefaultConfig()
	cfg.DailyLockPath = filepath.Join(tmpDir, "DAILY_CIRCUIT_BREAKER.lock")
	cfg.KillswitchLockPath = filepath.Join(tmpDir, "EMERGENCY_KILLSWITCH.lock")
	cfg.EmergencyCloseSignalPath = filepath.Join(tmpDir, "EMERGENCY_CLOSE.signal")
	cfg.EmergencyCloseGracePeriod = 0

	cb := NewCircuitBreaker(cfg, roDB, &mockProcessManager{})

	// 1. Trigger daily lock during Winter day (2026-01-15 15:00 UTC).
	lockTimeWinter := time.Date(2026, 1, 15, 15, 0, 0, 0, time.UTC)
	state := &SystemState{
		EquityUSD:        48950.0,
		DayOpenEquityUSD: sql.NullFloat64{Float64: 50000.0, Valid: true},
		DayOpenUTC:       sql.NullString{String: "2026-01-14T22:00:00Z", Valid: true},
		DailyPnLUSD:      -1050.0,
	}
	tripped, err := cb.CheckDailyLossAt(context.Background(), lockTimeWinter, state)
	if err != nil || !tripped {
		t.Fatalf("expected daily loss breach to trip lock, tripped=%v err=%v", tripped, err)
	}

	// Still locked 1 second before 22:00 UTC winter reset.
	unlocked, err := cb.CheckAndAutoUnlockDaily(time.Date(2026, 1, 15, 21, 59, 59, 0, time.UTC))
	if err != nil || unlocked || !fileExists(cfg.DailyLockPath) {
		t.Fatalf("expected daily lock to remain active before 22:00 UTC winter reset, unlocked=%v err=%v", unlocked, err)
	}

	// Auto-unlocks at exactly 22:00:00 UTC winter reset.
	afterResetWinter := time.Date(2026, 1, 15, 22, 0, 0, 0, time.UTC)
	unlocked, err = cb.CheckAndAutoUnlockDaily(afterResetWinter)
	if err != nil || !unlocked || fileExists(cfg.DailyLockPath) {
		t.Fatalf("expected daily lock to auto-unlock at 22:00 UTC winter reset, unlocked=%v err=%v", unlocked, err)
	}

	// Must NOT immediately re-lock on stale yesterday DailyPnLUSD before Loop A rolls day_open_utc.
	retripped, err := cb.CheckDailyLossAt(context.Background(), afterResetWinter.Add(5*time.Second), state)
	if err != nil || retripped || fileExists(cfg.DailyLockPath) {
		t.Fatalf("expected stale yesterday DailyPnLUSD not to re-trip after reset, retripped=%v err=%v", retripped, err)
	}

	// 2. Summer daily lock auto-unlocks at 21:00 UTC (NOT waiting for 22:00 UTC or 00:00 UTC).
	lockTimeSummer := time.Date(2026, 7, 15, 18, 0, 0, 0, time.UTC)
	summerState := &SystemState{
		EquityUSD:        48900.0,
		DayOpenEquityUSD: sql.NullFloat64{Float64: 50000.0, Valid: true},
		DayOpenUTC:       sql.NullString{String: "2026-07-14T21:00:00Z", Valid: true},
		DailyPnLUSD:      0.0, // Floating loss captured purely by day_open_equity - equity!
	}
	tripped, err = cb.CheckDailyLossAt(context.Background(), lockTimeSummer, summerState)
	if err != nil || !tripped {
		t.Fatalf("expected floating loss vs day_open_equity to trip daily lock, tripped=%v err=%v", tripped, err)
	}
	unlocked, err = cb.CheckAndAutoUnlockDaily(time.Date(2026, 7, 15, 20, 59, 59, 0, time.UTC))
	if err != nil || unlocked {
		t.Fatalf("expected summer daily lock to stay active at 20:59:59 UTC")
	}
	unlocked, err = cb.CheckAndAutoUnlockDaily(time.Date(2026, 7, 15, 21, 0, 0, 0, time.UTC))
	if err != nil || !unlocked {
		t.Fatalf("expected summer daily lock to auto-unlock at 21:00:00 UTC")
	}

	// 3. Corrupt daily lock payload fails closed (stays locked).
	if err := os.WriteFile(cfg.DailyLockPath, []byte("{bad-json"), 0o644); err != nil {
		t.Fatalf("write corrupt lock: %v", err)
	}
	unlocked, err = cb.CheckAndAutoUnlockDaily(time.Date(2026, 7, 20, 12, 0, 0, 0, time.UTC))
	if err == nil || unlocked || !fileExists(cfg.DailyLockPath) {
		t.Fatalf("expected corrupt daily lock to fail closed and stay locked, unlocked=%v err=%v", unlocked, err)
	}

	// 4. Static max DD lock (EMERGENCY_KILLSWITCH.lock) blocks auto-unlock even days later.
	validOldDaily, _ := json.Marshal(DailyLockPayload{
		LockType:     lockTypeDailyLoss,
		TimestampUTC: "2026-07-15T18:00:00Z",
	})
	_ = os.WriteFile(cfg.DailyLockPath, validOldDaily, 0o644)
	_ = os.WriteFile(cfg.KillswitchLockPath, []byte(`{"lock_type":"static_max_dd"}`), 0o644)

	unlocked, err = cb.CheckAndAutoUnlockDaily(time.Date(2026, 7, 30, 12, 0, 0, 0, time.UTC))
	if err != nil || unlocked || !fileExists(cfg.KillswitchLockPath) || !fileExists(cfg.DailyLockPath) {
		t.Fatalf("expected static max DD killswitch to prevent auto-unlock, unlocked=%v err=%v", unlocked, err)
	}
}

func TestWP3PersistedStaticMaxDDPostRestartAndEmergencyCloseSignal(t *testing.T) {
	dbPath, cleanup := createTestDB(t)
	defer cleanup()

	initDB, err := sql.Open("sqlite", dbPath)
	if err != nil {
		t.Fatalf("open init db: %v", err)
	}
	_, err = initDB.Exec(`
		UPDATE system_state
		SET initial_balance_usd = 50000.0,
		    peak_equity_usd = 52000.0,
		    day_open_equity_usd = 48500.0,
		    equity_usd = 47000.0,
		    account_login = 22222,
		    broker_server = 'FundingPips-Trial'
		WHERE id = 1
	`)
	if err != nil {
		t.Fatalf("seed static dd row: %v", err)
	}
	_ = initDB.Close()

	roDB, err := OpenReadOnly(dbPath)
	if err != nil {
		t.Fatalf("open ro db: %v", err)
	}
	defer roDB.Close()

	tmpDir := t.TempDir()
	// Simulate cold restart: RAM PeakEquity=0 and InitialBalanceUSD=0 (must read from SQLite!).
	cfg := DefaultConfig()
	cfg.PeakEquity = 0.0
	cfg.InitialBalanceUSD = 0.0
	cfg.StaticMaxDDPct = 0.06
	cfg.KillswitchLockPath = filepath.Join(tmpDir, "EMERGENCY_KILLSWITCH.lock")
	cfg.EmergencyCloseSignalPath = filepath.Join(tmpDir, "EMERGENCY_CLOSE.signal")
	cfg.EmergencyCloseGracePeriod = 0

	var hookOrder []string
	var capturedSig EmergencyCloseSignal
	procMock := &mockProcessManager{}
	cb := NewCircuitBreaker(cfg, roDB, procMock)
	cb.SetEmergencyCloseHook(func(ctx context.Context, sig EmergencyCloseSignal) error {
		if procMock.terminated {
			t.Fatalf("TerminateProcess must NOT run before EmergencyCloseHook")
		}
		if !fileExists(cfg.EmergencyCloseSignalPath) {
			t.Fatalf("EMERGENCY_CLOSE.signal must exist on disk before hook runs")
		}
		capturedSig = sig
		hookOrder = append(hookOrder, "hook")
		return nil
	})

	state, err := roDB.GetSystemState(context.Background())
	if err != nil {
		t.Fatalf("get state: %v", err)
	}

	// Just below 6.0% static DD (47001 / 50000 -> 5.998% DD) must NOT breach.
	stateAbove := *state
	stateAbove.EquityUSD = 47001.0
	tripped, err := cb.CheckDrawdown(context.Background(), &stateAbove)
	if err != nil || tripped {
		t.Fatalf("expected 5.998%% static DD not to breach 6.0%% cap, tripped=%v err=%v", tripped, err)
	}

	// At 6.0% static DD (47000 / 50000 -> 6.000% DD) MUST breach, emit signal, invoke hook, then terminate.
	tripped, err = cb.CheckDrawdown(context.Background(), state)
	if err != nil || !tripped {
		t.Fatalf("expected 6.0%% static DD to breach after restart, tripped=%v err=%v", tripped, err)
	}
	if !procMock.terminated || procMock.lastReason != "static_max_dd_breached" {
		t.Fatalf("expected termination with static_max_dd_breached, got term=%v reason=%s", procMock.terminated, procMock.lastReason)
	}
	if len(hookOrder) != 1 || capturedSig.Action != "FORCE_CLOSE_ALL" || capturedSig.MT5DirectOrder {
		t.Fatalf("unexpected emergency close signal: %+v", capturedSig)
	}
	if capturedSig.AccountLogin != 22222 || capturedSig.BrokerServer != "FundingPips-Trial" {
		t.Fatalf("expected account metadata on signal, got login=%d server=%s", capturedSig.AccountLogin, capturedSig.BrokerServer)
	}

	// Verify file persisted cleanly with expected JSON.
	rawSig, err := os.ReadFile(cfg.EmergencyCloseSignalPath)
	if err != nil {
		t.Fatalf("read close signal file: %v", err)
	}
	var diskSig EmergencyCloseSignal
	if err := json.Unmarshal(rawSig, &diskSig); err != nil {
		t.Fatalf("unmarshal close signal: %v", err)
	}
	if diskSig.LockType != lockTypeStaticDD || diskSig.InitialBalance != 50000.0 || math.Abs(diskSig.DrawdownPct-6.0) > 1e-6 {
		t.Fatalf("unexpected persisted close signal: %+v", diskSig)
	}

	// Fail-closed when initial_balance_usd <= 0 or NULL.
	invalidState := &SystemState{
		EquityUSD:         49000.0,
		InitialBalanceUSD: sql.NullFloat64{Float64: 0.0, Valid: true},
	}
	if _, err := cb.CheckDrawdown(context.Background(), invalidState); err == nil {
		t.Fatalf("expected fail-closed error when initial_balance_usd <= 0")
	}

	// RiskGate must also refuse orders when persisted initial_balance_usd <= 0
	// EVEN WHEN cfg.InitialBalanceUSD > 0 (e.g. loaded from SSOT YAML).
	initDB2, _ := sql.Open("sqlite", dbPath)
	_, _ = initDB2.Exec("UPDATE system_state SET initial_balance_usd = 0.0 WHERE id = 1")
	_ = initDB2.Close()
	cfgNoLock := DefaultConfig()
	cfgNoLock.InitialBalanceUSD = 50000.0
	cfgNoLock.DailyLockPath = filepath.Join(t.TempDir(), "DAILY_CIRCUIT_BREAKER.lock")
	cfgNoLock.KillswitchLockPath = filepath.Join(t.TempDir(), "EMERGENCY_KILLSWITCH.lock")
	gate := NewRiskGate(cfgNoLock, roDB)
	gate.SetNowFunc(func() time.Time { return time.Date(2026, 11, 1, 12, 0, 0, 0, time.UTC) })
	resp, err := gate.ValidateOrder(context.Background(), &OrderRequest{
		Pair:          "XAUUSD",
		Direction:     "LONG",
		LotSize:       0.01,
		EntryPrice:    2650.0,
		SLPrice:       2645.0,
		AccountEquity: 50000.0,
		ContractSize:  100.0,
	})
	if err != nil || resp.Allowed || resp.Reason != "invalid_initial_balance" {
		t.Fatalf("expected invalid_initial_balance fail-closed rejection (even with YAML fallback), got %+v err=%v", resp, err)
	}

	// RiskGate must also reject when persisted equity_usd <= 0 even if caller claims 50000.
	initDB3, _ := sql.Open("sqlite", dbPath)
	_, _ = initDB3.Exec("UPDATE system_state SET initial_balance_usd = 50000.0, equity_usd = 0.0 WHERE id = 1")
	_ = initDB3.Close()
	respEq, err := gate.ValidateOrder(context.Background(), &OrderRequest{
		Pair:          "XAUUSD",
		Direction:     "LONG",
		LotSize:       0.01,
		EntryPrice:    2650.0,
		SLPrice:       2645.0,
		AccountEquity: 50000.0,
		ContractSize:  100.0,
	})
	if err != nil || respEq.Allowed || respEq.Reason != "account_bankrupt" {
		t.Fatalf("expected account_bankrupt fail-closed when persisted equity_usd <= 0, got %+v err=%v", respEq, err)
	}

	// Killswitch retry safety: if lockfile write fails transiently, hook & TerminateProcess
	// must NOT be permanently skipped on the subsequent retry tick.
	retryDir := t.TempDir()
	blockingDir := filepath.Join(retryDir, "EMERGENCY_KILLSWITCH.lock")
	if err := os.Mkdir(blockingDir, 0o755); err != nil {
		t.Fatalf("create blocking dir: %v", err)
	}
	cfgRetry := DefaultConfig()
	cfgRetry.KillswitchLockPath = blockingDir
	cfgRetry.EmergencyCloseSignalPath = filepath.Join(retryDir, "EMERGENCY_CLOSE.signal")
	cfgRetry.EmergencyCloseGracePeriod = 0
	procRetry := &mockProcessManager{}
	hookCount := 0
	cbRetry := NewCircuitBreaker(cfgRetry, roDB, procRetry)
	cbRetry.SetEmergencyCloseHook(func(ctx context.Context, sig EmergencyCloseSignal) error {
		hookCount++
		return nil
	})
	breachState := &SystemState{
		InitialBalanceUSD: sql.NullFloat64{Float64: 50000.0, Valid: true},
		EquityUSD:         46500.0,
	}
	if _, err := cbRetry.CheckDrawdown(context.Background(), breachState); err == nil {
		t.Fatalf("expected lockfile write failure when path is a directory")
	}
	if hookCount != 0 || procRetry.terminated {
		t.Fatalf("hook/terminate must not run before lockfile succeeds")
	}
	// Clear transient obstacle and retry: MUST now succeed end-to-end.
	if err := os.Remove(blockingDir); err != nil {
		t.Fatalf("remove blocking dir: %v", err)
	}
	if tripped, err := cbRetry.CheckDrawdown(context.Background(), breachState); err != nil || !tripped {
		t.Fatalf("expected retry breach to succeed, tripped=%v err=%v", tripped, err)
	}
	if hookCount != 1 || !procRetry.terminated {
		t.Fatalf("expected retry to invoke hook once and terminate, hookCount=%d terminated=%v", hookCount, procRetry.terminated)
	}
}

func TestWP3LaptopSafeDeadmanSwitchHeartbeatMarketClosedAndResumeGrace(t *testing.T) {
	dbPath, cleanup := createTestDB(t)
	defer cleanup()

	initDB, err := sql.Open("sqlite", dbPath)
	if err != nil {
		t.Fatalf("open db: %v", err)
	}
	_, err = initDB.Exec(`INSERT INTO trades (trade_id, timestamp_entry_utc, timestamp_exit_utc, pair, pnl_usd) VALUES ('t_xau', '2026-07-17T10:00:00Z', NULL, 'XAUUSD', NULL)`)
	if err != nil {
		t.Fatalf("insert xau trade: %v", err)
	}
	_ = initDB.Close()

	roDB, err := OpenReadOnly(dbPath)
	if err != nil {
		t.Fatalf("open ro db: %v", err)
	}
	defer roDB.Close()

	tmpDir := t.TempDir()
	cfg := DefaultConfig()
	cfg.KillswitchLockPath = filepath.Join(tmpDir, "EMERGENCY_KILLSWITCH.lock")
	cfg.EmergencyCloseSignalPath = filepath.Join(tmpDir, "EMERGENCY_CLOSE.signal")
	cfg.EmergencyCloseGracePeriod = 0
	cfg.DeadmanTimeout = 180 * time.Second
	cfg.DeadmanResumeGrace = 120 * time.Second
	cfg.DeadmanClockJumpThreshold = 15 * time.Second

	procMock := &mockProcessManager{}
	cb := NewCircuitBreaker(cfg, roDB, procMock)

	// 1. Active session: stale broker tick (48h old), FRESH wall-clock heartbeat (10s old) -> NO kill-switch.
	wedActive := time.Date(2026, 7, 15, 14, 0, 0, 0, time.UTC)
	stFreshHB := &SystemState{
		ActivePositionsCount: 1,
		EquityUSD:            50000.0,
		InitialBalanceUSD:    sql.NullFloat64{Float64: 50000.0, Valid: true},
		LastUpdatedUTC:       wedActive.Add(-48 * time.Hour).Format(time.RFC3339),
		LastHeartbeatUTC:     sql.NullString{String: wedActive.Add(-10 * time.Second).Format(time.RFC3339), Valid: true},
	}
	tripped, err := cb.CheckDeadman(context.Background(), wedActive, stFreshHB)
	if err != nil || tripped || procMock.terminated {
		t.Fatalf("expected fresh last_heartbeat_utc to prevent deadman despite stale tick, tripped=%v err=%v", tripped, err)
	}

	// 2. Brief Wi-Fi drop (90s < 180s timeout) -> NO kill-switch.
	stWifiDrop := *stFreshHB
	stWifiDrop.LastHeartbeatUTC = sql.NullString{String: wedActive.Add(-90 * time.Second).Format(time.RFC3339), Valid: true}
	tripped, err = cb.CheckDeadman(context.Background(), wedActive.Add(2*time.Second), &stWifiDrop)
	if err != nil || tripped {
		t.Fatalf("expected brief Wi-Fi drop (<180s) not to trigger killswitch, tripped=%v err=%v", tripped, err)
	}

	// 3. Laptop sleep/resume wall-clock jump (30m jump) -> resume grace window protects against false killswitch.
	afterSleep := wedActive.Add(30 * time.Minute)
	stAfterSleep := *stFreshHB
	stAfterSleep.LastHeartbeatUTC = sql.NullString{String: wedActive.Format(time.RFC3339), Valid: true}
	tripped, err = cb.CheckDeadman(context.Background(), afterSleep, &stAfterSleep)
	if err != nil || tripped || procMock.terminated {
		t.Fatalf("expected sleep/resume grace window to prevent false killswitch, tripped=%v err=%v", tripped, err)
	}

	// Tick normally at 1 Hz through the 120s resume grace window with heartbeat STILL stale:
	// must NOT fire during grace, and MUST fire once grace expires.
	for i := 1; i <= 119; i++ {
		tripped, err = cb.CheckDeadman(context.Background(), afterSleep.Add(time.Duration(i)*time.Second), &stAfterSleep)
		if err != nil || tripped {
			t.Fatalf("expected deadman suppressed during grace second %d, tripped=%v err=%v", i, tripped, err)
		}
	}
	afterGrace := afterSleep.Add(120 * time.Second)
	tripped, err = cb.CheckDeadman(context.Background(), afterGrace, &stAfterSleep)
	if err != nil || !tripped || !procMock.terminated || procMock.lastReason != "deadman_switch_timeout" {
		t.Fatalf("expected deadman to trigger after resume grace expires with stale heartbeat, tripped=%v err=%v reason=%s", tripped, err, procMock.lastReason)
	}

	// 4. Weekend FX/Metal close (Saturday UTC) with ONLY XAUUSD open -> NO false killswitch even with 10h old heartbeat.
	procMockWeekend := &mockProcessManager{}
	cbWeekend := NewCircuitBreaker(cfg, roDB, procMockWeekend)
	satUTC := time.Date(2026, 7, 18, 12, 0, 0, 0, time.UTC)
	stWeekend := &SystemState{
		ActivePositionsCount: 1,
		EquityUSD:            50000.0,
		InitialBalanceUSD:    sql.NullFloat64{Float64: 50000.0, Valid: true},
		LastHeartbeatUTC:     sql.NullString{String: satUTC.Add(-10 * time.Hour).Format(time.RFC3339), Valid: true},
	}
	tripped, err = cbWeekend.CheckDeadman(context.Background(), satUTC, stWeekend)
	if err != nil || tripped || procMockWeekend.terminated {
		t.Fatalf("expected weekend close with only XAUUSD open to skip deadman, tripped=%v err=%v", tripped, err)
	}

	// 5. Weekend with 24/7 BTCUSD open and stale heartbeat -> STILL triggers killswitch!
	initDB2, _ := sql.Open("sqlite", dbPath)
	_, _ = initDB2.Exec(`INSERT INTO trades (trade_id, timestamp_entry_utc, timestamp_exit_utc, pair, pnl_usd) VALUES ('t_btc', '2026-07-18T01:00:00Z', NULL, 'BTCUSD', NULL)`)
	_ = initDB2.Close()
	tripped, err = cbWeekend.CheckDeadman(context.Background(), satUTC.Add(1*time.Second), stWeekend)
	if err != nil || !tripped || !procMockWeekend.terminated {
		t.Fatalf("expected weekend BTCUSD (24/7) stale heartbeat to trigger deadman, tripped=%v err=%v", tripped, err)
	}

	// 6. Missing last_heartbeat_utc fails closed with error (never falls back to last_updated_utc).
	stNoHB := &SystemState{
		ActivePositionsCount: 1,
		EquityUSD:            50000.0,
		LastUpdatedUTC:       wedActive.Format(time.RFC3339),
	}
	if _, err := cbWeekend.CheckDeadman(context.Background(), wedActive, stNoHB); err == nil {
		t.Fatalf("expected error on missing last_heartbeat_utc")
	}
}

func TestWP3FourSleeveConcurrencyQuotaAndAliasDedup(t *testing.T) {
	dbPath, cleanup := createTestDB(t)
	defer cleanup()

	roDB, err := OpenReadOnly(dbPath)
	if err != nil {
		t.Fatalf("open ro db: %v", err)
	}
	defer roDB.Close()

	cfg := DefaultConfig()
	cfg.MaxConcurrentPositions = 4
	cfg.MaxPositionsPerSymbol = 1
	cfg.MaxDailyTrades = 10
	cfg.DailyLockPath = filepath.Join(t.TempDir(), "DAILY_CIRCUIT_BREAKER.lock")
	cfg.KillswitchLockPath = filepath.Join(t.TempDir(), "EMERGENCY_KILLSWITCH.lock")

	gate := NewRiskGate(cfg, roDB)
	fixedNow := time.Date(2026, 7, 15, 14, 0, 0, 0, time.UTC)
	gate.SetNowFunc(func() time.Time { return fixedNow })

	insertOpen := func(id, pair string) {
		t.Helper()
		wdb, err := sql.Open("sqlite", dbPath)
		if err != nil {
			t.Fatalf("open wdb: %v", err)
		}
		defer wdb.Close()
		_, err = wdb.Exec(`INSERT INTO trades (trade_id, timestamp_entry_utc, timestamp_exit_utc, pair, pnl_usd) VALUES (?, ?, NULL, ?, NULL)`,
			id, fixedNow.Format(time.RFC3339), pair)
		if err != nil {
			t.Fatalf("insert open trade %s: %v", id, err)
		}
		_, err = wdb.Exec(`UPDATE system_state SET active_positions_count = (SELECT COUNT(*) FROM trades WHERE timestamp_exit_utc IS NULL) WHERE id = 1`)
		if err != nil {
			t.Fatalf("update active_positions_count: %v", err)
		}
	}

	makeReq := func(pair string, entry, sl, lot, cs float64) *OrderRequest {
		return &OrderRequest{
			Pair:          pair,
			Direction:     "LONG",
			LotSize:       lot,
			EntryPrice:    entry,
			SLPrice:       sl,
			AccountEquity: 10000.0,
			ContractSize:  cs,
		}
	}

	// Sleeve 1: XAUUSD -> ALLOWED
	if resp, err := gate.ValidateOrder(context.Background(), makeReq("XAUUSD", 3500, 3495, 0.05, 100)); err != nil || !resp.Allowed {
		t.Fatalf("sleeve 1 XAUUSD should be allowed, got %+v err=%v", resp, err)
	}
	insertOpen("o1", "XAUUSD")

	// Duplicate XAUUSD -> REJECT max_per_symbol_exceeded
	if resp, err := gate.ValidateOrder(context.Background(), makeReq("XAUUSD", 3500, 3495, 0.05, 100)); err != nil || resp.Allowed || resp.Reason != "max_per_symbol_exceeded" {
		t.Fatalf("duplicate XAUUSD must fail with max_per_symbol_exceeded, got %+v err=%v", resp, err)
	}

	// Sleeve 2: NDX100 -> ALLOWED
	if resp, err := gate.ValidateOrder(context.Background(), makeReq("NDX100", 20000, 19980, 0.1, 20)); err != nil || !resp.Allowed {
		t.Fatalf("sleeve 2 NDX100 should be allowed, got %+v err=%v", resp, err)
	}
	insertOpen("o2", "NDX100")

	// Alias duplicate NAS100 (matches open NDX100) -> REJECT max_per_symbol_exceeded
	if resp, err := gate.ValidateOrder(context.Background(), makeReq("NAS100", 20000, 19980, 0.1, 20)); err != nil || resp.Allowed || resp.Reason != "max_per_symbol_exceeded" {
		t.Fatalf("alias NAS100 must match open NDX100 and fail max_per_symbol_exceeded, got %+v err=%v", resp, err)
	}

	// Sleeve 3: BTCUSD -> ALLOWED
	if resp, err := gate.ValidateOrder(context.Background(), makeReq("BTCUSD", 50000, 49600, 0.1, 1)); err != nil || !resp.Allowed {
		t.Fatalf("sleeve 3 BTCUSD should be allowed, got %+v err=%v", resp, err)
	}
	insertOpen("o3", "BTCUSD")

	// Sleeve 4: USDJPY -> ALLOWED (total = 4)
	if resp, err := gate.ValidateOrder(context.Background(), makeReq("USDJPY", 150.0, 149.99, 0.04, 100000)); err != nil || !resp.Allowed {
		t.Fatalf("sleeve 4 USDJPY should be allowed, got %+v err=%v", resp, err)
	}
	insertOpen("o4", "USDJPY")

	// 5th position on brand new symbol EURUSD -> REJECT max_concurrent_exceeded
	if resp, err := gate.ValidateOrder(context.Background(), makeReq("EURUSD", 1.1000, 1.0990, 0.04, 100000)); err != nil || resp.Allowed || resp.Reason != "max_concurrent_exceeded" {
		t.Fatalf("5th position must fail with max_concurrent_exceeded, got %+v err=%v", resp, err)
	}

	// Missing contract spec stays fail-closed even when slots are open.
	cfg2 := DefaultConfig()
	cfg2.MaxConcurrentPositions = 5
	gate2 := NewRiskGate(cfg2, roDB)
	gate2.SetNowFunc(func() time.Time { return fixedNow })
	missResp, err := gate2.ValidateOrder(context.Background(), makeReq("GBPUSD", 1.2500, 1.2450, 0.01, 0))
	if err != nil || missResp.Allowed || missResp.Reason != "missing_contract_spec" {
		t.Fatalf("missing contract spec must remain fail-closed, got %+v err=%v", missResp, err)
	}

	// NaN lot size stays fail-closed.
	nanResp, err := gate2.ValidateOrder(context.Background(), makeReq("GBPUSD", 1.2500, 1.2450, math.NaN(), 100000))
	if err != nil || nanResp.Allowed {
		t.Fatalf("NaN lot size must fail closed, got %+v err=%v", nanResp, err)
	}
}

func TestWP3SSOTYAMLLoadingAndValidationBounds(t *testing.T) {
	cfg := DefaultConfig()
	yamlPath := filepath.Join("..", "..", "config", "cost_models_fundingpips_50k.yaml")
	if err := cfg.LoadSSOTYAML(yamlPath); err != nil {
		t.Fatalf("load SSOT yaml failed: %v", err)
	}
	if math.Abs(cfg.MaxDailyLossPct-0.02) > 1e-9 {
		t.Fatalf("expected MaxDailyLossPct=0.02 ratio, got %v", cfg.MaxDailyLossPct)
	}
	if math.Abs(cfg.StaticMaxDDPct-0.06) > 1e-9 {
		t.Fatalf("expected StaticMaxDDPct=0.06 ratio, got %v", cfg.StaticMaxDDPct)
	}
	if math.Abs(cfg.InitialBalanceUSD-50000.0) > 1e-9 {
		t.Fatalf("expected InitialBalanceUSD=50000.0, got %v", cfg.InitialBalanceUSD)
	}
	if cfg.CanonicalSymbol("NDX100") != "NAS100" {
		t.Fatalf("expected NDX100 alias -> NAS100, got %s", cfg.CanonicalSymbol("NDX100"))
	}
	if !cfg.IsAlwaysOpenSymbol("BTCUSD") {
		t.Fatalf("expected BTCUSD to be marked 24/7")
	}
	if cfg.IsAlwaysOpenSymbol("XAUUSD") {
		t.Fatalf("expected XAUUSD NOT to be marked 24/7")
	}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("expected valid config, got err: %v", err)
	}

	// Unit mismatch guard: percent value (6.0) instead of ratio (0.06) must fail Validate().
	badCfg := DefaultConfig()
	badCfg.StaticMaxDDPct = 6.0
	if err := badCfg.Validate(); err == nil || !strings.Contains(err.Error(), "ratio") {
		t.Fatalf("expected Validate() to reject non-ratio StaticMaxDDPct=6.0, got: %v", err)
	}
}
