# BTCUSD 24/7 Alpha Backtest Report (2017–2026 Binance 4h)

> Verdict: **REJECT** | Proportional Cost: `1x = max($12, 10bps)`, `3x = max($36, 30bps)` | Holdouts (`Pre-2020`, `Recency 24–26`) locked.

## Stage 1 — Fixed-Structure Alpha Comparison (`2020–2023` Dev)
| Hypothesis | Exit | Dev `1x` / `3x` | Pre-2020 (`17–19`) | Recency (`24–26`) | Stage 1 |
| :--- | :--- | :--- | ---: | ---: | :--- |
| `BTC_TREND_HURST_V1` | `FIXED` | `+0.1646R` / `+0.0999R` (`n=184`) | `+0.3261R` (`n=111`) | `-0.0850R` (`n=143`) | **False** |
| `BTC_TREND_HURST_V1` | `BE_TRAIL_1_5` | `+0.0734R` / `+0.0218R` (`n=209`) | `+0.1575R` (`n=123`) | `+0.0321R` (`n=162`) | **True** |
| `BTC_SQUEEZE_EXPANSION_V1` | `FIXED` | `+0.2765R` / `+0.1981R` (`n=119`) | `+0.2712R` (`n=81`) | `+0.1776R` (`n=101`) | **True** |
| `BTC_SQUEEZE_EXPANSION_V1` | `BE_TRAIL_1_5` | `+0.1794R` / `+0.1161R` (`n=119`) | `+0.0964R` (`n=86`) | `+0.0907R` (`n=104`) | **True** |
| `BTC_EMA_PULLBACK_MOMENTUM_V1` | `FIXED` | `+0.1271R` / `+0.0687R` (`n=209`) | `+0.1032R` (`n=127`) | `+0.0578R` (`n=166`) | **True** |
| `BTC_EMA_PULLBACK_MOMENTUM_V1` | `BE_TRAIL_1_5` | `+0.1080R` / `+0.0500R` (`n=260`) | `+0.1154R` (`n=156`) | `+0.0332R` (`n=200`) | **True** |

## Stage 2 — Sensitivity Surface (`BTC_SQUEEZE_EXPANSION_V1` / `FIXED`)
- Neighbors: `8` | Positive `1x`: `100.0%` | Mean `1x`: `+0.1857R` | Mean `3x`: `+0.1019R` | **Pass**: `True`

## Stage 3 — Tight Rolling Walk-Forward (`2020–2026`)
- `n_oos=191` (`32.3/yr`) | `WF 1x=+0.1389R` | `WF 3x=+0.0575R` | `Falsifier=REJECT` (`annual_pos=0.67`) | **Pass**: `False`

## Stage 4 — 1,000x Monte Carlo Funded DD & Streak
- Recommended Risk: `0.00%` | `p95 Max-DD=99.00%` | `p95 Max Consec Losses=16` | **Pass**: `False`
- Table: `{'0.25%': {'p95_max_dd_pct': 7.72, 'median_net_pct': 6.89}, '0.35%': {'p95_max_dd_pct': 10.67, 'median_net_pct': 9.68}, '0.50%': {'p95_max_dd_pct': 14.95, 'median_net_pct': 13.88}, '1.00%': {'p95_max_dd_pct': 27.98, 'median_net_pct': 28.0}}`

## H1 Check — `BTC_SQUEEZE_EXPANSION_V1 (FIXED)` (`2017–2026` Binance 1h, Fixed Structure)
- **Verdict**: **REJECT** | Config: `{'family': 'BTC_SQUEEZE_EXPANSION_V1', 'lookback': 24, 'sl_mult': 2.5, 'rr_target': 2.5, 'exit_mode': 'FIXED', 'hurst_min': 0.5, 'max_hold': 96}`
- **Stage 1**: Dev `1x=+0.1071R` / `3x=-0.0199R` | Pre2020 `1x=+0.2036R` (`n=189`) | Rec24-26 `1x=+0.0430R` (`n=286`) | **Pass**: `False`
- **Stage 2**: `{'n_neighbors': 8, 'positive_1x_frac': 1.0, 'mean_1x_r': 0.0657, 'mean_3x_r': -0.0769, 'passed': False}`
- **Stage 3**: `n_oos=530` (`89.2/yr`) | `WF 1x=+0.0063R` | `WF 3x=-0.1076R` | `Falsifier=REJECT` (`annual_pos=0.67`, `ci_low=-0.1031`) | **Pass**: `False`
- **Stage 4**: Risk=`0.00%` | `p95 DD=99.00%` | `p95 streak=21` | **Pass**: `False`
- **Table**: `{'0.10%': {'p95_max_dd_pct': 6.17, 'median_net_pct': 0.26}, '0.15%': {'p95_max_dd_pct': 9.14, 'median_net_pct': 0.35}, '0.20%': {'p95_max_dd_pct': 12.03, 'median_net_pct': 0.42}, '0.25%': {'p95_max_dd_pct': 14.85, 'median_net_pct': 0.46}, '0.35%': {'p95_max_dd_pct': 20.26, 'median_net_pct': 0.47}, '0.50%': {'p95_max_dd_pct': 27.83, 'median_net_pct': 0.3}}`