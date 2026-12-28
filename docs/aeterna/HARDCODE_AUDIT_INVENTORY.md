# AETERNA 100% Hardcode Audit Inventory (Fase 1 — Read-Only)

Generated: `2026-12-22` by AETERNA Lead coordinating 4 independent read-only sub-agents (`aeterna-architect` + `aeterna-execution`, `aeterna-risk`, `aeterna-backtest` + `aeterna-strategy`, `aeterna-verifier`).
Zero files modified during audit. Machine-readable mirror: `data/hardcode_inventory.json`.

## Summary Counts

| Domain Sub-Agent | Scope | Findings | P0_BLOCKER | P1_BIAS | P2_CLEANUP |
| :--- | :--- | ---: | ---: | ---: | ---: |
| `aeterna-architect` + `aeterna-execution` | `engine/` (excl. `risk_gate`), `ea/`, `data/trading.db` | 74 (`AE-001..074`) | 21 | 30 | 23 |
| `aeterna-risk` | `engine/risk_gate/`, `engine/state_machine/`, `engine/watchdog/` | 34 (`RK-001..034`) | 9 | 22 | 3 |
| `aeterna-backtest` + `aeterna-strategy` | `scripts/` (66 Python files) | 42 (`BS-001..042`) | 7 | 22 | 13 |
| `aeterna-verifier` | Deterministic AST/regex scan + `adapter.yaml` diff | 24 (`VF-001..024`) | 7 | 15 | 2 |
| **Total (cross-domain; some overlapping hot spots)** | **Full repo** | **174** | **44** | **89** | **41** |

Scan volume (`aeterna-verifier`):
- Broker/instrument symbol literals: **70 files, 325 hits**
- Parameter / risk / exit / cost / swap literals: **81 files, 638 hits**
- Cross-instrument schema gap: `instruments/usdjpy/adapter.yaml` **MISSING**; `exit_policy`, `max_hold_bars`, `session_windows_utc`, `swap_bps_per_night` absent across all 4 existing `adapter.yaml` files.

---

## Global Safety Invariants (ALLOWED & MUST STAY LOCKED)

- `risk_per_trade_pct <= 0.5%` (`0.005`) ceiling
- `max_daily_loss_pct <= 2.0%` (`0.02`) ceiling
- `max_drawdown_killswitch_pct <= 10.0%` (`0.10`) ceiling (`p95 DD < 6.0%` portfolio target)
- Floor-only lot rounding (never round up below `min_lot`)
- Zero-LLM in production runtime
- Zero-Lookahead, Zero-Dummy, Read-only audit/dashboard
- Fail-closed defaults (`UNKNOWN` news/spread/session -> `NO_ENTRY`)

---

## Top P0_BLOCKER Findings Requiring Immediate Refactor / Architectural Alignment

| ID | File:Line | Kategori | Nilai Hardcoded | Dampak ke FX/Crypto/Indices/Gold | Klasifikasi | Target SSOT Config |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| AE-001 / AE-002 | `engine/runtime/loop_a.py:107-125`; `engine/main.py:152-158` | DBSync | `_ensure_neutral_system_state` seeds zeros once, never updates; `make_ledger_provider` reads frozen `system_state` | ALL: `daily_pnl_usd=0.0` / `trades_today=0` / `active=0` blind daily loss & trade gates | `P0_BLOCKER` | Live sync writer `trades`/MT5 -> `system_state` |
| AE-005 | `engine/runtime/runtime_service.py:441` | Gate | `confidence_score=70.0` vs `pipeline.py:187-191` `[0..1]` | ALL: `70.0 >= 0.72` always returns `1.0x`, disabling tier scaling | `P0_BLOCKER` | Calibrated `[0..1]` score contract |
| AE-007 | `engine/execution/pipeline.py:276-277` | Gate | Default `vol_state="HIGH_VOL", trend_state="TRENDING"` | ALL: `RegimePermissionMatrix` always evaluates `HIGH_VOL\|TRENDING` | `P0_BLOCKER` | Required live regime states (fail-closed) |
| AE-008 / VF-005 | `engine/execution/position_manager.py:160-164` | Exit | Hardcoded dict for XAU/NAS + fallback `("LEGACY_PARTIAL", 1.5, 8)` | FX/Crypto/new assets choked to `LEGACY_PARTIAL` + 2h timeout | `P0_BLOCKER` | `instruments/<id>/adapter.yaml` (`exit_policy`) |
| AE-009 | `engine/execution/position_manager.py:125-126` | Exit | `slippage_cushion_usd=0.20, deadband_usd=0.20` | EURUSD: `0.20` = 2000 pips, breaks BE/trailing | `P0_BLOCKER` | Point/pip-scaled cushion in `adapter.yaml` |
| AE-017 / VF-004 | `engine/runtime/runtime_service.py:242,247` | Strategy | `tf_attr = "TIMEFRAME_H1" if inst_id == "NAS100" else "TIMEFRAME_H4"` | New H1/M15 assets silently get H4 ATR for trailing | `P0_BLOCKER` | `atr_trailing_timeframe` in `adapter.yaml` |
| AE-030 | `engine/runtime/bootstrap.py:374-376` | Strategy | `EMA(50,200)` vs EA/quant_engine `EMA(20,50)` | ALL: live Python regime disagrees with MQL5 & quant_engine | `P0_BLOCKER` | Shared SSOT regime config |
| AE-032 / VF-011 | `engine/runtime/restart_replay.py:51,325,336,370` | Lineage | Fallback `XAUUSDm` & XAU `parameters.yaml` | Non-XAU replay hashes XAU config or mislabels candles | `P0_BLOCKER` | Explicit `symbol` & `config_path` |
| AE-040 | `engine/execution/pipeline.py:321-323` | Spec | Silent fallback `c_size=1, t_size=0.01, t_val=1` | Gold (`100`) & FX (`100000`) notional corrupted if missing | `P0_BLOCKER` | Fail-closed when spec absent |
| AE-044 | `engine/ingestion/python/oanda_client.py:90` | Lineage | Hardcoded `"XAUUSD"` ignoring `self.instrument` | All non-XAU OANDA scans mislabeled `XAUUSD` | `P0_BLOCKER` | Derive from `self.instrument` |
| AE-055 / AE-059 | `engine/analysis_engine/rust/src/types.rs:65-124`; `py_bindings.rs:31` | Spec | Rust `BacktestConfig::default()` = XAU; no swap fields | Multi-day backtests omit swap; missing keys inherit XAU | `P0_BLOCKER` | Pass full spec + proportional swap (requires Rust rebuild) |
| RK-001 | `engine/risk_gate/adapter_contract.py:121-122` | Gate | `fail_closed_when_session_unverified is False -> return True` | Full bypass of session verification | `P0_BLOCKER` | Remove bypass; require exact pin enum |
| RK-002 | `engine/risk_gate/adapter_contract.py:127-130` | Gate | Substring match `"VERIFIED"` | `"UNVERIFIED"`/`"NOT_VERIFIED"` passes as verified | `P0_BLOCKER` | Exact enum match |
| RK-003 | `engine/risk_gate/liquidity.py:129-130` | Session | XAUUSD daily break hardcoded for all assets | Blocks BTCUSD 24/7 for 77 min/day | `P0_BLOCKER` | Per-instrument `session_rollover` schedule |
| RK-004 / RK-005 | `engine/risk_gate/sizing.py:46,50` | Spec/Risk | Legacy `contract_size=100.0`, `risk <= 1.0` | 1000x FX error & 100% risk allowed if legacy sizer called | `P0_BLOCKER` | Enforce `<= 0.005` & require explicit `contract_size` |
| RK-006 | `engine/risk_gate/universal_sizer.py:178-182` | Risk | `_dec(req.liquidity_scale) or Decimal(-1)` | `Decimal("0")` falsy trap breaks rollover block audit | `P0_BLOCKER` | Explicit `is None` check |
| RK-007..009 | `engine/watchdog/{gate,circuit_breaker,db}.go` | Gate/Risk | No pre-entry DD/daily budget check; `PeakEquity` not persisted; singleton `system_state id=1` | Cross-asset blocking & DD killswitch reset on restart | `P0_BLOCKER` | Operator decision: Go watchdog rebuild + DB schema migration |
| BS-001 / BS-002 | `scripts/walkforward_four_instruments.py:222`; `scripts/evaluate_3b_strategies.py:197` | Spec | `point_size=0.01` on XAUUSDm (real `0.001`) | **10x spread overcharge** (`$2.00/oz` vs `$0.20/oz`) | `P0_BLOCKER` | Read `tick_size` from `instruments/xauusd/adapter.yaml` |
| BS-003 / BS-004 | `scripts/calibrate_xau_btc.py:646,661` | CostSwap | `cost_px=0.34` (XAU, no swap), `cost_px=12.0` (BTC, no swap) | Asymmetric cost & missing swap; BTC 10.45x undercharged at peak | `P0_BLOCKER` | `config/cost_models.yaml` + `engine/shared/cost_model.py` |
| BS-005 / BS-006 | `scripts/dashboard/sources.py:40,79` | Lineage | Stale M15 MT5 reports wired to H4/H1 profiles | Dashboard split-brain (`L06_RealTick`, `USDJPY_DayTrading_M15`) | `P0_BLOCKER` | Disconnect stale M15 reports from active profile view |
| BS-007 | `scripts/falsify_btc_post_open_failed_continuation.py:33` | CostSwap | XAUUSD slippage points applied to BTCUSDm | Cross-asset cost contamination | `P0_BLOCKER` | `config/cost_models.yaml#BTCUSDm` |
| VF-001 / VF-002 | `engine/runtime/instrument_registry.py:92-149,265` | Spec/Decay | Inline contexts bypass `adapter.yaml`; `sigma_bt=1.3500` vs JSON `1.142` | 20% wrong decay monitor sigma if JSON missing | `P0_BLOCKER` | Hydrate from SSOT YAML & calibration report |

---

## Key P1_BIAS Findings (Fixed-Point Swap Distortion, Weekend Double-Count, Gates)

| ID | File:Line | Issue | Quantitative Impact | Target SSOT |
| :--- | :--- | :--- | :--- | :--- |
| BS-008 / BS-009 / BS-011 | `audit_swap_xau_nas.py:67-79`, `anatomy.py:43-46` | Fixed-point swap applied over 9–11 yr price range | **XAU 5.27x** (`4.54` vs `0.86 bps/n`), **NAS 8.10x** (`15.06` vs `1.86 bps/n`), **BTC 42.96x** (`33.70` vs `0.78 bps/n`) | Proportional `swap_bps_per_night` in `config/cost_models.yaml` |
| BS-010 / BS-018 / BS-019 | `audit_swap_xau_nas.py:127`, `run_eurusd_*.py:236,370`, `anatomy.py:86` | Weekend triple-swap double-count | Iterates Sat/Sun + 3x Wed/Fri -> **5 units instead of 3** across weekends | `engine/shared/cost_model.py` (business-day rollover) |
| BS-020..023 | `falsifier_gate.py:51-57`, `calibrate_*.py` | Standalone frequency/n gate (`n>=100`, `tpy>=40`, `ann_pos>=0.70`) | Kills clean low-frequency sleeves (`BTC_SQUEEZE`, `USDJPY SEC84`) | `STANDALONE_GATE` vs `PORTFOLIO_SLEEVE_GATE` in `config/validation_gates.yaml` |
| RK-010..013 | `universal_sizer.py:37-39`, `adapter_contract.py:75-79` | Global `min_rr=2.0`, `max_concurrent_positions=1`, `max_trades_per_day=5`, `>0.05` percent heuristic | Blocks FX MR (`RR 1.2–1.8`), multi-asset concurrent sleeves, divides `0.10` -> `0.001` | Per-instrument config + explicit unit fields |
| AE-063..072 | `ea/AeternaEA/*` | MQL5 EA parity drift (`MIN_SL_DISTANCE_DOLLARS=2.50`, `TIME_INVALIDATION_BARS=24` vs `16` vs `8` vs `192`, non-DST rollover, per-symbol count) | Deferred (needs MQL5 compile/MT5 terminal verification) | Generated `.set`/header from SSOT |

---

## Disposition for Fase 2 (Surgical & Zero Overengineering)

**Executed in Fase 2 (Python SSOT, zero global safety weakening, no Go/Rust/MQL5 rebuild required):**
1. SSOT configs: `config/cost_models.yaml` + `config/validation_gates.yaml`
2. Symmetrical cost & proportional swap engine: `engine/shared/cost_model.py` (fixes weekend 5-unit double-count + 10-year fixed-point bias!)
3. `scripts/falsifier_gate.py`: adds `STANDALONE_GATE` vs `PORTFOLIO_SLEEVE_GATE`
4. `scripts/walkforward_four_instruments.py` & `scripts/evaluate_3b_strategies.py`: fixes 10x XAUUSD `point_size` (`0.01` -> `0.001`)
5. `scripts/dashboard/sources.py`: disconnects stale M15 MT5 reports (`L06_RealTick`, `USDJPY_DayTrading_M15`)
6. `engine/risk_gate/adapter_contract.py`: fixes `RK-001` bypass, `RK-002` `"UNVERIFIED"` substring bug, `RK-013` percent heuristic
7. `engine/risk_gate/universal_sizer.py`: fixes `RK-006` `Decimal("0")` falsy trap & `RK-018` lower-bound validation; keeps `<= 0.5%` / `<= 2%` / `<= 10%` ceilings while supporting per-instrument `min_rr` / `max_positions_per_instrument`
8. `engine/execution/position_manager.py`: config-driven `ExitProfile` (`BE_TRAIL_1_5`, `FIXED`, `INTRADAY_FLAT`, `LEGACY_PARTIAL`) with fail-fast validation when profile missing
9. `engine/runtime/instrument_registry.py` + `runtime_service.py`: fixes `VF-002` (`sigma_bt` drift `1.3500` -> `1.142`) & `AE-017` (`atr_trailing_timeframe` from profile instead of `if inst_id == "NAS100"`)
10. `engine/ingestion/python/oanda_client.py`: fixes `AE-044` hardcoded `"XAUUSD"`
11. `engine/runtime/loop_a.py` + `loop_b.py`: adds `sync_system_state_snapshot()` & reads `instrument_state` spread in `_record_blocked()`

**Deferred with Explicit Reason (requires operator architectural decision / native rebuild):**
- `engine/watchdog/*.go` (`RK-007..009`, `RK-028..031`): requires Go rebuild + `account_risk_state` schema migration.
- `engine/analysis_engine/rust/*` (`AE-055..059`): requires Rust/PyO3 cargo rebuild.
- `ea/AeternaEA/*` (`AE-063..074`): requires MetaEditor compile + MT5 tester parity run.
- `instruments/usdjpy/adapter.yaml`: requires live MT5 probe for `USDJPYm` (do not invent contract/swap values!).
