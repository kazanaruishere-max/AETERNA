// Package main
// Module: watchdog.main
// Responsibility: Entrypoint: SSOT config load, graceful shutdown, background ticker monitor, panic-free goroutines.
// Owner: aeterna-risk
// Tier: A

package main

import (
	"context"
	"flag"
	"log"
	"os"
	"os/signal"
	"runtime/debug"
	"syscall"
	"time"
	_ "time/tzdata"
)

// runMonitorTick performs a single 1 Hz monitoring evaluation of system state.
func runMonitorTick(ctx context.Context, cb *CircuitBreaker, db DatabaseReader) {
	defer func() {
		if r := recover(); r != nil {
			log.Printf("[PANIC_RECOVERED] Monitor tick recovered: %v\nStack:\n%s", r, debug.Stack())
		}
	}()

	nowUTC := time.Now().UTC()

	// Auto-unlock DAILY_CIRCUIT_BREAKER.lock when crossing into a new FundingPips trading day
	// (never unlocks EMERGENCY_KILLSWITCH.lock / static DD breach).
	if _, err := cb.CheckAndAutoUnlockDaily(nowUTC); err != nil {
		log.Printf("[WARN] Daily auto-unlock check failed (keeping locked): %v", err)
	}

	state, err := db.GetSystemState(ctx)
	if err != nil {
		log.Printf("[WARN] Monitor tick failed to read system_state: %v", err)
		return
	}

	if _, err := cb.CheckDailyLossAt(ctx, nowUTC, state); err != nil {
		log.Printf("[ERROR] Daily loss check failed: %v", err)
	}

	if _, err := cb.CheckDrawdown(ctx, state); err != nil {
		log.Printf("[ERROR] Drawdown check failed: %v", err)
	}

	if _, err := cb.CheckDeadman(ctx, nowUTC, state); err != nil {
		log.Printf("[ERROR] Deadman check failed: %v", err)
	}
}

// startMonitorLoop runs the background 1 Hz ticker loop panic-free until context cancel.
func startMonitorLoop(ctx context.Context, cb *CircuitBreaker, db DatabaseReader) {
	defer func() {
		if r := recover(); r != nil {
			log.Printf("[PANIC_RECOVERED] Watchdog monitor loop recovered: %v\nStack:\n%s", r, debug.Stack())
		}
	}()

	ticker := time.NewTicker(1 * time.Second)
	defer ticker.Stop()

	for {
		select {
		case <-ctx.Done():
			log.Printf("[INFO] Monitor ticker stopped via context cancellation.")
			return
		case <-ticker.C:
			runMonitorTick(ctx, cb, db)
		}
	}
}

func main() {
	cfg := DefaultConfig()

	configPathFlag := os.Getenv("AETERNA_WATCHDOG_CONFIG_PATH")
	explicitConfig := configPathFlag != ""
	if configPathFlag == "" {
		configPathFlag = cfg.SSOTConfigPath
	}

	// Parse minimal flags after loading optional SSOT YAML and env overrides.
	flag.StringVar(&cfg.SSOTConfigPath, "config", configPathFlag, "SSOT YAML config path (env AETERNA_WATCHDOG_CONFIG_PATH)")
	flag.StringVar(&cfg.IPCBindAddr, "bind", cfg.IPCBindAddr, "IPC bind address (localhost only; env AETERNA_WATCHDOG_BIND_ADDR)")
	flag.StringVar(&cfg.DBPath, "db", cfg.DBPath, "SQLite database file path")
	flag.StringVar(&cfg.PIDFilePath, "pid-file", cfg.PIDFilePath, "Python engine PID file path")
	flag.Float64Var(&cfg.MaxDailyLossPct, "daily-loss-cap", cfg.MaxDailyLossPct, "Daily loss cap ratio (e.g. 0.02 = 2%)")
	flag.Float64Var(&cfg.StaticMaxDDPct, "static-max-dd", cfg.StaticMaxDDPct, "Static max DD killswitch ratio (e.g. 0.06 = 6%)")
	flag.IntVar(&cfg.MaxConcurrentPositions, "max-concurrent", cfg.MaxConcurrentPositions, "Portfolio max concurrent positions")
	flag.IntVar(&cfg.MaxPositionsPerSymbol, "max-per-symbol", cfg.MaxPositionsPerSymbol, "Per-symbol/sleeve max concurrent positions")
	flag.Parse()

	visited := make(map[string]bool)
	flag.Visit(func(f *flag.Flag) { visited[f.Name] = true })

	// Load SSOT YAML if explicitly specified or if default file exists on disk.
	if explicitConfig || visited["config"] {
		if err := cfg.LoadSSOTYAML(cfg.SSOTConfigPath); err != nil {
			log.Fatalf("[FATAL] Failed to load SSOT YAML config: %v", err)
		}
	} else if _, err := os.Stat(cfg.SSOTConfigPath); err == nil {
		if err := cfg.LoadSSOTYAML(cfg.SSOTConfigPath); err != nil {
			log.Fatalf("[FATAL] Failed to load default SSOT YAML config: %v", err)
		}
	}

	// Overlay environment variables, then re-apply explicitly passed CLI flags so flags win.
	if err := cfg.ApplyEnvOverrides(); err != nil {
		log.Fatalf("[FATAL] Invalid environment override: %v", err)
	}
	flag.Parse()

	if err := cfg.Validate(); err != nil {
		log.Fatalf("[FATAL] Invalid watchdog configuration: %v", err)
	}

	log.Printf("[INFO] Initializing AETERNA Risk Watchdog Daemon (Go 1.22+, daily=%.2f%% static_dd=%.2f%% max_pos=%d/%d reset=%s %02d:%02d deadman=%v)...",
		cfg.MaxDailyLossPct*100.0,
		cfg.StaticMaxDDPct*100.0,
		cfg.MaxConcurrentPositions,
		cfg.MaxPositionsPerSymbol,
		cfg.DailyResetTimezone,
		cfg.DailyResetHour,
		cfg.DailyResetMinute,
		cfg.DeadmanTimeout,
	)

	db, err := OpenReadOnly(cfg.DBPath)
	if err != nil {
		log.Fatalf("[FATAL] Failed to open SQLite read-only connection: %v", err)
	}
	defer db.Close()

	procMgr := NewOSProcessManager(cfg.PIDFilePath, cfg.EmergencyLogPath, cfg.SigkillGracePeriod)
	gate := NewRiskGate(cfg, db)
	cb := NewCircuitBreaker(cfg, db, procMgr)
	srv := NewServer(cfg, gate)

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	srvErrCh := make(chan error, 1)
	go func() {
		defer func() {
			if r := recover(); r != nil {
				log.Printf("[PANIC_RECOVERED] HTTP Server runner recovered: %v\nStack:\n%s", r, debug.Stack())
			}
		}()
		if err := srv.Start(); err != nil {
			srvErrCh <- err
		}
	}()

	go startMonitorLoop(ctx, cb, db)

	sigChan := make(chan os.Signal, 1)
	signal.Notify(sigChan, os.Interrupt, syscall.SIGTERM)

	select {
	case sig := <-sigChan:
		log.Printf("[INFO] Received signal %v, commencing graceful shutdown...", sig)
	case srvErr := <-srvErrCh:
		cancel()
		log.Fatalf("[FATAL] Watchdog HTTP IPC server failed: %v", srvErr)
	}
	cancel()

	shutdownCtx, shutdownCancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer shutdownCancel()

	if err := srv.Shutdown(shutdownCtx); err != nil {
		log.Printf("[WARN] HTTP Server graceful shutdown error: %v", err)
	}
	log.Printf("[INFO] AETERNA Watchdog Daemon terminated cleanly.")
}
