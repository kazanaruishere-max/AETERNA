# PAKET UJI COBA INTERNAL AETERNA — PERTANYAAN UNTUK PENASIHAT HUKUM

Dokumen kebijakan internal (bukan nasihat hukum). Status saat ini:
`GATE-VIRTUAL-JOURNAL = PASSED_INTERNAL_ONLY`; publikasi tetap `BLOCKED`
sampai opini hukum tertulis tersedia. Tidak ada biaya konsultasi,
pembelian challenge, atau perubahan kode pada tahap ini.

## Ringkasan produk yang dinilai

AETERNA adalah platform riset pasar internal. Produk yang sedang diuji
coba adalah kartu observasi struktural: deskripsi terukur tentang struktur
pasar (rezim, zona, jadwal terlarang) dan hasil audit mekanisme yang sudah
diuji. Kartu tidak memuat ukuran posisi, saldo, nomor transaksi, instruksi
transaksi, atau klaim kinerja. Bahasa kartu selalu deskriptif.

Tiga lampiran di bawah adalah bahasa aktual yang dipakai, agar penilaian
tidak mengandalkan parafrase tim internal.

## Pertanyaan 1 — Klasifikasi aktivitas

1. Apakah observasi deskriptif yang tidak memuat instruksi transaksi,
   ukuran posisi, atau klaim kinerja termasuk kegiatan yang memerlukan
   izin usaha, izin profesi, atau registrasi tertentu di Indonesia?
2. Regulator mana yang relevan untuk bentuk kegiatan ini (OJK, Bappebti,
   atau lainnya), dan apa batas antara observasi publik dan rekomendasi
   investasi personal?
3. Faktor apa yang paling mengubah klasifikasi: kompensasi, jumlah
   penerima, personifikasi konten, atau penggunaan saluran berbayar?

## Pertanyaan 2 — Batas uji coba internal terbatas

1. Untuk kegiatan yang hanya dibaca internal (tanpa publik, tanpa
   kompensasi, tanpa ajakan), kewajiban pencatatan dan penyimpanan
   dokumen apa yang harus dipenuhi?
2. Berapa lama catatan uji, metodologi, dan persetujuan internal sebaiknya
   disimpan, dan dalam format apa?
3. Apakah ada batas jumlah orang, durasi, atau bentuk distribusi internal
   yang mengubah status uji coba menjadi kegiatan yang diatur?

## Pertanyaan 3 — Batas aman bahasa

1. Frasa atau struktur kalimat apa yang harus dihindari agar konten tidak
   dibaca sebagai rekomendasi personal?
2. Apakah label peringatan (misalnya "observasi, bukan nasihat") cukup,
   atau ada kata-kata tertentu yang tetap terlarang meskipun dilabeli?
3. Apakah mencantumkan hasil pengukuran historis negatif/positif mengubah
   klasifikasi, meskipun disertai sumber dan status bukti?

## Pertanyaan 4 — Langkah bertahap dan batas subjek hukum

1. Tahap komunitas gratis (observasi deskriptif tanpa kompensasi):
   apakah ini aman dijalankan oleh **perorangan**, atau sudah memerlukan
   badan usaha/izin tertentu?
2. Pada tahapan apa badan usaha mulai diwajibkan: saat menerima pembayaran,
   saat memasarkan produk, saat merekrut pengguna berulang, atau saat
   menawarkan alat bantu eksekusi?
3. Syarat berurutan apa yang harus dipenuhi sebelum (a) komunitas gratis,
   (b) produk berbayar, (c) distribusi perangkat lunak eksekusi hasil
   karya sendiri?
4. Untuk perangkat lunak eksekusi hasil karya sendiri: pemberitahuan dan
   persetujuan tertulis dari penyelenggara platform apa yang harus
   diperoleh sebelum digunakan pada akun evaluasi pihak ketiga?

## Lampiran A — Kartu AUDIT_MECHANISM (bahasa aktual)

### OBS-XAU-001 Sweep PDH/PDL lalu reclaim (XAUUSD)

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

Sumber persis: `docs/aeterna/OBSERVATION_CARD_TEMPLATE_XAUUSD.md` (CARD-01).

## Lampiran B — Kartu REGIME_SESSION (bahasa aktual)

### OBS-XAU-R20261109-01

- instrument_id: XAUUSDm
- venue: Exness MT5, data historis H4
- session: 2026-11-09 (UTC, bar H4 terakhir hari itu)
- mechanism: Rezim H4 deterministik ADX/EMA (konteks observasi)
- observation_window: H4 bar terakhir 2026-11-09 20:00:00+00:00
- structure_note: Klasifikasi terukur: TREND_DOWN; ADX14=30.96, EMA50/200=4049.07/4110.26.
- evidence_ref: scripts/gen_p1_journal_cards.py; data/historical/xauusdm_h4.parquet
- measured_facts: n=- | cost_r_med=- | ctrl=- | verdict=CONTEXT_ONLY
- evidence_label: EVIDENCE
- status_evidence: OBSERVATION_CONTEXT (bukan hasil uji)
- structural_invalidation: Perubahan konfigurasi ADX/EMA atau DST venue membatalkan ringkasan.
- plain_summary: Kerangka empat jam memperlihatkan penataan turun terukur dengan amplitudo lebar. Ini deskripsi struktur, bukan penilaian atau anjuran tindakan.
- publication_state: INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW

Sumber persis: `.handoff/journal/p1_regime_cards.md` (batch terverifikasi,
hash `BC159BFDD6C52736C3597D071477FAD75CC19D2D4F3BAC224B07F43166F56A64`).

## Penutup

Dokumen ini hanya meminta penilaian. Ia bukan izin, bukan publikasi,
dan bukan janji bentuk usaha. Jawaban penasihat akan menentukan apakah
uji coba tetap internal, bergerak ke komunitas gratis, atau berhenti.
