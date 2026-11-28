# ADR-032 — NAS100 Adapter Binding

Status: ACCEPTED
Approved by: Human Operator
Decision date: 2026-11-27
Scope: Product/adapter binding decision only. Tidak ada runtime code, schema, order path, atau live activation yang diubah oleh ADR ini.

---

## 1. Context

`TASK-PLAN09-05A` berhasil memverifikasi dua kontrak indeks yang aktif di terminal MT5 lokal:

```text
USTECm       path=Standard\Indices\USTECm        contract_size=1   tick_value=0.01
USTEC_x100m  path=Standard\Idx_Enlarge\USTEC_x100m contract_size=100 tick_value=1
```

Keduanya memiliki deskripsi `US Tech 100 Index` dan quote identik, tetapi perbedaan `contract_size` / `tick_value` adalah `100x`. Karena itu, mapped symbol tidak boleh ditebak dari prefix atau description.

Riset sebelumnya mencatat `NAS100 -> USTEC` sebagai `[HYPOTHESIS]` dan menolak pemakaian runtime sampai ada binding eksplisit.

## 2. Decision

Untuk Exness Standard MT5 lokal, binding resmi:

```text
internal instrument_id: NAS100
venue_symbol:           USTECm
binding_status:         OPERATOR_APPROVED
runtime_status:         BLOCKED
```

Aturan turunan:

```text
USTEC_x100m = separate amplified contract
no prefix matching
no description matching
no auto-alias
no fallback from USTECm to USTEC_x100m
```

Jika `USTECm` tidak tersedia atau gagal validasi, loader wajib `NO_ENTRY / PAUSED`. Dilarang memilih `USTEC_x100m` sebagai pengganti otomatis.

## 3. Rationale

- `USTECm` cocok dengan Exness public brief untuk USTEC standar: `contract_size=1`, `min_lot=0.05`.
- `USTEC_x100m` memiliki `contract_size=100` dan `tick_value=1`, sehingga kesalahan interpretasi lot menghasilkan eksposur `100x`.
- `NAS100` adalah label produk/internal; MT5 tidak mengekspos simbol `NAS100` sebagai `SymbolInfo`.
- Binding ini adalah keputusan operator, bukan klaim bahwa MT5 mengembalikan alias `NAS100`.

## 4. Evidence

- `.handoff/audits/VENUE-USTEC-REPROBE-2026-11-26.json`
- `.handoff/research/VENUE-USTEC-VERIFICATION-2026-11-26.md`
- `.handoff/research/BRIEF-venue-equity-index-nas100.md`

Fakta relevan:

```text
EVIDENCE: USTECm       contract_size=1,   tick_value=0.01, min_lot=0.05
EVIDENCE: USTEC_x100m  contract_size=100, tick_value=1,    min_lot=0.01
EVIDENCE: live spread snapshot = 112 points at 2026-11-27T02:41:07Z
UNVERIFIED: MT5 SymbolInfo alias NAS100 -> USTEC*
UNVERIFIED: standard non-holiday Thu/Fri sessions
UNVERIFIED: summer/EDT sessions
UNVERIFIED: multi-day spread baseline
```

## 5. Consequences

- `GATE-ASSET-ADAPTER-SPEC` tetap `IN_PROGRESS`.
- Runtime adapter dan live activation tetap diblokir sampai `GATE-M5` dan `GATE-VIRTUAL-JOURNAL` `PASSED`.
- `TASK-PLAN09-05B` dan `TASK-PLAN09-05C` tetap deferred.
- Fake E2E boleh memakai `NAS100 -> USTECm` sebagai fixture binding, dengan label `[ASSUMPTION — E2E SYNTHETIC]` untuk data selain contract spec di atas.
- Setiap konfigurasi adapter harus menyimpan `venue_symbol=USTECm` secara eksplisit dan `config_hash`.
- Dilarang menambah logika yang memilih simbol berdasarkan awalan `USTEC` atau description `US Tech 100 Index`.

## 6. Rejected Alternatives

- `NAS100 -> USTEC_x100m`: ditolak karena risiko sizing `100x`.
- Auto-detect `USTEC*`: ditolak karena dua kontrak berbeda belum tentu identik secara risiko.
- Menunggu `05B` dan `05C` sebelum binding: ditolak karena binding adalah keputusan produk, bukan hasil kalender.

## 7. Verification

Ambang kepatuhan dokumen:

```powershell
rg -n "USTEC_x100m" docs/aeterna/ADR-032-NAS100-ADAPTER-BINDING.md
```

Expected:

```text
USTEC_x100m hanya muncul sebagai separate amplified contract / rejected alternative.
```

Pemeriksaan runtime di luar ADR ini:

```powershell
rg -n "USTEC|NAS100" engine/ instruments/ scripts/
```

Expected untuk ADR ini:

```text
0 perubahan runtime; ADR ini tidak menambah kode produksi.
```

## 8. Non-Authorization

ADR ini bukan:

```text
task packet
runtime adapter activation
demo order approval
live order approval
schema migration
legal opinion
signal-vending approval
```

Keputusan ini hanya mengunci binding adapter. Gate operasional tidak berubah.
