# Proposal: Probability-Scaled Risk + Scalping/Day Lanes (XAUUSD-first)

Status: DECISION_LOCKED / NOT_ACTIVE (2026-12-11; evidence matrix updated 2026-12-12). Naive score rejected; do not implement as invariant change or live sizing without a new calibrated lane-specific score.

## 1. Context

AETERNA target: stable, compounding algo trading + quant radar. Follow market, do not force market.
Current hard invariants (docs/aeterna/invariant-cheatsheet.md): risk_per_trade 0.5% (0.00% tol), daily_loss 2.0%, max_dd 10.0%, max_positions 1, max_trades_per_day 5, min_rr 2.0, 5-layer exits, rollover force-close 15m.

## 2. Proposed mechanism (Option A)

Probability/quality score is a **risk multiplier**, never a risk increase above cap.

```text
R_max = 0.5%   (hard cap)
m in {0.00, 0.25, 0.50, 1.00}
risk_usd   = equity * R_max * m
sl_usd_1lot = abs(entry_price - sl_price) * contract_size   # from venue adapter
lot_raw    = risk_usd / sl_usd_1lot
lot        = floor_to_step(lot_raw)
if lot < min_lot: NO_TRADE
```

| Level | m | Risk/trade | Risk USD @ $1000 | Action |
|---|---:|---:|---:|---|
| sangat buruk | 0.00 | 0.00% | $0 | NO_TRADE |
| buruk | 0.25 | 0.125% | $1.25 | tiny / only if edge > cost |
| bagus | 0.50 | 0.25% | $2.50 | moderate |
| sangat bagus | 1.00 | 0.50% | $5.00 | max (invariant cap) |

Math consequence: 4 full losses (-0.5%) = -2% daily stop. 16 small losses (-0.125%) = -2% but needs 16 trades.

## 3. Trade-count rule (recommendation)

Keep `max_trades_per_day=5` until test proves otherwise.
Reason: daily loss already limits $ loss, but scalping churn can bleed by spread/commission/slippage before daily-loss triggers. XAUUSD/USTEC cost is [UNKNOWN] until S1 measured.

Alternative (test only): no fixed count, but hard daily loss 2% + cooldown after 2 consecutive losses / -1R realized + daily cost cap.

## 4. Two lanes

- **Scalp lane**: minutes hold; requires edge > spread+commission+slippage; only when spread state normal, no news window, sufficient volatility.
- **Intraday/day lane**: H4 regime/H1 setup/M15 trigger; max hold within session; force-close before rollover.
- Lane selector follows market regime/volatility/spread/news state. Never run both lanes as forced simultaneous signals.

## 5. Cheapest falsification (executed, rough)

Data (local, gitignored): `data/historical/xauusdm_m15.parquet` SHA256 `54F17CA1C27966189A7275C9E6FD2F94227DAD5B3ACD891A3AB9E3381741588D` (100036 rows, 2022-09-16 14:00:00Z..2026-12-11 00:00:00Z, XAUUSDm MT5). H4: `data/historical/xauusd_h4.parquet` (10960 rows).

Proxy bucket test (deterministic rule score 0-3: H4+EMA alignment, ADX 10-30, ATR ratio 0.8-2.0; 17402 signals, 8 M15 bars max hold, spread cost = spread*0.001 / risk_price; no commission/slippage S1):

| bucket | n | gross mean R | spread-cost mean R | net spread mean R | net spread median R |
|---|---:|---:|---:|---:|---:|
| sangat_buruk | 585 | 0.045 | 0.025 | 0.020 | -0.021 |
| buruk | 3415 | 0.068 | 0.026 | 0.041 | 0.004 |
| bagus | 7598 | 0.083 | 0.027 | 0.056 | -0.008 |
| sangat_bagus | 5804 | 0.079 | 0.027 | 0.052 | 0.001 |

Cost_R median 0.0205, p90 0.0544.

**Result: FAIL (non-monotonic / weak).** Buckets do not separate edge cleanly after spread proxy; medians near zero/negative. This means the naive score is noise and must NOT drive lot size. S1 commission/slippage still UNKNOWN.

## 6. XAUUSD data reality (2026-12-11)

- Local: `data/historical/xauusd_h4.parquet` exists (2020-01-02..2026-11-06, 10960 rows).
- Local M15 export completed: `data/historical/xauusdm_m15.parquet` (2022-09-16 14:00:00+00:00 .. 2026-12-11 00:00:00+00:00, 100036 rows, MT5 XAUUSDm). Gitignored under data/.
- No XAUUSD adapter.yaml in instruments/xauusd; contract in config: 100 oz/lot. MT5 symbol XAUUSDm: digits=3, point=0.001, contract=100, min_lot=0.01, step=0.01.

## 7. Decision (LOCKED 2026-12-11)

1. **Keep `R_max=0.5%` as hard cap.** No live rule may exceed it.
2. **Keep `max_trades_per_day=5`.** Do not remove the count cap before cap-vs-nocap test passes.
3. **Score multiplier concept is accepted only as 0..1** (`0, 0.25, 0.5, 1.0`) and only after lane-specific calibration.
4. **This naive score is REJECTED for sizing.** Bucket test is non-monotonic and net medians are near zero/negative after spread proxy; S1 commission/slippage is still UNKNOWN.
5. **Next work is one lane at a time under the strategy-spec gate**, not generic scalping and not walk-forward. Current per-instrument evidence matrix: `.handoff/research/RISK-EVIDENCE-MATRIX-2026-12-12.md`. The score must be rebuilt from that lane's own features and re-tested with full S1 costs before any lot multiplier is enabled.
6. **Evidence status is not `PASS` yet.** XAUUSD S1 is partial (commission observed, slippage needs requested-price samples); NAS100 and EURUSD S1 remain `UNKNOWN`; official per-symbol session pins remain partial.
6. **No invariant change, no runtime wiring, no live/canary, no order** is authorized by this decision.
