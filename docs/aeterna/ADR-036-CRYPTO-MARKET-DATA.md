# ADR-036 — Crypto Market-Data Pipeline (Offline Archive First)

Status: ACCEPTED_FOR_RESEARCH_ONLY (2026-12-15)
Milestone: M7/P1
Scope: Binance Vision futures/um BTCUSDT aggTrades archive -> local Parquet/ZIP raw (gitignored) -> separate SQLite WAL `data/market_data.db`. No live WS, no order, no runtime execution in this ADR.

## Context
- AETERNA production runtime is Exness/MT5 signal-only and must remain isolated from exchange network/SDKs.
- Operator direction: crypto-first research branch because exchange-native data exposes real traded volume, taker side, and timestamped trades that MT5 `tick_volume` cannot.
- Verified evidence: Binance Vision BTCUSDT aggTrades 2025-01-01..07 all checksum OK; 7.955.150 rows; `is_buyer_maker` present; agg IDs monotonic. See `.handoff/research/BINANCE-VISION-AGGTRADES-MULTIDAY-2026-12-15.md`.

## Decision
1. **Boundary:** download/parse/aggregate/collector code lives outside `engine/`. `engine/` must not import exchange SDKs or open venue network connections.
2. **Storage:** raw ZIP/CSV stays gitignored under `data/raw/`; derived research bars go to a **separate** SQLite WAL file `data/market_data.db`. Never write research crypto bars into operational `data/trading.db`.
3. **Granularity:** raw aggTrades are aggregated offline to M1 bars before storage. No permanent raw tick/L2 storage in WAL.
4. **Provenance:** every imported file records source filename, SHA256, row count, first/last UTC timestamp, and UTC import time in `ingest_manifests` inside the market-data DB.
5. **Semantics:** Binance aggTrades quantity is base quantity. `is_buyer_maker=false` means buyer taker; `true` means seller taker. CVD is taker-buy minus taker-sell. Do not equate this with MT5 `tick_volume`.
6. **Fail-closed:** checksum mismatch, missing maker flag, non-monotonic agg IDs within a file, or DB write failure must abort that file. No silent imputation.
7. **Licensing:** Binance Vision CC BY-NC-SA 4.0 — personal non-production research/backtesting only. Commercial/live use requires separate permission/legal review; do not build EA-sale claims on this data without that review.

## Consequences
- Positive: deterministic offline dataset for CVD/taker-flow falsification; production runtime remains isolated.
- Negative: another DB/file family to operate; venue basis differs from BTCUSDm CFD and must never be aliased.
- Deferred: live WS collectors (Binance/Bybit), L2 depth storage, funding/OI/liquidation ingestion, ETHUSDT onboarding.

## Falsification / upgrade path
If a future forced-flow payer falsifier passes on this offline dataset with proper costs and anti-lookahead entry rules, a follow-up ADR may add live shadow collection. Until then, this pipeline is research-only.
