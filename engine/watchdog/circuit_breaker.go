// Package main
// Module: watchdog.circuit_breaker
// Responsibility: DST-aware FundingPips daily loss soft stop + auto-unlock,
// persisted static max DD killswitch, bridge emergency close coordination signal,
// and laptop-safe deadman switch liveness monitoring.
// Owner: aeterna-risk
// Tier: A

package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"math"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	_ "time/tzdata"
)

const (
	lockTypeDailyLoss  = "daily_loss"
	lockTypeStaticDD   = "static_max_dd"
	lockTypeDeadman    = "deadman_switch"
	emergencyCloseVerb = "FORCE_CLOSE_ALL"
)

var tmpFileSeq atomic.Uint64

// DailyLockPayload structures the written DAILY_CIRCUIT_BREAKER.lock file.
type DailyLockPayload struct {
	LockType           string  `json:"lock_type"`
	TimestampUTC       string  `json:"timestamp_utc"`
	TradingDayStartUTC string  `json:"trading_day_start_utc,omitempty"`
	DayOpenBalanceUSD  float64 `json:"day_open_balance_usd,omitempty"`
	DayOpenEquityUSD   float64 `json:"day_open_equity_usd,omitempty"`
	DailyLossBaseUSD   float64 `json:"daily_loss_base_usd,omitempty"`
	EquityUSD          float64 `json:"equity_usd"`
	DailyLossUSD       float64 `json:"daily_loss_usd"`
	DailyLossPct       float64 `json:"daily_loss_pct"`
}

// EmergencyLockPayload structures the written EMERGENCY_KILLSWITCH.lock file.
type EmergencyLockPayload struct {
	LockType       string  `json:"lock_type"`
	TimestampUTC   string  `json:"timestamp_utc"`
	TriggerReason  string  `json:"trigger_reason"`
	InitialBalance float64 `json:"initial_balance_usd,omitempty"`
	PeakEquity     float64 `json:"peak_equity"`
	CurrentEquity  float64 `json:"current_equity"`
	DrawdownPct    float64 `json:"drawdown_pct"`
}

// EmergencyCloseSignal documents the atomic coordination signal emitted to the Python bridge.
// Go watchdog NEVER calls MT5 order_send directly.
type EmergencyCloseSignal struct {
	SchemaVersion  string  `json:"schema_version"`
	Action         string  `json:"action"`
	TimestampUTC   string  `json:"timestamp_utc"`
	TriggerReason  string  `json:"trigger_reason"`
	LockType       string  `json:"lock_type"`
	AccountLogin   int64   `json:"account_login,omitempty"`
	BrokerServer   string  `json:"broker_server,omitempty"`
	InitialBalance float64 `json:"initial_balance_usd,omitempty"`
	PeakEquity     float64 `json:"peak_equity_usd,omitempty"`
	CurrentEquity  float64 `json:"current_equity_usd"`
	DrawdownPct    float64 `json:"drawdown_pct"`
	Source         string  `json:"source"`
	MT5DirectOrder bool    `json:"mt5_direct_order"`
}

// EmergencyCloseHook is an optional in-process callback invoked after writing EMERGENCY_CLOSE.signal.
type EmergencyCloseHook func(ctx context.Context, sig EmergencyCloseSignal) error

// CircuitBreaker orchestrates soft stop, auto-unlock, static max DD killswitch, and deadman monitoring.
type CircuitBreaker struct {
	cfg                 *Config
	db                  DatabaseReader
	procMgr             ProcessManager
	emergencyCloseHook  EmergencyCloseHook
	peakEquity          float64
	lastCheckUTC        time.Time
	resumeGraceUntilUTC time.Time
	killswitchInFlight  bool
	hookRan             bool
	terminated          bool
	mu                  sync.Mutex
}

// NewCircuitBreaker constructs an active CircuitBreaker supervisor.
func NewCircuitBreaker(cfg *Config, db DatabaseReader, procMgr ProcessManager) *CircuitBreaker {
	return &CircuitBreaker{
		cfg:        cfg,
		db:         db,
		procMgr:    procMgr,
		peakEquity: cfg.PeakEquity,
	}
}

// SetEmergencyCloseHook registers an optional coordination hook invoked on emergency kill-switch.
func (cb *CircuitBreaker) SetEmergencyCloseHook(hook EmergencyCloseHook) {
	cb.mu.Lock()
	defer cb.mu.Unlock()
	cb.emergencyCloseHook = hook
}

// SetPeakEquity explicitly overrides the observed high-watermark equity (useful in testing).
func (cb *CircuitBreaker) SetPeakEquity(peak float64) {
	cb.mu.Lock()
	defer cb.mu.Unlock()
	cb.peakEquity = peak
}

// isFinitePositive verifies a float is finite and strictly greater than zero.
func isFinitePositive(v float64) bool {
	return !math.IsNaN(v) && !math.IsInf(v, 0) && v > 0.0
}

// isFiniteNonNegative verifies a float is finite and >= 0.
func isFiniteNonNegative(v float64) bool {
	return !math.IsNaN(v) && !math.IsInf(v, 0) && v >= 0.0
}

// CalculateDrawdownPct computes percentage drawdown from baseEquity to currentEquity.
// Returns 0.0 if baseEquity <= 0 or NaN/Inf, or currentEquity >= baseEquity.
func CalculateDrawdownPct(baseEquity, currentEquity float64) float64 {
	if !isFinitePositive(baseEquity) {
		return 0.0
	}
	if math.IsNaN(currentEquity) || math.IsInf(currentEquity, 0) {
		return 0.0
	}
	if currentEquity >= baseEquity {
		return 0.0
	}
	return ((baseEquity - currentEquity) / baseEquity) * 100.0
}

// TradingDayStartUTC returns the UTC timestamp when the FundingPips trading day
// containing nowUTC started (default: 17:00 America/New_York = 22:00 UTC winter / 21:00 UTC summer).
func TradingDayStartUTC(nowUTC time.Time, tz string, resetHour, resetMinute int) (time.Time, error) {
	loc, err := time.LoadLocation(tz)
	if err != nil {
		return time.Time{}, fmt.Errorf("load reset timezone %q: %w", tz, err)
	}
	localNow := nowUTC.UTC().In(loc)
	boundaryToday := time.Date(localNow.Year(), localNow.Month(), localNow.Day(), resetHour, resetMinute, 0, 0, loc)
	if !localNow.Before(boundaryToday) {
		return boundaryToday.UTC(), nil
	}
	prev := localNow.AddDate(0, 0, -1)
	boundaryPrev := time.Date(prev.Year(), prev.Month(), prev.Day(), resetHour, resetMinute, 0, 0, loc)
	return boundaryPrev.UTC(), nil
}

// IsFXMetalMarketClosed reports whether nowUTC falls inside the DST-aware FX/Metals weekend close
// window (Friday 17:00 America/New_York through Sunday 17:00 America/New_York).
func IsFXMetalMarketClosed(nowUTC time.Time, tz string, resetHour, resetMinute int) (bool, error) {
	loc, err := time.LoadLocation(tz)
	if err != nil {
		return false, fmt.Errorf("load market timezone %q: %w", tz, err)
	}
	localNow := nowUTC.UTC().In(loc)
	wd := localNow.Weekday()
	mins := localNow.Hour()*60 + localNow.Minute()
	resetMins := resetHour*60 + resetMinute

	switch wd {
	case time.Saturday:
		return true, nil
	case time.Friday:
		return mins >= resetMins, nil
	case time.Sunday:
		return mins < resetMins, nil
	default:
		return false, nil
	}
}

// writeLockFileAtomically writes data to a uniquely named temp file, fsyncs, closes,
// and atomically renames onto path with bounded retries for transient Windows sharing locks.
// NEVER deletes the existing lock file before replacing (avoids unlock race window).
func writeLockFileAtomically(path string, data []byte) error {
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return fmt.Errorf("create lock dir %s: %w", dir, err)
	}
	seq := tmpFileSeq.Add(1)
	tmpPath := fmt.Sprintf("%s.tmp.%d.%d.%d", path, os.Getpid(), time.Now().UnixNano(), seq)

	f, err := os.OpenFile(tmpPath, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o644)
	if err != nil {
		return fmt.Errorf("create tmp lock file: %w", err)
	}
	if _, err := f.Write(data); err != nil {
		_ = f.Close()
		_ = os.Remove(tmpPath)
		return fmt.Errorf("write tmp lock file: %w", err)
	}
	if err := f.Sync(); err != nil {
		_ = f.Close()
		_ = os.Remove(tmpPath)
		return fmt.Errorf("sync tmp lock file: %w", err)
	}
	if err := f.Close(); err != nil {
		_ = os.Remove(tmpPath)
		return fmt.Errorf("close tmp lock file: %w", err)
	}

	var lastErr error
	for attempt := 0; attempt < 5; attempt++ {
		if err := os.Rename(tmpPath, path); err == nil {
			return nil
		} else {
			lastErr = err
			time.Sleep(time.Duration(attempt+1) * 15 * time.Millisecond)
		}
	}
	_ = os.Remove(tmpPath)
	return fmt.Errorf("atomic rename %s -> %s failed: %w", tmpPath, path, lastErr)
}

// lockFileState returns (exists, err) distinguishing os.ErrNotExist from real I/O errors (fail-closed).
func lockFileState(path string) (bool, error) {
	info, err := os.Stat(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return false, nil
		}
		return true, fmt.Errorf("stat lock file %s: %w", path, err)
	}
	if info.IsDir() {
		return true, fmt.Errorf("lock path %s is a directory", path)
	}
	return true, nil
}

// fileExists checks if a file exists; fails closed (returns true) on non-NotExist I/O errors.
func fileExists(path string) bool {
	exists, _ := lockFileState(path)
	return exists
}

// autoUnlockDailyLock removes DAILY_CIRCUIT_BREAKER.lock ONLY when:
// 1. EMERGENCY_KILLSWITCH.lock does NOT exist (static DD breach stays permanently locked).
// 2. DAILY_CIRCUIT_BREAKER.lock exists and parses as a valid daily_loss lock payload.
// 3. nowUTC has crossed into a strictly newer DST-aware trading day than the lock timestamp.
func autoUnlockDailyLock(cfg *Config, nowUTC time.Time) (bool, error) {
	ksExists, ksErr := lockFileState(cfg.KillswitchLockPath)
	if ksErr != nil {
		return false, ksErr
	}
	if ksExists {
		// Never auto-unlock when hard emergency killswitch (static DD / deadman) is active.
		return false, nil
	}

	dailyExists, dailyErr := lockFileState(cfg.DailyLockPath)
	if dailyErr != nil {
		return false, dailyErr
	}
	if !dailyExists {
		return false, nil
	}

	raw, err := os.ReadFile(cfg.DailyLockPath)
	if err != nil {
		return false, fmt.Errorf("read daily lock file: %w", err)
	}
	var payload DailyLockPayload
	if err := json.Unmarshal(raw, &payload); err != nil {
		return false, fmt.Errorf("parse daily lock payload (keeping locked): %w", err)
	}
	if payload.LockType != "" && payload.LockType != lockTypeDailyLoss {
		// Defensive guard: never auto-unlock a non-daily-loss lock type.
		return false, nil
	}

	lockTime, err := parseTimestampUTC(payload.TimestampUTC)
	if err != nil {
		return false, fmt.Errorf("parse daily lock timestamp (keeping locked): %w", err)
	}

	currentDayStart, err := TradingDayStartUTC(nowUTC, cfg.DailyResetTimezone, cfg.DailyResetHour, cfg.DailyResetMinute)
	if err != nil {
		return false, err
	}
	lockDayStart, err := TradingDayStartUTC(lockTime, cfg.DailyResetTimezone, cfg.DailyResetHour, cfg.DailyResetMinute)
	if err != nil {
		return false, err
	}

	if !currentDayStart.After(lockDayStart) {
		return false, nil
	}

	if err := os.Remove(cfg.DailyLockPath); err != nil && !errors.Is(err, os.ErrNotExist) {
		return false, fmt.Errorf("remove expired daily lock file: %w", err)
	}
	log.Printf("[INFO] Auto-unlocked DAILY_CIRCUIT_BREAKER.lock: lock_day=%s new_day=%s",
		lockDayStart.Format(time.RFC3339), currentDayStart.Format(time.RFC3339))
	return true, nil
}

// CheckAndAutoUnlockDaily evaluates whether an existing daily circuit breaker lock
// should be auto-unlocked upon crossing the FundingPips DST-aware daily reset boundary.
func (cb *CircuitBreaker) CheckAndAutoUnlockDaily(nowUTC time.Time) (bool, error) {
	return autoUnlockDailyLock(cb.cfg, nowUTC)
}

// CheckDailyLoss evaluates daily loss using current wall-clock UTC.
func (cb *CircuitBreaker) CheckDailyLoss(ctx context.Context, state *SystemState) (bool, error) {
	return cb.CheckDailyLossAt(ctx, time.Now().UTC(), state)
}

// resolveDailyLossBase computes FundingPips dailyBase = max(day_open_balance_usd, day_open_equity_usd).
// Handles pre-migration NULL day_open_balance_usd with an explicit warning and WP-3 fail-closed behavior.
func resolveDailyLossBase(state *SystemState, fallbackEquity float64) (float64, float64, float64, error) {
	openBal := 0.0
	openEq := 0.0

	if state.DayOpenBalanceUSD.Valid {
		if !isFinitePositive(state.DayOpenBalanceUSD.Float64) {
			return 0.0, 0.0, 0.0, fmt.Errorf("invalid non-positive day_open_balance_usd: %v", state.DayOpenBalanceUSD.Float64)
		}
		openBal = state.DayOpenBalanceUSD.Float64
	} else {
		log.Printf("[WARN] day_open_balance_usd is NULL (pre-migration); falling back to day_open_equity_usd")
	}

	if state.DayOpenEquityUSD.Valid {
		if !isFinitePositive(state.DayOpenEquityUSD.Float64) {
			return 0.0, 0.0, 0.0, fmt.Errorf("invalid non-positive day_open_equity_usd: %v", state.DayOpenEquityUSD.Float64)
		}
		openEq = state.DayOpenEquityUSD.Float64
	} else if isFinitePositive(fallbackEquity) {
		openEq = fallbackEquity
	}

	dailyBase := openEq
	if openBal > dailyBase {
		dailyBase = openBal
	}
	return dailyBase, openBal, openEq, nil
}

// CheckDailyLossAt evaluates whether the internal daily loss cap (default 2.0%) has been breached
// against max(day_open_balance_usd, day_open_equity_usd) (including floating PnL) for the DST-aware trading day.
func (cb *CircuitBreaker) CheckDailyLossAt(ctx context.Context, nowUTC time.Time, state *SystemState) (bool, error) {
	if state == nil {
		return false, fmt.Errorf("daily loss check: nil system state")
	}
	if math.IsNaN(state.EquityUSD) || math.IsInf(state.EquityUSD, 0) ||
		math.IsNaN(state.DailyPnLUSD) || math.IsInf(state.DailyPnLUSD, 0) {
		return false, fmt.Errorf("daily loss check: invalid non-finite equity/pnl state")
	}

	dayStartUTC, err := TradingDayStartUTC(nowUTC, cb.cfg.DailyResetTimezone, cb.cfg.DailyResetHour, cb.cfg.DailyResetMinute)
	if err != nil {
		return false, err
	}

	closedLoss, dbErr := cb.db.GetDailyLossSinceUTC(ctx, dayStartUTC)
	if dbErr != nil {
		return false, fmt.Errorf("daily loss db query: %w", dbErr)
	}

	// Determine whether state.DayOpenUTC belongs to the current FundingPips trading day.
	// If Loop A has not rolled day_open_utc past NY 17:00 yet, ignore stale yesterday DailyPnLUSD
	// so we never falsely re-lock immediately after auto-unlock.
	stateInCurrentDay := true
	if state.DayOpenUTC.Valid && strings.TrimSpace(state.DayOpenUTC.String) != "" {
		dayOpenTs, parseErr := parseTimestampUTC(state.DayOpenUTC.String)
		if parseErr != nil {
			return false, fmt.Errorf("daily loss check: invalid day_open_utc %q: %w", state.DayOpenUTC.String, parseErr)
		}
		dayOpenTradingStart, tzErr := TradingDayStartUTC(dayOpenTs, cb.cfg.DailyResetTimezone, cb.cfg.DailyResetHour, cb.cfg.DailyResetMinute)
		if tzErr != nil {
			return false, tzErr
		}
		stateInCurrentDay = !dayOpenTradingStart.Before(dayStartUTC)
	}

	dailyBase, openBal, openEq, baseErr := resolveDailyLossBase(state, cb.cfg.InitialDailyEquity)
	if baseErr != nil {
		return false, fmt.Errorf("daily loss check: %w", baseErr)
	}

	if !isFinitePositive(dailyBase) {
		if !isFinitePositive(state.EquityUSD) {
			return false, nil
		}
		return false, fmt.Errorf("daily loss check: missing valid day_open_balance_usd / day_open_equity_usd")
	}

	lossUSD := closedLoss
	if stateInCurrentDay {
		if state.DailyPnLUSD < 0 && math.Abs(state.DailyPnLUSD) > lossUSD {
			lossUSD = math.Abs(state.DailyPnLUSD)
		}
		if isFinitePositive(state.EquityUSD) && dailyBase > state.EquityUSD {
			equityDrop := dailyBase - state.EquityUSD
			if equityDrop > lossUSD {
				lossUSD = equityDrop
			}
		}
	}

	lossRatio := lossUSD / dailyBase
	if lossRatio >= cb.cfg.MaxDailyLossPct {
		payload := DailyLockPayload{
			LockType:           lockTypeDailyLoss,
			TimestampUTC:       nowUTC.UTC().Format(time.RFC3339),
			TradingDayStartUTC: dayStartUTC.Format(time.RFC3339),
			DayOpenBalanceUSD:  openBal,
			DayOpenEquityUSD:   openEq,
			DailyLossBaseUSD:   dailyBase,
			EquityUSD:          state.EquityUSD,
			DailyLossUSD:       lossUSD,
			DailyLossPct:       lossRatio * 100.0,
		}
		data, err := json.MarshalIndent(payload, "", "  ")
		if err != nil {
			return false, fmt.Errorf("marshal daily lock payload: %w", err)
		}
		if err := writeLockFileAtomically(cb.cfg.DailyLockPath, data); err != nil {
			return true, fmt.Errorf("write daily lock file: %w", err)
		}
		return true, nil
	}
	return false, nil
}

// triggerEmergencyKillswitchWithState writes EMERGENCY_KILLSWITCH.lock, writes the atomic
// EMERGENCY_CLOSE.signal coordination file for the Python bridge (zero direct MT5 order_send),
// invokes any registered hook, waits bounded grace period, and then terminates Python.
func (cb *CircuitBreaker) triggerEmergencyKillswitchWithState(
	ctx context.Context,
	nowUTC time.Time,
	reason string,
	lockType string,
	initialBalance float64,
	peak float64,
	current float64,
	ddPct float64,
	state *SystemState,
) error {
	cb.mu.Lock()
	if cb.killswitchInFlight {
		cb.mu.Unlock()
		return nil
	}
	cb.killswitchInFlight = true
	hook := cb.emergencyCloseHook
	hookAlreadyRan := cb.hookRan
	alreadyTerminated := cb.terminated
	cb.mu.Unlock()
	defer func() {
		cb.mu.Lock()
		cb.killswitchInFlight = false
		cb.mu.Unlock()
	}()

	ts := nowUTC.UTC().Format(time.RFC3339)

	lockPayload := EmergencyLockPayload{
		LockType:       lockType,
		TimestampUTC:   ts,
		TriggerReason:  reason,
		InitialBalance: initialBalance,
		PeakEquity:     peak,
		CurrentEquity:  current,
		DrawdownPct:    ddPct,
	}
	lockData, err := json.MarshalIndent(lockPayload, "", "  ")
	if err != nil {
		return fmt.Errorf("marshal emergency killswitch lock payload: %w", err)
	}
	if err := writeLockFileAtomically(cb.cfg.KillswitchLockPath, lockData); err != nil {
		return fmt.Errorf("write emergency killswitch lock file: %w", err)
	}

	// Emit atomic coordination signal BEFORE terminating Python (bridge closes positions; Go never calls MT5).
	closeSig := EmergencyCloseSignal{
		SchemaVersion:  "1.0",
		Action:         emergencyCloseVerb,
		TimestampUTC:   ts,
		TriggerReason:  reason,
		LockType:       lockType,
		InitialBalance: initialBalance,
		PeakEquity:     peak,
		CurrentEquity:  current,
		DrawdownPct:    ddPct,
		Source:         "go_watchdog",
		MT5DirectOrder: false,
	}
	if state != nil {
		if state.AccountLogin.Valid {
			closeSig.AccountLogin = state.AccountLogin.Int64
		}
		if state.BrokerServer.Valid {
			closeSig.BrokerServer = strings.TrimSpace(state.BrokerServer.String)
		}
	}
	if cb.cfg.EmergencyCloseSignalPath != "" {
		sigData, err := json.MarshalIndent(closeSig, "", "  ")
		if err != nil {
			return fmt.Errorf("marshal emergency close signal: %w", err)
		}
		if err := writeLockFileAtomically(cb.cfg.EmergencyCloseSignalPath, sigData); err != nil {
			return fmt.Errorf("write emergency close signal file: %w", err)
		}
		log.Printf("[CRITICAL] Emitted EMERGENCY_CLOSE.signal (%s) for bridge liquidation", reason)
	}

	var hookErr error
	if hook != nil && !hookAlreadyRan {
		if err := hook(ctx, closeSig); err != nil {
			hookErr = err
			log.Printf("[ERROR] EmergencyCloseHook returned error: %v", err)
		} else {
			cb.mu.Lock()
			cb.hookRan = true
			cb.mu.Unlock()
		}
	}

	if cb.procMgr != nil && !alreadyTerminated {
		if cb.cfg.EmergencyCloseGracePeriod > 0 {
			select {
			case <-ctx.Done():
			case <-time.After(cb.cfg.EmergencyCloseGracePeriod):
			}
		}
		if termErr := cb.procMgr.TerminateProcess(ctx, reason); termErr != nil {
			if hookErr != nil {
				return fmt.Errorf("hook=%v; terminate=%w", hookErr, termErr)
			}
			return termErr
		}
		cb.mu.Lock()
		cb.terminated = true
		cb.mu.Unlock()
	}
	return hookErr
}

// TriggerEmergencyKillswitch records emergency lock file, emits EMERGENCY_CLOSE.signal,
// and executes process escalation.
func (cb *CircuitBreaker) TriggerEmergencyKillswitch(ctx context.Context, reason string, peak, current, ddPct float64) error {
	return cb.triggerEmergencyKillswitchWithState(ctx, time.Now().UTC(), reason, lockTypeStaticDD, cb.cfg.InitialBalanceUSD, peak, current, ddPct, nil)
}

// resolveInitialBalance returns persisted initial_balance_usd (preferred) or explicit config fallback.
func (cb *CircuitBreaker) resolveInitialBalance(state *SystemState) (float64, bool) {
	if state != nil && state.InitialBalanceUSD.Valid {
		if isFinitePositive(state.InitialBalanceUSD.Float64) {
			return state.InitialBalanceUSD.Float64, true
		}
		return 0.0, false
	}
	if isFinitePositive(cb.cfg.InitialBalanceUSD) {
		return cb.cfg.InitialBalanceUSD, true
	}
	return 0.0, false
}

// resolvePeakEquity returns the highest observed peak equity from SQLite or memory.
func (cb *CircuitBreaker) resolvePeakEquity(state *SystemState) float64 {
	cb.mu.Lock()
	defer cb.mu.Unlock()
	if state != nil && state.PeakEquityUSD.Valid && isFinitePositive(state.PeakEquityUSD.Float64) {
		if state.PeakEquityUSD.Float64 > cb.peakEquity {
			cb.peakEquity = state.PeakEquityUSD.Float64
		}
	}
	if state != nil && isFinitePositive(state.EquityUSD) && state.EquityUSD > cb.peakEquity {
		cb.peakEquity = state.EquityUSD
	}
	return cb.peakEquity
}

// CheckDrawdown enforces persisted Static Max DD (< 6.0% default) against initial_balance_usd.
// Fails closed if initial_balance_usd <= 0 or equity state is invalid/non-finite.
func (cb *CircuitBreaker) CheckDrawdown(ctx context.Context, state *SystemState) (bool, error) {
	if state == nil {
		return false, fmt.Errorf("static max dd check: nil system state")
	}
	if math.IsNaN(state.EquityUSD) || math.IsInf(state.EquityUSD, 0) {
		return false, fmt.Errorf("static max dd check: non-finite equity_usd")
	}

	initialBalance, ok := cb.resolveInitialBalance(state)
	if !ok {
		// Fail-closed error (do not silently return 0% drawdown).
		return false, fmt.Errorf("static max dd check: invalid or missing initial_balance_usd")
	}
	peak := cb.resolvePeakEquity(state)

	ddPct := 100.0
	if state.EquityUSD > 0.0 {
		ddPct = CalculateDrawdownPct(initialBalance, state.EquityUSD)
	}
	if ddPct >= cb.cfg.StaticMaxDDPct*100.0 {
		err := cb.triggerEmergencyKillswitchWithState(
			ctx,
			time.Now().UTC(),
			"static_max_dd_breached",
			lockTypeStaticDD,
			initialBalance,
			peak,
			state.EquityUSD,
			ddPct,
			state,
		)
		return true, err
	}
	return false, nil
}

// parseTimestampUTC attempts standard RFC3339 and ISO-8601 layout parsing.
func parseTimestampUTC(raw string) (time.Time, error) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return time.Time{}, fmt.Errorf("empty timestamp")
	}
	layouts := []string{
		time.RFC3339Nano,
		time.RFC3339,
		"2006-01-02T15:04:05.999999",
		"2006-01-02T15:04:05",
		"2006-01-02 15:04:05.999999",
		"2006-01-02 15:04:05",
	}
	for _, l := range layouts {
		if t, err := time.Parse(l, trimmed); err == nil {
			return t.UTC(), nil
		}
	}
	return time.Time{}, fmt.Errorf("unable to parse timestamp: %s", trimmed)
}

// isMarketClosedForOpenPositions returns true only when FX/Metals market is closed
// AND no open position belongs to a 24/7 symbol (e.g. BTCUSD).
func (cb *CircuitBreaker) isMarketClosedForOpenPositions(ctx context.Context, nowUTC time.Time) (bool, error) {
	if !cb.cfg.SkipDeadmanMarketClosed {
		return false, nil
	}
	closed, err := IsFXMetalMarketClosed(nowUTC, cb.cfg.DailyResetTimezone, cb.cfg.DailyResetHour, cb.cfg.DailyResetMinute)
	if err != nil {
		return false, err
	}
	if !closed {
		return false, nil
	}
	openSymbols, err := cb.db.GetOpenSymbols(ctx)
	if err != nil {
		return false, fmt.Errorf("deadman check open symbols: %w", err)
	}
	for _, sym := range openSymbols {
		if cb.cfg.IsAlwaysOpenSymbol(sym) {
			return false, nil
		}
	}
	return true, nil
}

// CheckDeadman inspects wall-clock last_heartbeat_utc when positions are open.
// Laptop-safe (non-VPS / non-VPN):
// - Monitors last_heartbeat_utc (NOT broker tick last_updated_utc).
// - Skips during FX/Metals weekend close when no 24/7 symbol is open.
// - Detects sleep/resume wall-clock jumps and grants configurable resume grace window.
func (cb *CircuitBreaker) CheckDeadman(ctx context.Context, nowUTC time.Time, state *SystemState) (bool, error) {
	if state == nil {
		return false, fmt.Errorf("deadman check: nil system state")
	}

	cb.mu.Lock()
	if !cb.lastCheckUTC.IsZero() && cb.cfg.DeadmanClockJumpThreshold > 0 {
		gap := nowUTC.Sub(cb.lastCheckUTC)
		if gap > cb.cfg.DeadmanClockJumpThreshold {
			cb.resumeGraceUntilUTC = nowUTC.Add(cb.cfg.DeadmanResumeGrace)
			log.Printf("[INFO] Deadman detected wall-clock jump (%v); resume grace active until %s",
				gap, cb.resumeGraceUntilUTC.UTC().Format(time.RFC3339))
		}
	}
	cb.lastCheckUTC = nowUTC
	resumeGraceUntil := cb.resumeGraceUntilUTC
	cb.mu.Unlock()

	if state.ActivePositionsCount <= 0 {
		return false, nil
	}

	marketClosed, err := cb.isMarketClosedForOpenPositions(ctx, nowUTC)
	if err != nil {
		return false, err
	}
	if marketClosed {
		return false, nil
	}

	if !resumeGraceUntil.IsZero() && nowUTC.Before(resumeGraceUntil) {
		return false, nil
	}

	if !state.LastHeartbeatUTC.Valid || strings.TrimSpace(state.LastHeartbeatUTC.String) == "" {
		return false, fmt.Errorf("deadman check: missing last_heartbeat_utc")
	}

	lastHeartbeat, err := parseTimestampUTC(state.LastHeartbeatUTC.String)
	if err != nil {
		return false, fmt.Errorf("deadman parse last_heartbeat_utc: %w", err)
	}

	elapsed := nowUTC.UTC().Sub(lastHeartbeat)
	if elapsed < 0 {
		log.Printf("[WARN] Deadman observed negative heartbeat elapsed (%v), clamping to 0 (NTP skew)", elapsed)
		elapsed = 0
	}

	if elapsed > cb.cfg.DeadmanTimeout {
		initBal, _ := cb.resolveInitialBalance(state)
		peak := cb.resolvePeakEquity(state)
		ddPct := CalculateDrawdownPct(initBal, state.EquityUSD)
		err := cb.triggerEmergencyKillswitchWithState(
			ctx,
			nowUTC,
			"deadman_switch_timeout",
			lockTypeDeadman,
			initBal,
			peak,
			state.EquityUSD,
			ddPct,
			state,
		)
		return true, err
	}

	return false, nil
}
