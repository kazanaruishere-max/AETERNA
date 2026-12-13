# SPEC-MODUL13-PRECISION-BREAKEVEN — Precision Adaptive Breakeven (R4 Paired Ablation Spec)

metadata:
  spec_id: SPEC-MODUL13-PRECISION-BREAKEVEN
  date_utc: "2026-12-13"
  status: CANDIDATE_ONLY_NOT_PASSED
  strategy_spec_gate_status: BLOCKED
  instrument_id: XAUUSD
  venue_symbol: XAUUSDm
  venue: Exness MT5 (terminal-verified)
  trading_style: day_trade
  parent_strata: [R1_sweep_reclaim, R2_squeeze_breakout]
  ea_authorized: false
  session_window_frozen: "07:00-19:45 UTC (operator decision 2026-12-13)"
  daily_dd_invariant: "2.0% tetap (operator decision; usulan 2.5% DITOLAK)"

## 0. Gate verdict (honest)

`strategy_spec_gate: BLOCKED`. Modul #13 adalah overlay exit, bukan entry engine. Tidak ada klaim performa. Implementasi EA/runtime live DILARANG sampai gate PASS + S1 PINNED. R4 adalah paired ablation OFFLINE saja.

Blocking missing fields (dari 5 brief delegasi 2026-12-13):
- `cost_model.commission` distribusi = UNKNOWN (cost-buffered placement hanya proxy sampai S1 pinned).
- `stops_level` / `freeze_level` XAUUSDm belum ter-pin (wajib read-only symbol_info sebelum demo apa pun).
- `trailing_distance` L2 tidak dispesifikasikan di invariant (hanya aktivasi +1.0R).
- Urutan mutasi +1R (BE vs trailing vs partial) belum ter-pin untuk live.
- Parent R1/R2 formalization (Level_ref) harus dibekukan di packet R1/R2.

## 1. Definisi beku per trade (anti-lookahead)

| Simbol | Definisi |
|---|---|
| `d` | +1 long / -1 short dari parent R1/R2 |
| `E` | Open bar M15 sesudah parent trigger close |
| `ATR0` | ATR14 M15 dari 14 closed bar s.d. trigger bar; dibekukan di entry |
| `SL0` | SL server-side parent: 1.5 x ATR0 di balik signal extreme |
| `R0` | `abs(E - SL0)`, dibekukan; tidak dihitung ulang |
| `Level_ref` | R2: ambang breakout yang di-close. R1: level swept yang di-reclaim |
| `t_act` | Bar M15 pertama yang memenuhi trigger di bawah |

Trade tanpa E/ATR0/SL0/R0/Level_ref lengkap dieksklusi dari semesta paired sebagai `missing_record` (tidak diimputasi).

## 2. Trigger utama (satu-satunya definisi, M15 close-confirmed)

```
trigger(t) = belum latched
  AND posisi masih terbuka pada close bar t (SL0 intrabar bar t = batal)
  AND t >= entry_bar
  AND d * (Close_t - E) >= 1.00 * R0
```

- Ambang `1.00R` terikat ke aktivasi L2/L3 invariant (floating +1.0R). Usulan BE-awal <1.0R (0.5R) DITOLAK sebagai lengan eligible-adopsi oleh risk brief: pada payoff simetris baseline positif, BE-awal selalu menurunkan mean kecuali cushion terbukti selektif paired (alpha >> beta). Lengan <1.0R hanya boleh eksploratori, tidak eligible PASS adopsi.
- Spike/wick intrabar saja TIDAK memicu. BE efektif mulai open bar t_act+1 (tidak ada fill retroaktif).
- Swing-internal-close (pivot 3-bar) dicatat sebagai telemetri diagnostik saja, BUKAN trigger v0 (definisi pivot menambah variabel bebas).

## 3. Dua placement kandidat (lengan terpisah, bukan tuning)

Buffer biaya beku pada bar aktivasi:
```
C_act = SpreadPrice_act + CommPrice_act
SpreadPrice_act = spread_points[t_act] * point_size_adapter   (point=0.001 XAUUSDm)
CommPrice_act = commission_roundtrip_USD / (contract_size * lots)  (saat ini 0 = batas bawah proxy, S1 belum pinned)
```

Kandidat 1 — Cost-Buffered Entry BE (`BE_C`):
```
long : BE_C = E + 1.00 * C_act
short: BE_C = E - 1.00 * C_act
```
Label: PROXY_ONLY sampai komisi+slippage ter-pin dari S1 capture operator. Jebakan referensi: long fill di ask, BE terpicu di bid -> wajib namai harga fill secara eksplisit di simulator.

Kandidat 2 — Structure/ATR-Cushioned BE (`BE_S`):
```
long : BE_S_raw = Level_ref - 0.25 * ATR0 ;  BE_S = max(BE_S_raw, BE_C)
short: BE_S_raw = Level_ref + 0.25 * ATR0 ;  BE_S = min(BE_S_raw, BE_C)
```
Feasibility: hanya diterapkan bila long `SL0 < BE < Close[t_act]` (short mirror); selain itu `no-op` dicatat infeasible. Sekali latched, BE tidak pernah digeser/dilonggarkan. Event `BE_stop < fill` dicatat `STRUCTURAL_TIGHTEN`, bukan `TRUE_BE`.

Ablasi: `T0` parent tanpa #13, `T1` parent+BE_C, `T2` parent+BE_S. Semesta & fill parent identik per strata R1/R2 (dilarang pool strata untuk klaim R4).

## 4. Slot terhadap exit 5 lapis (invariant)

Slot = L1.5: sesudah L1 fixed SL/TP, mendahului L2/L3 secara waktu arming, TIDAK menggantikan lapis mana pun.

Urutan evaluasi per close M15 (terkunci):
1. L5 regime-H4 / rollover 15m / L4 time-8-bar bila terpicu -> exit; #13 tidak arm pada bar itu.
2. Trigger #13; modify SL server-side ke harga BE kandidat.
3. L3 partial 50% dan L2 trailing pada +1.0R tetap dievaluasi sesudahnya; bar sama melompati +1.0R -> keduanya tetap terpicu pada close itu.
4. Sesudah L2 aktif, SL efektif = yang lebih ketat antara BE-latch dan trailing-SL (max long / min short), monoton mengetat; BE tidak pernah melonggarkan trailing.

Urutan live mutasi (belum ter-pin untuk demo): satu target SL tunggal (paling protektif) -> modify SATU kali -> read-back POSITION_SL/volume -> partial 50% -> read-back ulang. Mismatch `POSITION_SL == 0` atau tak cocok target -> CRITICAL, entry baru dilarang.

## 5. Variabel bebas terkunci (pre-register, tanpa optimasi di R4)

| Var | Nilai | Status |
|---|---|---|
| `r_act` | `1.00 x R0` | terkunci invariant L2/L3 |
| `k` (cushion) | `0.25 x ATR0` | terkunci, bukan tuning |
| `buffer_scale` | `1.00` | definisi biaya |

ATR0/R0/C_act/Level_ref/point/contract adalah turunan beku/adapter, bukan variabel bebas #13. Perubahan nilai mana pun = versi spec baru.

## 6. Broker guardrail (wajib sebelum demo; sekarang UNVERIFIED)

- `SYMBOL_TRADE_STOPS_LEVEL` dan `SYMBOL_TRADE_FREEZE_LEVEL` XAUUSDm BELUM ter-pin di adapter. Pre-flight: jarak live >= max(stops, freeze) + spread_live. Gagal -> skip BE bar itu, posisi tetap SL lama, entry baru PAUSED.
- Modify dilarang saat mendekati rollover (force-close 20:44 summer / 21:44 winter UTC mendahului semua modify). BE close-confirmed sesudah cutoff modify -> dibatalkan, bukan ditunda.
- Deadband/cooldown modify (usulan brief: >=30 poin / >=5 detik / maks 1 attempt per bar) BELUM ter-pin resmi -> UNVERIFIED, tidak boleh dianggap aktif.
- Agent DILARANG memanggil PositionModify/order_send pada fase ini. Jalur demo masa depan = checklist operator-only manual dengan read-back POSITION_SL/TP/volume.

## 7. Transferability

Semua ambang dimensionless (xR0, xATR0, biaya per harga). Transfer sah hanya bila adapter memasok point_size/contract_size + definisi ATR14 closed-bar identik + CommPrice terkonversi. Beban biaya `C_act/ATR0` wajib dilapor per instrumen; bila median beban >= ambang trigger, transfer GAGAL untuk adapter itu. PASS tidak boleh dipinjam lintas instrumen/strata. NAS100/EURUSD tetap CONTEXT_ONLY.

## 8. Kriteria R4 (paired, dari brief backtest+risk)

PASS (maks `SMOKE_PASS_PROXY_ONLY`) hanya bila SEMUA lolos per lengan treatment:
- Tail turun: fraksi net_R <= -0.9R pada subset BE-aktif turun >=2pp vs control, dan tail_all tidak naik >0.5pp.
- DD turun: DD harian virtual turun >=0.25R dan DD_all tidak naik.
- Mean tidak turun: mean_X >= mean_C - 0.02R (pooled dan per strata).
- Median tidak turun: median_X >= median_C - 0.05R (pooled).
- Payoff B layak: B_X >= 1.20 dan B_X >= B_C - 0.10 (definisi B = mean(win)/|mean(loss)|).
- Anti-amputasi: fraksi BE-exit sebelum TP <= 60% dari event BE-aktif.
- Edge dasar ada: mean control > 0 dan mean treatment > 0.
- Sampel: n_pooled >= 40 dan n_per_set >= 15 (guardrail); di bawah itu INSUFFICIENT (tidak PASS).

Satu gagal -> REJECT untuk lengan itu. Tidak ada pemilihan A-vs-B pasca-hoc, tidak ada kompensasi antar-kriteria. Hand-check 3 event (BE_HIT, TP-setelah-BE, GAP_SL) wajib cocok persis reason/harga/R sebelum run penuh.

## 9. Urutan pipeline

R0 smoke -> R1 sweep-reclaim -> R2 squeeze -> R3 audit jangkauan -> R4 paired (#13). Task aktif ini hanya R0+R1. R2/R3/R4 adalah task terpisah; jangan jalankan sekarang.

## 10. Evidence labels

| Claim | Label |
|---|---|
| Aktivasi L2/L3 +1.0R, partial 50%, SL 1.5xATR14, rollover 15m | FACT invariant-cheatsheet |
| Spread median 200 / p90 260 poin XAUUSDm | FACT adapter (sampel) |
| Komisi/slippage distribusi | UNKNOWN (sampel demo 0.00 saja) |
| Edge BE presisi > control | HYPOTHESIS (belum diuji paired) |
| stops/freeze level XAUUSDm | UNVERIFIED (belum ter-pin) |
