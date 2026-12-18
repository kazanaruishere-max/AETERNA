# AETERNA Quant Engine — Beta Development Repository

> **Repository role:** `AETERNA` is the beta development source of truth. Public release artifacts are published only to `OpenAeterna`. Development updates, task packets, gate evidence, and research briefs belong here, not in the release repository.

<div align="center">

[ English ](README.md) • [ Bahasa Indonesia ](README.id.md)

[![CI Pipeline](https://github.com/kazanaruishere-max/AETERNA/actions/workflows/ci.yml/badge.svg)](https://github.com/kazanaruishere-max/AETERNA/actions/workflows/ci.yml)
[![CodeQL SAST Analysis](https://github.com/kazanaruishere-max/AETERNA/actions/workflows/codeql.yml/badge.svg)](https://github.com/kazanaruishere-max/AETERNA/actions/workflows/codeql.yml)
[![Deterministic Golden Tests](https://img.shields.io/badge/Financial%20Tests-100%25%20Passing-brightgreen.svg)](https://github.com/kazanaruishere-max/AETERNA/actions)
[![Security Scan](https://img.shields.io/badge/Gitleaks-Clean%20Audit-success.svg)](https://github.com/kazanaruishere-max/AETERNA/actions)
[![Supply Chain](https://img.shields.io/badge/Dependabot-Security%20Only-blue.svg)](https://github.com/kazanaruishere-max/AETERNA)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-blue.svg)](https://www.python.org/)
[![Rust 2021](https://img.shields.io/badge/Rust-PyO3%20FFI-orange.svg)](https://www.rust-lang.org/)
[![Go 1.22+](https://img.shields.io/badge/Go-Watchdog%20Daemon-cyan.svg)](https://go.dev/)

</div>

---

## 1. Executive Summary

**AETERNA Quant Engine** is a multi-stack, **multi-asset quantitative trading platform** covering 4 core market sectors: **Commodities (`XAUUSD`)**, **Forex (`EURUSD`)**, **Stock Index (`NAS100`)**, and **Cryptocurrency (`BTCUSD`)**. It separates a **Quant Engine** (multi-horizon market intelligence, deterministic regime classification, multi-currency news & macro features) from an **Algo Engine** (regime-conditional strategy routing, universal asset-agnostic sizing, Go Watchdog supervision, and MT5 execution/reconciliation).

The engine strictly enforces a **Zero-LLM Live Execution Boundary**: Large Language Models and autonomous sub-agents are utilized exclusively offline as engineering and development tooling. All runtime market data evaluation, statistical regime classification, dynamic position sizing, and broker trade executions are 100% deterministic, executed across a polyglot architecture:

- **Python (3.12+)**: High-level strategy orchestration, Tri-Loop runtime architecture (Loop A 2s fast-tick guard, Loop B structural analysis, Virtual Signal Tracker, and Signal-Only Admin Dashboard), `[ACTIVE - DETERMINISTIC]` `MultiHorizonQuantEngine` (H4/D1/W1 + macro), `LiveDecayMonitor` (2σ), `UniversalSizer`, and asynchronous Telegram administration. *(Note: `Kronos ONNX` is `[RESEARCH TRACK / DEPRECATED IN PROD]`.)*
- **Rust (PyO3 C-Extension)**: Ultra-low latency backtesting engine, Exness-specific adaptive slippage modeling, and 1,000-iteration Monte Carlo permutation verification.
- **Go (Watchdog Daemon)**: Independent out-of-process supervisor running locally on `127.0.0.1:20129`, acting as an unbypassable master risk gate, deadman switch, and emergency circuit breaker.

---

## 2. End-to-End Operational Workflow

The system operates continuously across eight deterministic pipeline stages, ensuring comprehensive verification before any capital is committed to the market:

### System Architecture & Operational Workflow

> **Diagram 1 of 2 — Ingestion, Runtime Loops & Strategy Pool (Stages 1–4)**

```mermaid
flowchart TD
    MT5["MetaTrader 5 Exness\nTick Stream + M1/M15/H1/H4 OHLCV"]
    OANDA["OANDA v20 REST API\nRetail Positioning & Order Book Skew"]
    FRED["FRED Macro API\nUS TIPS 10Y Real Yield & DXY Proxy"]
    DB[("SQLite WAL\nmarket_candles · bar_cursors\nsignal_observations · news_telemetry")]

    subgraph S1["Stage 1 — Multi-Source Ingestion & Storage"]
        MT5 --> DB
        OANDA --> DB
        FRED --> DB
        CACHE["24h Offline Macro Cache\nGraceful Fallback & Zero-Crash Degradation"]
        FRED --> CACHE --> DB
    end

    subgraph S2["Stage 2 — Runtime Loop A: Fast-Tick Engine & Spread Guard (2.0s cadence)"]
        TICK["asyncio.to_thread Tick Poller\nMT5 threading.RLock — Non-Blocking"]
        EWMA["Online EWMA Spread Baseline α=0.08\nS_base = 0.08·S + 0.92·S_base_prev"]
        ZSCORE["Spread Z-Score Gate\nZ = (S - S_base) / σ_S\nTrigger PAUSED if Z ≥ 3.0"]
        NEWS["High-Impact News Blackout\nT-10min Pre-Release Window"]
        STCHECK{"System State\n== NORMAL?"}
        BARCLOSE{"M15 Bar\nClosed?"}

        TICK --> EWMA --> ZSCORE --> STCHECK
        NEWS --> STCHECK
        TICK --> BARCLOSE
    end

    PAUSED["State = PAUSED / PRE_NEWS\nAll Entry Signals Inhibited"]
    STCHECK -- "NO — Spread Spike / News" --> PAUSED

    subgraph S3["Stage 3 — Runtime Loop B: Deterministic Quant Engine & Regime Gate (Event-Driven)"]
        M15EVT["Closed-Bar Event Triggered\nReplay-Safe Cursor via bar_cursors"]
        H4CTX["Multi-Horizon Context (H4 / D1 / W1)\nMonotonic Chronological Gate · Zero Lookahead"]
        QUANT["MultiHorizonQuantEngine [ACTIVE - DETERMINISTIC]\nADX / EMA / Macro + RegimePermissionMatrix + LiveDecayMonitor (2σ)"]
        KRONOS["Kronos ONNX / KronosML [RESEARCH TRACK]\nNot Active in Production Execution Path"]
        REGIME["Regime & Permission Resolved\nALLOW_1X · HALF_SIZE_0_5X · BLOCK_0X"]
    end

    subgraph S4["Stage 4 — Calibrated Multi-Class Strategy Pool & Signal Generation"]
        ST1["XAUUSD [ACTIVE - CALIBRATED_PASS]\nH4 Donchian(16) + SL 2.25×ATR + TP 3.0R · BE_TRAIL_1_5 (0.25% Risk)"]
        ST2["NAS100 [ACTIVE - CALIBRATED_PASS]\nH1 NY-Session (13:00–20:00 UTC) Donchian(20) · BE_TRAIL_1_5 (0.15% Risk)"]
        ST3["EURUSD & BTCUSD [FAIL-CLOSED - NO_ENTRY]\nRegistered in instrument_registry · runtime_ready=False"]
        ST4["Legacy M15 Pool [DEPRECATED / FALSIFIED]\nM15 Volatility Breakout · Contrarian · Mean-Reversion"]
        RRGATE["R:R Ratio ≥ 2.0 Mandatory Gate\nRejects All Sub-2.0 Setups"]
        OBSEMIT["Idempotent SignalObservationRecord\nWritten to SQLite WAL"]
    end

    DB --> S2
    BARCLOSE -- "YES" --> M15EVT
    STCHECK -- "YES" --> S3
    M15EVT --> H4CTX --> QUANT --> REGIME --> S4
    H4CTX -. "Offline Comparator" .-> KRONOS
    ST1 --> RRGATE
    ST2 --> RRGATE
    ST3 --> RRGATE
    ST4 --> RRGATE
    RRGATE --> OBSEMIT
```

> **Diagram 2 of 2 — Virtual Tracker, Risk Gate, Broker Execution & Orchestration (Stages 5–8)**

```mermaid
flowchart TD
    OBSEMIT["SignalObservationRecord\nin SQLite WAL"]

    subgraph S5["Stage 5 — Virtual Signal Tracker & Calibrated Exit Model"]
        VPOLL["Poll Open Signal Observations\nZero Capital Risk — Pure Forward-Test Journal"]
        EXIT1["L1: Mandatory Server-Side SL/TP (2.25×ATR SL, 2.5–3.0R TP)"]
        EXIT2["L2: BE_TRAIL_1_5 — Move to Breakeven at +1.0R\nTrail by 1.5×ATR Thereafter"]
        EXIT3["L3: Max-Hold Cap (48 H4 Bars XAUUSD / 36 H1 Bars NAS100)"]
        EXIT4["L4: H4 Regime Flip & LiveDecayMonitor (2σ) Halt"]
        ROLLOVER["Hard Rollover: Force Exit 15m Before Bank Break\n20:44 UTC Summer / 21:44 UTC Winter"]
        VJRNL["Update Observation Outcome\nDeterministic Net Realized R Recorded"]
    end

    subgraph S6["Stage 6 — Master Risk Gate & UniversalSizer (Go Watchdog — 127.0.0.1:20129)"]
        WDOG["Independent Go Daemon Supervisor\nRead-Only SQLite WAL Isolation — Out-of-Process"]
        RC1["Equity > 0"]
        RC2["Daily Loss < 2.0%"]
        RC3["Max Drawdown < 10.0%"]
        RC4["Open Positions ≤ Cap"]
        RC5["Trades Today < 5"]
        SIZING["UniversalSizer (Probability-Scaled)\nXAUUSD Cap 0.25% · NAS100 Cap 0.15% (≤ 0.5% Hard Ceiling)\nQuant Prob Tier {0.25x, 0.5x, 1.0x} × Regime × Decay Scale"]
        KILL["Emergency Deadman Switch\nMulti-Stage SIGKILL Escalation\nPersistent Lockfile on Breach"]
    end

    subgraph S7["Stage 7 — Broker Bridge Execution (Exness MetaTrader 5)"]
        RLOCK["ExnessBrokerBridge\nthreading.RLock Mutual Exclusion"]
        SLTP["Mandatory Server-Side SL (2.25×ATR) + TP\nNaked Orders Strictly Prohibited"]
        FILLMODE["Dynamic Fill Mode Selection\nFill-Or-Kill (FOK) / IOC per Broker Capability"]
        SIGONLY["SIGNAL_ONLY Lock Default (execution_enabled=False)\nUnlocked Only by Explicit Operator Approval"]
    end

    subgraph S8["Stage 8 — Orchestration & Dual-Stream Telegram Operations"]
        TASKGRP["RuntimeService — asyncio.TaskGroup\nLoop A + Loop B + Tracker + Publisher Concurrent"]
        DASH["Stream 1: Signal-Only Admin Dashboard\nStrict Lexical Purity — Zero Lot/Equity/Ticket/Imperatives"]
        CTRL["Stream 2: Admin Control Panel\nWhitelisted TELEGRAM_ADMIN_ID\n60s Single-Use Nonces · 15s Two-Step Confirm"]
        REPORT["Stream 3: Daily Session Metrics Reporter\nNet PnL · Win Ratio · Max Drawdown · Audit Ledger"]
    end

    OBSEMIT --> VPOLL
    VPOLL --> EXIT1 --> EXIT2 --> EXIT3 --> EXIT4 --> ROLLOVER --> VJRNL
    OBSEMIT --> WDOG
    WDOG --> RC1
    WDOG --> RC2
    WDOG --> RC3
    WDOG --> RC4
    WDOG --> RC5
    RC1 --> SIZING
    RC2 --> SIZING
    RC3 --> SIZING
    RC4 --> SIZING
    RC5 --> SIZING
    RC1 -- "Breach" --> KILL
    RC2 -- "Breach" --> KILL
    RC3 -- "Breach" --> KILL
    RC4 -- "Breach" --> KILL
    RC5 -- "Breach" --> KILL
    SIZING --> RLOCK
    RLOCK --> SLTP --> FILLMODE --> SIGONLY
    VJRNL --> TASKGRP
    SIGONLY --> TASKGRP
    TASKGRP --> DASH
    TASKGRP --> CTRL
    TASKGRP --> REPORT
```

### Detailed Workflow Stages

1. **Stage 1 — Multi-Source Ingestion**:
   - Ingests M1, M15, H1, and H4 OHLCV bars plus tick volume directly from the MetaTrader 5 terminal via native C-bindings.
   - Polls OANDA v20 REST API every 15–30 minutes for retail positioning and order book distributions.
   - Fetches macroeconomic series from FRED API (US TIPS 10Y Real Yield: `DFII10`, DXY Dollar Index: `DTWEXBGS`) backed by an isolated 24-hour SQLite cache and zero-crash graceful fallback.
   - Commits records into canonical SQLite Write-Ahead Logging (WAL) tables (`market_candles`, `macro_features_cache`).

2. **Stage 2 — Spread & News State Machine**:
   - Tracks dynamic spread expansion via Exponentially Weighted Moving Average (EWMA):
     $$S_{baseline}(t) = \alpha \cdot S(t) + (1 - \alpha) \cdot S_{baseline}(t - 1), \quad \alpha = 0.08$$
   - Calculates real-time spread Z-score: $Z(t) = (S(t) - S_{baseline}(t)) / \sigma_S(t)$.
   - Manages four distinct states: `NORMAL`, `PRE_NEWS_WATCH` (starts $T-10$ min before high-impact release), `PAUSED` ($Z \ge 3.0$ or scheduled release active), and `RECOVERY_CHECK` ($Z < 1.5$ sustained for $K=12$ readings).
   - All trade entry authorizations are blocked unless the system state is strictly `NORMAL`.

3. **Stage 3 — Deterministic Quant Engine & Regime Gate (`[ACTIVE - DETERMINISTIC]`)**:
   - Evaluates multi-horizon context (H4/D1/W1 + macro policy-rate regime) using `MultiHorizonQuantEngine` with strict ascending temporal ordering ($\max(\text{timestamp}(X)) < \text{timestamp}(y)$).
   - Applies causal `RegimePermissionMatrix` (`ALLOW_1X`, `HALF_SIZE_0_5X`, `BLOCK_0X`) and `LiveDecayMonitor` (`2σ` circuit breaker calibrated against OOS `(mu_bt, sigma_bt)`).
   - *Note*: `Kronos ONNX` (`engine/models/kronos/`) and `KronosML` remain **`[RESEARCH TRACK / DEPRECATED IN PROD]`** and do not drive live order execution.

4. **Stage 4 — Calibrated Multi-Class Strategy Pool**:
   - **`XAUUSD` (`[ACTIVE - CALIBRATED_PASS]`)**: `XauusdH4CalibratedStrategy` — H4 Donchian(16) breakout, `SL = 2.25 × ATR(14)`, `TP = 3.0R`, `BE_TRAIL_1_5` exit, `0.25%` funded risk cap.
   - **`NAS100` (`[ACTIVE - CALIBRATED_PASS]`)**: `Nas100H1NyDonchianStrategy` — H1 Donchian(20) breakout strictly within US liquidity hours (`13:00–20:00 UTC`), `ADX >= 18`, `SL = 2.25 × ATR(14)`, `TP = 2.5R`, `BE_TRAIL_1_5`, `0.15%` funded risk cap.
   - **`EURUSD` & `BTCUSD` (`[FAIL-CLOSED - NO_ENTRY]`)**: Registered in `instrument_registry.py` with `runtime_ready=False` until strategies pass all OOS & cost-stress gates.
   - **Legacy M15 Pool (`[DEPRECATED / FALSIFIED]`)**: M15 Volatility Breakout, Contrarian, and Mean-Reversion M15 are retired from active promotion after failing 3x costed OOS falsifier gates.

5. **Stage 5 — Master Risk Gate & UniversalSizer (Go Daemon + Python Sizer)**:
   - Out-of-process Go supervisor queries SQLite WAL in pure read-only mode (`query_only(true)`), checking equity $>0$, daily loss $<2.0\%$, cumulative drawdown $<10.0\%$, concurrent position cap, and daily trade count $<5$.
   - `UniversalSizer` computes asset-agnostic lot sizing from account equity, ATR stop distance, `tick_size`/`tick_value`, calibrated per-asset risk caps (`0.25%` XAUUSD / `0.15%` NAS100, bounded by the `0.5%` invariant ceiling), and Quant probability tier (`{0.25x, 0.5x, 1.0x}`), floored to broker `lot_step`.

6. **Stage 6 — Broker Bridge Execution**:
   - Interacts with MetaTrader 5 via `ExnessBrokerBridge`, synchronized across threads using `threading.RLock()`.
   - Attaches mandatory server-side Stop Loss (`2.25 × ATR(14)` for calibrated strategies) and Take Profit directly to the broker order; `execution_enabled=False` (`SIGNAL_ONLY`) remains default.
   - Dynamically selects order filling modes (IOC / FOK) respecting broker account capabilities.

7. **Stage 7 — Exit Management (`BE_TRAIL_1_5` & Hard Rollover)**:
   - **Server-Side Bracket**: Permanent fixed SL/TP attached at `order_send` on broker servers.
   - **Breakeven + ATR Trail (`BE_TRAIL_1_5`)**: Moves stop to breakeven once favorable excursion reaches `+1.0R`, then trails at `1.5 × ATR(14)` without relaxing risk.
   - **Max-Hold & Regime/Decay Guards**: Enforces `max_hold` horizon (`48` H4 bars XAUUSD / `36` H1 bars NAS100) plus `LiveDecayMonitor (2σ)` / regime halt.
   - **Hard Rollover Liquidation**: All positions liquidated 15 minutes before daily bank break (`20:44 UTC` Summer / `21:44 UTC` Winter).

8. **Stage 8 — Reporting & Dual-Stream Telegram Distribution**:
   - **Admin Control Panel**: Private communication with whitelisted integer `TELEGRAM_ADMIN_ID`, protected by 60s single-use nonces and 15s two-step confirmations for destructive actions (`/pause`, `/resume`, `/force_close`, `/killswitch`).
   - **Admin-Only Observation Dashboard**: Emits internal structural observations to `TELEGRAM_ADMIN_ID` with strict lexical purity. Public/VIP signal broadcasting is blocked in the current phase.
   - **Daily Session Metrics**: Generates automated end-of-session reports including Net P&L, realized win ratio, max intraday drawdown, and audit ledger links.

---

## 3. The 5 Absolute Invariants (Non-Negotiable Commandments)

> ⚠️ **CRITICAL WARNING FOR AI AGENTS & DEVELOPERS**:
> The following invariants are immutable hard boundaries. Any pull request, modification, or automated action that violates, loosens, or bypasses these constraints will be rejected immediately with zero exceptions.

### I. Hard Risk & Capital Allocation Budget
- **Risk Per Trade Ceiling**: Absolute ceiling **`0.5%`** of current account equity per setup (`0.00%` upward tolerance). Calibrated active portfolio allocations are tighter: **`0.25%` (`XAUUSD` H4)** and **`0.15%` (`NAS100` H1)** via `UniversalSizer`.
- **Daily Loss Circuit Breaker**: Exactly **`2.0%`** of starting equity. If reached, all trading halts until the next calendar day.
- **Hard Drawdown Killswitch**: Exactly **`10.0%`** from peak high-water mark equity. If breached, the Go Watchdog triggers an emergency liquidation and writes a persistent physical lockfile stopping the process loop.
- **Position & Trade Limits**: Maximum **1 concurrent open position per active instrument** and maximum **5 trades per day**. Minimum Reward-to-Risk ratio must be $\ge 2.0$.

### II. Mandatory Server-Side SL/TP Attachment (Zero Naked Orders)
- Every trade sent to the MetaTrader 5 broker terminal **MUST** attach server-side Stop Loss and Take Profit levels directly at the moment of order placement (`order_send`).
- Client-side virtual stop-losses are strictly prohibited. The position must remain protected on broker infrastructure even in the event of hardware power failure, local crash, or network severance.
- Active calibrated exit geometry uses server-side SL/TP + **`BE_TRAIL_1_5`** (breakeven at `+1.0R` then `1.5×ATR` trail), `max_hold` horizon (`48` H4 bars `XAUUSD` / `36` H1 bars `NAS100`), plus `LiveDecayMonitor (2σ)` and regime invalidation. *(Legacy M15 8-bar time invalidation and 50% partial exit are `[DEPRECATED]` for active strategies.)*
- All open positions **MUST** be liquidated 15 minutes before daily Exness bank break (`20:44 UTC` Summer / `21:44 UTC` Winter).

### III. Zero-Plaintext Security & DPAPI Isolation
- Zero plain-text credentials in Git history, configuration files, environment variables, or disk logs.
- Credentials (MT5 master password, Telegram bot token) are encrypted at rest using native **Windows Data Protection API (DPAPI)** with `CurrentUser` scope and application-isolated cryptographic entropy.
- Secret values exist in RAM solely as encrypted cipher bytes, decrypted only at the exact instant of transmission via JIT `SecretString`.
- Access to databases and debug logs is locked to the active OS user via Windows ACL (`icacls`).

### IV. Contract-First Parallel Development Protocol (Tier A Governance)
- Parallel feature streams are strictly prohibited from modifying core interfaces on the fly.
- All abstract protocols, data models (`dataclass(frozen=True)`), and database schemas must be locked and merged to `main` via an explicit **Contract PR** prior to creating isolated worktrees.
- Canonical database DDL (`db/schema.sql`) and starting parameters (`instruments/xauusd/config/parameters.yaml`) are **frozen** during parallel execution.
- Auto-merge commands (`gh pr merge`) are strictly forbidden. Final integration into `main` requires manual operator review and serial squash-merging.

### V. Zero Lookahead Bias & Temporal Isolation
- Feature engineering, rolling normalization, and neural inference must enforce absolute temporal ordering: $\max(\text{timestamp}(X)) < \text{timestamp}(y)$.
- Normalization (mean and standard deviation) is strictly confined to an isolated context window (512 candles) using `RollingFeatureScaler`. Global dataset scalers (e.g. `StandardScaler` across an entire dataset) are banned to eliminate future data leakage.
- Time-series datasets must be loaded iteratively in chunks via PyArrow to prevent Out-Of-Memory (OOM) faults.

---

## 4. Directory Map & Component Architecture

```
AETERNA - QUANT PROJECT/
├── .agents/                         # Antigravity CLI Setup (Synced w/ .opencode via sync_agents.py)
│   ├── agents/                      # 11 specialist role definitions
│   ├── commands/                    # 6 workflow templates
│   ├── rules/                       # Workspace auto-rules (aeterna-lead.md, no-overclaim.md)
│   └── skills/                      # 5 canonical AETERNA skill gates
├── .github/                         # Continuous Integration & Repository Security
│   ├── dependabot.yml               # Security-only monthly dependency advisory scanning
│   └── workflows/
│       ├── ci.yml                   # Multi-stack CI pipeline + .opencode/.agents sync check
│       └── codeql.yml               # GitHub CodeQL SAST scanning (Python & Go)
├── .handoff/                        # Inter-Session State & Agentic Continuity (gitignored)
│   ├── latest.md                    # Single Source of Truth for current session state
│   └── tasks/                       # Self-contained task packets (TASK-M*-*.md)
├── .opencode/                       # OpenCode CLI Setup (agents, commands, skills)
├── aeterna.ps1                      # Windows PowerShell launcher & orchestration helper
├── db/
│   └── schema.sql                   # Canonical SQLite WAL schema (market_candles, bar_cursors, signal_obs, news)
├── docs/                            # Architectural & Operational Documentation
│   ├── PRD.md                       # Product Requirements Document
│   ├── architecture.md              # End-to-end technical architecture & mathematical specs
│   ├── security.md                  # Security posture, DPAPI specs, and incident response
│   └── aeterna/
│       ├── agent-contract.md        # Strict operational rules for autonomous agents
│       ├── code-ownership.md        # Ownership matrix and Single Responsibility mapping
│       ├── invariant-cheatsheet.md  # Single Source of Truth for numerical constants
│       └── requirements.md          # Requirement Traceability Matrix (RTM M1-M7)
├── ea/                              # MQL5 Expert Advisors (Split Public vs Internal)
│   ├── AeternaEA/                   # Public EA package & CalendarFilter/Invariants includes
│   └── AeternaInternalEA/           # Internal AETERNA execution & MT5 recording EA
├── engine/                          # Core Algorithmic & Execution Engines
│   ├── analysis_engine/             # Mathematical modeling, indicator pipelines, PyO3 FFI
│   │   ├── python/                  # Python facade, Wilder 1978 indicators, character_profiler
│   │   └── rust/                    # PyO3 C-Extension (PnL, Exness slippage, Monte Carlo)
│   ├── execution/                   # Broker bridge, server-side SL/TP, pipeline.py, position_manager
│   ├── ingestion/                   # Data pipelines (MT5 M1/M15/H1/H4 rates, OANDA v20 REST)
│   ├── models/
│   │   ├── quant_engine.py          # [ACTIVE - DETERMINISTIC] MultiHorizonQuantEngine
│   │   └── kronos/                  # [RESEARCH TRACK / DEPRECATED IN PROD] Kronos ONNX prototype
│   ├── monitoring/                  # LiveDecayMonitor (2σ), RegimePermissionMatrix, session metrics
│   ├── risk_gate/                   # UniversalSizer (probability-scaled), AdapterContract, pre-rollover
│   ├── runtime/                     # Tri-loop runtime, multi-class instrument_registry, dashboard
│   │   ├── instrument_registry.py   # Multi-asset registry (XAUUSD & NAS100 ready; EURUSD & BTCUSD fail-closed)
│   │   ├── loop_a.py                # 2s fast-tick polling, spread guard, bar-close emitter
│   │   ├── loop_b.py                # Event-driven structural analysis & deterministic signal gate
│   │   ├── virtual_tracker.py       # Mark-to-market virtual forward-test tracker
│   │   ├── dashboard.py             # Admin-only observation card formatter & purity validator
│   │   └── runtime_service.py       # Asynchronous TaskGroup orchestrator for tri-loop lifecycle
│   ├── security/                    # Windows DPAPI encryption, log sanitization, and ACL lockdown
│   ├── state_machine/               # Online EWMA spread baseline (α=0.08) & Z-score news gate
│   ├── telegram_bot/                # Admin control panel, 2-step confirmation, signal templates
│   └── watchdog/                    # Standalone Go daemon (127.0.0.1:20129) & risk circuit breaker
├── instruments/                     # Multi-Class Instrument Profiles & Strategies
│   ├── xauusd/                      # [ACTIVE - CALIBRATED_PASS] H4 Donchian(16) BE_TRAIL_1_5 + macro
│   ├── nas100/                      # [ACTIVE - CALIBRATED_PASS] H1 NY-session Donchian(20) BE_TRAIL_1_5
│   ├── eurusd/                      # [FAIL-CLOSED - NO_ENTRY] Character, macro rates & research backlog
│   └── btcusd/                      # [FAIL-CLOSED - NO_ENTRY] 24/7 character & alpha research backlog
├── scripts/                         # Operational, Calibration, & Verification Tooling
│   ├── audit_security.py            # Local unified SCA vulnerability auditor (pip, cargo, go)
│   ├── calibrate_xau_btc.py         # 2015-2026 XAUUSD/BTCUSD plateau & Monte Carlo calibration
│   ├── calibrate_eur_nas.py         # 2016-2026 HistData+MT5 EURUSD/NAS100 calibration
│   ├── simulate_portfolio_xau_nas.py# Combined XAUUSD + NAS100 funded DD simulation
│   ├── sync_agents.py               # Bidirectional .opencode <-> .agents sync & parity check
│   ├── setup_secrets.py             # Offline interactive DPAPI secret bootstrapping
│   └── verify_ecosystem.py          # 5-Pillar automated safety & invariant audit runner
└── tests/                           # Complete Verification Test Suite (684 deterministic tests)
    ├── analysis/                    # Backtest runner, indicators, PyO3 parity, Macro tests
    ├── e2e/                         # Multi-asset runtime & restart replay E2E tests
    ├── runtime/                     # Loop A, Loop B, Registry, Virtual Tracker, RuntimeService tests
    └── strategies/                  # Strategy execution, bracket bounds, and regime filter tests
```

---

## 5. Local Environment Setup

### Prerequisites
- **Operating System**: Windows 11 (64-bit) native environment.
- **Python**: Version `3.12+` managed via `uv`.
- **Rust**: Stable toolchain (`cargo`, `clippy`, `rustfmt`) with MSVC compiler.
- **Go**: Version `1.22+`.
- **Broker**: Local desktop installation of MetaTrader 5 (Exness terminal).

### Step-by-Step Initialization

```powershell
# 1. Clone the repository
git clone https://github.com/kazanaruishere-max/AETERNA.git
cd "AETERNA - QUANT PROJECT"

# 2. Synchronize Python virtual environment in locked mode
uv sync --frozen --all-groups

# 3. Build and compile the Rust PyO3 Extension in locked mode
uv run maturin develop --locked --manifest-path engine/analysis_engine/rust/Cargo.toml

# 4. Compile the Go Watchdog Daemon
cd engine/watchdog
go build -o watchdog.exe .
cd ../..

# 5. Bootstrap Encrypted Credentials via Windows DPAPI (One-time setup)
uv run python scripts/setup_secrets.py
# -> Prompts for MT5 Login ID, Server, Password, Telegram Token, and Admin ID.
# -> Saves encrypted ciphertext strictly to data/.secrets.enc.
```

---

## 6. Agentic Workflow (Tier A Parallel Protocol)

To ensure high-velocity development without introducing architectural drift, merge conflicts, or financial regressions, engineering tasks are managed through the **Tier A Parallel Protocol**:

```
                         [Human Operator / Solo Reviewer]
                                        │ (Review & Manual Merge)
                                        ▼
                             [main / Production Trunk]
                                        │ (Contract-First PR)
                   ┌────────────────────┴────────────────────┐
                   ▼                                         ▼
         [API Lock Merged]                         [Schema & Config Freeze]
                   │                                         │
     ┌─────────────┴─────────────┐                           │
     ▼                           ▼                           ▼
[.worktrees/stream-a]   [.worktrees/stream-b]       [.worktrees/stream-c]
   OMP Builder 1           OMP Builder 2               OMP Builder 3
 (Isolated Worktree)     (Isolated Worktree)         (Isolated Worktree)
     │                           │                           │
     └─────────────┬─────────────┘                           │
                   ▼                                         │
      [Serial Integration Queue] ◄───────────────────────────┘
      1. Review PR 1 -> Manual Merge to main
      2. Rebase PR 2 on main -> Verify -> Manual Merge
      3. Rebase PR 3 on main -> Verify -> Manual Merge
```

### The 5 Rules of Tier A Parallelism:
1. **Contract-First Development**: Data types, protocol signatures, and return schemas must be locked on `main` before opening worker branches.
2. **Schema & Config Freeze**: `db/schema.sql` and `parameters.yaml` are strictly read-only while parallel branches are active.
3. **Strict Mock Boundaries**: Builders must rely on interface protocols and mocks for dependencies outside their explicit task scope.
4. **Git Worktree Isolation**: Autonomous builders (`omp.exe`) work exclusively within dedicated `.worktrees/<slug>` directories to prevent cross-stream contamination.
5. **Serial Integration & Human Gate**: Merges into `main` are executed one at a time with mandatory rebases. Autonomous agents are forbidden from executing `gh pr merge`.

---

## 7. Verification & Audit Commands

Never assume correctness without verifiable mechanical proof. All pull requests must pass the following multi-stack audit gates locally prior to submission:

```powershell
# 1. Python Unit, Contract, & Financial Golden Tests (684 tests)
uv run pytest tests/ -v

# 2. Python Code Quality, Formatting, Strict Typing, & Agent Config Parity
uv run ruff check .
uv run pyright
uv run python scripts/sync_agents.py --check

# 3. Rust Engine Tests & Clippy Linter
uv run cargo test --locked --manifest-path engine/analysis_engine/rust/Cargo.toml --all --verbose
uv run cargo clippy --locked --manifest-path engine/analysis_engine/rust/Cargo.toml --all-targets --all-features -- -D warnings

# 4. Go Watchdog Race Detection & Static Analysis
cd engine/watchdog
go vet ./...
go test -v -race ./...
cd ../..

# 5. Local Supply-Chain Vulnerability Audit (SCA)
uv run python scripts/audit_security.py

# 6. Comprehensive 5-Pillar Ecosystem Safety & Invariant Audit
uv run python scripts/verify_ecosystem.py
```

Expected output for an approved, production-grade build:
```
================================================================================
AETERNA QUANT — 5-PILLAR ECOSYSTEM SAFETY AUDIT
================================================================================
PILAR                          | PEMERIKSAAN                            | STATUS
--------------------------------------------------------------------------------
Pilar 2: Financial Safety      | Fail-Fast Fault-Out (No Swallowing)   | PASS
Pilar 3: Runtime Safety        | Zero-LLM Production Boundary           | PASS
Pilar 3: Runtime Safety        | 9router (Port 20128) Immunity          | PASS
Pilar 2: Financial Safety      | Numerical Invariants Conformance       | PASS
Pilar 1: Test Authenticity     | Python Ruff Lint                       | PASS
Pilar 1: Test Authenticity     | Python Pyright Strict                  | PASS
Pilar 1: Test Authenticity     | Python Unit & Golden Tests             | PASS
Pilar 3: Runtime Safety        | Rust Clippy                            | PASS
Pilar 2: Financial Safety      | Rust Backtest Simulation Tests         | PASS
Pilar 3: Runtime Safety        | Go Vet                                 | PASS
================================================================================
VERDICT: ECOSYSTEM SAFE (Lolos Seluruh Pemeriksaan)
```

---

## 8. License & Repository Governance

Source code is licensed under **AGPL-3.0-only**. This repository is the **beta development** source of truth: task packets, gates, research, CI fixes, and implementation history are maintained here.

Public release artifacts are published in `OpenAeterna` only for official releases. Agents must not push development updates to `OpenAeterna`. See `docs/aeterna/REPO_BOUNDARY.md`.

Live trading capital use requires verified safety gates and explicit human approval. No performance or profitability claim is made in this repository.
