# ADR-037 — Multi-Class Runtime Architecture, Character Playbook, & Dual-Tier Product Contract

Status: ACCEPTED
Approved by: Human Operator (2026-12-16)
Milestone: M7 / Task Packet #1 (`TASK-M7-FOUNDATION-DEHARDCODE-01`)
Supersedes: Non-Goals implementation freeze in `docs/aeterna/ASSET_CLASS_ADAPTER_WORKFLOW.md §2` (`engine/runtime/*`, `db/schema.sql`)

---

## 1. Decision Summary (`HIGH-01` & `HIGH-06` & Multi-Class Runtime)

1. **Product & Execution Track (`HIGH-01`):**
   - **AETERNA Core (`Quant Engine + Algo Engine`)**: Python + Go Watchdog is the primary automated execution path on the operator's Demo / Funded 50k MT5 account (`ExnessBrokerBridge` + `PositionManager` + SQLite `trades` reconciliation).
   - **Telegram 2-Tier Distribution**:
     - **Free Community Channel (Hook #1)**: Zone & Directional Market Intelligence (`ObservationCard`, non-imperative, zero lot/profit/order instruction; compliant with `GATE-VIRTUAL-JOURNAL`).
     - **Premium Copy-Trade Channel**: Structured execution alerts under a dedicated Terms of Service (ToS).
   - **Dual-Track MQL5 EA (Hook #2)**: Separate internal EA and buyer-product EA; buyer EA packages only strategies verified through AETERNA's OOS Tier B & S1 cost protocol.
2. **Hard Risk Invariants vs Strategy Exit Horizon (`HIGH-06`):**
   - **Immutable Hard Invariants**: `risk_per_trade <= 0.5%`, `max_daily_loss <= 2.0%`, `max_drawdown <= 10.0%`, `max_concurrent_positions = 1`, `max_trades_per_day <= 5`, `min_rr >= 2.0`, server-side SL/TP required, Zero-LLM production.
   - **Per-Asset Strategy Exit Horizon**: `time_invalidation_bars` and session windows are owned per instrument/timeframe in `strategy_profile.yaml` (not globally forced to `8` M15 bars).
   - **Min-Lot Partial Close Policy**: When `lot <= min_lot` (`0.01` FX/Gold/BTC or `0.05` NAS100), L3 partial close is explicitly skipped (`PARTIAL_SKIPPED_MIN_LOT`) and L2 Break-Even + Trailing takes over.

---

## 2. Multi-Class Operational Contracts

### 2.1 `SessionPolicy` by Asset Class (No Global XAUUSD Rollover)
| Class | Instruments | Rollover / Break Policy | Force-Close Rule |
| :--- | :--- | :--- | :--- |
| **Commodities & FX** | `XAUUSDm`, `EURUSDm` | Exness NY-DST rollover (`20:59–22:01` EDT / `21:59–23:01` EST) | 15 min buffer (`20:44` EDT / `21:44` EST) |
| **Stock Index** | `USTECm` | `America/New_York` DST-aware NY break + US holiday/early-close calendar | 15 min before daily break / early close |
| **Cryptocurrency** | `BTCUSDm` | Continuous `24/7` market (no daily FX rollover break) | Maintenance-window only (`always False` normal days) |

### 2.2 Go Watchdog `/v1/validate_order` Contract (Asset-Agnostic)
- Python callers MUST pass `pair`, `direction`, `lot_size`, `entry_price`, `sl_price`, `account_equity`, **`contract_size`**, **`tick_size`**, and **`tick_value`**.
- Go Watchdog (`engine/watchdog/gate.go`) MUST compute risk deterministically from `(math.Abs(entry - sl) / tick_size) * tick_value * lot_size` (falling back to `math.Abs(entry - sl) * lot_size * contract_size` only when `tick_size`/`tick_value` are zero, and failing closed if `contract_size <= 0` when required). No hardcoded `* 100.0`.
- `aeterna.ps1` MUST pass explicit absolute `-db` and `-pid-file` paths; `engine/main.py` MUST write `data/python_engine.pid` on startup and remove it on clean shutdown.

### 2.3 Multi-Asset Concurrency & Normalization
- **Single MT5 Terminal (`ExnessClient`)**: One `ExnessClient` + `threading.RLock` serves up to 4 concurrent `InstrumentContext` loops. `ExnessClient` MUST NOT mutate `self.symbol` silently (fail-closed on exact symbol mismatch).
- **Single-Slot Arbitration**: `route_candidates()` arbitrates across instruments before any entry so `system_state.active_positions_count` (`<= 1`) is never raced.
- **Per-Asset Unit Normalization**:
  - `SpreadFilter.min_std_dev` is parameterized per `InstrumentContext` (not fixed at `0.5` pips).
  - `PositionManager` rounds prices to `digits` / `tick_size`, enforces `min_lot` & `lot_step` from `InstrumentContext`, aligns regime strings (`TRENDING_BULLISH` / `TRENDING_BEARISH`), and runs L4/L5/rollover checks consistently.
