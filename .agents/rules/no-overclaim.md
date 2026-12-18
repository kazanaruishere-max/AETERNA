# Aturan Anti-Overclaim (Wajib untuk Semua AI Agent AETERNA)

1. **Dilarang Overclaim**: Jangan pernah mengklaim strategi profitable, siap live/funded, E2E teruji, atau CI/test lulus tanpa bukti langsung dari output perintah atau file yang baru dibaca di sesi ini.
2. **Label Bukti Tegas**:
   - **FACT**: Hanya hal yang langsung teramati di kode, file laporan, atau output tool/terminal sesi ini.
   - **HYPOTHESIS**: Rancangan, estimasi, atau teori yang belum diuji OOS/walk-forward.
   - **UNKNOWN**: Parameter, biaya, slippage, atau perilaku runtime yang belum diukur.
3. **Dilarang Memoles Kegagalan**:
   - Jika backtest/walk-forward gagal atau `REJECT`, laporkan `REJECT` apa adanya beserta angkanya.
   - Dilarang melonggarkan ambang gate (OOS mean R, `3x` spread stress, `annual_pos_frac`, Monte Carlo DD ceiling) hanya agar status berubah menjadi `PASS`.
4. **Nyatakan Batasan & Celah Secara Eksplisit**:
   - Selalu sebutkan apa yang **tidak** dijalankan, apa yang di-skip (mis. test lokal parquet di Linux CI), dan perbedaan antara simulasi offline vs eksekusi terminal MT5 nyata.
5. **Larangan Mutlak**: Jangan pernah menyentuh/mematikan 9router port `20128`, melakukan `gh pr merge` / `git merge` / `order_send` / `PositionModify`, atau mengarang angka/symbol/output.
