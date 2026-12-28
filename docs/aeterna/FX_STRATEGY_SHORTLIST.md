# Shortlist Strategi CFD (*151 Trading Strategies*) & Pemetaan Awal 7 FX Majors

> **Status:** `PRE-SCREEN READ-ONLY` — **Belum ada backtest/sweep parameter FX yang dijalankan.**
> **Sumber primer lokal:** `.handoff/research/SSRN_151TRADING_STRATEGI.pdf` (`1.696.549` bytes, `361` halaman PDF)
> **Bibliografi:** Zura Kakushadze & Juan Andrés Serur, *151 Trading Strategies* (August 17, 2018), SSRN `https://ssrn.com/abstract=3247865` (Palgrave Macmillan/Springer Nature, ISBN `978-3-030-02791-9`).
> **Penomoran halaman:** Pada file lokal, `Halaman PDF = Halaman Buku + 1`.
> **Status bukti:** Paper ini bersifat **deskriptif & pedagogis** — *tidak memuat backtest, simulasi numerik, maupun uji empiris biaya broker* (Sec. 1, buku hlm. 16 / PDF hlm. 17). Seluruh arketipe di bawah berstatus **`[HYPOTHESIS]`** dan wajib difalsifikasi terpisah pada DEV/OOS dengan biaya 1x/3x dan swap simetris.

---

## 1. Kategori Non-CFD yang Dibuang (Anti *Multiple-Testing Bias*)

Untuk mencegah *data-mining / multiple-testing bias*, seluruh strategi yang tidak dapat dieksekusi bersih pada retail CFD spot/rolling (Exness/FTMO) dibuang **sebelum** menyusun hipotesis:

- **Opsi & Volatility-as-Asset-Class:** Bab `2` (`2.2–2.57`), Sec. `3.5`, `6.3`, Bab `7` (`7.2–7.6`: VIX/VXX/VXZ/VRP/skew/variance swaps), `13.2.1`.
- **Obligasi, Fixed Income, Credit, Structured, Convertibles, Distressed:** Bab `5` (`5.2–5.15`), `11`, `12`, `15`, Sec. `19.4`.
- **Ekuitas Cross-Sectional, Fundamental, Corporate Events, Market Making:** Sec. `3.1–3.4`, `3.6–3.7`, `3.9–3.10`, `3.16`, `3.18–3.19`, `4.2–4.3`, `4.5`.
- **Futures Term-Structure / Calendar Spread / Roll Yield / Data Eksternal Non-CFD:** Sec. `6.2`, `9.1–9.2` (COT), `9.4–9.6`, `10.1–10.2`, `10.3.1` (Open Interest — tidak tersedia pada CFD MT5).
- **Arbitrase Latensi / HFT:** Sec. `6.4`, `8.5` (triangular FX arb — EV negatif setelah spread retail & latensi).
- **Real Estate, Tax, Cash, Infrastructure, Misc:** Bab `13`, `14`, `16`, `17`, `20`.
- **ML / NLP Black-Box (di luar invariant indikator deterministik ringkas):** Sec. `3.17` (KNN), `18.2` (ANN), `18.3` (Naïve Bayes Twitter).

*(Catatan: `ATR`, `ADX`, dan `Bollinger Bands` tidak muncul sebagai judul section tersendiri di TOC PDF; `RSI` hanya muncul sebagai fitur input di Sec. `18.2` buku hlm. 117. Indikator tersebut adalah ekstensi implementasi deterministik AETERNA.)*

---

## 2. Shortlist 12 Arketipe CFD Realistis (Deterministik & Ringkas)

| ID | Arketipe (Indikator Ringkas AETERNA) | Rujukan PDF (Sec / Buku / PDF / Eq) | Mekanisme Mikrostruktur | Horizon | Kecocokan Biaya Retail CFD | Peringatan Bias / Overfitting |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `ARCH-01` | Single MA Trend (`EMA`/`SMA` + `ATR` SL) | Sec `3.11` / b.49–50 / p.50–51 / Eq. `319–321` | Underreaction & flow persistence institusional | `H4`/`D1` | Baik di XAU/NAS/JPY (turnover rendah) | Whipsaw sideways; risiko overfit periode `T` |
| `ARCH-02` | Dual MA Crossover (`EMA_fast`/`EMA_slow` + `ATR`) | Sec `3.12` / b.50–51 / p.51–52 / Eq. `322–323` | Sama dgn #1 + kurangi noise crossing tunggal | `H4`/`D1` | Baik di `H4`/`D1`; hindari `H1` non-sesi | Grid `(T', T)` rawan spike IS palsu |
| `ARCH-03` | Triple MA Alignment (`3x EMA` + `ATR` exit) | Sec `3.13` / b.51 / p.52 / Eq. `324` | Filter *false breakout* saat struktur belum selaras | `H4`/`D1` | Baik (frekuensi lebih rendah) | Lag tinggi (R:R efektif turun); DOF 3 periode |
| `ARCH-04` | Donchian Breakout / Bounce (`Donchian` + `ATR` + sesi) | Sec `3.15` / b.52 / p.53 / Eq. `329–331` | Breakout: stop-cascade; Bounce: overreaction range *(Eq. 331 menulis versi bounce)* | `H1` sesi / `H4` | Terbukti di baseline `XAU H4` & `NAS H1 NY`; gagal di `BTC` raw breakout | Jangan duplikasi baseline tanpa mekanisme baru |
| `ARCH-05` | Daily Pivot S/R (`PH/PL/PC` + filter sesi) | Sec `3.14` / b.51 / p.52 / Eq. `325–328` | Anchoring & konsentrasi stop/limit di level harian | `H1` intraday | Sedang di FX/NAS/XAU likuid; buruk di BTC | Sensitif cutoff hari UTC vs server; crowding post-2015 |
| `ARCH-06` | Time-Series Momentum (`ROC` / `sign(R)` diskala `σ`) | Sec `10.4` / b.96 / p.97 / Eq. `474–476` | Underreaction lintas minggu–bulan & hedging flow | `D1` (atau `H4` panjang) | Spread rendah, **waspada swap** hold >1 minggu | *Momentum crash* V-shape; `n_trades` rendah |
| `ARCH-07` | Dual Momentum (Absolut + Relatif) | Sec `4.1.2` (+`4.1.1`) / b.62–63 / p.63–64 / Eq. `362–363` | Rotasi ke aset terkuat + filter cash saat risk-off | `D1` | Turnover sangat rendah; cek swap leg long | Sampel kecil pd rotasi bulanan |
| `ARCH-08` | Internal Bar Strength / IBS MR (`(C-L)/(H-L)`) | Sec `4.4` / b.64 / p.65 / Eq. `370` | Tekanan likuidasi akhir bar → *snap-back* | `D1` / `H4` | Baik di `NAS100` (`0.60 bps`); cek swap | *Falling knife* saat crash → wajib SL keras |
| `ARCH-09` | Short-Horizon Contrarian / Return Z-Score MR (`z-score` / `RSI` / Bollinger) | Sec `10.3` / b.95 / p.96 / Eq. `469–471` *(tanpa OI `10.3.1`)* | Overreaction likuiditas / forced stops | `H1` / `H4` | Wajib target gerak ≥ 5–10× spread RT | *Tail loss* saat tren struktural; jaga DOF ≤ 3 |
| `ARCH-10` | Causal-Smoothed MA Crossover (anti-noise FX) | Sec `8.1` / b.85–86 / p.86–87 / Eq. `437–439` | Kurangi noise mikrostruktur FX sebelum crossover | `H4` / `D1` | Baik di `EURUSD`/`USDJPY`/`GBPUSD` `H4` | **KRITIS:** HP filter Eq. `438` bersifat *two-sided* (**lookahead bias**)! Wajib ganti filter kausal (`EMA`/`DEMA`/one-sided HP) |
| `ARCH-11` | Volatility Targeting Overlay (`w = σ*/σ` + band `κ`) | Sec `6.5` / b.80 / p.81 | Menjaga risiko konstan saat rezim volatilitas berubah | `H4` / `D1` (overlay) | Menekan biaya rebalance via band `κ` | Bukan alpha entry; tetap dibatasi `risk <= 0.5%` |
| `ARCH-12` | Momentum + Carry Filter Combo (`EMA`/`ROC` + tanda swap riil) | Sec `8.4` (+`8.2–8.3`) / b.86–88 / p.87–89 / Eq. `440–452` | *Forward premium puzzle* + rem crash via momentum | `D1` | Lemah di Exness saat markup swap negatif semua sisi; butuh audit rate makro riil | Beda besar suku bunga antarbank vs swap retail CFD |

**Catatan borderline (di luar 12 utama):** Sec. `19.5` (FOMC announcement drift, buku hlm. 123 — konflik dgn news blackout & sampel kecil ~8/tahun) dan Sec. `3.8` (Pairs trading — melanggar `max_positions=1` & bayar `2×` biaya).

---

## 3. Profil Empiris 7/7 FX Majors (Data Live MT5 Exness `2026-12-22`)

Sumber: `data/fx_majors_profile.json` & `config/cost_models.yaml` (setelah `scripts/probe_pull_fx_majors.py`, `swap_mode=1` `SYMBOL_SWAP_MODE_POINTS`).

| Pair | Histori (Span) | H1 Cost/ATR | H4 Cost/ATR (`<5%`) | Swap Long / Short (`bps/malam`, 3x) | H1 / H4 Hurst | H4 `VR(2/4/8)` / `OU HL` | Diversifier (`XAU / NAS / BTC`) | Keputusan Pra-Strategi |
| :--- | :--- | ---: | ---: | :--- | :--- | :--- | :--- | :--- |
| **`USDJPYm`** | `2016–2026` (~11 th) | `6.02%` | **`2.91%`** ✅ | `0.00 / -0.8846` (Rab=3) | `0.565 / 0.565` | `0.988/0.999/1.002` / `42.2` | **`0.8569`** (`-0.402 / -0.015 / -0.013`) | **PRIORITAS #1** |
| **`GBPUSDm`** | `2022–2026` (4.4 th)* | `6.21%` | **`3.04%`** ✅ | **`-0.1641 / -0.0391`** (Rab=3) | `0.550 / 0.562` | `0.999/0.972/0.977` / `36.1` | `0.6855` (`+0.415 / +0.310 / +0.219`) | **PRIORITAS #2** (waspada span pendek!) |
| **`EURUSDm`** | `2016–2026` (~11 th) | `6.40%` | **`2.99%`** ✅ | `-0.5370 / 0.00` (Rab=3) | `0.539 / 0.552` | `0.975/0.952/0.939` / `37.3` | `0.7676` (`+0.388 / +0.205 / +0.104`) | **PRIORITAS #3** (korelasi XAU `>0.35`, MR bias) |
| `USDCHFm` | `2022–2026` (4.4 th)* | `11.81%` | `5.31%` ❌ | `0.00 / -1.3440` (Rab=3) | `0.560 / 0.556` | `1.012/1.010/1.000` / `41.4` | **`0.8113`** (`-0.416 / -0.059 / -0.091`) | Watchlist (diversifier #2, gagal cost Exness tipis; cek ulang di FTMO Raw) |
| `AUDUSDm` | `2022–2026` (4.4 th)* | `8.30%` | `4.08%` ✅ | `0.00 / -0.2922` (Rab=3) | `0.542 / 0.554` | `1.005/0.996/0.955` / `35.0` | `0.5616` (`+0.480 / +0.514 / +0.322`) | Ditunda (diversifier terburuk — proxy risk-on `NAS`) |
| `USDCADm` | `2022–2026` (4.4 th)* | `12.02%` | `5.92%` ❌ | `0.00 / -0.6070` (Kam=4) | `0.553 / 0.571` | `0.997/0.973/0.945` / `39.1` | `0.6769` (`-0.376 / -0.344 / -0.249`) | Ditunda (cost H4 tinggi `5.92%`) |
| `NZDUSDm` | `2022–2026` (4.4 th)* | `16.91%` | `8.33%` ❌ | `-0.7050 / 0.00` (Rab=3) | `0.546 / 0.565` | `1.021/1.012/0.986` / `40.1` | `0.6191` (`+0.442 / +0.412 / +0.290`) | Ditolak di Exness Standard (cost H4 `8.33%`) |

*\*`SHORT_HISTORY`: MT5 Exness hanya mengembalikan data mulai `2022-08-01` (`~4.4 th`). Tidak boleh dipakai untuk klaim OOS 2016–2026 tanpa backfill HistData/sumber terverifikasi.*

---

## 4. Pemetaan Awal Hipotesis Arketipe (Top-3 Pair FX Majors — Maks 3 Hipotesis/Pair)

> **BELUM DIUJI.** Semua usulan di bawah hanya pra-registrasi hipotesis tanpa parameter sweep. Perhatikan bahwa **seluruh 7 FX Majors GAGAL `Cost/ATR < 5%` di H1**, sehingga seluruh hipotesis wajib dimulai di **`H4` atau `D1`** (atau filter sesi ketat dengan target besar).

### A. `USDJPYm` (Prioritas #1 — Diversifier `0.8569`, Cost H4 `2.91%`, History 11 th)
1. **`ARCH-10` (Causal-Smoothed MA Crossover `H4`/`D1`)** — memanfaatkan Hurst tertinggi (`0.565`) dan `VR(4/8) H1 >= 1.006` dengan filter kausal (`EMA`/`DEMA`, *bukan* HP filter two-sided) untuk mengurangi whipsaw.
2. **`ARCH-06` (TSMOM `D1` / `H4` lookback panjang, long-biased/asymmetric swap-aware)** — memanfaatkan arah *long* bebas swap Exness (`swap_long = 0.0` vs `swap_short = -0.8846 bps/malam`).
3. **`ARCH-04` (Session-Filtered `H4` Breakout/Volatility Expansion, *Tokyo/London*)** — variasi mekanisme sesi untuk menjaga korelasi strategi rendah terhadap `XAU/NAS/BTC`.

### B. `GBPUSDm` (Prioritas #2 — Swap Dua Arah Terendah `-0.16/-0.04 bps`, Cost H4 `3.04%`)
1. **`ARCH-09` (Return Z-Score / Bollinger Mean-Reversion `H4`)** — selaras dengan `VR(4/8) < 0.98` dan `OU HL = 36.1 bar` serta biaya swap dua arah nyaris nol (aman menahan posisi beberapa hari).
2. **`ARCH-05` (Daily Pivot S/R London-NY `H1`/`H4` *only* jika target ≥ 8× spread)** — menguji reaksi likuiditas sesi London/NY pada `GBPUSDm` tanpa beban carry.
   - *Syarat sebelum backtest:* backfill HistData `2016–2022` + uji paritas 2023 agar tidak mengandalkan `4.4 th` MT5 saja (`SHORT_HISTORY`).

### C. `EURUSDm` (Prioritas #3 — Cost H4 `2.99%`, History 11 th; Korelasi `XAU=+0.388`)
1. **`ARCH-09` (Short-Horizon Contrarian / Z-Score MR `H4`)** — selaras dengan penurunan monoton `VR(2/4/8) = 0.975 -> 0.952 -> 0.939` dan `OU HL = 37.3 bar` (alasan breakout murni gagal di Task #8).
2. **`ARCH-08` (IBS Mean-Reversion `D1` dgn Hard SL)** — DOF paling kecil (nol lookback); hanya diuji jika korelasi *strategy return* aktual terhadap `XAUUSDm` terbukti `< 0.35`.

---

## 5. Catatan Target Evaluasi **FTMO 50K** & Guardrail Internal

| Parameter | Aturan FTMO 50K (Target Eksternal) | Guardrail Internal AETERNA (Lebih Ketat — Wajib!) |
| :--- | :--- | :--- |
| Profit Target Phase 1 | `$5,000` (`10.0%`) | Tidak boleh dicapai dengan melanggar risk/DD cap |
| Profit Target Phase 2 | `$2,500` (`5.0%`) | Idem |
| Max Daily Loss | `$2,500` (`5.0%`) | **`2.0%` (`$1,000`)** circuit breaker harian |
| Max Total Loss | `$5,000` (`10.0%`) | Hard killswitch `10.0%`, target **MC `p95 DD < 6.0%`** (margin aman `< 5.5%`) |
| Min Trading Days | `4` hari | Evaluasi kelulusan strategi tetap wajib `n_oos >= 100` (standalone) atau `>= 50` (sleeve) |
| Time Period | Unlimited | Prioritaskan konsistensi bulanan & *recovery factor* tinggi dibanding lot agresif |

> **Peringatan Audit Wajib (Belum Diverifikasi):** Seluruh angka biaya di atas berasal dari **Exness Standard MT5 lokal**. Sebelum deploy atau mengklaim kesiapan pada akun **FTMO 50K**, **wajib audit terpisah** untuk:
> 1. Spread aktual & komisi per lot akun **FTMO** (raw spread + komisi berbeda dari Exness Standard).
> 2. Tabel `swap_long` / `swap_short` / `triple_day` spesifik server FTMO (termasuk opsi akun *Swing* vs *Standard*).
> 3. **FTMO News Trading Restriction** (jendela larangan ±2 menit untuk akun non-Swing) & aturan *weekend holding*.
> 4. Verifikasi kembali korelasi *strategy return* (bukan harga mentah) antar-sleeve setelah setiap penambahan pair FX baru.

---

## 6. Kriteria Falsifikasi Sebelum Masuk ke Sweep Apa Pun
Untuk **1 kandidat** per pair (pra-registrasi `≤ 3` parameter, DEV `2020–2023`, OOS `2024–2026` — untuk `SHORT_HISTORY` wajib backfill dulu):
- `REJECT` jika `mean_net_3x_r <= 0`, `MC p95 DD >= 6.0%`, `positive_cell_frac` plateau DEV `< 0.70`, atau korelasi *return strategi* terhadap `XAU/NAS/BTC >= 0.35`.
- Evaluasi `STANDALONE_GATE` vs `PORTFOLIO_SLEEVE_GATE` wajib mengacu ke `config/validation_gates.yaml`.
