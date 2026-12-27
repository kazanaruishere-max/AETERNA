// Package main
// Module: watchdog.gate
// Responsibility: Pre-entry order validation logic (auto-unlock daily lock, 4-sleeve quota,
// DST-aware daily trades, static DD state check, NaN/Inf fail-closed, contract spec enforcement).
// Owner: aeterna-risk
// Tier: A

package main

import (
	"context"
	"fmt"
	"math"
	"strings"
	"time"
)

// OrderRequest models incoming order parameters from Python trading engine.
type OrderRequest struct {
	Pair          string  `json:"pair"`
	Direction     string  `json:"direction"`
	LotSize       float64 `json:"lot_size"`
	EntryPrice    float64 `json:"entry_price"`
	SLPrice       float64 `json:"sl_price"`
	AccountEquity float64 `json:"account_equity"`
	ContractSize  float64 `json:"contract_size"`
	TickSize      float64 `json:"tick_size"`
	TickValue     float64 `json:"tick_value"`
	MagicNumber   int64   `json:"magic_number"`
}

// OrderResponse conveys the risk gate evaluation result.
type OrderResponse struct {
	Allowed bool    `json:"allowed"`
	Reason  string  `json:"reason"`
	RiskUSD float64 `json:"risk_usd"`
	RiskPct float64 `json:"risk_pct"`
}

// RiskGate enforces hard pre-entry risk constraints.
type RiskGate struct {
	cfg     *Config
	db      DatabaseReader
	nowFunc func() time.Time
}

// NewRiskGate constructs an operational RiskGate instance.
func NewRiskGate(cfg *Config, db DatabaseReader) *RiskGate {
	return &RiskGate{
		cfg: cfg,
		db:  db,
		nowFunc: func() time.Time {
			return time.Now().UTC()
		},
	}
}

// SetNowFunc overrides the wall-clock provider (for deterministic DST tests).
func (g *RiskGate) SetNowFunc(fn func() time.Time) {
	if fn != nil {
		g.nowFunc = fn
	}
}

// checkLocks verifies whether physical circuit breaker lock files exist (fail-closed on I/O errors),
// auto-unlocking DAILY_CIRCUIT_BREAKER.lock if nowUTC has crossed into a new DST-aware trading day
// while NEVER unlocking EMERGENCY_KILLSWITCH.lock.
func (g *RiskGate) checkLocks(nowUTC time.Time) (bool, error) {
	ksExists, ksErr := lockFileState(g.cfg.KillswitchLockPath)
	if ksErr != nil {
		return true, ksErr
	}
	if ksExists {
		return true, nil
	}

	dailyExists, dailyErr := lockFileState(g.cfg.DailyLockPath)
	if dailyErr != nil {
		return true, dailyErr
	}
	if !dailyExists {
		return false, nil
	}

	unlocked, unlockErr := autoUnlockDailyLock(g.cfg, nowUTC)
	if unlockErr != nil {
		// Fail-closed: keep lock active if payload/clock cannot be validated.
		return true, unlockErr
	}
	return !unlocked, nil
}

// checkConcurrency enforces account-wide quota (< MaxConcurrentPositions),
// per-symbol quota with SSOT overrides (< MaxPositionsForSymbol), and strict
// per-magic_number quota (< MaxPositionsPerMagic).
func (g *RiskGate) checkConcurrency(ctx context.Context, state *SystemState, pair string, magicNumber int64) (string, error) {
	if state.ActivePositionsCount >= g.cfg.MaxConcurrentPositions {
		return "max_concurrent_exceeded", nil
	}
	openCount, err := g.db.GetOpenPositionsCount(ctx)
	if err != nil {
		return "database_error", fmt.Errorf("check open positions count: %w", err)
	}
	if openCount >= g.cfg.MaxConcurrentPositions {
		return "max_concurrent_exceeded", nil
	}
	symCount, err := g.db.GetOpenPositionsCountBySymbol(ctx, pair, g.cfg.CanonicalSymbol)
	if err != nil {
		return "database_error", fmt.Errorf("check open positions count for %s: %w", pair, err)
	}
	if symCount >= g.cfg.MaxPositionsForSymbol(pair) {
		return "max_per_symbol_exceeded", nil
	}
	if magicNumber > 0 {
		magicCount, err := g.db.GetOpenPositionsCountByMagic(ctx, magicNumber)
		if err != nil {
			return "database_error", fmt.Errorf("check open positions count for magic %d: %w", magicNumber, err)
		}
		if magicCount >= g.cfg.MaxPositionsPerMagic {
			return "max_per_magic_exceeded", nil
		}
	}
	return "", nil
}

// checkDailyTrades verifies if maximum allowed trades for the DST-aware FundingPips trading day has been reached.
func (g *RiskGate) checkDailyTrades(ctx context.Context, nowUTC time.Time, state *SystemState) (bool, error) {
	dayStartUTC, err := TradingDayStartUTC(nowUTC, g.cfg.DailyResetTimezone, g.cfg.DailyResetHour, g.cfg.DailyResetMinute)
	if err != nil {
		return true, err
	}

	stateInCurrentDay := true
	if state.DayOpenUTC.Valid && strings.TrimSpace(state.DayOpenUTC.String) != "" {
		dayOpenTs, parseErr := parseTimestampUTC(state.DayOpenUTC.String)
		if parseErr != nil {
			return true, fmt.Errorf("invalid day_open_utc %q: %w", state.DayOpenUTC.String, parseErr)
		}
		dayOpenStart, tzErr := TradingDayStartUTC(dayOpenTs, g.cfg.DailyResetTimezone, g.cfg.DailyResetHour, g.cfg.DailyResetMinute)
		if tzErr != nil {
			return true, tzErr
		}
		stateInCurrentDay = !dayOpenStart.Before(dayStartUTC)
	}

	if stateInCurrentDay && state.TradesTodayCount >= g.cfg.MaxDailyTrades {
		return true, nil
	}
	tradesCount, err := g.db.GetTradesCountSinceUTC(ctx, dayStartUTC)
	if err != nil {
		return false, fmt.Errorf("check trades count since %s: %w", dayStartUTC.Format(time.RFC3339), err)
	}
	return tradesCount >= g.cfg.MaxDailyTrades, nil
}

// ValidateOrder performs fail-fast deterministic checks on a candidate order.
func (g *RiskGate) ValidateOrder(ctx context.Context, req *OrderRequest) (*OrderResponse, error) {
	nowUTC := g.nowFunc().UTC()

	locked, lockErr := g.checkLocks(nowUTC)
	if locked {
		return &OrderResponse{Allowed: false, Reason: "circuit_breaker_lock_active"}, lockErr
	}

	if req == nil {
		return &OrderResponse{Allowed: false, Reason: "invalid_order_parameters"}, nil
	}

	state, err := g.db.GetSystemState(ctx)
	if err != nil {
		return &OrderResponse{Allowed: false, Reason: "system_state_not_normal"}, err
	}

	// Fail-closed if persisted initial_balance_usd is invalid (even if YAML fallback > 0),
	// or if both DB and config lack a finite positive initial_balance_usd.
	if state.InitialBalanceUSD.Valid {
		if !isFinitePositive(state.InitialBalanceUSD.Float64) {
			return &OrderResponse{Allowed: false, Reason: "invalid_initial_balance"}, nil
		}
	} else if !isFinitePositive(g.cfg.InitialBalanceUSD) {
		return &OrderResponse{Allowed: false, Reason: "invalid_initial_balance"}, nil
	}

	if !isFinitePositive(state.EquityUSD) {
		return &OrderResponse{Allowed: false, Reason: "account_bankrupt"}, nil
	}

	// Pre-entry FundingPips daily loss guard: dailyBase = max(day_open_balance_usd, day_open_equity_usd).
	// Pre-migration NULL day_open_balance_usd logs a warning and falls back to valid day_open_equity_usd.
	dailyBase, _, _, baseErr := resolveDailyLossBase(state, g.cfg.InitialDailyEquity)
	if baseErr != nil {
		return &OrderResponse{Allowed: false, Reason: "invalid_daily_open_base"}, nil
	}
	if !isFinitePositive(dailyBase) {
		return &OrderResponse{Allowed: false, Reason: "invalid_daily_open_base"}, nil
	}
	if g.cfg.MaxDailyLossPct > 0 {
		stateInCurrentDay := true
		dayStartUTC, tzErr := TradingDayStartUTC(nowUTC, g.cfg.DailyResetTimezone, g.cfg.DailyResetHour, g.cfg.DailyResetMinute)
		if tzErr != nil {
			return &OrderResponse{Allowed: false, Reason: "database_error"}, tzErr
		}
		if state.DayOpenUTC.Valid && strings.TrimSpace(state.DayOpenUTC.String) != "" {
			dayOpenTs, parseErr := parseTimestampUTC(state.DayOpenUTC.String)
			if parseErr != nil {
				return &OrderResponse{Allowed: false, Reason: "database_error"}, fmt.Errorf("invalid day_open_utc %q: %w", state.DayOpenUTC.String, parseErr)
			}
			dayOpenStart, startErr := TradingDayStartUTC(dayOpenTs, g.cfg.DailyResetTimezone, g.cfg.DailyResetHour, g.cfg.DailyResetMinute)
			if startErr != nil {
				return &OrderResponse{Allowed: false, Reason: "database_error"}, startErr
			}
			stateInCurrentDay = !dayOpenStart.Before(dayStartUTC)
		}
		if stateInCurrentDay {
			dailyDrop := dailyBase - state.EquityUSD
			if dailyDrop < 0 {
				dailyDrop = 0
			}
			if state.DailyPnLUSD < 0 && math.Abs(state.DailyPnLUSD) > dailyDrop {
				dailyDrop = math.Abs(state.DailyPnLUSD)
			}
			if dailyDrop > 0 && (dailyDrop/dailyBase) >= g.cfg.MaxDailyLossPct {
				return &OrderResponse{Allowed: false, Reason: "daily_loss_limit_exceeded"}, nil
			}
		}
	}

	if strings.TrimSpace(req.Pair) == "" {
		return &OrderResponse{Allowed: false, Reason: "missing_pair"}, nil
	}

	if reason, err := g.checkConcurrency(ctx, state, req.Pair, req.MagicNumber); err != nil || reason != "" {
		if err != nil {
			return &OrderResponse{Allowed: false, Reason: "database_error"}, err
		}
		return &OrderResponse{Allowed: false, Reason: reason}, nil
	}

	if maxed, err := g.checkDailyTrades(ctx, nowUTC, state); err != nil || maxed {
		if err != nil {
			return &OrderResponse{Allowed: false, Reason: "database_error"}, err
		}
		return &OrderResponse{Allowed: false, Reason: "max_daily_trades_exceeded"}, nil
	}

	if !isFinitePositive(req.AccountEquity) {
		return &OrderResponse{Allowed: false, Reason: "account_bankrupt"}, nil
	}

	if !isFinitePositive(req.LotSize) || !isFinitePositive(req.EntryPrice) || !isFinitePositive(req.SLPrice) || req.EntryPrice == req.SLPrice {
		return &OrderResponse{Allowed: false, Reason: "invalid_order_parameters"}, nil
	}

	dir := strings.ToUpper(strings.TrimSpace(req.Direction))
	switch dir {
	case "LONG", "BUY":
		if req.SLPrice >= req.EntryPrice {
			return &OrderResponse{Allowed: false, Reason: "invalid_bracket"}, nil
		}
	case "SHORT", "SELL":
		if req.SLPrice <= req.EntryPrice {
			return &OrderResponse{Allowed: false, Reason: "invalid_bracket"}, nil
		}
	default:
		return &OrderResponse{Allowed: false, Reason: "invalid_direction"}, nil
	}

	var riskUSD float64
	if isFinitePositive(req.TickSize) && isFinitePositive(req.TickValue) {
		riskUSD = (math.Abs(req.EntryPrice-req.SLPrice) / req.TickSize) * req.TickValue * req.LotSize
	} else if isFinitePositive(req.ContractSize) {
		riskUSD = math.Abs(req.EntryPrice-req.SLPrice) * req.LotSize * req.ContractSize
	} else {
		return &OrderResponse{Allowed: false, Reason: "missing_contract_spec"}, nil
	}
	if !isFiniteNonNegative(riskUSD) {
		return &OrderResponse{Allowed: false, Reason: "invalid_order_parameters"}, nil
	}

	// Conservative equity basis: use the lower of caller equity and persisted system_state.equity_usd
	// so a stale/inflated caller equity cannot bypass the 0.5% risk cap.
	effectiveEquity := req.AccountEquity
	if state.EquityUSD < effectiveEquity {
		effectiveEquity = state.EquityUSD
	}

	riskPct := riskUSD / effectiveEquity
	if !isFiniteNonNegative(riskPct) {
		return &OrderResponse{Allowed: false, Reason: "invalid_order_parameters"}, nil
	}
	if riskPct > g.cfg.RiskLimitEpsilonForMagic(req.MagicNumber) {
		return &OrderResponse{Allowed: false, Reason: "risk_limit_exceeded", RiskUSD: riskUSD, RiskPct: riskPct}, nil
	}

	if state.State != "NORMAL" {
		return &OrderResponse{Allowed: false, Reason: "system_state_not_normal", RiskUSD: riskUSD, RiskPct: riskPct}, nil
	}

	return &OrderResponse{Allowed: true, Reason: "OK", RiskUSD: riskUSD, RiskPct: riskPct}, nil
}
