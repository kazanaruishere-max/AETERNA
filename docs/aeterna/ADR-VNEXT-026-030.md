# AETERNA vNext ADR Bundle — ADR-026..ADR-030

Status: ACCEPTED
Approved by: Human Operator
Decision date: 2026-11-25
Scope: Planning and authorization boundary only. Tidak ada runtime code yang diubah oleh ADR ini.

---

## ADR-026 — Exit Geometry & Recovery SSOT

**Status:** ACCEPTED

**Decision:**
`docs/aeterna/invariant-cheatsheet.md` tetap menjadi SSOT untuk exit geometry dan recovery window:

```text
BE / partial      = 1.0R
Trailing start    = 1.0R
Time invalidation = 8 bar M15
Recovery M        = 300 detik
Z pause           = 3.0
Z resume          = 1.5
K stabil          = 12
```

Konfigurasi MQL5 legacy yang memakai `1.5R`, `2.0R`, `16 bar`, `24 bar`, atau `180s` ditandai sebagai **drift**, bukan standar vNext.

**Rationale:**
- Invariant saat ini menjadi dasar M4 dan virtual tracker.
- Mengubah angka tanpa ablation OOS net-of-cost akan merusak paritas virtual/live.
- Perubahan angka memerlukan bukti, bukan preferensi.

**Rejected alternatives:**
- Mengadopsi `1.5R/2.0R/16 bar` dari laporan MQL5 lama.
- Mengubah cheatsheet sebelum ablation 2020–2026 selesai.

**Consequences:**
- Semua task vNext wajib mengikuti angka ini.
- Ablation boleh dijalankan sebagai Riset, tetapi tidak otomatis mengubah invariant.
- Perubahan hanya boleh lewat ADR baru.

**Verification:**
- `rg -n "1\\.5R|2\\.0R|16 bar|24 bar|180s" docs/aeterna/invariant-cheatsheet.md` → tidak boleh menambah nilai baru.
- Task sertifikasi strategi wajib mencatat matriks ablation sebelum rekomendasi amandemen.

---

## ADR-027 — Deterministic Multi-Instrument Arbitration

**Status:** ACCEPTED

**Decision:**
Dengan `max_concurrent_positions = 1`:

1. Jika `active_positions >= 1`, semua kandidat baru ditolak:
   ```text
   NO_TRADE
   reason = max_concurrent_exceeded
   ```

2. Jika `active_positions == 0` dan lebih dari satu instrumen valid pada siklus yang sama, pemenang dipilih deterministik:

```text
1. projected_margin_utilization terendah
2. spread_cost_to_atr_ratio terendah
3. h4_regime_confidence tertinggi
4. canonical_instrument_id
5. strategy_id
```

Kandidat kalah dicatat:

```text
blocked_signals.reason_blocked = arbitration_lost
```

**Rationale:**
- Safety first: margin utilization mengurutkan mana yang paling aman secara account-level.
- Cost second: spread-to-ATR mencegah instrumen mahal menang hanya karena sinyal bagus.
- Confidence third: regime H4 sebagai tie-break struktural.
- ID lexicographic sebagai final tie-break agar urutan list tidak berpengaruh.

**Rejected alternatives:**
- `oos_expectancy` sebagai kriteria utama lintas instrumen.
- Prioritas manual per instrumen.
- First-in-list order.

**Consequences:**
- Router wajib invariant terhadap urutan kandidat.
- Loser wajib dicatat sebagai `arbitration_lost`, bukan `max_concurrent_exceeded`.
- Tidak boleh ada engine SCALPING dan DAY yang berebut order.

**Verification:**
- Uji dua kandidat `[EURUSD, NAS100]` dan `[NAS100, EURUSD]` harus menghasilkan pemenang identik.
- Saat posisi aktif, semua kandidat baru wajib `max_concurrent_exceeded`.

---

## ADR-028 — Canonical Adapter Path

**Status:** ACCEPTED

**Decision:**
Satu namespace kanonik untuk konfigurasi instrumen dan sektor:

```text
instruments/<instrument_id>/adapter.yaml
instruments/<instrument_id>/strategy_profile.yaml
asset_classes/<sector>/calibration.yaml
```

Venue evidence brief tetap berada di:

```text
.handoff/research/BRIEF-venue-<venue>.md
```

Path `adapters/<id>/...` ditolak dan tidak boleh dipakai.

**Rationale:**
- XAUUSD sudah berada di `instruments/xauusd/`.
- `code-ownership.md` dan restart replay sudah bertumpu pada struktur ini.
- Mencegah dua pohon konfigurasi paralel.
- Memisahkan runtime config dari research evidence.

**Rejected alternatives:**
- `adapters/<id>/...`
- Menyimpan venue brief sebagai runtime config.

**Consequences:**
- `ASSET_CLASS_ADAPTER_WORKFLOW.md` dan PLAN-09 wajib diselaraskan.
- XAUUSD tidak perlu dipindah.
- Config hash dihitung dari file adapter, strategy profile, dan calibration yang kanonik.

**Verification:**
- Tidak boleh ada duplikasi `parameters.yaml` / `adapter.yaml`.
- Loader wajib gagal jika kontrak ditemukan di dua path berbeda.

---

## ADR-029 — Replay Storage Split

**Status:** ACCEPTED

**Decision:**
Pemisahan storage berdasarkan peran:

```text
Restart-gap replay:
data/trading.db
origin = 'REPLAY'
replay_id + replay_runs

Research / WFO / multi-asset dry-run:
DB terpisah atau tmp_path DB
```

**Rationale:**
- Restart-gap replay sudah PASSED di `dfe0540`.
- Atomicity dengan `bar_cursors` dan watchdog harus dipertahankan.
- Research replay tidak boleh mengganggu WAL produksi.

**Rejected alternatives:**
- Memindahkan semua replay ke DB baru sekarang.
- Mencampur research replay dengan `trading.db` produksi.

**Consequences:**
- Schema restart replay tidak diubah oleh ADR ini.
- Task research/WFO boleh memakai DB tersendiri.
- Rilis public tidak boleh memuat replay data yang berisi data pribadi/akun.

**Verification:**
- Setelah restart replay, `origin` dan `replay_id` tetap tercatat.
- Research replay test wajib memakai `tmp_path` DB.
- `system_state` live tidak berubah saat research replay berjalan.

---

## ADR-030 — Fake E2E Authorization in P1

**Status:** ACCEPTED

**Decision:**
Diizinkan menjalankan fake E2E di P1 dengan batas:

```text
ALLOW_FAKE_TEST_HARNESS_ONLY
BLOCK_PRODUCTION_ADAPTER_UNTIL_GATE_M5_AND_VIRTUAL_JOURNAL_PASS
```

Yang diizinkan:
- `tests/e2e/` fake EURUSD + fake NAS100;
- `tmp_path` DB;
- mock broker dan Telegram;
- `order_send == 0`;
- `PositionModify == 0`;
- no live state mutation;
- no production adapter activation;
- no production schema migration.

Yang diblokir:
- adapter runtime produksi;
- live activation;
- order demo/live;
- perubahan schema produksi;
- koneksi ke broker nyata untuk instrumen baru.

**Rationale:**
- Arsitektur multi-asset bisa diuji lebih awal tanpa risiko modal.
- Gate M5 dan Virtual Journal tetap dihormati untuk aktivasi nyata.
- `git diff core == 0` dapat dibuktikan setelah core vNext dibekukan.

**Rejected alternatives:**
- Menjalankan adapter produksi sebelum gate lulus.
- Menunda seluruh desain E2E sampai P1 selesai.
- Memakai akun live untuk validasi arsitektur.

**Consequences:**
- Task test harness dapat disiapkan, tetapi `active_task` harus ditetapkan lebih dulu.
- Core vNext boleh berubah saat dibangun; `core-zero` berlaku setelah freeze untuk onboarding adapter berikutnya.
- Semua fake fixture wajib diberi label `[ASSUMPTION — E2E SYNTHETIC]`.

**Verification:**
- `git diff --name-only -- engine/ db/ instruments/ ea/` kosong saat menambah fake adapter ke-3.
- `order_send_calls == 0`, `position_modify_calls == 0`, `llm_imports == 0`, `port_20128_contacts == 0`.

---

## Supersession

ADR ini menyelesaikan:

```text
Q-000 git verification
Q-001 exit geometry
Q-002 arbitration
Q-003 adapter path
Q-004 replay storage
Q-005 fake E2E authorization
```

Gate operasional tidak berubah:

```text
GATE-M5: PENDING_HUMAN_AUDIT
GATE-VIRTUAL-JOURNAL: QUEUED
GATE-P1-E2E-*: CODE_PASS_LIVE_BLOCKED
GATE-ASSET-ADAPTER-WORKFLOW: IN_PROGRESS
```

Dokumen ini bukan task packet dan bukan izin menulis kode produksi.
