# Template Kartu Observasi Struktural — XAUUSD (Internal Smoke)

Status dokumen: **INTERNAL_SMOKE_ONLY — PENDING_MANUAL_COMPLIANCE_REVIEW**.
Dokumen ini boleh dibaca internal. Ia belum diterbitkan dan tidak boleh
diteruskan ke mana pun sebelum review kepatuhan manual operator selesai.

## 1. Kontrak produk (empat klausul operator)

1. Produk publik = observasi struktural deskriptif saja.
2. Model AI kuantitatif = jalur riset; bukan klaim produk.
3. Akun evaluasi berbayar = hanya sesudah ada bukti terukur yang lolos.
4. Instrumen pertama yang dimatangkan = XAUUSD.

Batasan bahasa yang menyertainya:

- Deskriptif, bukan imperatif. Tidak ada ajakan bertindak pada harga tertentu.
- Tidak ada ukuran posisi, tidak ada saldo akun, tidak ada nomor transaksi.
- Tidak ada klaim kinerja, janji hasil, atau angka tanpa sumber.
- Angka yang tertulis adalah hasil pengukuran audit pada definisi uji yang
  dibekukan, lengkap dengan status buktinya.

## 2. Pemisahan tiga jalur

| Jalur | Isi dokumen ini | Status |
|---|---|---|
| Product-journal (dokumen ini) | Kartu observasi + ledger falsifikasi | Aktif, internal saja |
| Alpha-research track | Mekanisme baru dengan payer berbeda | Berhenti menunggu packet baru dan data baru |
| Jalur akun evaluasi | Aturan, izin, dan simulator kepatuhan | Ditahan; hanya dibuka bila ada kandidat lolos |

Ketiga jalur tidak saling menggantikan. Hasil negatif pada jalur riset
adalah isi sah jalur jurnal; ia bukan janji dan bukan ajakan.

## 3. Field wajib tiap kartu (format identik, urutan tetap)

- card_id: pengenal unik `OBS-XAU-###`.
- instrument_id: simbol tepat, misalnya `XAUUSDm`.
- venue: tempat data berasal.
- session: jendela waktu pengukuran (UTC, dengan catatan DST bila relevan).
- mechanism: nama mekanisme yang diuji, satu frasa deskriptif.
- measurement_definition: definisi terukur yang dibekukan sebelum pengukuran.
- evidence_ref: path file/commit/sumber angka.
- measured_facts: fakta pengukuran (n, biaya terukur, kontrol, verdict uji).
- evidence_label: `EVIDENCE` | `HYPOTHESIS` | `UNVERIFIED`.
- status_evidence: status bukti mekanisme pada definisi tersebut.
- structural_invalidation: kondisi struktur yang membatalkan definisi uji.
- publication_state: selalu `INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW`
  selama belum ada tanda tangan review kepatuhan manual.

Daftar periksa sebelum kartu apa pun boleh berubah status:

```text
[ ] Tidak ada imperatif transaksi.
[ ] Tidak ada ukuran posisi / saldo / nomor transaksi.
[ ] Tidak ada klaim kinerja atau janji hasil.
[ ] Setiap angka memiliki evidence_ref dan label.
[ ] Tidak ada klaim model AI; model disebut hanya sebagai jalur riset.
[ ] Tidak ada penyebutan jalur akun evaluasi sebagai janji.
[ ] Reviewer kepatuhan manual membubuhkan tanda tangan dan tanggal.
```

## 4. Sampel kartu (9 kartu, format identik)

### CARD-01 — OBS-XAU-001 Sweep PDH/PDL lalu reclaim (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, data historis M15
- session: 2022-09..2026-12 (rentang data uji)
- mechanism: Sweep level harian ekstrem lalu reclaim terukur
- measurement_definition: Event terukur pada bar tertutup; pengukuran pathwise
  mengikuti definisi uji beku, jarak risiko 1,5×ATR, objektif geometri 2R.
- evidence_ref: commit `11ed4fc`; artefak `scripts/falsify_r0_r1_xauusd.py`.
- measured_facts: n=1624; rata-rata hasil terukur −0,0827R pada biaya historis;
  median terukur −1,0R; ambang uji tidak terpenuhi.
- evidence_label: EVIDENCE
- status_evidence: FALSIFIED_NOT_TRADEABLE (definisi ini)
- structural_invalidation: Close kembali ke zona sweep membatasi definisi uji.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

### CARD-02 — OBS-XAU-002 Squeeze lalu peluasan (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, data historis M15
- session: 2022-09..2026-12 (rentang data uji)
- mechanism: Kompresi volatilitas lalu peluasan terarah
- measurement_definition: Trigger terukur pada bar tertutup dengan geometri
  uji beku yang sama (1,5×ATR; 2R); tanpa penyesuaian sesudah hasil terlihat.
- evidence_ref: commit `30a4068`; artefak `scripts/falsify_r2_squeeze_xauusd.py`.
- measured_facts: n=135; rata-rata hasil terukur −0,1915R; median terukur −1,0R.
- evidence_label: EVIDENCE
- status_evidence: FALSIFIED_NOT_TRADEABLE (definisi ini)
- structural_invalidation: Close kembali ke dalam rentang kompresi.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

### CARD-03 — OBS-XAU-003 Pullback nilai dinamis (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, data historis M15
- session: 1319 hari kalender dalam rentang uji
- mechanism: Tarik-balik ke jangkar nilai lalu kelanjutan terarah
- measurement_definition: Strategi kandidat dipakai apa adanya; pengukuran
  pathwise pada definisi beku. Catatan audit: penetapan harga penutup harian
  pada jalur uji lama bermasalah; angka di bawah adalah angka jalur lama.
- evidence_ref: commit `72fc35b`; artefak `scripts/falsify_r10_pullback_xauusd.py`.
- measured_facts: n=474; rata-rata hasil terukur −0,3909R; kasus objektif
  tercapai 52 kali; angka lama tidak dipakai sebagai bukti pasar final.
- evidence_label: EVIDENCE (angka jalur lama) / UNVERIFIED (reklasifikasi audit)
- status_evidence: FALSIFIED_NOT_TRADEABLE (definisi lama); klasifikasi ulang
  menunggu reproduksi terpisah.
- structural_invalidation: Close melewati level invalidasi yang tertulis di
  definisi uji kandidat.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

### CARD-04 — OBS-XAU-004 Rentang pembuka sesi New York (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, data historis M15
- session: Rentang uji mengikuti definisi beku sesi NY
- mechanism: Peluasan dari rentang awal sesi
- measurement_definition: Definisi rentang awal dan geometri uji dibekukan
  pada packet falsifier; tidak ada pemotongan jendela sesudah hasil.
- evidence_ref: commit `61c54df`; artefak `scripts/falsify_ny_session_orb_xauusd.py`.
- measured_facts: n=993; rata-rata bruto terukur +0,0088R; rata-rata setelah
  biaya terukur −0,0123R; mayoritas pengukuran berakhir oleh batas sesi.
- evidence_label: EVIDENCE
- status_evidence: FALSIFIED_NOT_TRADEABLE (definisi ini)
- structural_invalidation: Close kembali ke dalam rentang awal sesi.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

### CARD-05 — OBS-XAU-005 Peluasan overlap sesi (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, data historis M15
- session: 100.036 bar dalam rentang uji
- mechanism: Peluasan setelah overlap dua sesi
- measurement_definition: Kondisi multi-syarat dibekukan; jumlah kejadian
  mentah yang memenuhi syarat sangat kecil pada data yang sama.
- evidence_ref: commit `542e15a`; artefak `scripts/falsify_overlap_expansion_xauusd.py`.
- measured_facts: n=3 kejadian memenuhi syarat; uji dinyatakan tidak berdaya
  karena n jauh di bawah ambang minimum 100.
- evidence_label: EVIDENCE
- status_evidence: REJECT_DESIGN_N_LT_100 (belum teruji sebagai hipotesis)
- structural_invalidation: Tidak dinyatakan; definisi tidak berdaya pada data ini.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

### CARD-06 — OBS-XAU-006 Pemulihan likuiditas pasca-jeda (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, data historis M1 dangkal
- session: Probe M1 2026, jendela terukur terbatas
- mechanism: Pemulihan harga setelah jeda likuiditas terukur
- measurement_definition: Probe deskriptif; perlakuan dibandingkan dengan
  kontrol acak pada jam yang sama.
- evidence_ref: commit `9aabaa7`; artefak `scripts/probe_xau_reopen_z.py`.
- measured_facts: n=29; rata-rata terukur perlakuan −0,184R; kontrol jam sama
  −0,190R; tidak lebih baik dari kontrol.
- evidence_label: EVIDENCE
- status_evidence: REJECT_DESIGN_N_LT_100 (probe kecil, bukan hipotesis final)
- structural_invalidation: Tidak dinyatakan; probe deskriptif saja.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

### CARD-07 — OBS-XAU-007 Repricing pasca rilis terjadwal (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, data historis M15; kalender USD terjadwal
- session: Event jam 12–19 UTC dalam rentang data
- mechanism: Kelanjutan repricing setelah rilis terjadwal terkonfirmasi
- measurement_definition: Rentang pra-rilis 1 jam; konfirmasi close sesudah
  jendela dua menit; titik awal pengukuran bar berikutnya; geometri
  1,5×ATR dan 2R; batas flat 20:30 UTC.
- evidence_ref: commit `d4e5f80`; artefak `scripts/falsify_xau_postnews.py`.
- measured_facts: kandidat mentah n=480; median biaya terukur 0,0259R pada
  skala 1×; rata-rata terukur negatif pada 1×/3×/5× untuk horizon 2 jam dan
  4 jam; kontrol jam sama tidak kalah.
- evidence_label: EVIDENCE (label dampak kalender = proxy ketat, lihat packet)
- status_evidence: FALSIFIED_NOT_TRADEABLE (definisi beku ini)
- structural_invalidation: Close kembali ke dalam rentang pra-rilis.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

### CARD-08 — OBS-XAU-008 Volatilitas breakout H1 (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, data historis M15 diresample ke H1
- session: 2022-09-16..2026-12-11, jendela uji 07:00–16:00 UTC
- mechanism: Tembus kanal Donchian 20 dengan filter rezim H4 deterministik
- measurement_definition: Definisi walk-forward beku; hasil direproduksi
  identik dari commit bersih, lalu diuji sensitivitas biaya dan jendela.
- evidence_ref: commit `ca6a467`; verifikasi `ef69848`;
  artefak `scripts/walkforward_xauusd_vb_h1.py`.
- measured_facts: n=232; angka skala 1× terukur positif pada jalur historis,
  tetapi gugur pada uji sensitivitas biaya 5× dan pada pelebaran jendela
  (batas bawah interval keyakinan menembus nol).
- evidence_label: EVIDENCE
- status_evidence: REPRODUCED_BUT_FRAGILE_NOT_TRADEABLE (definisi ini)
- structural_invalidation: Close kembali ke dalam kanal sebelum objektif.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

### CARD-09 — OBS-XAU-009 Kegagalan rentang pembuka (XAUUSD)

- instrument_id: XAUUSDm
- venue: Exness MT5, data historis M15
- session: 2022-09..2026-12 (rentang data uji)
- mechanism: Reversi setelah kegagalan melanjutkan rentang pembuka
- measurement_definition: Probe pembayar; perlakuan dibandingkan dengan
  kandidat acak pada jam yang sama, geometri identik.
- evidence_ref: `.handoff/research/PAYER-PROBE-2026-12-14.md`.
- measured_facts: n=413; rata-rata terukur −0,462R; kontrol acak se-jam
  −0,464R; perbedaan praktis nol.
- evidence_label: EVIDENCE
- status_evidence: FALSIFIED_NOT_TRADEABLE (definisi probe ini)
- structural_invalidation: Tidak dinyatakan; probe deskriptif pembayar.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

## 5. Penandaan review

- Status saat ini: `PENDING_MANUAL_COMPLIANCE_REVIEW`.
- Penandatangan review kepatuhan manual: ______________________  Tanggal: __________
- Catatan reviewer (wajib diisi sebelum status berubah): ______________________

Selama blok ini kosong, dokumen ini internal dan tidak diterbitkan ke mana pun.
