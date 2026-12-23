# AETERNA Visual Diagnostic Lab

Dashboard HTML statis, self-contained, zero-CORS (`file://`), dan append-only history ledger untuk memantau kondisi 4-Sleeve (`XAUUSD`, `NDX100`, `BTCUSD`, `USDJPY`) pada Exness vs FundingPips.

## Membuka Dashboard

Buka langsung file berikut di browser (tanpa web server):

```text
docs/dashboard/aeterna_lab.html
```

Opsional (server HTTP lokal ringan):

```powershell
uv run python scripts/lab_history.py --serve --port 8765
```

## Backfill & Rebuild Manual

```powershell
# Ingest artefak laporan eksisting (idempoten, anti-duplikasi hash) + rebuild HTML
uv run python scripts/lab_history.py --backfill-existing --rebuild

# Rebuild HTML saja dari data/lab_history/runs.jsonl (cepat, < 0.3s)
uv run python scripts/lab_history.py --rebuild

# Full rebuild termasuk anatomi Parquet MAE/MFE/3D + diagnostic_summary.json
uv run python scripts/render_quant_dashboard.py
```

## Auto-Update Hook 1 Baris untuk Skrip Strategi Baru

Tidak ada daemon atau background watcher. Setiap skrip backtest/riset cukup menambahkan 1 pemanggilan fail-safe di akhir `main()`:

```python
from scripts.lab_history import record_and_rebuild_lab

record_and_rebuild_lab(
    root=args.root.resolve(),
    script_name="scripts/nama_skrip_baru.py",
    strategy_id="NAMA_STRATEGI_V1",
    broker_venue="fundingpips_50k",  # atau "exness"
    report=report_dict,
    source_artifact=str(args.out),
    cost_config="config/cost_models_fundingpips_50k.yaml",
)
```

### Jaminan Hook
- **Append-only:** setiap run baru ditambahkan ke `data/lab_history/runs.jsonl` (dan snapshot detail ke `data/lab_history/runs/<run_id>.json` bila tersedia). Run lama tidak pernah ditimpa.
- **Idempoten:** `payload_hash` (SHA-256) mencegah duplikasi identik saat `--backfill-existing` atau `--rebuild` dijalankan ulang.
- **Fail-safe:** bila perekaman/rebuild gagal, error dicatat eksplisit ke `logging` dan `stderr` (`[WARN] lab_history hook failed ...`), tanpa membatalkan hasil/exit code skrip utama.
- **ZERO-DUMMY:** metrik yang tidak ada pada artefak sumber disimpan sebagai `null` dan dirender sebagai `N/A`.
- **Bypass sementara untuk unit test cepat:** set env `AETERNA_LAB_NO_AUTO_REBUILD=1` atau `AETERNA_LAB_DISABLE_HOOK=1`.

## Skrip yang Sudah Terpasang Hook
- `scripts/compare_exness_vs_prop_4sleeve.py`
- `scripts/simulate_4sleeve_portfolio.py`
- `scripts/simulate_3sleeve_portfolio.py`
- `scripts/recalibrate_symmetrical.py`
- `scripts/falsify_usdjpy_h4.py`
- `scripts/research_btcusd_alpha.py`
- `scripts/forensic_audit.py`
- `scripts/render_quant_dashboard.py`
