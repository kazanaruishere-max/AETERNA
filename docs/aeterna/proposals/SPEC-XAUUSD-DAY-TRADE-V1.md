# XAUUSD Day Trade Strategy Spec — v1 (Strategy-Spec-Gate)

metadata:
  spec_id: SPEC-XAUUSD-DAY-TRADE-V1
  date_utc: "2026-12-12"
  status: DRAFT_BLOCKED_NOT_APPROVED
  strategy_spec_gate_status: BLOCKED
  instrument_id: XAUUSD
  venue_symbol: XAUUSDm
  venue: Exness MT5 (terminal-verified)
  trading_style: day_trade
  supersedes_style_assumption: intraday (agent-made, rejected by operator 2026-12-12)
  canary_blocked: true
  s1_capture_status: PARTIAL_NOT_PINNED
  performance_claim: NONE

## 0. Gate verdict (honest)

`strategy_spec_gate: BLOCKED` (per `docs/aeterna/strategy-spec-gate.md`).

Blocking missing fields:
- `cost_model.slippage` distribution = PARTIAL (`n` small; requested-price samples incomplete).
- `session_utc` official per-symbol holiday/DST pin = PARTIAL.
- `edge_payer` = HYPOTHESIS (no measured edge after full S1 costs).
- `news_state` historical/fail-closed proof = PARTIAL.
- Walk-forward/optimization/probability sizing: FORBIDDEN until gate PASS.

## 1. Strategy spec

```yaml
strategy_spec:
  strategy_id: "xauusd_day_trade_pullback_continuation_v1"
  instrument_id: "XAUUSD"
  venue: "Exness MT5 XAUUSDm"                 # FACT: MT5 symbol_info 2026-12-11
  session_utc: "07:00-20:29 UTC entry window; no new entry after 19:45 UTC; flat before XAUUSD daily break (force-close 15m before break)" # HYPOTHESIS day window; venue break policy FACT, official per-symbol pin PARTIAL
  trading_style: day_trade
  horizon: "H4 regime / H1 setup / M15 trigger (execution)"
  edge_payer: "HYPOTHESIS: intraday liquidity providers and late London/NY breakout participants during a single UTC day; not verified after S1 costs"
  setup: "H4 direction from last closed H4 close vs EMA50. H1 pullback: last closed H1 touches/approaches EMA50 while H4 bias remains intact. M15 setup bar range in [0.5,3.0]*ATR14_m15."
  trigger: "LONG: M15 close breaks max(high[i-2],high[i-1]) with close>open when H4 up. SHORT mirror. Entry = next M15 open."
  invalidation: "LONG invalid before entry if H4 flips to SHORT/RANGING, H1 closes below EMA50, session/news/spread unknown, or price trades <= min(low[i-2],low[i-1]) before trigger. SHORT mirror. After entry, invalidation level is prior-2-bar extreme; if hit before SL/TP, thesis invalid (exit research-only)."
  exits: "SL=1.5*ATR14_m15 beyond signal bar extreme; TP=2.0R; hard time exit at same-day close / before rollover force-close; trailing/partial/regime layers per 5-layer invariant; server-side SL/TP required before live."
  max_hold: "same UTC day only; flat before daily break/weekend; no overnight, no weekend hold"
  risk: "0.5% max risk per trade (multiplier m in {0,0.25,0.5,1.0} only after calibrated score); max 1 position; max 5 trades/day; min RR 2.0; daily loss 2.0%; max DD 10.0%."
  cost_model:
    S1_status: PARTIAL_NOT_PINNED
    s1_capture_status: NEEDS_OPERATOR_APPROVAL
    spread: "OBSERVED: XAUUSDm M15 spread median 200 points (point=0.001, = $0.20), p90 260, max observed 3352 in sampled hours (2022-09-16..2026-12-11 export)."
    commission: "OBSERVED_SAMPLE 0.00 USD on operator demo fills; distribution not pinned"
    slippage: "PARTIAL: observable fill-vs-tick ~0 in tiny clean sample; requested-price distribution still required"
  data_window: "XAUUSDm M15 2022-09-16T14:00:00Z..2026-12-11T00:00:00Z (100036 bars, SHA256 54F17CA1C27966189A7275C9E6FD2F94227DAD5B3ACD891A3AB9E3381741588D); XAUUSDm H4 2020-01-02T00:00:00Z..2026-12-11T00:00:00Z (11109 bars)."
  cheapest_falsification: "Deterministic day-smoke on 1 known-normal weekday: assert day_trade window, RR>=2.0, no overnight hold, no entries when spread/news/session unknown, deterministic count. Then operator S1 requested-price captures (3x 0.01 lot XAUUSDm)."
  kill_criteria: "S1 net expectancy <= 0; positive only in S0; monotonicity failure of calibrated score buckets; >20% trades infeasible after S1 costs; any invariant violation; DD >10%; daily loss >2%; overnight/weekend hold."
```

## 2. Evidence (labels)

| Claim | Label | Source |
|---|---|---|
| XAUUSDm contract 100 oz, digits 3, point 0.001, min lot 0.01, step 0.01, spread_float true | FACT | MT5 symbol_info (2026-12-11 local terminal) |
| XAUUSDm M15 export 100036 rows 2022-09-16..2026-12-11 | FACT | `data/historical/xauusdm_m15.parquet` SHA256 `54F17CA1...588D` |
| XAUUSDm H4 export 11109 rows 2020-01-02..2026-12-11 | FACT | `data/historical/xauusdm_h4.parquet` |
| Median spread 200 points, p90 260 | FACT (observed sample) | M15 export spread column |
| Day window 07:00-20:29 UTC | HYPOTHESIS | lane design; official per-symbol pin PARTIAL |
| Edge payer exists | HYPOTHESIS | no primary evidence |
| S1 commission | FACT (sample) / PARTIAL distribution | operator demo fills: commission 0.00 on clean 0.01 samples |
| S1 slippage | PARTIAL | tick-observable ~0 in tiny clean sample; requested-price distribution incomplete |
| Full XAUUSD session/holiday pin | PARTIAL/UNKNOWN | Exness policy known; per-symbol calendar artifact incomplete |

## 3. Session/cost guardrails

- Entry only inside `session_utc` day window; no entry after `19:45 UTC`.
- Spread gate: block when spread > 260 points or spread state != NORMAL.
- News gate: block `PRE_NEWS_WATCH` / `PAUSED` / `UNKNOWN`.
- Rollover: force close 15m before Exness daily break (summer 20:44 UTC / winter 21:44 UTC).
- Weekend: no hold; flat before Friday close buffer.

## 4. Probability/lot rule (locked)

- `R_max=0.5%` hard cap. Multiplier `m in {0,0.25,0.5,1.0}` only.
- Naive score remains REJECTED. No score-driven sizing until lane-specific calibration passes:
  - monotonic net mean and median after full S1 costs,
  - top bucket net median > 0,
  - top bucket PF > 1.0,
  - adequate n per bucket,
  - holdout confirms.
- `max_trades_per_day=5` remains.

## 5. Superseded reference

`docs/aeterna/proposals/SPEC-XAUUSD-INTRADAY-PULLBACK-V0.md` is retained only as rejected intraday assumption history. Do not use its window/time-exit design for this lane.

## 6. Next cheapest tests (in order)

1. Deterministic day-smoke on 1 known-normal weekday (window/RR/no-overnight assertions). No walk-forward.
2. Operator S1 requested-price samples for XAUUSDm.
3. Rebuild score features from this day-trade mechanism and rerun bucket test including S1.
4. Only then consider implementation of a day-trade evaluator.
