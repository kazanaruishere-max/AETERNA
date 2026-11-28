# ADR-033 — Multi-Asset Runtime Context & Global Arbitration

Status: ACCEPTED
Approved by: Human Operator
Decision date: 2026-11-27
Approval evidence: Operator instructed "lanjutkan apa yang sudah dikerjakan dan apa yang gw usulkan" on 2026-11-27.
Scope: Architecture decision only. Tidak ada runtime code, schema migration, order path, atau live activation yang diubah oleh ADR ini.

---

## 1. Context

AETERNA saat ini adalah runtime single-instrument yang berjalan untuk XAUUSD. Fondasi yang sudah ada dan tetap dipakai:

```text
RuntimeBundle + dependency injection
Loop A / Loop B
VirtualSignalTracker
SQLite WAL + DatabaseManager
StrategyEvaluator protocol
CandleDict contract
system_state global risk ledger
bar_cursors keyed by (symbol, timeframe)
signal_observations keyed by (symbol, bar_ts, strategy_id)
```

Namun core runtime masih membawa asumsi XAUUSD:

```text
engine/runtime/bootstrap.py:367      symbol="XAUUSDm"
engine/runtime/loop_a.py:38          symbol="XAUUSDm"
engine/runtime/loop_b.py:61          symbol="XAUUSDm"
engine/runtime/virtual_tracker.py:49 symbol="XAUUSDm"
engine/runtime/runtime_service.py:35 symbol="XAUUSDm"
engine/runtime/loop_a.py:33          PIP_MULTIPLIER = 10.0
engine/risk_gate/liquidity.py:108    rollover window global XAUUSD
engine/runtime/loop_b.py:33          import instruments.xauusd...
engine/runtime/bootstrap.py:55       import instruments.xauusd...
```

Tanpa seam, penambahan aset kedua akan menghasilkan duplikasi engine atau dua runtime yang tidak berbagi risk ledger.

## 2. Decision

AETERNA multi-asset menggunakan model:

```text
one engine
N InstrumentContext
N Loop A/B instances
one shared DatabaseManager
one global RiskLedger / system_state
one DecisionRouter
zero LLM
zero live order until gates pass
```

### 2.1 InstrumentContext

Setiap instrumen wajib memiliki immutable `InstrumentContext` minimal:

```text
instrument_id
venue_id
venue_symbol
display_name
strategy_id
contract_size
tick_size
tick_value
min_lot
lot_step
pip_size
config_hash
```

Aturan:

```text
1. Core runtime tidak boleh memakai string default "XAUUSDm".
2. Context wajib diberikan eksplisit; context hilang => fail closed.
3. Tidak ada prefix matching, description matching, atau auto-alias.
4. XAUUSD menjadi context pertama, bukan default global.
5. Venue symbol NAS100 adalah USTECm sesuai ADR-032; USTEC_x100m adalah kontrak terpisah.
```

### 2.2 Loop dan orchestration

```text
InstrumentRuntime = {InstrumentContext, Loop A, Loop B, VirtualSignalTracker}
MultiAssetRuntime = list[InstrumentRuntime] + DecisionRouter + shared DB + global risk ledger
```

Loop A/B boleh per instrumen. Yang tidak boleh diduplikasi:

```text
database per aset
risk ledger per aset
engine fork per aset
strategy clone per aset
```

### 2.3 State split

Global:

```text
system_state: equity, daily_pnl, active_positions, trades_today_count, state
```

Per instrumen:

```text
bar_cursors(symbol, timeframe)
signal_observations(symbol, bar_ts, strategy_id)
spread/session state keyed by (instrument_id, venue_id)
```

`system_state` tetap singleton. State spread/session tidak boleh ditulis global jika bisa menimpa instrumen lain.

### 2.4 DecisionRouter

`max_concurrent_positions = 1` berlaku global, termasuk virtual journal.

```text
if active_positions >= 1:
    reject all candidates -> max_concurrent_exceeded
else:
    rank candidates according to ADR-027
    winner -> observation
    loser -> blocked_signals(reason=arbitration_lost)
```

`arbitration_lost` wajib ditambahkan ke domain model dan CHECK constraint sebelum E2E multi-asset dianggap valid.

### 2.5 Exit geometry

`docs/aeterna/invariant-cheatsheet.md` dan ADR-026 tetap SSOT:

```text
BE / partial      = 1.0R
Trailing start    = 1.0R
Time invalidation = 8 bar M15
```

Drift `engine/runtime/virtual_tracker.py:30` yang memakai `1.5R` harus direkonsiliasi sebelum E2E multi-asset. E2E tidak boleh mengunci geometri yang bertentangan dengan SSOT.

## 3. Implementation Sequence

```text
ASSET-00  Baseline freeze
          - uv run pytest tests/ -q
          - expected 390 passed

ASSET-01  InstrumentContext
          - add immutable context
          - XAUUSD context first
          - no behavior change

ASSET-02  Runtime injection
          - Loop A/B, tracker, service, bootstrap accept context
          - remove XAUUSDm defaults from core constructors

ASSET-03  State split
          - global system_state vs per-instrument spread/session state
          - no per-asset risk ledger

ASSET-04  DecisionRouter
          - global max_concurrent_positions=1
          - ADR-027 ranking
          - add arbitration_lost to model/schema

ASSET-05  Fake multi-asset E2E
          - XAUUSD + fake NAS100
          - one tmp_path DB
          - one router
          - one observation + one arbitration_lost
          - order_send=0, PositionModify=0

ASSET-06  Real adapter sequence
          - EURUSD first
          - XAGUSD second
          - NAS100 third
          - runtime adapter blocked until GATE-M5 + GATE-VIRTUAL-JOURNAL
```

## 4. Rejected Alternatives

- Menambah `instruments/nas100/` sebelum seam: ditolak karena menghasilkan engine fork.
- Menjalankan dua `RuntimeService` tanpa router: ditolak karena melanggar `max_concurrent_positions=1` dan memisahkan risk ledger.
- Membuat database per aset: ditolak karena audit trail lintas aset hilang.
- Meng-clone strategi XAUUSD: ditolak karena strategy harus menjadi profile per instrumen, bukan duplikasi kode.
- Menunggu `GATE-M5` sebelum fake E2E: ditolak karena ADR-030 mengizinkan fake harness P1 tanpa order.

## 5. Consequences

- XAUUSD tetap berjalan dengan context pertama.
- Aset kedua masuk lewat context dan evaluator injection.
- E2E multi-asset dapat dibangun tanpa order dan tanpa broker nyata.
- `GATE-ASSET-ADAPTER-SPEC` tetap `IN_PROGRESS`; ADR ini tidak menutup gate venue.
- `GATE-M5` dan `GATE-VIRTUAL-JOURNAL` tetap blocker untuk runtime/live.
- Perubahan schema `arbitration_lost` memerlukan task terpisah dan verifikasi.

## 6. Verification

Baseline:

```powershell
uv run pytest tests/ -q
```

Expected:

```text
390 passed
```

Seam check setelah ASSET-02:

```powershell
rg -n "XAUUSDm" engine/runtime/loop_a.py engine/runtime/loop_b.py engine/runtime/virtual_tracker.py engine/runtime/runtime_service.py
```

Expected:

```text
no default constructor hits
```

E2E check setelah ASSET-05:

```powershell
uv run pytest tests/e2e/test_multi_asset_runtime_e2e.py -q
```

Expected:

```text
1 open observation
1 blocked_signal arbitration_lost
order_send_calls == 0
position_modify_calls == 0
```

## 7. Non-Authorization

ADR ini bukan:

```text
task packet
runtime adapter activation
demo/live order approval
production schema migration
legal opinion
signal-vending approval
```

Eksekusi tetap membutuhkan `active_task`, `allowed_paths`, dan gate yang sesuai.
