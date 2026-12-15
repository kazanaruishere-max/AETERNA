# Strategy Spec Gate — AETERNA Quant (docs/aeterna/strategy-spec-gate.md)

Dokumen ini adalah gerbang strategi untuk semua agen AETERNA. Tujuannya mencegah
kesalahan proses berulang: melompat ke walk-forward/backtest besar sebelum
strategi benar-benar terdefinisi.

## 1. Hard Rule

**Dilarang** merencanakan atau menjalankan walk-forward, optimasi parameter,
Monte Carlo untuk promosi, canary, atau klaim performa sebelum gate ini
berstatus `PASS`.

Jika gate belum `PASS`, status wajib `BLOCKED` dengan daftar field yang hilang.
Hasil S0 (tanpa biaya/slippage) hanya boleh dipakai sebagai smoke/falsifier
murah, bukan bukti eksekusi.

## 2. Trading Style (wajib dipilih, tidak boleh ambigu)

Pilih tepat satu:

| Style | Definisi kerja | Konsekuensi wajib |
|---|---|---|
| `scalp` | Tahan menit, frekuensi tinggi, target kecil dekat spread | Wajib buktikan edge > spread+commission+slippage; S1 wajib sebelum optimasi. |
| `day_trade` | Masuk-keluar dalam hari kalender yang sama; tanpa overnight/weekend | Wajib session UTC eksplisit, DST/rollover fail-closed, flat sebelum daily break. |
| `intraday` | Masuk-keluar dalam 1 sesi, tanpa overnight | Legacy alias untuk sub-window intraday; gunakan `day_trade` untuk lane harian penuh. |
| `swing` | Tahan >1 sesi/hari | Wajib model swap/gap/weekend; mulai dari `BLOCKED` bila invariant rollover belum terpenuhi. |

Jika style tidak dipilih atau hanya ditulis “day/scalp” tanpa holding time dan
frekuensi target, gate = `BLOCKED`.

## 3. Required Strategy Spec (semua mandatory)

```yaml
strategy_spec:
  strategy_id: "<instrument>_<style>_<family>_v0"
  instrument_id: "XAUUSD | EURUSD | NAS100 | ..."
  venue: "Exness MT5 <exact_symbol>"
  session_utc: "<open-close UTC + daily break>"
  trading_style: scalp | day_trade | intraday | swing
  horizon: "H4 regime / H1 setup / M15 trigger (atau eksplisit lain)"
  edge_payer: "<siapa yang rugi sehingga ada edge>"
  setup: "<kondisi pasar yang dicari, terukur>"
  trigger: "<event bar/tick yang memicu entry>"
  invalidation: "<kondisi yang membatalkan tesis sebelum SL>"
  exits: "SL/TP + trailing/partial/time/regime/rollover sesuai invariant"
  risk: "0.5% risk, max 1 posisi, max 5 trade/hari, min RR 2.0"
  cost_model:
    S1_status: UNKNOWN | PINNED
    spread: "points/distribusi + sumber"
    commission: "USD/lot + sumber atau UNKNOWN"
    slippage: "points/distribusi + sumber atau UNKNOWN"
  data_window: "<start..end, TF, venue symbol>"
  cheapest_falsification: "<uji termurah + ambang gagal angka>"
  kill_criteria: "<PF/expectancy/DD/invariant yang menghentikan lane>"
```

Field kosong, `TBD`, atau hanya nama strategi = `BLOCKED`.

## 4. Gate Checklist (PASS hanya jika semua YA)

1. Style terpilih dan konsisten dengan session/hold.
2. Edge payer dinyatakan tanpa jargon retail kosong.
3. Setup dan trigger terpisah (filter ≠ entry engine).
4. Invalidation ada sebelum SL.
5. Exit geometry patuh 5 lapis + rollover 15 menit (Tier A live default: `1.0R/8-bar M15`; Tier B research boleh menguji horizon `H1/H4` serta `L3 >= 1.5R` atau `disabled`).
6. Risiko patuh invariant (0.5% / 2.0% / 10.0% / 1 / 5 / RR 2.0), zero LLM produksi.
7. Ada data window dan sumber data.
8. Ada falsifier termurah dengan ambang gagal numerik.
9. S1 status dinyatakan jujur; bila `UNKNOWN`, hanya smoke/falsifier, bukan walk-forward promosi.

## 5. Output Wajib Agen

Setiap respons strategi/backtest yang menyentuh pengujian wajib memuat:

```yaml
strategy_spec_gate:
  status: PASS | BLOCKED
  trading_style: scalp | day_trade | intraday | swing | MISSING
  missing_fields: []
  next_cheapest_test: "<uji termurah atau BLOCKED>"
```

## 6. Anti-Pattern (langsung BLOCKED)

- “Adapter/data selesai → rencanakan walk-forward.”
- “Hipotesis bernama → backtest besar.”
- “S0 positif → strategi bagus.”
- “Scalp” tanpa bukti edge > biaya.
- Parameter banyak (>12) tanpa justifikasi dan falsifier.
- News/session `UNKNOWN` tetapi tetap entry.
