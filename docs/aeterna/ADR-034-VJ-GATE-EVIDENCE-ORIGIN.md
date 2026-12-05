# ADR-034 — Virtual Journal Gate Evidence Origin

Status: ACCEPTED
Approved by: Human Operator
Decision date: 2026-11-28
Approval evidence: Operator selected Option C on 2026-11-28.
Scope: Gate evidence admissibility only. Tidak ada runtime code, schema, order path, atau live activation yang diubah oleh ADR ini.

---

## 1. Context

`TASK-VJ-02` menghasilkan 61 observasi dari bar historis MT5 yang ditandai `origin="REPLAY"`. Output mekanisnya valid, tetapi bertabrakan dengan kontrak restart-gap replay:

```text
OD-02: REPLAY observations are permanently excluded from milestone gates,
including GATE-VIRTUAL-JOURNAL.
```

`TASK-VJ-02` sendiri mengizinkan `REPLAY`/`DRYRUN` karena dry run dimaksudkan sebagai readiness check. Itu menciptakan konflik normatif untuk promosi gate.

Pada saat yang sama, `TASK-RISK-01` sudah merekonstruksi exit geometry ke ADR-026:

```text
BE / partial = 1.0R
Trailing start = 1.0R
```

## 2. Decision

Untuk `GATE-VIRTUAL-JOURNAL`:

```text
origin=LIVE only
```

Admissibility:

```text
LIVE       = admissible gate evidence
REPLAY     = readiness / restart-gap evidence only
DRYRUN     = readiness only
SYNTHETIC  = unit/fake-harness only
```

Aturan turunan:

1. `REPLAY` tidak pernah boleh dihitung sebagai sampel gate, termasuk yang dibuat dari bar MT5 historis.
2. `DRYRUN` dan `SYNTHETIC_FALLBACK` tidak boleh dihitung sebagai sampel gate.
3. `LIVE` hanya berarti observasi yang dibuat runtime signal-only saat data pasar real-time diterima.
4. Historical replay tidak boleh dilabel ulang menjadi `LIVE`.
5. Gate evidence minimum tetap 50 observasi selesai; target operasional 50–100.
6. Evidence harus bergeometri ADR-026 `1.0R` dan memakai `512` candle H4 serta `100` candle M15.
7. Tidak ada forward test sampai VJ dan M5 masing-masing PASSED.

## 3. Effect on VJ-02

`TASK-VJ-02` tetap tercatat `CLOSED_WITH_FINDINGS` sebagai readiness replay. Ia tidak menaikkan gate.

Konsekuensi eksplisit:

```text
GATE-VIRTUAL-JOURNAL: tetap QUEUED
61 REPLAY rows: tidak dihitung
18 synthetic VJ-01 rows: tidak dihitung
```

Ini bukan penolakan kualitas replay. Ini pemisahan admissibility: replay membuktikan determinisme, bukan perilaku live journal.

## 4. Rationale

Gate VJ adalah bukti bahwa sistem dapat menghasilkan jurnal virtual dari data pasar live tanpa order. Jika replay dihitung sebagai gate, sistem kehilangan kemampuan membedakan:

```text
offline determinism
```

dari:

```text
runtime behavior under current market/session conditions
```

Pemisahan ini mencegah false confidence sebelum forward test.

## 5. Consequences

- `TASK-VJ-03` wajib menggunakan `origin=LIVE`.
- Collector VJ-03 harus signal-only dan zero order APIs.
- VJ-03 harus mendokumentasikan canary sebelum full collection.
- REPLAY tooling tetap sah untuk readiness dan regression setelah gate, tetapi output-nya tidak mempromosikan gate.
- Tidak ada perubahan schema atau production wiring yang diizinkan oleh ADR ini.

## 6. Rejected Alternatives

- Mengizinkan REPLAY untuk gate: ditolak karena melanggar OD-02.
- Mengizinkan DRYRUN/SYNTHETIC sebagai sampel gate: ditolak karena evidence tidak berasal dari pasar live.
- Menurunkan minimum sampel di bawah 50: ditolak karena gate ladder mensyaratkan 50–100.

## 7. Verification

```powershell
rg -n "origin=LIVE|REPLAY.*excluded|REPLAY.*permanently excluded|GATE-VIRTUAL-JOURNAL|1.0R" docs/aeterna/ADR-034-VJ-GATE-EVIDENCE-ORIGIN.md
git diff --check
```

Expected:

```text
LIVE-only gate admissibility recorded.
REPLAY remains readiness-only.
ADR-026 1.0R geometry recorded.
```

## 8. Non-Authorization

ADR ini bukan:

```text
task packet for VJ-03
runtime activation
forward-test approval
M5 approval
live order approval
schema migration
merger approval
```

Dokumen ini hanya menetapkan admissibility evidence.
