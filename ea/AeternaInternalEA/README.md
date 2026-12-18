# AeternaInternalEA (Internal Execution Bridge Track)

EA MQL5 khusus internal AETERNA untuk mengeksekusi sinyal tervalidasi dari Python Core + Go Watchdog (`FILE_COMMON\aeterna_signal_queue.json`) langsung di terminal MT5 akun Demo / 50k, terpisah dari **Public Buyer EA** (`ea/AeternaEA/`).

- Default `InpDryRun = true` (aman sampai demo audit `GATE-M5` lulus).
- Menegakkan `MAX_CONCURRENT_POSITIONS = 1`, `SL/TP` wajib, dan `IsInThe5ersNewsWindow(TimeGMT(), 120)`.
- Menulis konfirmasi ke `FILE_COMMON\aeterna_exec_ack.json` untuk rekonsiliasi Python.
