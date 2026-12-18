# AETERNA Quant Engine — Repositori Beta Development

> **Peran repositori:** `AETERNA` adalah source of truth untuk pengembangan beta. Artifact rilis publik hanya dipublish ke `OpenAeterna`. Update development, task packet, bukti gate, dan brief riset berada di sini, bukan di repositori rilis.

<div align="center">

[ English ](README.md) • [ Bahasa Indonesia ](README.id.md)

[![CI Pipeline](https://github.com/kazanaruishere-max/AETERNA/actions/workflows/ci.yml/badge.svg)](https://github.com/kazanaruishere-max/AETERNA/actions/workflows/ci.yml)
[![CodeQL SAST Analysis](https://github.com/kazanaruishere-max/AETERNA/actions/workflows/codeql.yml/badge.svg)](https://github.com/kazanaruishere-max/AETERNA/actions/workflows/codeql.yml)
[![Deterministic Golden Tests](https://img.shields.io/badge/Financial%20Tests-100%25%20Passing-brightgreen.svg)](https://github.com/kazanaruishere-max/AETERNA/actions)
[![Security Scan](https://img.shields.io/badge/Gitleaks-Clean%20Audit-success.svg)](https://github.com/kazanaruishere-max/AETERNA/actions)
[![Supply Chain](https://img.shields.io/badge/Dependabot-Security%20Only-blue.svg)](https://github.com/kazanaruishere-max/AETERNA)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-blue.svg)](https://www.python.org/)
[![Rust 2021](https://img.shields.io/badge/Rust-PyO3%20FFI-orange.svg)](https://www.rust-lang.org/)
[![Go 1.22+](https://img.shields.io/badge/Go-Watchdog%20Daemon-cyan.svg)](https://go.dev/)

</div>

---

## 1. Ringkasan Eksekutif

**AETERNA Quant Engine** adalah platform trading kuantitatif **multi-aset dan multi-stack** yang mencakup 4 sektor pasar utama: **Komoditas (`XAUUSD`)**, **Forex (`EURUSD`)**, **Indeks Saham (`NAS100`)**, dan **Kripto (`BTCUSD`)**. Sistem memisahkan **Quant Engine** (intelijen pasar multi-horizon, klasifikasi rezim deterministik, fitur makro & berita multi-mata uang) dari **Algo Engine** (routing strategi kondisional rezim, sizing agnostik aset `UniversalSizer`, pengawasan Go Watchdog, serta eksekusi/rekonsiliasi MT5).

Sistem ini menerapkan batasan mutlak **Zero-LLM di Jalur Produksi**: Model Bahasa Besar (*Large Language Models*) dan agen otonom hanya digunakan secara offline sebagai alat bantu rekayasa dan pengembangan perangkat lunak. Seluruh evaluasi data pasar secara *real-time*, klasifikasi rezim statistik, perhitungan ukuran posisi, dan eksekusi pesanan broker 100% deterministik, dijalankan melalui arsitektur multi-bahasa:

- **Python (3.12+)**: Orkestrasi strategi tingkat tinggi, arsitektur Tri-Loop runtime (Loop A guard 2s fast-tick, Loop B analisis struktural, Virtual Signal Tracker, dan Dashboard Observasi Admin), `MultiHorizonQuantEngine` **`[ACTIVE - DETERMINISTIC]`** (H4/D1/W1 + makro), `LiveDecayMonitor` (2σ), `UniversalSizer`, dan administrasi Telegram asinkron. *(Catatan: `Kronos ONNX` berstatus `[RESEARCH TRACK / DEPRECATED IN PROD]`.)*
- **Rust (PyO3 C-Extension)**: Mesin backtesting berlatensi ultra-rendah, pemodelan *slippage* realistis spesifik Exness, dan validasi permutasi Monte Carlo 1.000 iterasi.
- **Go (Watchdog Daemon)**: Proses pengawas independen (*out-of-process supervisor*) yang berjalan lokal di `127.0.0.1:20129`, bertindak sebagai gerbang risiko (*master risk gate*), sakelar keselamatan (*deadman switch*), dan pemutus sirkuit darurat (*killswitch*).

---

## 2. Alur Kerja Operasional End-to-End (E2E Workflow)

Sistem beroperasi terus-menerus melalui tahapan pipeline deterministik untuk memastikan validasi menyeluruh sebelum modal dipaparkan ke pasar:

### Diagram Alur Kerja & Arsitektur Sistem

> **Diagram 1 dari 2 — Ingestion, Runtime Loop & Strategy Pool (Tahap 1–4)**

```mermaid
flowchart TD
    MT5["MetaTrader 5 Exness\nTick Stream Real-Time + M1/M15/H1/H4 OHLCV"]
    OANDA["OANDA v20 REST API\nSentimen Ritel & Distribusi Buku Pesanan"]
    FRED["FRED Macro API\nUS TIPS 10Y Real Yield & Proxy Indeks DXY"]
    DB[("SQLite WAL\nmarket_candles · bar_cursors\nsignal_observations · news_telemetry")]

    subgraph S1["Tahap 1 — Ingestion Multi-Sumber & Mesin Penyimpanan"]
        MT5 --> DB
        OANDA --> DB
        FRED --> DB
        CACHE["Cache Makro Offline 24 Jam\nFallback Anggun & Degradasi Zero-Crash"]
        FRED --> CACHE --> DB
    end

    subgraph S2["Tahap 2 — Runtime Loop A: Mesin Fast-Tick & Pengawal Spread (Kadensi 2.0s)"]
        TICK["asyncio.to_thread Tick Poller\nMT5 threading.RLock — Non-Blocking"]
        EWMA["Baseline Spread EWMA Online α=0.08\nS_base = 0.08·S + 0.92·S_base_prev"]
        ZSCORE["Gerbang Z-Score Spread Dinamis\nZ = (S - S_base) / σ_S\nTrigger PAUSED jika Z ≥ 3.0"]
        NEWS["Blackout Berita Dampak Tinggi\nJendela T-10 Menit Sebelum Rilis"]
        STCHECK{"Status Sistem\n== NORMAL?"}
        BARCLOSE{"Bar M15\nTertutup?"}

        TICK --> EWMA --> ZSCORE --> STCHECK
        NEWS --> STCHECK
        TICK --> BARCLOSE
    end

    PAUSED["Status = PAUSED / PRE_NEWS\nSeluruh Sinyal Entry Diblokir"]
    STCHECK -- "TIDAK — Spread Spike / Berita" --> PAUSED

    subgraph S3["Tahap 3 — Runtime Loop B: Quant Engine Deterministik & Gerbang Rezim (Event-Driven)"]
        M15EVT["Event Penutupan Bar Dipicu\nKursor Replay-Safe via bar_cursors"]
        H4CTX["Konteks Multi-Horizon (H4 / D1 / W1)\nGerbang Kronologis Monotonik · Zero Lookahead"]
        QUANT["MultiHorizonQuantEngine [ACTIVE - DETERMINISTIC]\nADX / EMA / Makro + RegimePermissionMatrix + LiveDecayMonitor (2σ)"]
        KRONOS["Kronos ONNX / KronosML [RESEARCH TRACK]\nTidak Aktif di Jalur Eksekusi Produksi"]
        REGIME["Rezim & Izin Ditetapkan\nALLOW_1X · HALF_SIZE_0_5X · BLOCK_0X"]
    end

    subgraph S4["Tahap 4 — Kumpulan Strategi Multi-Class Terkalibrasi & Generasi Sinyal"]
        ST1["XAUUSD [ACTIVE - CALIBRATED_PASS]\nH4 Donchian(16) + SL 2.25×ATR + TP 3.0R · BE_TRAIL_1_5 (Risiko 0.25%)"]
        ST2["NAS100 [ACTIVE - CALIBRATED_PASS]\nH1 Sesi NY (13:00–20:00 UTC) Donchian(20) · BE_TRAIL_1_5 (Risiko 0.15%)"]
        ST3["EURUSD & BTCUSD [FAIL-CLOSED - NO_ENTRY]\nTerdaftar di instrument_registry · runtime_ready=False"]
        ST4["Pool M15 Lama [DEPRECATED / FALSIFIED]\nM15 Volatility Breakout · Contrarian · Mean-Reversion"]
        RRGATE["Gerbang Wajib R:R ≥ 2.0\nTolak Semua Setup Di Bawah 2.0"]
        OBSEMIT["SignalObservationRecord Idempoten\nDitulis ke SQLite WAL"]
    end

    DB --> S2
    BARCLOSE -- "YA" --> M15EVT
    STCHECK -- "YA" --> S3
    M15EVT --> H4CTX --> QUANT --> REGIME --> S4
    H4CTX -. "Komparator Offline" .-> KRONOS
    ST1 --> RRGATE
    ST2 --> RRGATE
    ST3 --> RRGATE
    ST4 --> RRGATE
    RRGATE --> OBSEMIT
```

> **Diagram 2 dari 2 — Virtual Tracker, Risk Gate, Eksekusi Broker & Orkestrasi (Tahap 5–8)**

```mermaid
flowchart TD
    OBSEMIT["SignalObservationRecord\ndi SQLite WAL"]

    subgraph S5["Tahap 5 — Virtual Signal Tracker & Model Exit Terkalibrasi"]
        VPOLL["Poll Observasi Sinyal Terbuka\nZero Modal Riil — Jurnal Forward-Test Murni"]
        EXIT1["L1: Mandatory Server-Side SL/TP (2.25×ATR SL, 2.5–3.0R TP)"]
        EXIT2["L2: BE_TRAIL_1_5 — Geser ke Breakeven di +1.0R\nTrail 1.5×ATR Setelahnya"]
        EXIT3["L3: Batas Max-Hold (48 Bar H4 XAUUSD / 36 Bar H1 NAS100)"]
        EXIT4["L4: Flip Rezim H4 & Halt LiveDecayMonitor (2σ)"]
        ROLLOVER["Hard Rollover: Force Exit 15m Sebelum Bank Break\n20:44 UTC Musim Panas / 21:44 UTC Musim Dingin"]
        VJRNL["Update Outcome Observasi\nNet R Terealisasi Deterministik Dicatat"]
    end

    subgraph S6["Tahap 6 — Master Risk Gate & UniversalSizer (Go Watchdog — 127.0.0.1:20129)"]
        WDOG["Supervisor Daemon Go Independen\nIsolasi SQLite WAL Read-Only — Out-of-Process"]
        RC1["Ekuitas > 0"]
        RC2["Daily Loss < 2.0%"]
        RC3["Max Drawdown < 10.0%"]
        RC4["Posisi Terbuka ≤ Batas"]
        RC5["Trade Hari Ini < 5"]
        SIZING["UniversalSizer (Skala Probabilitas)\nBatas XAUUSD 0.25% · NAS100 0.15% (≤ Plafon 0.5%)\nTier Prob Quant {0.25x, 0.5x, 1.0x} × Rezim × Decay"]
        KILL["Emergency Deadman Switch\nEskalasi Multi-Tahap SIGKILL\nLockfile Persisten saat Pelanggaran"]
    end

    subgraph S7["Tahap 7 — Eksekusi Broker Bridge (Exness MetaTrader 5)"]
        RLOCK["ExnessBrokerBridge\nthreading.RLock Mutual Exclusion"]
        SLTP["Wajib Server-Side SL (2.25×ATR) + TP\nNaked Order Dilarang Keras"]
        FILLMODE["Pemilihan Mode Fill Dinamis\nFill-Or-Kill (FOK) / IOC per Kapabilitas Broker"]
        SIGONLY["Default Terkunci SIGNAL_ONLY (execution_enabled=False)\nDibuka Hanya oleh Persetujuan Operator Eksplisit"]
    end

    subgraph S8["Tahap 8 — Orkestrasi & Operasional Telegram Ganda"]
        TASKGRP["RuntimeService — asyncio.TaskGroup\nLoop A + Loop B + Tracker + Publisher Konkuren"]
        DASH["Stream 1: Dashboard Observasi Admin Signal-Only\nKemurnian Leksikal Ketat — Zero Lot/Ekuitas/Tiket/Perintah"]
        CTRL["Stream 2: Bot Control Panel Admin\nWhitelist TELEGRAM_ADMIN_ID\nNonce 60s Sekali Pakai · Konfirmasi 2-Langkah 15s"]
        REPORT["Stream 3: Pelapor Metrik Sesi Harian\nNet PnL · Rasio Win · Max Drawdown · Audit Ledger"]
    end

    OBSEMIT --> VPOLL
    VPOLL --> EXIT1 --> EXIT2 --> EXIT3 --> EXIT4 --> ROLLOVER --> VJRNL
    OBSEMIT --> WDOG
    WDOG --> RC1
    WDOG --> RC2
    WDOG --> RC3
    WDOG --> RC4
    WDOG --> RC5
    RC1 --> SIZING
    RC2 --> SIZING
    RC3 --> SIZING
    RC4 --> SIZING
    RC5 --> SIZING
    RC1 -- "Pelanggaran" --> KILL
    RC2 -- "Pelanggaran" --> KILL
    RC3 -- "Pelanggaran" --> KILL
    RC4 -- "Pelanggaran" --> KILL
    RC5 -- "Pelanggaran" --> KILL
    SIZING --> RLOCK
    RLOCK --> SLTP --> FILLMODE --> SIGONLY
    VJRNL --> TASKGRP
    SIGONLY --> TASKGRP
    TASKGRP --> DASH
    TASKGRP --> CTRL
    TASKGRP --> REPORT
```

### Penjelasan Rinci Tahapan Alur Kerja

1. **Tahap 1 — Ingestion Multi-Sumber**:
   - Menarik bar OHLCV M1, M15, H1, dan H4 beserta *tick volume* langsung dari terminal MetaTrader 5 melalui *native C-bindings*.
   - Melakukan *polling* ke OANDA v20 REST API setiap 15–30 menit untuk membaca rasio sentimen dan buku pesanan ritel.
   - Mengambil data makroekonomi dari FRED API (Imbal Hasil Riil US TIPS 10Y: `DFII10`, Indeks Dolar: `DTWEXBGS`) dengan *cache* SQLite 24 jam mandiri dan mekanisme *graceful degradation* (anti-crash).
   - Menyimpan seluruh data ke dalam tabel Write-Ahead Logging (WAL) SQLite kanonik (`market_candles`, `macro_features_cache`).

2. **Tahap 2 — State Machine Berita & Spread**:
   - Memantau lonjakan spread menggunakan *Exponentially Weighted Moving Average* (EWMA):
     $$S_{baseline}(t) = \alpha \cdot S(t) + (1 - \alpha) \cdot S_{baseline}(t - 1), \quad \alpha = 0.08$$
   - Menghitung Z-score spread secara *real-time*: $Z(t) = (S(t) - S_{baseline}(t)) / \sigma_S(t)$.
   - Mengelola 4 status: `NORMAL`, `PRE_NEWS_WATCH` ($T-10$ menit sebelum rilis berita besar), `PAUSED` ($Z \ge 3.0$ atau berita sedang berlangsung), dan `RECOVERY_CHECK` ($Z < 1.5$ bertahan selama minimal $K=12$ pembacaan).
   - Seluruh izin pembukaan order diblokir seketika jika status sistem bukan `NORMAL`.

3. **Tahap 3 — Quant Engine Deterministik & Gerbang Rezim (`[ACTIVE - DETERMINISTIC]`)**:
   - Mengevaluasi konteks multi-horizon (H4/D1/W1 + rezim suku bunga makro) menggunakan `MultiHorizonQuantEngine` dengan urutan waktu menaik mutlak ($\max(\text{timestamp}(X)) < \text{timestamp}(y)$).
   - Menerapkan `RegimePermissionMatrix` kausal (`ALLOW_1X`, `HALF_SIZE_0_5X`, `BLOCK_0X`) dan `LiveDecayMonitor` (*circuit breaker* `2σ` terkalibrasi terhadap `(mu_bt, sigma_bt)` OOS).
   - *Catatan*: `Kronos ONNX` (`engine/models/kronos/`) dan `KronosML` berstatus **`[RESEARCH TRACK / DEPRECATED IN PROD]`** dan tidak mengendalikan eksekusi order live.

4. **Tahap 4 — Kumpulan Strategi Multi-Class Terkalibrasi**:
   - **`XAUUSD` (`[ACTIVE - CALIBRATED_PASS]`)**: `XauusdH4CalibratedStrategy` — Breakout H4 Donchian(16), `SL = 2.25 × ATR(14)`, `TP = 3.0R`, exit `BE_TRAIL_1_5`, alokasi risiko funded `0.25%`.
   - **`NAS100` (`[ACTIVE - CALIBRATED_PASS]`)**: `Nas100H1NyDonchianStrategy` — Breakout H1 Donchian(20) khusus jam likuiditas US (`13:00–20:00 UTC`), `ADX >= 18`, `SL = 2.25 × ATR(14)`, `TP = 2.5R`, exit `BE_TRAIL_1_5`, alokasi risiko funded `0.15%`.
   - **`EURUSD` & `BTCUSD` (`[FAIL-CLOSED - NO_ENTRY]`)**: Terdaftar di `instrument_registry.py` dengan `runtime_ready=False` sampai lolos seluruh gerbang OOS & stress biaya.
   - **Pool M15 Lama (`[DEPRECATED / FALSIFIED]`)**: M15 Volatility Breakout, Contrarian, dan Mean-Reversion M15 dipensiunkan dari jalur aktif setelah gagal melewati gerbang falsifikasi OOS dengan stress biaya 3x.

5. **Tahap 5 — Master Risk Gate & UniversalSizer (Go Daemon + Python Sizer)**:
   - Daemon pengawas Go membaca basis data SQLite WAL dalam mode murni *read-only* (`query_only(true)`), memvalidasi ekuitas $>0$, kerugian harian $<2.0\%$, drawdown kumulatif $<10.0\%$, batas posisi serentak, dan kuota harian $<5$ trade.
   - `UniversalSizer` menghitung lot agnostik aset dari ekuitas akun, jarak SL ATR, `tick_size`/`tick_value`, plafon risiko terkalibrasi per aset (`0.25%` XAUUSD / `0.15%` NAS100, dalam batas plafon invariant `0.5%`), dan tier probabilitas Quant (`{0.25x, 0.5x, 1.0x}`), di-floor ke `lot_step` broker.

6. **Tahap 6 — Eksekusi Broker Bridge (MT5)**:
   - Mengirim pesanan ke terminal MetaTrader 5 melalui `ExnessBrokerBridge`, dilindungi oleh `threading.RLock()` lintas thread.
   - Wajib menyertakan Stop Loss (`2.25 × ATR(14)` pada strategi terkalibrasi) dan Take Profit langsung ke server broker; default tetap `execution_enabled=False` (`SIGNAL_ONLY`).
   - Memilih tipe pengisian pesanan secara dinamis (IOC / FOK) sesuai spesifikasi broker.

7. **Tahap 7 — Manajemen Exit (`BE_TRAIL_1_5` & Hard Rollover)**:
   - **Bracket Server-Side**: Fixed SL & TP permanen dipasang saat `order_send` di server broker.
   - **Breakeven + ATR Trail (`BE_TRAIL_1_5`)**: Memindahkan SL ke breakeven saat profit menyentuh `+1.0R`, lalu trailing `1.5 × ATR(14)` tanpa melonggarkan risiko.
   - **Batas Max-Hold & Guard Rezim/Decay**: Menegakkan horizon `max_hold` (`48` bar H4 XAUUSD / `36` bar H1 NAS100) serta halt `LiveDecayMonitor (2σ)` / flip rezim.
   - **Hard Rollover Liquidation**: Seluruh posisi ditutup tepat 15 menit sebelum jeda harian Exness (`20:44 UTC` Musim Panas / `21:44 UTC` Musim Dingin).

8. **Tahap 8 — Pelaporan & Distribusi Dua Jalur Telegram**:
   - **Admin Control Panel**: Komunikasi privat dengan `TELEGRAM_ADMIN_ID` (integer whitelist), dilindungi *nonce* sekali pakai 60 detik dan konfirmasi dua langkah 15 detik untuk perintah destruktif (`/pause`, `/resume`, `/force_close`, `/killswitch`).
   - **Dashboard Observasi Admin-Only**: Mengirim observasi struktural internal ke `TELEGRAM_ADMIN_ID` dengan kemurnian leksikal ketat. Siaran sinyal publik/VIP diblokir pada fase ini.
   - **Metrik Sesi Harian**: Menghasilkan dashboard laporan penutupan sesi otomatis yang merangkum laba/rugi bersih, rasio kemenangan terealisasi, drawdown maksimal, dan tautan audit.

---

## 3. 5 Aturan Invariant Mutlak (The 5 Commandments)

> ⚠️ **PERINGATAN KERAS UNTUK AGEN AI & PENGEMBANG**:
> Aturan invariant di bawah ini adalah batas mati sistem (*hard boundaries*). Setiap pull request, modifikasi kode, atau tindakan otomatis yang melanggar, melonggarkan, atau mengabaikan batasan ini akan langsung ditolak tanpa kompromi.

### I. Batas Anggaran Risiko & Alokasi Modal
- **Plafon Risiko Per Trade**: Plafon mutlak **`0.5%`** dari ekuitas akun saat entry (toleransi kenaikan `0.00%`). Alokasi portofolio aktif yang terkalibrasi lebih ketat: **`0.25%` (`XAUUSD` H4)** dan **`0.15%` (`NAS100` H1)** via `UniversalSizer`.
- **Circuit Breaker Rugi Harian**: Tepat **`2.0%`** dari ekuitas awal hari. Jika tersentuh, seluruh aktivitas trading dihentikan hingga hari kalender berikutnya.
- **Hard Drawdown Killswitch**: Tepat **`10.0%`** dari puncak ekuitas tertinggi (*high-water mark*). Jika terlanggar, Go Watchdog memicu likuidasi darurat dan menulis file kunci fisik permanen untuk mematikan loop sistem.
- **Batasan Posisi & Transaksi**: Maksimal **1 posisi terbuka serentak per instrumen aktif** dan maksimal **5 transaksi per hari**. Rasio Reward-to-Risk minimal $\ge 2.0$.

### II. Kewajiban Pemasangan SL/TP di Server Broker (Zero Naked Orders)
- Setiap transaksi yang dikirim ke MetaTrader 5 **WAJIB menyertakan Stop Loss dan Take Profit langsung ke server broker** saat order dibuat (`order_send`).
- Penggunaan SL virtual di memori laptop dilarang keras. Posisi wajib terlindungi di server broker jika terjadi laptop mati, sistem crash, atau jaringan terputus.
- Geometri exit aktif memakai SL/TP server-side + **`BE_TRAIL_1_5`** (breakeven di `+1.0R` lalu trailing `1.5×ATR`), batas `max_hold` (`48` bar H4 `XAUUSD` / `36` bar H1 `NAS100`), serta guard `LiveDecayMonitor (2σ)` dan invalidasi rezim. *(Time invalidation 8 bar M15 dan partial close 50% lama berstatus `[DEPRECATED]` untuk strategi aktif.)*
- Seluruh posisi terbuka **WAJIB ditutup paksa 15 menit sebelum daily break Exness** (`20:44 UTC` Musim Panas / `21:44 UTC` Musim Dingin).

### III. Nol Teks Polos & Isolasi Kredensial DPAPI
- Dilarang menyimpan kredensial dalam bentuk teks polos pada histori Git, file konfigurasi, environment variable, maupun file log.
- Seluruh kredensial sensitif dienkripsi saat istirahat (*at rest*) menggunakan **Windows Data Protection API (DPAPI)** dengan cakupan `CurrentUser` dan entropi kriptografi terisolasi.
- Nilai rahasia di RAM hanya ada sebagai byte terenkripsi, didekripsi secara Just-In-Time (`SecretString`) saat hendak dikirim ke broker atau Telegram.
- File basis data dan direktori log dikunci izin aksesnya hanya untuk akun OS aktif via Windows ACL (`icacls`).

### IV. Protokol Paralel Contract-First (Tata Kelola Tier A)
- Seluruh pengerjaan paralel dilarang keras memodifikasi interface inti secara sembarangan.
- Seluruh protokol abstrak, tipe data dataclass (`frozen=True`), dan skema database wajib dikunci dan di-merge ke branch `main` terlebih dahulu melalui **Contract PR** sebelum worktree paralel dibuka.
- File DDL kanonik (`db/schema.sql`) dan parameter awal (`instruments/xauusd/config/parameters.yaml`) **dibekukan mutlak** selama eksekusi paralel berjalan.
- Perintah auto-merge (`gh pr merge`) dilarang keras. Integrasi akhir ke `main` wajib melalui audit manual operator dan serial squash-merging.

### V. Bebas Kebocoran Waktu (Zero Lookahead Bias)
- Rekayasa fitur, normalisasi, dan inferensi model wajib mematuhi pemisahan urutan waktu mutlak: $\max(\text{timestamp}(X)) < \text{timestamp}(y)$.
- Normalisasi fitur (mean dan standar deviasi) dibatasi ketat hanya pada jendela konteks terisolasi (512 candle) menggunakan `RollingFeatureScaler`. Penggunaan scaler global diharamkan.
- Pembacaan dataset time-series besar wajib menggunakan streaming chunked PyArrow untuk mencegah kehabisan memori (*Out-Of-Memory*).

---

## 4. Peta Direktori & Arsitektur Modul

```
AETERNA - QUANT PROJECT/
├── .agents/                         # Setup Antigravity CLI (sinkron dg .opencode via sync_agents.py)
│   ├── agents/                      # 11 definisi peran spesialis
│   ├── commands/                    # 6 template workflow
│   ├── rules/                       # Aturan workspace otomatis (aeterna-lead.md, no-overclaim.md)
│   └── skills/                      # 5 skill gate kanonik AETERNA
├── .github/                         # Otomasi CI & Keamanan Repositori
│   ├── dependabot.yml               # Pemindaian advisori keamanan bulanan
│   └── workflows/
│       ├── ci.yml                   # Pipeline pengujian multi-stack + cek sinkronisasi .opencode/.agents
│       └── codeql.yml               # Pemindaian SAST GitHub CodeQL (Python & Go)
├── .handoff/                        # Kontinuitas State Antar-Sesi & Handoff (gitignored)
│   ├── latest.md                    # Single Source of Truth status sesi aktif
│   └── tasks/                       # Paket tugas mandiri builder (TASK-M*-*.md)
├── .opencode/                       # Setup OpenCode CLI (agents, commands, skills)
├── aeterna.ps1                      # Launcher PowerShell Windows & orkestrasi
├── db/
│   └── schema.sql                   # Skema kanonik SQLite WAL (market_candles, bar_cursors, signal_obs, news)
├── docs/                            # Dokumentasi Teknis & Arsitektur
│   ├── PRD.md                       # Product Requirements Document
│   ├── architecture.md              # Spesifikasi teknis & formulasi matematika lengkap
│   ├── security.md                  # Spesifikasi keamanan DPAPI dan respon insiden
│   └── aeterna/
│       ├── agent-contract.md        # Kontrak kerja mutlak seluruh agen AI
│       ├── code-ownership.md        # Matriks kepemilikan kode & Single Responsibility
│       ├── invariant-cheatsheet.md  # Single Source of Truth konstanta numerik
│       └── requirements.md          # Matriks Keterlacakan Kebutuhan (RTM M1-M7)
├── ea/                              # Expert Advisor MQL5 (Terpisah Publik vs Internal)
│   ├── AeternaEA/                   # Paket EA publik & include CalendarFilter/Invariants
│   └── AeternaInternalEA/           # EA eksekusi internal AETERNA & perekaman MT5
├── engine/                          # Mesin Utama Algoritmik & Eksekusi
│   ├── analysis_engine/             # Pemodelan matematika, indikator Wilder, FFI PyO3
│   │   ├── python/                  # Facade Python, indikator teknikal, character_profiler
│   │   └── rust/                    # C-Extension PyO3 (PnL, slippage Exness, Monte Carlo)
│   ├── execution/                   # Broker bridge, server-side SL/TP, pipeline.py, position_manager
│   ├── ingestion/                   # Pakan data (MT5 M1/M15/H1/H4 rates, OANDA v20 REST)
│   ├── models/
│   │   ├── quant_engine.py          # [ACTIVE - DETERMINISTIC] MultiHorizonQuantEngine
│   │   └── kronos/                  # [RESEARCH TRACK / DEPRECATED IN PROD] Prototipe Kronos ONNX
│   ├── monitoring/                  # LiveDecayMonitor (2σ), RegimePermissionMatrix, metrik sesi
│   ├── risk_gate/                   # UniversalSizer (skala probabilitas), AdapterContract, pre-rollover
│   ├── runtime/                     # Tri-loop runtime, instrument_registry multi-class, dashboard
│   │   ├── instrument_registry.py   # Registry multi-aset (XAUUSD & NAS100 siap; EURUSD & BTCUSD fail-closed)
│   │   ├── loop_a.py                # Fast-tick 2s poller, spread guard, emitter penutupan bar
│   │   ├── loop_b.py                # Analisis struktural event-driven & gerbang sinyal deterministik
│   │   ├── virtual_tracker.py       # Mark-to-market virtual forward-test tracker
│   │   ├── dashboard.py             # Formatter kartu observasi admin & validator leksikal
│   │   └── runtime_service.py       # TaskGroup orchestrator asinkron siklus hidup tri-loop
│   ├── security/                    # Enkripsi Windows DPAPI, sanitasi log, dan ACL
│   ├── state_machine/               # EWMA spread baseline (α=0.08) & Z-score filter berita
│   ├── telegram_bot/                # Control panel admin, 2-step confirm, template sinyal
│   └── watchdog/                    # Go daemon mandiri (127.0.0.1:20129) & risk circuit breaker
├── instruments/                     # Profil & Strategi Multi-Class per Instrumen
│   ├── xauusd/                      # [ACTIVE - CALIBRATED_PASS] H4 Donchian(16) BE_TRAIL_1_5 + makro
│   ├── nas100/                      # [ACTIVE - CALIBRATED_PASS] H1 Sesi NY Donchian(20) BE_TRAIL_1_5
│   ├── eurusd/                      # [FAIL-CLOSED - NO_ENTRY] Karakter, suku bunga makro & backlog riset
│   └── btcusd/                      # [FAIL-CLOSED - NO_ENTRY] Karakter 24/7 & backlog riset alpha
├── scripts/                         # Skrip Kalibrasi, Audit, & Utilitas Operasional
│   ├── audit_security.py            # Auditor kerentanan dependensi lokal (pip, cargo, go)
│   ├── calibrate_xau_btc.py         # Kalibrasi plateau & Monte Carlo XAUUSD/BTCUSD (2015-2026)
│   ├── calibrate_eur_nas.py         # Kalibrasi HistData+MT5 EURUSD/NAS100 (2016-2026)
│   ├── simulate_portfolio_xau_nas.py# Simulasi portofolio gabungan XAUUSD + NAS100
│   ├── sync_agents.py               # Sinkronisasi dua arah .opencode <-> .agents & cek paritas CI
│   ├── setup_secrets.py             # CLI offline bootstrap enkripsi DPAPI kredensial
│   └── verify_ecosystem.py          # Auditor otomatis 5-Pilar keselamatan & invariant
└── tests/                           # Suite Pengujian Verifikasi Penuh (684 tes deterministik)
    ├── analysis/                    # Tes runner backtest, indikator, PyO3 parity, Makro
    ├── e2e/                         # Tes E2E runtime multi-aset & restart replay
    ├── runtime/                     # Tes golden Loop A, Loop B, Registry, Virtual Tracker, RuntimeService
    └── strategies/                  # Tes eksekusi strategi, batas bracket, dan filter rezim
```

---

## 5. Panduan Instalasi Lokal

### Prasyarat Sistem
- **Sistem Operasi**: Windows 11 (64-bit) lingkungan native.
- **Python**: Versi `3.12+` dikelola melalui `uv`.
- **Rust**: Toolchain stabil (`cargo`, `clippy`, `rustfmt`) dengan compiler MSVC.
- **Go**: Versi `1.22+`.
- **Broker**: Terminal MetaTrader 5 Exness terpasang di komputer lokal.

### Langkah Inisialisasi

```powershell
# 1. Kloning repositori
git clone https://github.com/kazanaruishere-max/AETERNA.git
cd "AETERNA - QUANT PROJECT"

# 2. Sinkronisasi virtual environment Python dalam mode terkunci (locked)
uv sync --frozen --all-groups

# 3. Kompilasi modul PyO3 C-Extension Rust dalam mode terkunci
uv run maturin develop --locked --manifest-path engine/analysis_engine/rust/Cargo.toml

# 4. Kompilasi Daemon Watchdog Go
cd engine/watchdog
go build -o watchdog.exe .
cd ../..

# 5. Bootstrap Enkripsi Kredensial via Windows DPAPI (Sekali saja saat setup)
uv run python scripts/setup_secrets.py
# -> Masukkan Akun Login MT5, Server, Password, Bot Token, dan Admin ID.
# -> Kredensial langsung terenkripsi ke file data/.secrets.enc.
```

---

## 6. Alur Kerja Multi-Agent (Protokol Paralel Tier A)

Untuk memastikan pengembangan berkecepatan tinggi tanpa memicu deviasi arsitektur, konflik merge, atau celah finansial, seluruh tugas diatur melalui **Protokol Paralel Tier A**:

```
                         [Human Operator / Solo Reviewer]
                                        │ (Review & Merge Manual)
                                        ▼
                             [main / Production Trunk]
                                        │ (Contract-First PR)
                   ┌────────────────────┴────────────────────┐
                   ▼                                         ▼
         [API Lock Merged]                         [Schema & Config Freeze]
                   │                                         │
     ┌─────────────┴─────────────┐                           │
     ▼                           ▼                           ▼
[.worktrees/stream-a]   [.worktrees/stream-b]       [.worktrees/stream-c]
   OMP Builder 1           OMP Builder 2               OMP Builder 3
 (Worktree Terisolasi)   (Worktree Terisolasi)       (Worktree Terisolasi)
     │                           │                           │
     └─────────────┬─────────────┘                           │
                   ▼                                         │
      [Antrean Integrasi Serial] ◄───────────────────────────┘
      1. Review PR 1 -> Merge Manual ke main
      2. Rebase PR 2 ke main terbaru -> Verifikasi -> Merge Manual
      3. Rebase PR 3 ke main terbaru -> Verifikasi -> Merge Manual
```

### 5 Aturan Baku Protokol Paralel:
1. **Contract-First Development**: Tipe data, kontrak protokol, dan skema kembalian wajib di-merge ke `main` sebelum branch pekerja dibuka.
2. **Schema & Config Freeze**: File `db/schema.sql` dan `parameters.yaml` dibekukan mutlak selama branch paralel aktif.
3. **Batas Mock yang Ketat**: Builder wajib menggunakan mock untuk komponen di luar domain tugas spesifiknya.
4. **Isolasi Git Worktree**: Agen builder (`omp.exe`) bekerja eksklusif di dalam folder `.worktrees/<slug>` terpisah.
5. **Antrean Integrasi Serial & Human Gate**: Penggabungan ke `main` dilakukan satu per satu secara serial dengan rebase wajib. Agen AI dilarang keras memanggil perintah `gh pr merge`.

---

## 7. Perintah Audit & Verifikasi

Dilarang mengklaim fitur selesai tanpa bukti pengujian mekanis yang sah. Seluruh pull request wajib lulus verifikasi lokal berikut sebelum diajukan:

```powershell
# 1. Tes Unit, Kontrak, & Golden Tests Finansial Python (684 tes)
uv run pytest tests/ -v

# 2. Pemeriksaan Kualitas Kode, Format, Strict Typecheck, & Paritas Konfig Agen
uv run ruff check .
uv run pyright
uv run python scripts/sync_agents.py --check

# 3. Tes Engine Rust & Linter Clippy
uv run cargo test --locked --manifest-path engine/analysis_engine/rust/Cargo.toml --all --verbose
uv run cargo clippy --locked --manifest-path engine/analysis_engine/rust/Cargo.toml --all-targets --all-features -- -D warnings

# 4. Deteksi Data Race & Analisis Statis Go Watchdog
cd engine/watchdog
go vet ./...
go test -v -race ./...
cd ../..

# 5. Audit Kerentanan Supply-Chain Lokal (SCA)
uv run python scripts/audit_security.py

# 6. Audit Komprehensif 5-Pilar Keselamatan Ekosistem & Invariant
uv run python scripts/verify_ecosystem.py
```

Luaran yang diharapkan dari build yang sehat dan layak produksi:
```
================================================================================
AETERNA QUANT — 5-PILLAR ECOSYSTEM SAFETY AUDIT
================================================================================
PILAR                          | PEMERIKSAAN                            | STATUS
--------------------------------------------------------------------------------
Pilar 2: Financial Safety      | Fail-Fast Fault-Out (No Swallowing)   | PASS
Pilar 3: Runtime Safety        | Zero-LLM Production Boundary           | PASS
Pilar 3: Runtime Safety        | 9router (Port 20128) Immunity          | PASS
Pilar 2: Financial Safety      | Numerical Invariants Conformance       | PASS
Pilar 1: Test Authenticity     | Python Ruff Lint                       | PASS
Pilar 1: Test Authenticity     | Python Pyright Strict                  | PASS
Pilar 1: Test Authenticity     | Python Unit & Golden Tests             | PASS
Pilar 3: Runtime Safety        | Rust Clippy                            | PASS
Pilar 2: Financial Safety      | Rust Backtest Simulation Tests         | PASS
Pilar 3: Runtime Safety        | Go Vet                                 | PASS
================================================================================
VERDICT: ECOSYSTEM SAFE (Lolos Seluruh Pemeriksaan)
```

---

## 8. Lisensi & Tata Kelola Repositori

Kode sumber berlisensi **AGPL-3.0-only**. Repositori ini adalah **beta development** source of truth: task packet, gate, riset, perbaikan CI, dan riwayat implementasi dikelola di sini.

Artifact rilis publik hanya dipublish di `OpenAeterna` untuk rilis resmi. Agent dilarang push update development ke `OpenAeterna`. Lihat `docs/aeterna/REPO_BOUNDARY.md`.

Penggunaan modal trading riil memerlukan gate keselamatan terverifikasi dan persetujuan manusia eksplisit. Tidak ada klaim performa atau profitabilitas di repositori ini.
