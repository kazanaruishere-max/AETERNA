# XAUUSD Intraday/Day Strategy Spec — v0 (Strategy-Spec-Gate)

metadata:
  spec_id: SPEC-XAUUSD-INTRADAY-PULLBACK-V0
  date_utc: "2026-12-11"
  status: DRAFT_BLOCKED_NOT_APPROVED
  strategy_spec_gate_status: BLOCKED
  instrument_id: XAUUSD
  venue_symbol: XAUUSDm
  venue: Exness MT5 (terminal-verified)
  trading_style: intraday
  canary_blocked: true
  s1_capture_status: NEEDS_OPERATOR_APPROVAL
  s1_capture_protocol_path: .handoff/research/XAUUSD-S1-CAPTURE-PROTOCOL.md
  performance_claim: NONE
  next_action_owner: operator (approve S1 capture) / aeterna-strategy (lane code+test)

## 0. Gate verdict (honest)

`strategy_spec_gate: BLOCKED` (per `docs/aeterna/strategy-spec-gate.md`).

Blocking missing fields:
- `cost_model.commission` = UNKNOWN (no verified XAUUSDm fill/deal record captured in repo evidence for this spec).
- `cost_model.slippage` = UNKNOWN (no verified XAUUSDm fill/deal record captured in repo evidence for this spec).
- `session_utc` official venue-holiday/DST pin for XAUUSDm = PARTIAL (Exness policy known; per-symbol holiday/session not fully pinned in repo artifact). Calendar fail-closed still required.
- `edge_payer` = HYPOTHESIS (no primary paper/internal measured edge proof after S1 costs).
- Walk-forward/optimization: FORBIDDEN until gate PASS.

## 1. Strategy spec

```yaml
strategy_spec:
  strategy_id: "xauusd_intraday_pullback_continuation_v0"
  instrument_id: "XAUUSD"
  venue: "Exness MT5 XAUUSDm"                 # FACT: MT5 symbol_info 2026-12-11
  session_utc: "13:00-17:00 UTC entry window (NY overlap); no new entry after 16:45 UTC; force-close 15m before daily break" # HYPOTHESIS lane window; venue break policy FACT from Exness
  trading_style: intraday
  horizon: "H4 regime / M15 setup+trigger (execution)"
  edge_payer: "HYPOTHESIS: intraday liquidity providers/late breakout chasers during NY overlap; not verified after S1 costs"
  setup: "H4 direction = sign(close_h4_last_closed - EMA50_h4). M15 setup bar range in [0.5,3.0]*ATR14_m15."
  trigger: "LONG: m15 close > max(high[i-2],high[i-1]) and close>open when H4 up. SHORT mirror when H4 down. Entry = next M15 open."
  invalidation: "LONG invalid if price <= min(low[i-2],low[i-1]) before SL/TP/time exit OR H4 regime flips. SHORT mirror. Also invalid if spread/news/session unknown."
  exits: "SL=1.5*ATR14_m15 beyond signal bar extreme; TP=2.0R; time exit after 8 M15 bars (2h); trailing/partial/regime/rollover per 5-layer invariant; server-side SL/TP required before live."
  risk: "0.5% max risk per trade (multiplier m in {0,0.25,0.5,1.0} only after calibrated score); max 1 position; max 5 trades/day; min RR 2.0; daily loss 2.0%; max DD 10.0%."
  cost_model:
    S1_status: UNKNOWN
    s1_capture_status: NEEDS_OPERATOR_APPROVAL
    spread: "OBSERVED proxy: XAUUSDm M15 spread median 200 points (point=0.001, = $0.20), p90 260, max observed 3352 in sampled hours (2022-09-16..2026-12-11 export)."
    commission: "UNKNOWN (no verified XAUUSDm S1 deal capture in repo)"
    slippage: "UNKNOWN (no verified XAUUSDm S1 deal capture in repo)"
  data_window: "XAUUSDm M15 2022-09-16T14:00:00Z..2026-12-11T00:00:00Z (100036 bars, SHA256 54F17CA1C27966189A7275C9E6FD2F94227DAD5B3ACD891A3AB9E3381741588D); XAUUSDm H4 2020-01-02T00:00:00Z..2026-12-11T00:00:00Z (11109 bars)."
  cheapest_falsification: "Run deterministic session smoke on 1 VERIFIED/known-normal XAUUSD day: assert RR>=2.0, no entries outside 13:00-16:45 UTC, no entries when spread_z>2 or news unknown, deterministic count. Then S1 capture 1 round-trip 0.01 lot XAUUSDm demo with redacted deal log."
  kill_criteria: "S1 net expectancy <= 0; positive only in S0; monotonicity failure of calibrated score buckets; >20% trades infeasible after S1 costs; any invariant violation; DD >10%; daily loss >2%."
```

## 2. Evidence (labels)

| Claim | Label | Source |
|---|---|---|
| XAUUSDm contract 100 oz, digits 3, point 0.001, min lot 0.01, step 0.01, spread_float true | FACT | MT5 symbol_info (2026-12-11 local terminal) |
| XAUUSDm M15 export 100036 rows 2022-09-16..2026-12-11 | FACT | `data/historical/xauusdm_m15.parquet` SHA256 `54F17CA1...588D` |
| XAUUSD H4 11109 rows 2020-01-02..2026-12-11 | FACT | `data/historical/xauusdm_h4.parquet` |
| Median spread 200 points, p90 260 | FACT (observed sample) | M15 export spread column |
| NY overlap has higher median M15 range than late Asia | FACT (observed sample) | hour median TR: 13:00=6.03,14:00=5.89,15:00=4.76 vs 00:00=2.44 |
| Proxy session smoke NY_13_17 net_mean +0.077R net_med +0.047R after spread proxy (n=4250) | HYPOTHESIS/SMOKE | local script 2026-12-11; no S1, no walk-forward, no news filter, no slippage |
| Proxy session smoke LONDON_07_11 net_mean -0.001R net_med -0.062R | HYPOTHESIS/SMOKE | same script |
| Edge payer exists | HYPOTHESIS | no primary evidence |
| S1 commission/slippage | UNKNOWN | no verified deal capture |
| Full XAUUSD session/holiday pin | PARTIAL/UNKNOWN | Exness policy known; per-symbol calendar artifact incomplete |

## 3. Session/cost guardrails

- Entry only 13:00:00Z..16:45:00Z (candidate). No new entry inside 30m of open or 45m before break/close.
- Spread gate: block when spread_z >= 3.0 or spread > calibrated max (placeholder until calibrated).
- News gate: block PRE_NEWS_WATCH/PAUSED/UNKNOWN per invariant; USD high-impact calendar required.
- Rollover: force close 15m before Exness daily break (summer 20:44 UTC / winter 21:44 UTC).
- No weekend hold.

## 4. Probability/lot rule (locked decision)

- `R_max=0.5%` hard cap. Multiplier `m in {0,0.25,0.5,1.0}` only.
- Current naive score: REJECTED (non-monotonic). No score-driven sizing until lane-specific calibrated score passes monotonicity + net>0 after S1 costs.
- `max_trades_per_day=5` remains.

## 5. Next cheapest tests (in order)

1. Add XAUUSD adapter evidence file (contract/session/cost fields, fail-closed). No code.
2. Deterministic smoke on 1 known-normal day for NY lane (assert RR/window/spread gate). No walk-forward.
3. Operator-approved 1 demo round-trip XAUUSDm 0.01 lot, capture redacted S1 deal log.
4. Rebuild lane-specific score and rerun bucket test including S1. Reject if non-monotonic.

## 6. Forbidden

- Walk-forward / optimization / Monte Carlo promotion claim before gate PASS.
- Canaries, live orders, runtime wiring.
- Using naive rejected score for lot sizing.
- Weakening any invariant in `docs/aeterna/invariant-cheatsheet.md`.
