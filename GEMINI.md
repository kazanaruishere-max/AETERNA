# GEMINI.md — Thin Context Bridge for AETERNA Quant (`agy` / Antigravity CLI)

Dokumen ini adalah jembatan konteks ringkas (<120 baris) agar `agy` tidak menduplikasi 11 playbook di `.opencode/agents/`. Baca dokumen ini + file SSOT sesuai kebutuhan.

---

## 1. Hard Invariants (Non-Negotiable)

| Parameter / Aturan | Nilai Resmi |
| :--- | :--- |
| Risiko per trade (`risk_per_trade_pct`) | `0.5%` (kalibrasi aktif: XAU `0.25%`, NAS100 `0.15%`) |
| Daily loss circuit breaker (`max_daily_loss_pct`) | `2.0%` |
| Hard drawdown killswitch (`max_drawdown_killswitch_pct`) | `10.0%` (target portofolio `p95 DD < 6.0%`) |
| Posisi terbuka serentak / trade per hari / min R:R | `1` / `5` / `2.0` |
| Zero LLM di produksi | Inferensi, sizing, dan eksekusi 100% deterministik |
| Larangan mutlak | `gh pr merge`, `git merge`, `order_send`, `PositionModify`, mematikan 9router (`localhost:20128`) |
| Python runner | Wajib `uv run python` |
| Repo boundary | Development di `AETERNA`; dilarang push harian ke `OpenAeterna` |

Sumber kanonik: `docs/aeterna/invariant-cheatsheet.md`, `docs/aeterna/agent-state.md`, `docs/aeterna/REPO_BOUNDARY.md`.

---

## 2. Single Source of Truth — Data & Diagnostic Artifacts

| Artefak | Peran | Status / Cara Pakai |
| :--- | :--- | :--- |
| `docs/aeterna/agent-state.md` | State fase, `active_task`, `allowed_paths`, gate status | Baca pertama; jika `active_task=null`, audit read-only |
| `docs/dashboard/aeterna_lab.html` | Visual Diagnostic Lab (3 tab: `PORTFOLIO`, `STRATEGY`, `BACKTEST`) | Output read-only dari `scripts/render_quant_dashboard.py` |
| `data/diagnostic_summary.json` | Ringkasan anatomi MAE/MFE, exit `TP/SL/BE_TRAIL/MAX_HOLD`, cost waterfall, plateau DEV | **Wajib dibaca** AI agent sebelum diagnosis/strategi |
| `data/forensic_audit.json` | Output 5 cek keras (`LINEAGE`, `COVERAGE`, `SPEC_SWAP_CORR`, `DB_SYNC`, `HARDCODE`) | Output dari `scripts/forensic_audit.py` |
| `data/trading.db` | Runtime SQLite WAL (`?mode=ro` untuk audit) | Sumber Tab 1 (`DEMO` vs `REAL` terpisah keras) |
| `data/calibrated_profiles_xau_btc.json` | Profil terkalibrasi XAUUSD (`CALIBRATED_PASS`) & BTCUSD (`REJECT`) | Acuan Task #6 |
| `data/eur_nas_calibration_report.json` | Profil terkalibrasi NAS100 (`CALIBRATED_PASS`) & EURUSD (`REJECT`) | Acuan Task #8 |
| `data/portfolio_xau_nas_report.json` | Simulasi portofolio XAUUSD + NAS100 (`PORTFOLIO_PASS`) | Korelasi trade `-0.0433`, `p95 DD 5.51%` |

Regenerasi Visual Lab + summary JSON:
```powershell
uv run python scripts/render_quant_dashboard.py
```

---

## 3. On-Demand Pointers ke 11 Playbook `.opencode/agents/`

Jangan salin isi file-file ini ke `.gemini/`; baca hanya playbook yang relevan dengan tugas:

| Domain | Playbook Kanonik |
| :--- | :--- |
| Arsitektur, strategi bisnis, task packet, keputusan fase | `.opencode/agents/aeterna-lead.md` |
| Audit independen, test, lint, RTM, verdict `MERGE_READY` | `.opencode/agents/aeterna-verifier.md` |
| Skema SQLite WAL, batas modul, ADR | `.opencode/agents/aeterna-architect.md` |
| Engine backtest (Rust/PyO3), slippage, MC, walk-forward | `.opencode/agents/aeterna-backtest.md` |
| Desain strategi deterministik & exit geometry | `.opencode/agents/aeterna-strategy.md` |
| Risk gate, state machine berita, exit 5 lapis, watchdog | `.opencode/agents/aeterna-risk.md` |
| Riset literatur/paper, falsifikasi klaim eksternal | `.opencode/agents/aeterna-research.md` |
| Ingestion data MT5/OANDA/Binance & kualitas Parquet | `.opencode/agents/aeterna-ingestion.md` |
| Secret, DPAPI, auth Telegram, supply chain | `.opencode/agents/aeterna-security.md` |
| Eksekusi MT5 Exness & Telegram C&C (dorman s.d. P4) | `.opencode/agents/aeterna-execution.md` |
| Builder EA MQL5 berbasis bukti & invariant | `.opencode/agents/aeterna-ea-builder.md` |

Skill protokol lokal: `.opencode/skills/aeterna-{task-protocol,invariants,milestone-gate,verify,handoff}/SKILL.md`.

---

## 4. Mandatory Pre-Audit & Pre-Strategy Gate

Sebelum memulai audit, diagnosis performa, atau mengusulkan/menulis strategi baru:

1. **Baca `data/diagnostic_summary.json`** — dilarang menebak metrik, exit chokehold, atau cost drag. Jika data belum ada, tulis eksplisit `NO DATA / UNVERIFIED`.
2. **Jalankan deterministic forensic gate:**
   ```powershell
   uv run python scripts/forensic_audit.py
   ```
   Exit code `1` berarti ada temuan `CRITICAL` (`LINEAGE`, `COVERAGE`, `SPEC_SWAP_CORR`, `DB_SYNC`, atau `HARDCODE`) yang wajib diungkap sebelum mengeluarkan verdict.
3. **Verifikasi keselamatan ekosistem:**
   ```powershell
   uv run python scripts/verify_ecosystem.py --safety
   ```
4. **Dilarang overengineering** (tanpa Dupire/SABR/Heston/CWT rawan lookahead) dan **dilarang data dummy**.
5. **ZERO-HARDCODE RULE:** Setiap parameter instrumen, broker cost/swap, exit policy, session, dan risk limit WAJIB dibaca dari SSOT config (`config/cost_models.yaml`, `config/validation_gates.yaml`, `instruments/*/adapter.yaml`, `instrument_registry.py`) dengan fail-fast jika kosong. Dilarang menulis magic number/asumsi 1 instrumen di engine atau backtester. Setiap PR/task WAJIB lolos `uv run python scripts/forensic_audit.py` tanpa pelanggaran `HARDCODE` baru.
