# Template Kartu Observasi Struktural — XAUUSD (Internal Smoke)

Status dokumen: **INTERNAL_SMOKE_ONLY — PENDING_MANUAL_COMPLIANCE_REVIEW**.
Dokumen ini boleh dibaca internal. Ia belum diterbitkan dan tidak boleh
diteruskan ke mana pun sebelum review kepatuhan manual operator selesai.

## 1. Kontrak produk (empat klausul operator)

1. Produk publik = observasi struktural deskriptif saja.
2. Model kuantitatif = jalur riset; bukan klaim produk.
3. Akun evaluasi berbayar = hanya sesudah ada bukti terukur yang lolos.
4. Instrumen pertama yang dimatangkan = XAUUSD.

Batasan bahasa: deskriptif, bukan imperatif; tidak ada ukuran posisi, saldo,
atau nomor transaksi; tidak ada janji hasil; setiap angka punya sumber.

## 2. Pemisahan tiga jalur

| Jalur | Isi dokumen ini | Status |
|---|---|---|
| Product-journal | Kartu observasi + ledger falsifikasi | Aktif, internal saja |
| Alpha-research track | Mekanisme baru dengan payer berbeda | Berhenti menunggu packet/data baru |
| Jalur akun evaluasi | Aturan, izin, simulator kepatuhan | Ditahan; hanya dibuka bila ada kandidat lolos |

## 3. Dua varian kartu

| Varian | Tujuan | Field khusus |
|---|---|---|
| `AUDIT_MECHANISM` | Merekam hasil uji mekanisme yang sudah dijalankan | `measured_facts`, `status_evidence` |
| `REGIME_SESSION` | Merekam observasi struktur harian (rezim deterministik, zona, blackout) | `observation_window`, `structure_note` |

Keduanya wajib memuat `plain_summary` yang mudah dibaca, tetap deskriptif.

## 4. Field wajib (13, urutan tetap)

- card_id; instrument_id; venue; session; mechanism
- measurement_definition (Audit) atau observation_window + structure_note (Regime)
- evidence_ref; measured_facts; evidence_label; status_evidence
- structural_invalidation; plain_summary
- publication_state

Format wajib `measured_facts` (Audit):

```text
n=<int> | cost_r_med=<float atau -> | ctrl=<float atau -> | verdict=<TOKEN>
```

Tanda `-` berarti tidak tersedia pada bukti yang diverifikasi; alasan ditulis
di `plain_summary`. Dilarang mengarang angka pengganti.

Daftar periksa sebelum status berubah:

```text
[ ] Tidak ada imperatif transaksi.
[ ] Tidak ada ukuran posisi / saldo / nomor transaksi.
[ ] Tidak ada klaim kinerja atau janji hasil.
[ ] Setiap angka memiliki evidence_ref dan label.
[ ] Tidak ada klaim model kuantitatif sebagai produk.
[ ] Tidak ada janji terkait jalur akun evaluasi.
[ ] Reviewer kepatuhan manual membubuhkan tanda tangan dan tanggal.
```

## 5. Kartu Audit Mekanisme (9 sampel, format identik)

### CARD-01 — OBS-XAU-001 Sweep PDH/PDL lalu reclaim (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, data historis M15
- session: 2022-09-16..2026-12-11
- mechanism: Sweep level harian ekstrem lalu reclaim terukur
- measurement_definition: Event pada bar tertutup; geometri uji beku; tanpa penyesuaian pasca-hasil.
- evidence_ref: commit `11ed4fc`; `scripts/falsify_r0_r1_xauusd.py` (rerun 2026-12-15).
- measured_facts: n=1624 | cost_r_med=0.03925 | ctrl=- | verdict=REJECT
- evidence_label: EVIDENCE
- status_evidence: FALSIFIED_NOT_TRADEABLE (definisi ini)
- structural_invalidation: Close kembali ke zona sweep membatasi definisi uji.
- plain_summary: Pola sweep-level yang diuji tidak menyisakan pergerakan searah yang cukup setelah seluruh biaya historis. Kontrol same-hour tidak tersedia pada uji lama, jadi angka ini hanya berlaku untuk definisi yang dibekukan.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

### CARD-02 — OBS-XAU-002 Squeeze lalu peluasan (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, data historis M15
- session: 2022-09-16..2026-12-11
- mechanism: Kompresi volatilitas lalu peluasan terarah
- measurement_definition: Trigger bar tertutup, geometri uji beku, tanpa tuning.
- evidence_ref: commit `30a4068`; `scripts/falsify_r2_squeeze_xauusd.py` (rerun 2026-12-15).
- measured_facts: n=135 | cost_r_med=0.02312 | ctrl=- | verdict=REJECT
- evidence_label: EVIDENCE
- status_evidence: FALSIFIED_NOT_TRADEABLE (definisi ini)
- structural_invalidation: Close kembali ke dalam rentang kompresi.
- plain_summary: Kompresi yang diukur tidak diikuti pergerakan lanjutan yang cukup untuk melewati biaya. Uji ini tidak menyediakan kontrol same-hour, jadi hasilnya hanya deskriptif untuk definisi ini.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

### CARD-03 — OBS-XAU-003 Pullback nilai dinamis (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, data historis M15
- session: 1319 hari kalender dalam rentang uji
- mechanism: Tarik-balik ke jangkar nilai lalu kelanjutan terarah
- measurement_definition: Kandidat dipakai apa adanya; angka berikut adalah angka jalur lama.
- evidence_ref: commit `72fc35b`; `scripts/falsify_r10_pullback_xauusd.py`.
- measured_facts: n=474 | cost_r_med=- | ctrl=- | verdict=REJECT_HYPOTHESIS_LEGACY
- evidence_label: EVIDENCE (jalur lama) / UNVERIFIED (reklasifikasi audit)
- status_evidence: FALSIFIED_NOT_TRADEABLE (definisi lama); revisi menunggu reproduksi.
- structural_invalidation: Close melewati level invalidasi pada definisi kandidat.
- plain_summary: Angka lama untuk tarik-balik ini tidak bisa dipakai sebagai bukti pasar karena ada catatan masalah pada penetapan harga penutup harian di jalur uji. Statusnya menunggu pengukuran ulang terpisah.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

### CARD-04 — OBS-XAU-004 Rentang pembuka sesi New York (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, data historis M15
- session: Definisi sesi NY pada packet uji
- mechanism: Peluasan dari rentang awal sesi
- measurement_definition: Rentang dan geometri uji dibekukan; jendela tidak dipotong pasca-hasil.
- evidence_ref: commit `61c54df`; `scripts/falsify_ny_session_orb_xauusd.py` (rerun 2026-12-15).
- measured_facts: n=993 | cost_r_med=0.01785 | ctrl=- | verdict=REJECT
- evidence_label: EVIDENCE
- status_evidence: FALSIFIED_NOT_TRADEABLE (definisi ini)
- structural_invalidation: Close kembali ke dalam rentang awal sesi.
- plain_summary: Rentang pembuka sesi terukur tidak memberi kelanjutan yang cukup setelah biaya; sebagian besar pengukuran berakhir oleh batas waktu sesi. Kontrol same-hour tidak tersedia pada uji ini.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

### CARD-05 — OBS-XAU-005 Peluasan overlap sesi (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, data historis M15
- session: 100.036 bar dalam rentang uji
- mechanism: Peluasan setelah overlap dua sesi
- measurement_definition: Kondisi multi-syarat dibekukan; kejadian sangat jarang.
- evidence_ref: commit `542e15a`; `scripts/falsify_overlap_expansion_xauusd.py`.
- measured_facts: n=3 | cost_r_med=- | ctrl=- | verdict=REJECT_DESIGN_N_LT_100
- evidence_label: EVIDENCE
- status_evidence: REJECT_DESIGN_N_LT_100 (belum teruji sebagai hipotesis)
- structural_invalidation: Tidak dinyatakan; definisi tidak berdaya pada data ini.
- plain_summary: Kondisi yang disyaratkan hanya muncul tiga kali dalam seluruh data, jadi uji ini belum cukup untuk apa pun. Biaya dan kontrol tidak dihitung karena sampel terlalu kecil.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

### CARD-06 — OBS-XAU-006 Pemulihan likuiditas pasca-jeda (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, data M1 dangkal
- session: Probe M1 2026, jendela terbatas
- mechanism: Pemulihan harga setelah jeda terukur
- measurement_definition: Probe deskriptif; perlakuan dibanding kontrol acak jam sama.
- evidence_ref: commit `9aabaa7`; `scripts/probe_xau_reopen_z.py`.
- measured_facts: n=29 | cost_r_med=- | ctrl=-0.190 | verdict=REJECT_DESIGN_N_LT_100
- evidence_label: EVIDENCE
- status_evidence: REJECT_DESIGN_N_LT_100 (probe kecil)
- structural_invalidation: Tidak dinyatakan; probe deskriptif saja.
- plain_summary: Pemulihan setelah jeda tidak lebih baik daripada harga acak pada jam yang sama, tetapi jumlah kejadian terlalu kecil untuk vonis akhir. Biaya tidak dihitung pada probe ini.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

### CARD-07 — OBS-XAU-007 Repricing pasca rilis terjadwal (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5 M15; kalender USD terjadwal
- session: 12–19 UTC dalam rentang data
- mechanism: Kelanjutan repricing setelah rilis terjadwal terkonfirmasi
- measurement_definition: Rentang pra-rilis 1 jam; konfirmasi close sesudah jendela dua menit; geometri 1,5×ATR dan 2R; flat 20:30 UTC.
- evidence_ref: commit `d4e5f80`; `scripts/falsify_xau_postnews.py`.
- measured_facts: n=480 | cost_r_med=0.02590 | ctrl=+0.0164 | verdict=REJECT
- evidence_label: EVIDENCE (label dampak kalender = proxy ketat)
- status_evidence: FALSIFIED_NOT_TRADEABLE (definisi beku ini)
- structural_invalidation: Close kembali ke dalam rentang pra-rilis.
- plain_summary: Setelah rilis terjadwal, harga tidak menunjukkan kelanjutan yang bisa diandalkan; pada biaya paling rendah pun kandidat acak di jam yang sama sedikit lebih baik. Label dampak kalender masih proxy sehingga hasil ini terbatas pada definisi yang diuji.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

### CARD-08 — OBS-XAU-008 Volatilitas breakout H1 (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, M15 diresample ke H1
- session: 2022-09-16..2026-12-11, 07:00–16:00 UTC
- mechanism: Tembus kanal 20-periode dengan filter rezim H4 deterministik
- measurement_definition: Walk-forward beku; reproduksi identik, lalu diuji sensitivitas.
- evidence_ref: commit `ca6a467`; verifikasi `ef69848`; `scripts/walkforward_xauusd_vb_h1.py`.
- measured_facts: n=232 | cost_r_med=0.02345 | ctrl=-0.0476 | verdict=REJECT_5X_AND_WIDE
- evidence_label: EVIDENCE
- status_evidence: REPRODUCED_BUT_FRAGILE_NOT_TRADEABLE (definisi ini)
- structural_invalidation: Close kembali ke dalam kanal sebelum objektif.
- plain_summary: Jalur historisnya terlihat rapi, tetapi hasilnya tidak bertahan saat biaya dinaikkan lima kali lipat atau jendela waktunya diperlebar; kontrol acak mengungguli pada pengukuran dasar. Karena itu kandidat ini tidak dipromosikan.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

### CARD-09 — OBS-XAU-009 Kegagalan rentang pembuka (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, data historis M15
- session: 2022-09..2026-12
- mechanism: Reversi setelah kegagalan melanjutkan rentang pembuka
- measurement_definition: Probe pembayar; perlakuan dibanding kontrol acak jam sama.
- evidence_ref: `.handoff/research/PAYER-PROBE-2026-12-14.md`.
- measured_facts: n=413 | cost_r_med=- | ctrl=-0.464 | verdict=REJECT
- evidence_label: EVIDENCE
- status_evidence: FALSIFIED_NOT_TRADEABLE (definisi probe ini)
- structural_invalidation: Tidak dinyatakan; probe deskriptif pembayar.
- plain_summary: Kondisi gagal-lanjut ternyata hampir sama dengan pilihan acak pada jam yang sama, sehingga tidak ada struktur yang bisa diandalkan. Biaya tidak dihitung pada probe ini.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

## 6. Kartu Regime Sesi (2 contoh varian baru)

### CARD-10 — OBS-XAU-R01 Rezim H4 deterministik (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, data H4 historis
- session: Rezim H4 per bar tertutup, lengkap dengan DST venue
- observation_window: Seluruh bar H4 yang tersedia (2020-01-02..2026-12-11).
- structure_note: Rezim dihitung dari ADX14 dan EMA50/EMA200 yang sudah ada di engine; digunakan sebagai konteks, bukan penentu transaksi.
- evidence_ref: `instruments/xauusd/adapter.yaml` (H4), commit `8e73712` (regime deterministik).
- measured_facts: n=- | cost_r_med=- | ctrl=- | verdict=CONTEXT_ONLY
- evidence_label: EVIDENCE
- status_evidence: OBSERVATION_CONTEXT (bukan hasil uji)
- structural_invalidation: Perubahan konfigurasi ADX/EMA atau DST venue membatalkan ringkasan.
- plain_summary: Daerah ini menggambarkan apakah pasar cenderung tren atau rentang pada kerangka empat jam. Ia tidak menyarankan tindakan apa pun dan belum dihitung sebagai sampel jurnal harian.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

### CARD-11 — OBS-XAU-R02 Zona likuiditas + blackout USD (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5 M15; kalender USD terjadwal
- session: Jendela harian UTC dengan force-close sebelum jeda harian venue
- observation_window: Level ekstrem sesi sebelumnya dan daftar jendela rilis USD terjadwal.
- structure_note: Zona adalah area pada harga historis; blackout adalah jendela kalender. Keduanya observasi, bukan panduan.
- evidence_ref: `data/calendar_archive/usd_official_schedule_2022_2026.csv`; `instruments/xauusd/adapter.yaml`.
- measured_facts: n=- | cost_r_med=- | ctrl=- | verdict=CONTEXT_ONLY
- evidence_label: EVIDENCE (kalender) / UNVERIFIED (label dampak)
- status_evidence: OBSERVATION_CONTEXT (bukan hasil uji)
- structural_invalidation: Perubahan jadwal rilis atau konfigurasi sesi broker.
- plain_summary: Kartu ini mencatat di mana struktur harga sebelumnya berada dan kapan jendela pengumuman terjadi. Tidak ada arah, ukuran, atau anjuran; label dampak berita masih belum terverifikasi.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

## 7. Penandaan review

- Status saat ini: `APPROVED_INTERNAL_TEMPLATE` (tetap internal; belum untuk publikasi luar).
- Penandatangan review kepatuhan manual: Operator AETERNA  Tanggal: 2026-12-16
- Catatan reviewer: APPROVED_INTERNAL_TEMPLATE. Template dan sampel disetujui sebagai
  format internal menuju 50–100 sampel. Belum disetujui untuk publikasi eksternal.
  Syarat lanjutan: (1) opini hukum tertulis sebelum monetisasi apa pun, (2) grep token
  terlarang tetap 0 baris pada setiap batch baru, (3) perubahan format field wajib
  packet baru.

Selama blok ini belum mencantumkan `APPROVED_FOR_PUBLICATION`, dokumen ini internal
dan tidak diterbitkan ke mana pun.
