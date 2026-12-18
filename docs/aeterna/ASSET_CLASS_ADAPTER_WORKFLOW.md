# Asset-Class Adapter Workflow — AETERNA Quant

- `doc_id`: DOC-AETERNA-ASSET-CLASS-ADAPTER-WORKFLOW
- `plan_id`: PLAN-09 (`.handoff/plans/PLAN-09-ASSET-CLASS-ADAPTER-WORKFLOW.md`)
- `created_utc`: "2026-11-24"
- `updated_utc`: "2026-11-26"
- `status`: DRAFT_HARDENING
- `approval`: NOT_ACCEPTED_FOR_IMPLEMENTATION
- `maturity_status`: CHANGES_REQUESTED_REMEDIATED_DRAFT
- `prior_red_team_score`: 33/100 — immature
- `adr_bundle`: `docs/aeterna/ADR-VNEXT-026-030.md` (ACCEPTED planning/authorization boundary)
- `phase`: P1 Journal
- `mode`: SIGNAL_ONLY
- `operator_focus`: PLAN-09 all-in; P1 live evidence de-prioritized but gates unchanged
- `owner`: `aeterna-lead` + `aeterna-architect` + `aeterna-strategy` + `aeterna-research` + `aeterna-ingestion` + `aeterna-risk` + `aeterna-verifier`
- `canonical_state`: `docs/aeterna/agent-state.md`

---

## 1. Purpose

AETERNA tidak boleh permanen-terikat ke XAUUSD. Dokumen ini mendefinisikan workflow adapter lintas asset class agar ekspansi ke FX, commodities, equities/equity-index, dan akhirnya crypto/altcoin dapat dilakukan tanpa mengubah core engine berulang kali.

Prinsip:

```text
satu peternakan, banyak kandang
satu core engine, banyak adapter
satu global risk ledger, banyak instrumen
```

Operator secara eksplisit menyatakan:

```text
rencana ini belum diterima
harus dibuat benar-benar matang dulu
fokus saat ini all-in ke workflow ini
```

Dokumen ini **bukan** persetujuan implementasi.

## 2. Non-Goals

Tidak dilakukan sekarang:

```text
engine/runtime/*
db/schema.sql runtime migration
instruments/* runtime adapter
order_send / PositionModify
LLM production path
public/VIP signal output
klaim performa lintas instrumen
mengubah gate P1
mengubah invariant finansial
```

`GATE-M5`, `GATE-VIRTUAL-JOURNAL`, dan P1 live gates tetap apa adanya walaupun fokus kerja dialihkan.

## 3. Hardening Status

Draf awal dinilai `aeterna-verifier` 33/100 dengan verdict `CHANGES_REQUESTED`.

P0 yang sudah diperbaiki dalam draf ini:

```text
single gate registry
entity/cardinality model, bukan false containment
two-pass portability audit
venue brief + legal counsel gate
closed-bar / BAR_CONFLICT / symbol identity requirements
fixed UTC day boundary
spread/news keyed per (instrument, venue)
adapter fail-closed
ADR set
```

Sudah diselesaikan pasca red-team awal:

```text
ADR-026..030 ACCEPTED (planning/authorization boundary; superseding ADR-A6)
4 venue evidence briefs dibuat di .handoff/research/BRIEF-venue-*.md (BLOCKED_FOR_RUNTIME)
two-pass portability audit terklasifikasi: 184 match, 0 unclassified
```

Belum selesai / tetap memblokir aktivasi:

```text
operator acceptance untuk GATE-ASSET-ADAPTER-WORKFLOW (wajib re-review >=85)
code-ownership.md merge untuk asset_classes/ & instruments/<id>/adapter.yaml (saat contract PR)
required status check wiring di CI
platform mt5.symbol_info verification untuk field UNVERIFIED pada venue briefs
strategy briefs tertunda (BRIEF-fx-liquidity-transferability, BRIEF-archetype-mapping)
GATE-M5 + GATE-VIRTUAL-JOURNAL PASSED sebelum production runtime adapter
```

Gate status (`docs/aeterna/agent-state.md`):

```text
GATE-ASSET-ADAPTER-WORKFLOW    = IN_PROGRESS / NOT_ACCEPTED
GATE-ASSET-ADAPTER-PORTABILITY = PASSED (audit 184/184 classified, 0 unclassified)
GATE-ASSET-ADAPTER-SPEC        = IN_PROGRESS
```

## 4. Entity Model

Notasi sebelumnya `AssetClass -> Instrument -> ...` adalah dependency chain, bukan containment 1:1. Model yang benar:

| Entity | PK | Cardinality | Immutable? | Catatan |
|---|---|---|---|---|
| `AssetClass` | `asset_class_id` | 1:N instrument | Mostly | Metadata only |
| `Instrument` | `instrument_id` | N:1 asset class | Yes | Contoh `XAUUSD`, `EURUSD` |
| `Venue` | `venue_id` | 1:N instrument | No | Exness, exchange, CFD venue |
| `InstrumentVenue` | `(instrument_id, venue_id)` | N:N resolved | Versioned | `venue_symbol`, suffix, contract id |
| `AdapterConfig` | `(instrument_id, venue_id, adapter_version)` | N | Immutable per version | JSON canonical + `config_hash` |
| `MacroCalendar` | `calendar_id` | N | Versioned | Event source, timezone, filters |
| `FundamentalSource` | `source_id` | N | Versioned | Provenance wajib |
| `StrategyFamily` | `strategy_id` | N | Versioned | Harus diuji per instrumen |
| `RiskLedger` | singleton `id=1` | 1 | Runtime-managed | Global, bukan per instrumen |
| `Journal` | event id | N | Append-only | LIVE/REPLAY/JOURNAL terpisah |
| `Audit` | audit id | N | Immutable | Config hash, model id, gate id |

Aturan:

```text
RiskProfile bukan child instrument; ia adalah constraint dari global ledger.
Journal dan Audit adalah event streams lintas instrumen.
asset_priority tidak dipakai sebagai runtime tie-break; arbitrasi mengikuti ADR-027 deterministik.
```

## 5. One Core, Many Thin Adapters

```text
engine/                                asset-agnostic
  -> InstrumentAdapterContract         schema & fail-closed loader
       -> instruments/xauusd/          P1 baseline (frozen config/parameters.yaml)
       -> instruments/eurusd/          future (adapter.yaml + strategy_profile.yaml)
       -> instruments/xagusd/          future (adapter.yaml + strategy_profile.yaml)
       -> instruments/nas100/          future (adapter.yaml + strategy_profile.yaml)
  -> asset_classes/<sector>/calibration.yaml
  -> SQLite WAL / system_state         one global risk ledger
```

Aturan:

```text
1. engine/ mengimpor contract, bukan instrument konkret.
2. adapter hanya membawa identity/venue/macro/fundamental metadata.
3. adapter tidak mengandung risk math, state machine, DB schema, order logic.
4. adapter load failure => NO_ENTRY / PAUSED, tidak fallback ke XAUUSD.
5. tidak ada engine fork.
6. tidak ada risk ledger per instrumen.
```

## 6. Directory Shape (ADR-028 Canonical)

Saat ini jangan pindahkan XAUUSD (`ADR-028` ACCEPTED).

```text
asset_classes/
  fx/calibration.yaml
  commodity/calibration.yaml
  equity_index/calibration.yaml
  crypto/calibration.yaml          metadata only; BLOCKED

instruments/
  _contracts/
    instrument_adapter.schema.json
  xauusd/                          existing P1 path, freeze
    config/parameters.yaml         canonical P1 config (no duplicate adapter.yaml)
  <instrument_id>/                 future (eurusd, xagusd, nas100)
    adapter.yaml
    strategy_profile.yaml
```

Aturan path kanonik (`ADR-028`):

```text
1. Namespace kanonik:
   - instruments/<instrument_id>/adapter.yaml
   - instruments/<instrument_id>/strategy_profile.yaml
   - asset_classes/<sector>/calibration.yaml
2. Path adapters/<id>/... DITOLAK dan tidak boleh dipakai.
3. Regrouping ke instruments/metals/xauusd/ DITOLAK; XAUUSD tetap di instruments/xauusd/.
4. Venue evidence briefs tetap berada di .handoff/research/BRIEF-venue-<venue>.md, bukan runtime config.
5. Tidak boleh ada duplikasi parameters.yaml / adapter.yaml; loader wajib fail-closed jika kontrak ditemukan di dua path berbeda.
6. Config hash dihitung dari file adapter, strategy_profile, dan calibration yang kanonik.
```

## 7. Asset-Class Priority

| Priority | Class | Status | Reason |
|---:|---|---|---|
| 1 | FX | NEXT DOCS | Butuh session/swap/tick/rollover evidence |
| 2 | Commodity | NEXT DOCS | XAUUSD ada; XAGUSD/WTI butuh roll & holiday rules |
| 3 | Equity-index | NEXT DOCS | Halts, funding, corporate actions; Nasdaq = index/CFD proxy |
| 4 | Crypto/altcoin | BLOCKED | 24/7, funding, liquidation, day-boundary, custody |

Claim:

```text
FX "paling mirip studies dasar" = [HYPOTHESIS]
Nasdaq sebagai index/CFD = [HYPOTHESIS] sampai venue spec bersumber
```

Altcoin tidak hanya bertabrakan dengan rollover. Juga belum ada:

```text
funding cost model
synthetic settlement window
24/7 day_id
thin-book slippage model
leverage/liquidation regime
```

## 8. Strategy Family Rule

Global invariants:

```text
R:R >= 2.0
5-layer exit structure
global risk ledger
zero LLM production
```

Numeric exit geometry & recovery (`ADR-026` ACCEPTED SSOT di `docs/aeterna/invariant-cheatsheet.md`: `BE/partial = 1.0R`, `trailing start = 1.0R`, `time invalidation = 8 bar M15`, `recovery M = 300s`, `Z pause = 3.0`, `Z resume = 1.5`, `K = 12`; nilai legacy `1.5R`, `2.0R`, `16 bar`, `24 bar`, `180s` adalah drift) dan SL multiplier ATR(14)×1.5 bukan adapter field. Kalau instrumen baru tidak kompatibel, hasilnya `NEEDS_DECISION`, bukan override.

`[EVIDENCE]` VolatilityBreakout memblokir RANGING/TRANSITIONING (`volatility_breakout.py:189-190`). Itu perilaku filter XAUUSD, bukan hukum universal.

Strategy table:

| Archetype | Regime | Role | Strategy | Status |
|---|---|---|---|---|
| `tren_momentum` | Trending | ENTRY_ENGINE | VolatilityBreakout | XAUUSD only |
| `tren_momentum` | Ranging | FILTER | block | EVIDENCE |
| `likuiditas_dalam` | Trending | ENTRY_ENGINE | session breakout | HYPOTHESIS |
| `likuiditas_dalam` | Ranging | ENTRY_ENGINE | range-fade | HYPOTHESIS |
| `risk_sensitive` | shock | FILTER | avoid mean-reversion | HYPOTHESIS |

Crypto bukan regime; crypto adalah asset class dan dibahas di §7.

Minimum evidence sebelum strategi dipakai:

```text
1. backtest pada instrumen yang sama
2. per-regime result, bukan blended
3. rolling IS/OOS walk-forward
4. purge >= 1 bar
5. min 4 OOS folds
6. parameter frozen OOS
7. reject jika OOS PF < 1.0 atau parameter drift > 1 sigma
8. net expectancy > 0 setelah spread + commission + swap/funding + slippage
9. regime model: retrain atau frozen-transfer test pada target
10. zero LLM di inference
```

Angka walk-forward di atas adalah `policy proposal`, bukan market evidence.

Failure modes yang wajib diuji:

```text
false breakout saat compression
regime-transition whipsaw
cost erosion
```

`≥100 trades AND ≥6 weeks` tetap **kill/evaluation criteria**, bukan bukti keberhasilan.

## 9. Research & Venue Evidence

Hierarki sumber:

```text
primary paper / official venue / regulator
internal golden test / audit report
blog / forum = discovery only
```

Setiap external claim wajib punya:

```text
BRIEF-<slug>.md
URL / access date
sample / scope
costs included?
transferability label
```

Venue briefs & research artifacts:

```text
Tersedia (READY_FOR_REVIEW / BLOCKED_FOR_RUNTIME):
- .handoff/research/BRIEF-venue-fx-eurusd.md
- .handoff/research/BRIEF-venue-commodity-xagusd.md
- .handoff/research/BRIEF-venue-equity-index-nas100.md
- .handoff/research/BRIEF-venue-hours-day-boundary.md

Terpenuhi oleh audit ledger:
- .handoff/audits/PORTABILITY-AUDIT-CLASSIFIED-2026-11-25.md (menggantikan BRIEF-portability-literals)

Pending (riset strategi sebelum runtime adapter):
- BRIEF-fx-liquidity-transferability
- BRIEF-archetype-mapping
```

Wajib bersumber:

```text
contract size
tick size
pip value
swap / funding
margin
stop distance / freeze
session hours
holiday calendar
rollover time
contract roll
corporate actions
news calendar provenance
```

Yang masih `[UNVERIFIED]` (memblokir runtime per `.handoff/research/BRIEF-venue-*.md`):

```text
angka venue/platform per simbol: tick_size, tick_value, point_size, pip_multiplier,
  lot_step, stop_level, freeze_level, market_hours_utc, spread_baseline,
  effective_financing_tier, contract_id, NAS100->USTEC mapping, halt_calendar
transferability antar instrumen -> [HYPOTHESIS]
altcoin venue rules -> BLOCKED
```

Compliance:

```text
dilarang: instruksi transaksi personal, lot, equity, tiket, server,
klaim performa, imbalan hasil, pengelolaan dana pihak lain.
```

Legal counsel gate:

```text
sebelum publik/VIP/monetisasi harus ada pendapat penasihat hukum Indonesia
dokumen counsel disimpan sebagai bukti
bukan nasihat hukum dari agent
```

## 10. Data & Ingestion Contract

P0 requirements untuk contract branch:

| ID | Requirement |
|---|---|
| F1 | Closed-bar guard: `bar_close_utc <= now_utc`; forming bar ditolak |
| F2 | Duplicate conflict: `INSERT ... ON CONFLICT DO NOTHING`; mismatch ⇒ `BAR_CONFLICT`, quarantine |
| F3 | Symbol identity: `instrument_id`, `venue`, `venue_symbol`, `contract_id` |
| F4 | `timestamp_utc` = bar-open UTC ISO-8601; ada `received_at_utc`, `feed_id`, `adapter_version`, `quality` |
| F5 | Stale feed ⇒ `PAUSED`; freshness threshold perlu kalibrasi |
| F6 | LIVE/REPLAY rows separated; replay dilarang mutate `system_state` |
| F8 | Contract roll + corporate action: raw prices immutable, adjustment di read boundary |
| F10 | Append-only inserts, WAL checkpoint/vacuum protocol, STRICT table |

Canonical time decision:

```text
timestamp_utc = bar-open time
```

Dataset split:

```text
market facts = immutable
dataset split = manifest property, bukan kolom per bar
operational rows = data_tag
```

Replay storage split (`ADR-029` ACCEPTED):

```text
Restart-gap replay : data/trading.db, origin='REPLAY', replay_id + replay_runs
                     (atomicity bar_cursors & watchdog terjaga; schema tidak diubah)
Research / WFO /
multi-asset dry-run: DB terpisah atau tmp_path DB
                     (dilarang menyentuh data/trading.db atau system_state live)
```

## 11. Global Risk & Portfolio

Invariants:

```text
risk_per_trade_pct       = 0.5%
max_daily_loss_pct       = 2.0%
max_drawdown_killswitch  = 10.0%
max_concurrent_positions = 1
max_trades_per_day       = 5
min_rr                   = 2.0
```

Fixed rule:

```text
day_id = floor(utc_now / 24h)
```

Venue break hanya:

```text
block entries
force close positions
```

Venue break tidak boleh:

```text
menggeser daily loss boundary
reset accumulator
mengubah day_id
```

Daily loss accumulator:

```text
satu accumulator dalam account currency
pnl_account_ccy disimpan
konversi memakai venue contract spec saat fill
```

Spread/news gates:

```text
spread baseline keyed by (instrument_id, venue_id)
alpha 0.08, Z>=3.0 pause, Z<1.5/K=12/M=5 tidak adapter-adjustable
missing/stale MacroCalendar => PAUSED
cold-start spread => [HYPOTHESIS] n<50 ⇒ Z undefined ⇒ PAUSED
spread/news re-check saat order dispatch
```

Arbitration (`ADR-027` ACCEPTED, supersedes `ADR-A6`):

```text
1. max_concurrent_positions = 1 tetap invariant mutlak.
2. Jika active_positions >= 1: semua kandidat baru ditolak -> NO_TRADE, reason = max_concurrent_exceeded.
3. Jika active_positions == 0 dan >1 instrumen valid pada siklus yang sama, pemenang dipilih deterministik:
   1. projected_margin_utilization terendah
   2. spread_cost_to_atr_ratio terendah
   3. h4_regime_confidence tertinggi
   4. canonical_instrument_id
   5. strategy_id
4. Kandidat kalah dicatat: blocked_signals.reason_blocked = arbitration_lost (bukan max_concurrent_exceeded).
```

Adapter load-time constraints:

```text
risk_per_trade_pct <= 0.5
min_rr >= 2.0
max_daily_loss <= 2.0
max_dd <= 10.0
max_positions <= 1
max_trades <= 5
```

Pelanggaran ⇒ load fail, never clamp.

## 12. Portability Audit

Audit dua-pass telah dijalankan dan terklasifikasi penuh (`GATE-ASSET-ADAPTER-PORTABILITY = PASSED`):

```powershell
rg -n "XAUUSD|XAUUSDm|100 oz|contract_size|rollover" engine/ instruments/
rg -n "0\.10|100\.0|20:44|21:44|DEFAULT_APP_ENTROPY" engine/ --sort path
```

Artefak audit:

```text
Pass-1 raw        : .handoff/audits/PORTABILITY-AUDIT-RAW-2026-11-24.md (108 matches in 39 files)
Pass-2 numeric raw: .handoff/audits/PORTABILITY-AUDIT-NUMERIC-RAW.md (76 matches, delta 0)
Classified ledger : .handoff/audits/PORTABILITY-AUDIT-CLASSIFIED-2026-11-25.md
Total             : 184 matches (46 ADAPTER_MOVABLE, 22 CORE_INVARIANT, 116 NOT_DEFECT)
Unclassified      : 0 UNCLASSIFIED, 0 NOT_YET_CLASSIFIED
```

Setiap match diklasifikasi:

```text
file:line -> ADAPTER_MOVABLE | CORE_INVARIANT | NOT_DEFECT -> target_artifact
```

Catatan: ekstraksi runtime untuk 46 item `ADAPTER_MOVABLE` tidak dilakukan pada fase docs-only; pelaksanaannya menunggu `active_task` contract branch setelah gate docs lulus.

PASS hanya jika:

```text
nol match unclassified (terpenuhi: 0)
tidak ada adapter yang mengubah risk global
tidak ada runtime code pada docs phase
```

## 13. Single Gate Registry

Satu-satunya namespace gate:

| Gate | Entry | Exit | Blocking |
|---|---|---|---|
| `GATE-ASSET-ADAPTER-WORKFLOW` | docs draft | operator acceptance | P0 maturity gaps |
| `GATE-ASSET-ADAPTER-SPEC` | adapter schema + venue briefs | schema review | unsourced field |
| `GATE-ASSET-ADAPTER-DRYRUN` | ADR-030 fake E2E + `tmp_path` DB | 7 anti-tests + ADR-030 pass | duplicate/live mutation/`order_send!=0` |
| `GATE-ASSET-ADAPTER-PORTABILITY` | raw audit | zero unclassified (`PASSED`) | any unclassified literal |
| `GATE-ASSET-ADAPTER-SNAPSHOT` | resolved venue numbers | brief archive | any `[UNVERIFIED]` number |
| `GATE-ASSET-ADAPTER-FX` | EURUSD spec | CI + review | M5/VJ not PASSED |
| `GATE-ASSET-ADAPTER-COMMODITY` | XAGUSD spec | CI + review | contract roll unresolved |
| `GATE-ASSET-ADAPTER-EQUITY_INDEX` | NAS100 spec | CI + review | halts/corp actions unresolved |
| `GATE-ASSET-ADAPTER-CRYPTO` | invariant amendment | Lead decision | never open by default |

Alias gate usang (hanya disimpan sebagai rujukan penolakan dengan marker `DEPRECATED_ALIAS`):

```text
GATE-DOC-REVIEW: DEPRECATED_ALIAS -> GATE-ASSET-ADAPTER-WORKFLOW
GATE-M7-ADAPTER: DEPRECATED_ALIAS -> GATE-ASSET-ADAPTER-SPEC / GATE-ASSET-ADAPTER-WORKFLOW
GATE-M7-ADAPTER-CONTRACT: DEPRECATED_ALIAS -> GATE-ASSET-ADAPTER-SPEC
GATE-M7-ADAPTER-SPEC: DEPRECATED_ALIAS -> GATE-ASSET-ADAPTER-SPEC
GATE-M7-ADAPTER-EURUSD: DEPRECATED_ALIAS -> GATE-ASSET-ADAPTER-FX
```

Branch names:

```text
docs/asset-class-adapter-workflow
feat/adapter-contract-v1
docs/adapter-eurusd-spec
feat/adapter-eurusd
```

Tidak memakai prefix `m7-` untuk adapter work.

## 14. Definition of Ready / Done

DoR per gate wajib memuat:

```text
owner
artifact path
entry criteria
exit command
raw evidence format
blocking dependencies
```

DoD docs-only:

```text
git diff --name-only menunjukkan hanya canonical doc (plan/audit ter-ignore di .handoff/)
canonical doc + PLAN-09 + ADR-026..030 + agent-state sinkron
secret scan clean
zero unclassified portability matches
no active deprecated gate aliases
no runtime file touched
```

Sign-off & Two-Key Review:

```text
GATE-ASSET-ADAPTER-WORKFLOW : wajib maturity >=85 (aeterna-verifier) + operator acceptance tertulis
Tier A / gate / contract PR : wajib Two-Key Review (owner + aeterna-verifier) + human merge
Builder self-verification   : bukan independent audit; tidak menggantikan operator sign-off
```

Acceptance commands (docs-only + cross-cutting):

```powershell
rg -n "GATE-DOC-REVIEW|GATE-M7-ADAPTER" docs/aeterna/ASSET_CLASS_ADAPTER_WORKFLOW.md .handoff/plans/PLAN-09-ASSET-CLASS-ADAPTER-WORKFLOW.md # expect only DEPRECATED_ALIAS rows
rg -n "UNCLASSIFIED|NOT_YET_CLASSIFIED" .handoff/audits/PORTABILITY-AUDIT-CLASSIFIED-2026-11-25.md .handoff/audits/PORTABILITY-AUDIT-NUMERIC-RAW.md
git status --porcelain=v1 --ignored=matching -- .handoff/audits/ .handoff/plans/
git diff --name-only -- docs/aeterna/ engine/ instruments/ ea/ db/ tests/ scripts/
git diff --check
uv run pytest tests/ -q
uv run ruff check .
uv run pyright
rg -n -i "password|passwd|api[_-]?key|token|secret" docs/aeterna/ASSET_CLASS_ADAPTER_WORKFLOW.md
```

Tujuh anti-tests sebelum runtime adapter (`GATE-ASSET-ADAPTER-DRYRUN` / `ADR-030`):

```text
config_hash reproducible
no duplicate observations
no live-state mutation
no order_send / PositionModify (order_send_calls == 0, position_modify_calls == 0)
no LLM import/call (llm_imports == 0)
no 9router contact (port_20128_contacts == 0)
no per-instrument risk override
```

Golden tests deterministik wajib sebelum runtime adapter (spesifikasi dry-run / `ADR-026..030`):

| Golden Test | Acuan | Skenario & Ekspektasi |
|---|---|---|
| `GT-ARB-01` | `ADR-027` | `[EURUSD, NAS100]` vs `[NAS100, EURUSD]` pada `active_positions==0` memilih pemenang identik; kalah => `arbitration_lost`; `active_positions>=1` => `max_concurrent_exceeded` |
| `GT-PATH-01` | `ADR-028` | Loader gagal (fail-closed) jika duplikat `parameters.yaml` / `adapter.yaml` atau path `adapters/<id>/...` terdeteksi |
| `GT-REPLAY-01` | `ADR-029` | Restart-gap replay menulis `origin='REPLAY'` + `replay_id` di `data/trading.db`; research/fake dry-run memakai `tmp_path` DB dan `system_state` live tetap identik |
| `GT-FAKE-E2E-01` | `ADR-030` | Fake `EURUSD` + `NAS100` (`[ASSUMPTION — E2E SYNTHETIC]`) lolos dry-run P1 dengan `order_send==0`, `PositionModify==0`, dan `git diff core == 0` saat menambah fake adapter ke-3 setelah core freeze |
| `GT-ING-01` | `F1/F2/ADR-A4` | Forming bar (`bar_close_utc > now_utc`) ditolak; duplicate mismatch memicu `BAR_CONFLICT`; `day_id = floor(utc_now/86400)` tidak bergeser saat venue break |

Traceability map (docs phase):

```text
REQ-ING-001     -> canonical workflow & path alignment (ADR-028) -> TASK-PLAN09-02
REQ-ING-002     -> portability audit 184/184 classified (0 unclassified) -> PORTABILITY-AUDIT-CLASSIFIED-2026-11-25.md
REQ-RUNTIME-011 -> replay storage split alignment (ADR-029) -> ASSET_CLASS_ADAPTER_WORKFLOW.md §10
```

Fake E2E authorization in P1 (`ADR-030` ACCEPTED):

```text
ALLOW_FAKE_TEST_HARNESS_ONLY
BLOCK_PRODUCTION_ADAPTER_UNTIL_GATE_M5_AND_VIRTUAL_JOURNAL_PASS
```

Diizinkan di P1 setelah `active_task` terbit: `tests/e2e/` fake `EURUSD` + fake `NAS100` berlabel `[ASSUMPTION — E2E SYNTHETIC]`, `tmp_path` DB, mock broker & Telegram, `order_send == 0`, `PositionModify == 0`, zero mutasi state live. Tetap diblokir: production runtime adapter, live activation, order demo/live, migrasi schema produksi, dan koneksi broker nyata untuk instrumen baru.

Maturity rubric:

| Dimension | Weight | Current target |
|---|---:|---:|
| gate registry | 15 | >=13 |
| DoR/DoD/sign-off | 15 | >=12 |
| acceptance commands | 15 | >=12 |
| golden tests | 20 | >=16 |
| anti-fabrication | 15 | >=13 |
| ownership/branch protection | 10 | >=8 |
| traceability | 10 | >=8 |
| total | 100 | >=85 |

Skor re-review dicatat di `.handoff/audits/PLAN-09-MATURITY-AUDIT.md`; gate akhir tetap menunggu operator acceptance.

## 15. ADR Set

| ADR | Decision | Status |
|---|---|---|
| ADR-A1 | `instrument_id` canonical; `venue_symbol` terpisah | ACCEPTED (draft baseline) |
| ADR-A2 | Adapter `config_hash` = SHA256 canonical JSON | ACCEPTED (draft baseline) |
| ADR-A3 | Bar immutability: reject conflicting duplicate, no silent REPLACE | ACCEPTED (draft baseline) |
| ADR-A4 | `day_id` = UTC fixed, venue break tidak menggeser accumulator | ACCEPTED (draft baseline) |
| ADR-A5 | `asset_classes/`, `instruments/_contracts/`, venue briefs dikecualikan dari OpenAeterna archive | ACCEPTED (draft baseline) |
| ADR-A6 | Arbitration ranking ditunda sampai invariant 1-position diubah | SUPERSEDED by `ADR-027` |
| ADR-026 | Exit Geometry & Recovery SSOT tetap di `invariant-cheatsheet.md`; legacy MQL5 values adalah drift | ACCEPTED (`ADR-VNEXT-026-030.md`) |
| ADR-027 | Deterministic Multi-Instrument Arbitration (`margin_util -> spread/atr -> h4_conf -> instrument_id -> strategy_id`) | ACCEPTED (`ADR-VNEXT-026-030.md`) |
| ADR-028 | Canonical Adapter Path (`instruments/<id>/adapter.yaml`, `strategy_profile.yaml`, `asset_classes/<sector>/calibration.yaml`) | ACCEPTED (`ADR-VNEXT-026-030.md`) |
| ADR-029 | Replay Storage Split (`data/trading.db` `origin='REPLAY'` vs separate/`tmp_path` DB untuk research/WFO/dry-run) | ACCEPTED (`ADR-VNEXT-026-030.md`) |
| ADR-030 | Fake E2E Authorization in P1 (`ALLOW_FAKE_TEST_HARNESS_ONLY`; production adapter blocked until M5 & Virtual Journal pass) | ACCEPTED (`ADR-VNEXT-026-030.md`) |

## 16. Decisions & Open Questions

| ID | Decision | Status |
|---|---|---|
| D-01 | Tiga sektor pertama: FX, commodities, equities/index | DRAFT |
| D-02 | Altcoin ditunda | ACCEPTED_AS_BLOCKED |
| D-03 | Nasdaq = equity-index/CFD | HYPOTHESIS until venue brief |
| D-04 | Satu global risk ledger | DRAFT |
| D-05 | EURUSD first adapter candidate | PROPOSED |
| D-06 | Fixed UTC day boundary | DRAFT RULE |
| D-07 | Tie-break arbitrator | ACCEPTED via ADR-027 |
| D-08 | Contract branch scope | ACCEPTED via ADR-028 |
| D-09 | Legal counsel before any public/VIP | ACCEPTED |
| D-10 | Replay storage split | ACCEPTED via ADR-029 |
| D-11 | Fake E2E in P1 | ACCEPTED via ADR-030 |

## 17. Explicit Non-Authorization

Dokumen ini bukan:

```text
accepted plan
task packet
ADR final
runtime code approval
DB migration approval
live order approval
publication approval
performance claim
```

Semua implementasi butuh task packet, `active_task`, `allowed_paths`, `base_commit`, acceptance commands, raw evidence, dan human merge.
