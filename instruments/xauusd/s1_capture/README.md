# XAUUSD S1 capture inbox

Tempatkan SATU file redacted JSON di folder ini:

```text
xauusd_s1_capture_redacted.json
```

Isi minimal:

- `symbol = XAUUSDm`
- `trade_mode = DEMO`
- `approval_ref`
- `raw_export_sha256`
- `captured_utc`
- `session_window_ok = true`
- `news_state = NORMAL`
- `spread_state = NORMAL`
- `expected_volume_lot = 0.01`
- `contract_snapshot.point = 0.001`
- `contract_snapshot.tick_value_usd_per_point_per_lot = 0.1`
- 6 deal rows untuk 3 round-trip: `IN` + `OUT`, semua volume `0.01`

Setiap deal wajib berisi:

- `time_utc`
- `type` (`BUY`/`SELL`)
- `entry` (`IN`/`OUT`)
- `volume`
- `requested_price`
- `price`
- `commission`
- `swap`
- `fee`
- `spread_at_send_points` atau `spread_at_fill_points`

Jangan taruh raw MT5 export mentah di repo. Folder ini hanya untuk JSON redacted yang siap divalidasi validator.

Jalankan setelah file tersedia:

```powershell
uv run python scripts/validate_s1_capture.py instruments/xauusd/s1_capture/xauusd_s1_capture_redacted.json
```
