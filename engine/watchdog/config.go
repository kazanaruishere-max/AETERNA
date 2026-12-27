// Package main
// Module: watchdog.config
// Responsibility: Financial risk invariants, SSOT config/env loading, and daemon runtime configuration.
// Owner: aeterna-risk
// Tier: A

package main

import (
	"bufio"
	"fmt"
	"math"
	"os"
	"strconv"
	"strings"
	"time"
)

// Canonical FundingPips internal guardrail defaults (all ratios are 0.0..1.0).
const (
	// RiskPerTradeLimitPct defines the maximum risk per single trade (0.5% ratio).
	RiskPerTradeLimitPct = 0.005

	// RiskLimitEpsilon defines floating point tolerance threshold for 0.5% risk (0.0050001).
	RiskLimitEpsilon = 0.0050001

	// MaxDailyLossPct defines the internal daily loss soft-stop threshold (2.0% ratio).
	MaxDailyLossPct = 0.02

	// StaticMaxDDPct defines the internal static max drawdown killswitch threshold (6.0% ratio)
	// measured against persisted system_state.initial_balance_usd.
	StaticMaxDDPct = 0.06

	// MaxConcurrentPositions defines the default portfolio concurrency quota (4 sleeves).
	MaxConcurrentPositions = 4

	// MaxPositionsPerSymbol defines the default per-symbol/sleeve concurrency quota (1 per sleeve).
	MaxPositionsPerSymbol = 1

	// MaxPositionsPerMagic defines the strict per-magic_number concurrency quota (1 per sleeve).
	MaxPositionsPerMagic = 1

	// MaxDailyTrades defines the maximum trades allowed per FundingPips trading day.
	MaxDailyTrades = 5

	// DefaultDailyResetTimezone defines the DST-aware timezone for FundingPips daily reset.
	DefaultDailyResetTimezone = "America/New_York"

	// DefaultDailyResetHour defines the reset hour in DefaultDailyResetTimezone (17:00 NY = 22:00 UTC winter / 21:00 UTC summer).
	DefaultDailyResetHour = 17

	// DefaultDailyResetMinute defines the reset minute in DefaultDailyResetTimezone.
	DefaultDailyResetMinute = 0

	// DefaultDeadmanTimeout defines max permissible wall-clock heartbeat silence while a position is open.
	// Set to 180s to avoid false kill-switches on brief home Wi-Fi drops (non-VPS / non-VPN).
	DefaultDeadmanTimeout = 180 * time.Second

	// DefaultDeadmanResumeGrace defines the reconnect grace window after a detected laptop sleep/resume clock jump.
	DefaultDeadmanResumeGrace = 120 * time.Second

	// DefaultDeadmanClockJumpThreshold detects host sleep/resume when gap between consecutive checks exceeds this value.
	DefaultDeadmanClockJumpThreshold = 15 * time.Second

	// DefaultEmergencyCloseGracePeriod defines how long watchdog waits after emitting
	// EMERGENCY_CLOSE.signal before terminating the Python process.
	DefaultEmergencyCloseGracePeriod = 3 * time.Second

	// DefaultSigkillGracePeriod defines the grace duration between SIGTERM and SIGKILL.
	DefaultSigkillGracePeriod = 5 * time.Second

	// DefaultIPCBindAddr defines the private localhost interface for Python-Go IPC.
	DefaultIPCBindAddr = "127.0.0.1:20129"

	// DefaultSSOTConfigPath defines the default FundingPips SSOT YAML config file path.
	DefaultSSOTConfigPath = "config/cost_models_fundingpips_50k.yaml"

	// DefaultDBPath defines the canonical SQLite WAL database file path.
	DefaultDBPath = "data/trading.db"

	// DefaultDailyLockPath defines physical lock file path for Daily Circuit Breaker soft stop.
	DefaultDailyLockPath = "data/DAILY_CIRCUIT_BREAKER.lock"

	// DefaultKillswitchLockPath defines physical lock file path for Hard Emergency Killswitch.
	DefaultKillswitchLockPath = "data/EMERGENCY_KILLSWITCH.lock"

	// DefaultEmergencyCloseSignalPath defines the atomic bridge coordination signal file path.
	// Go watchdog NEVER sends MT5 orders directly; it writes this signal for the Python bridge.
	DefaultEmergencyCloseSignalPath = "data/EMERGENCY_CLOSE.signal"

	// DefaultPIDFilePath defines file path storing Python engine PID for process tracking.
	DefaultPIDFilePath = "data/python_engine.pid"

	// DefaultEmergencyLogPath defines dedicated log path for critical watchdog interventions.
	DefaultEmergencyLogPath = "logs/watchdog_emergency.log"
)

// Config encapsulates operational limits, timeouts, DST reset rules, and file paths.
// All drawdown and daily-loss thresholds are ratios (e.g. 0.02 = 2.0%, 0.06 = 6.0%).
type Config struct {
	RiskPerTradeLimitPct           float64
	RiskLimitEpsilon               float64
	RiskPerTradeMagicOverrides     map[int64]float64
	MaxDailyLossPct                float64
	StaticMaxDDPct            float64
	MaxConcurrentPositions         int
	MaxPositionsPerSymbol          int
	MaxPositionsPerMagic           int
	MaxPositionsPerSymbolOverrides map[string]int
	MaxDailyTrades                 int
	DailyResetTimezone        string
	DailyResetHour            int
	DailyResetMinute          int
	DeadmanTimeout            time.Duration
	DeadmanResumeGrace        time.Duration
	DeadmanClockJumpThreshold time.Duration
	SkipDeadmanMarketClosed   bool
	AlwaysOpenSymbols         map[string]bool
	SymbolAliases             map[string]string
	EmergencyCloseGracePeriod time.Duration
	SigkillGracePeriod        time.Duration
	IPCBindAddr               string
	SSOTConfigPath            string
	DBPath                    string
	DailyLockPath             string
	KillswitchLockPath        string
	EmergencyCloseSignalPath  string
	PIDFilePath               string
	EmergencyLogPath          string
	InitialDailyEquity        float64
	InitialBalanceUSD         float64
	PeakEquity                float64
}

// DefaultConfig instantiates a Config populated with FundingPips internal SSOT defaults.
func DefaultConfig() *Config {
	return &Config{
		RiskPerTradeLimitPct:           RiskPerTradeLimitPct,
		RiskLimitEpsilon:               RiskLimitEpsilon,
		RiskPerTradeMagicOverrides:     map[int64]float64{},
		MaxDailyLossPct:                MaxDailyLossPct,
		StaticMaxDDPct:            StaticMaxDDPct,
		MaxConcurrentPositions:         MaxConcurrentPositions,
		MaxPositionsPerSymbol:          MaxPositionsPerSymbol,
		MaxPositionsPerMagic:           MaxPositionsPerMagic,
		MaxPositionsPerSymbolOverrides: map[string]int{},
		MaxDailyTrades:                 MaxDailyTrades,
		DailyResetTimezone:        DefaultDailyResetTimezone,
		DailyResetHour:            DefaultDailyResetHour,
		DailyResetMinute:          DefaultDailyResetMinute,
		DeadmanTimeout:            DefaultDeadmanTimeout,
		DeadmanResumeGrace:        DefaultDeadmanResumeGrace,
		DeadmanClockJumpThreshold: DefaultDeadmanClockJumpThreshold,
		SkipDeadmanMarketClosed:   true,
		AlwaysOpenSymbols: map[string]bool{
			"BTCUSD":  true,
			"BTCUSDM": true,
			"ETHUSD":  true,
			"ETHUSDM": true,
		},
		SymbolAliases: map[string]string{
			"NDX100": "NAS100",
			"USTEC":  "NAS100",
			"USTECM": "NAS100",
		},
		EmergencyCloseGracePeriod: DefaultEmergencyCloseGracePeriod,
		SigkillGracePeriod:        DefaultSigkillGracePeriod,
		IPCBindAddr:               DefaultIPCBindAddr,
		SSOTConfigPath:            DefaultSSOTConfigPath,
		DBPath:                    DefaultDBPath,
		DailyLockPath:             DefaultDailyLockPath,
		KillswitchLockPath:        DefaultKillswitchLockPath,
		EmergencyCloseSignalPath:  DefaultEmergencyCloseSignalPath,
		PIDFilePath:               DefaultPIDFilePath,
		EmergencyLogPath:          DefaultEmergencyLogPath,
		InitialDailyEquity:        0.0,
		InitialBalanceUSD:         0.0,
		PeakEquity:                0.0,
	}
}

// CanonicalSymbol normalizes trim/case and resolves known broker symbol aliases.
func (c *Config) CanonicalSymbol(sym string) string {
	norm := strings.ToUpper(strings.TrimSpace(sym))
	if norm == "" {
		return ""
	}
	if c != nil && c.SymbolAliases != nil {
		if canonical, ok := c.SymbolAliases[norm]; ok {
			return strings.ToUpper(strings.TrimSpace(canonical))
		}
	}
	return norm
}

// RiskLimitEpsilonForMagic returns the per-magic risk cap epsilon override when configured,
// otherwise strictly returns the global RiskLimitEpsilon (0.50% default).
func (c *Config) RiskLimitEpsilonForMagic(magicNumber int64) float64 {
	if c == nil {
		return RiskLimitEpsilon
	}
	if magicNumber > 0 && c.RiskPerTradeMagicOverrides != nil {
		if capPct, ok := c.RiskPerTradeMagicOverrides[magicNumber]; ok && capPct > 0 {
			return capPct + 1e-7
		}
	}
	return c.RiskLimitEpsilon
}

// MaxPositionsForSymbol returns the effective per-symbol position quota (override or default).
func (c *Config) MaxPositionsForSymbol(sym string) int {
	if c == nil {
		return MaxPositionsPerSymbol
	}
	canon := c.CanonicalSymbol(sym)
	raw := strings.ToUpper(strings.TrimSpace(sym))
	if c.MaxPositionsPerSymbolOverrides != nil {
		if lim, ok := c.MaxPositionsPerSymbolOverrides[canon]; ok && lim > 0 {
			return lim
		}
		if lim, ok := c.MaxPositionsPerSymbolOverrides[raw]; ok && lim > 0 {
			return lim
		}
	}
	return c.MaxPositionsPerSymbol
}

// IsAlwaysOpenSymbol reports whether a symbol trades 24/7 (e.g. BTCUSD).
func (c *Config) IsAlwaysOpenSymbol(sym string) bool {
	norm := strings.ToUpper(strings.TrimSpace(sym))
	canon := c.CanonicalSymbol(sym)
	if c == nil || c.AlwaysOpenSymbols == nil {
		return false
	}
	return c.AlwaysOpenSymbols[norm] || c.AlwaysOpenSymbols[canon]
}

// stripYAMLComment strips inline YAML comments outside quotes.
func stripYAMLComment(s string) string {
	inSingle := false
	inDouble := false
	for i := 0; i < len(s); i++ {
		ch := s[i]
		if ch == '\'' && !inDouble {
			inSingle = !inSingle
		} else if ch == '"' && !inSingle {
			inDouble = !inDouble
		} else if ch == '#' && !inSingle && !inDouble {
			return strings.TrimSpace(s[:i])
		}
	}
	return strings.TrimSpace(s)
}

// LoadSSOTYAML parses flat FundingPips guardrail fields and instrument metadata
// from the SSOT YAML file without introducing external dependencies.
// YAML percent values (e.g. internal_daily_loss_cap_pct: 2.0) are converted to ratios (0.02).
func (c *Config) LoadSSOTYAML(path string) error {
	f, err := os.Open(path)
	if err != nil {
		return fmt.Errorf("open ssot yaml %s: %w", path, err)
	}
	defer f.Close()

	section := ""
	subSection := ""
	currentInstrument := ""
	activeRiskProfile := ""
	profileMagicOverrides := make(map[string]map[int64]float64)
	inMagicOverrides := false
	scanner := bufio.NewScanner(f)
	for scanner.Scan() {
		raw := scanner.Text()
		trimmed := stripYAMLComment(raw)
		if trimmed == "" {
			continue
		}
		indent := len(raw) - len(strings.TrimLeft(raw, " "))
		parts := strings.SplitN(trimmed, ":", 2)
		if len(parts) != 2 {
			continue
		}
		key := strings.TrimSpace(parts[0])
		val := strings.Trim(strings.TrimSpace(parts[1]), `"'`)

		if indent == 0 {
			section = key
			subSection = ""
			currentInstrument = ""
			if key == "active_risk_profile" && val != "" {
				activeRiskProfile = val
			}
			continue
		}
		if section == "concurrency" {
			if indent == 2 {
				switch key {
				case "max_concurrent_positions":
					n, parseErr := strconv.Atoi(val)
					if parseErr != nil {
						return fmt.Errorf("parse max_concurrent_positions: %w", parseErr)
					}
					c.MaxConcurrentPositions = n
				case "max_positions_per_symbol":
					n, parseErr := strconv.Atoi(val)
					if parseErr != nil {
						return fmt.Errorf("parse max_positions_per_symbol: %w", parseErr)
					}
					c.MaxPositionsPerSymbol = n
				case "max_positions_per_magic":
					n, parseErr := strconv.Atoi(val)
					if parseErr != nil {
						return fmt.Errorf("parse max_positions_per_magic: %w", parseErr)
					}
					c.MaxPositionsPerMagic = n
				case "max_positions_per_symbol_overrides":
					subSection = "overrides"
				}
			} else if indent == 4 && subSection == "overrides" {
				n, parseErr := strconv.Atoi(val)
				if parseErr != nil {
					return fmt.Errorf("parse symbol override %s: %w", key, parseErr)
				}
				if c.MaxPositionsPerSymbolOverrides == nil {
					c.MaxPositionsPerSymbolOverrides = make(map[string]int)
				}
				c.MaxPositionsPerSymbolOverrides[strings.ToUpper(key)] = n
			}
			continue
		}
		if section == "baseline4_risk_profiles" {
			if indent == 2 {
				subSection = key
				inMagicOverrides = false
			} else if indent == 4 && subSection != "" {
				if key == "risk_per_trade_magic_overrides" {
					inMagicOverrides = true
				} else {
					inMagicOverrides = false
				}
			} else if indent == 6 && subSection != "" && inMagicOverrides {
				magic, mErr := strconv.ParseInt(key, 10, 64)
				if mErr != nil {
					return fmt.Errorf("parse magic override key %q for %s: %w", key, subSection, mErr)
				}
				fVal, parseErr := strconv.ParseFloat(val, 64)
				if parseErr != nil {
					return fmt.Errorf("parse magic override value for %s/%d: %w", subSection, magic, parseErr)
				}
				if profileMagicOverrides[subSection] == nil {
					profileMagicOverrides[subSection] = make(map[int64]float64)
				}
				profileMagicOverrides[subSection][magic] = fVal
			}
			continue
		}
		if section == "challenge_rules_50k" && indent == 2 {
			switch key {
			case "internal_daily_loss_cap_pct":
				pct, parseErr := strconv.ParseFloat(val, 64)
				if parseErr != nil {
					return fmt.Errorf("parse internal_daily_loss_cap_pct: %w", parseErr)
				}
				c.MaxDailyLossPct = pct / 100.0
			case "internal_p95_dd_target_pct", "internal_static_max_dd_pct":
				pct, parseErr := strconv.ParseFloat(val, 64)
				if parseErr != nil {
					return fmt.Errorf("parse %s: %w", key, parseErr)
				}
				c.StaticMaxDDPct = pct / 100.0
			case "initial_balance_usd":
				bal, parseErr := strconv.ParseFloat(val, 64)
				if parseErr != nil {
					return fmt.Errorf("parse initial_balance_usd: %w", parseErr)
				}
				c.InitialBalanceUSD = bal
			}
			continue
		}
		if section == "instruments" {
			if indent == 2 {
				currentInstrument = strings.ToUpper(key)
			} else if indent == 4 && currentInstrument != "" {
				switch key {
				case "broker_symbol":
					brokerSym := strings.ToUpper(val)
					if brokerSym != "" && brokerSym != currentInstrument {
						if c.SymbolAliases == nil {
							c.SymbolAliases = make(map[string]string)
						}
						c.SymbolAliases[brokerSym] = currentInstrument
					}
				case "is_24_7":
					if c.AlwaysOpenSymbols == nil {
						c.AlwaysOpenSymbols = make(map[string]bool)
					}
					if strings.EqualFold(val, "true") {
						c.AlwaysOpenSymbols[currentInstrument] = true
					} else if strings.EqualFold(val, "false") {
						delete(c.AlwaysOpenSymbols, currentInstrument)
					}
				}
			}
		}
	}
	if err := scanner.Err(); err != nil {
		return fmt.Errorf("scan ssot yaml %s: %w", path, err)
	}
	if activeRiskProfile != "" {
		if overrides, ok := profileMagicOverrides[activeRiskProfile]; ok {
			if c.RiskPerTradeMagicOverrides == nil {
				c.RiskPerTradeMagicOverrides = make(map[int64]float64)
			}
			for magic, capPct := range overrides {
				c.RiskPerTradeMagicOverrides[magic] = capPct
			}
		}
	}
	return nil
}

// ApplyEnvOverrides overlays explicit environment variables onto Config (fail-fast on malformed values).
func (c *Config) ApplyEnvOverrides() error {
	if v := strings.TrimSpace(os.Getenv("AETERNA_WATCHDOG_BIND_ADDR")); v != "" {
		c.IPCBindAddr = v
	}
	if v := strings.TrimSpace(os.Getenv("AETERNA_DB_PATH")); v != "" {
		c.DBPath = v
	}
	if v := strings.TrimSpace(os.Getenv("AETERNA_DAILY_LOSS_CAP_PCT")); v != "" {
		f, err := strconv.ParseFloat(v, 64)
		if err != nil {
			return fmt.Errorf("invalid AETERNA_DAILY_LOSS_CAP_PCT %q: %w", v, err)
		}
		c.MaxDailyLossPct = f
	}
	if v := strings.TrimSpace(os.Getenv("AETERNA_STATIC_MAX_DD_PCT")); v != "" {
		f, err := strconv.ParseFloat(v, 64)
		if err != nil {
			return fmt.Errorf("invalid AETERNA_STATIC_MAX_DD_PCT %q: %w", v, err)
		}
		c.StaticMaxDDPct = f
	}
	if v := strings.TrimSpace(os.Getenv("AETERNA_MAX_CONCURRENT_POSITIONS")); v != "" {
		n, err := strconv.Atoi(v)
		if err != nil {
			return fmt.Errorf("invalid AETERNA_MAX_CONCURRENT_POSITIONS %q: %w", v, err)
		}
		c.MaxConcurrentPositions = n
	}
	if v := strings.TrimSpace(os.Getenv("AETERNA_MAX_PER_SYMBOL_POSITIONS")); v != "" {
		n, err := strconv.Atoi(v)
		if err != nil {
			return fmt.Errorf("invalid AETERNA_MAX_PER_SYMBOL_POSITIONS %q: %w", v, err)
		}
		c.MaxPositionsPerSymbol = n
	}
	if v := strings.TrimSpace(os.Getenv("AETERNA_DAILY_RESET_TZ")); v != "" {
		c.DailyResetTimezone = v
	}
	if v := strings.TrimSpace(os.Getenv("AETERNA_DEADMAN_TIMEOUT_SEC")); v != "" {
		sec, err := strconv.Atoi(v)
		if err != nil {
			return fmt.Errorf("invalid AETERNA_DEADMAN_TIMEOUT_SEC %q: %w", v, err)
		}
		c.DeadmanTimeout = time.Duration(sec) * time.Second
	}
	if v := strings.TrimSpace(os.Getenv("AETERNA_DEADMAN_RESUME_GRACE_SEC")); v != "" {
		sec, err := strconv.Atoi(v)
		if err != nil {
			return fmt.Errorf("invalid AETERNA_DEADMAN_RESUME_GRACE_SEC %q: %w", v, err)
		}
		c.DeadmanResumeGrace = time.Duration(sec) * time.Second
	}
	if v := strings.TrimSpace(os.Getenv("AETERNA_EMERGENCY_CLOSE_SIGNAL_PATH")); v != "" {
		c.EmergencyCloseSignalPath = v
	}
	return nil
}

// Validate enforces fail-fast unit and bounds checks on all critical risk parameters.
func (c *Config) Validate() error {
	if math.IsNaN(c.MaxDailyLossPct) || math.IsInf(c.MaxDailyLossPct, 0) || c.MaxDailyLossPct <= 0.0 || c.MaxDailyLossPct >= 1.0 {
		return fmt.Errorf("MaxDailyLossPct must be a ratio in (0, 1), got %v", c.MaxDailyLossPct)
	}
	if math.IsNaN(c.StaticMaxDDPct) || math.IsInf(c.StaticMaxDDPct, 0) || c.StaticMaxDDPct <= 0.0 || c.StaticMaxDDPct >= 1.0 {
		return fmt.Errorf("StaticMaxDDPct must be a ratio in (0, 1), got %v", c.StaticMaxDDPct)
	}
	if c.MaxConcurrentPositions <= 0 {
		return fmt.Errorf("MaxConcurrentPositions must be > 0, got %d", c.MaxConcurrentPositions)
	}
	if c.MaxPositionsPerSymbol <= 0 || c.MaxPositionsPerSymbol > c.MaxConcurrentPositions {
		return fmt.Errorf("MaxPositionsPerSymbol must be in [1, %d], got %d", c.MaxConcurrentPositions, c.MaxPositionsPerSymbol)
	}
	if c.MaxPositionsPerMagic <= 0 || c.MaxPositionsPerMagic > c.MaxConcurrentPositions {
		return fmt.Errorf("MaxPositionsPerMagic must be in [1, %d], got %d", c.MaxConcurrentPositions, c.MaxPositionsPerMagic)
	}
	for sym, lim := range c.MaxPositionsPerSymbolOverrides {
		if lim <= 0 || lim > c.MaxConcurrentPositions {
			return fmt.Errorf("MaxPositionsPerSymbolOverrides[%s] must be in [1, %d], got %d", sym, c.MaxConcurrentPositions, lim)
		}
	}
	for magic, capPct := range c.RiskPerTradeMagicOverrides {
		if magic <= 0 {
			return fmt.Errorf("RiskPerTradeMagicOverrides key must be > 0, got %d", magic)
		}
		if math.IsNaN(capPct) || math.IsInf(capPct, 0) || capPct <= 0.0 || capPct > 0.01 {
			return fmt.Errorf("RiskPerTradeMagicOverrides[%d] must be in (0, 0.01], got %v", magic, capPct)
		}
	}
	if c.MaxDailyTrades <= 0 {
		return fmt.Errorf("MaxDailyTrades must be > 0, got %d", c.MaxDailyTrades)
	}
	if c.DeadmanTimeout <= 0 {
		return fmt.Errorf("DeadmanTimeout must be > 0, got %v", c.DeadmanTimeout)
	}
	if c.DeadmanResumeGrace < 0 {
		return fmt.Errorf("DeadmanResumeGrace must be >= 0, got %v", c.DeadmanResumeGrace)
	}
	if c.DailyResetHour < 0 || c.DailyResetHour > 23 || c.DailyResetMinute < 0 || c.DailyResetMinute > 59 {
		return fmt.Errorf("invalid daily reset time %02d:%02d", c.DailyResetHour, c.DailyResetMinute)
	}
	if _, err := time.LoadLocation(c.DailyResetTimezone); err != nil {
		return fmt.Errorf("invalid DailyResetTimezone %q: %w", c.DailyResetTimezone, err)
	}
	return nil
}
