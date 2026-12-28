"""Unit tests for the deterministic AETERNA forensic gate (scripts/forensic_audit.py)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from scripts.forensic_audit import main, run_forensic_audit


def _write_clean_repo(tmp_path: Path) -> tuple[Path, Path]:
    (tmp_path / "scripts" / "dashboard").mkdir(parents=True)
    (tmp_path / "scripts" / "dashboard" / "sources.py").write_text("# clean\n", encoding="utf-8")
    (tmp_path / "engine" / "runtime").mkdir(parents=True)
    (tmp_path / "engine" / "runtime" / "instrument_registry.py").write_text(
        '"XAUUSD": InstrumentRuntimeBinding(runtime_ready=True,)\n', encoding="utf-8"
    )
    summary_doc: dict[str, Any] = {
        "portfolio": {
            "correlation": {
                "status": "OK",
                "labels": ["XAUUSDm", "USTECm", "BTCUSDm", "USDJPYm"],
                "values": [
                    [1.0, 0.1, 0.1, -0.2],
                    [0.1, 1.0, 0.2, 0.0],
                    [0.1, 0.2, 1.0, 0.0],
                    [-0.2, 0.0, 0.0, 1.0],
                ],
            }
        },
        "instruments": {
            k: {
                "anatomy_status": "OK",
                "swap_status": "VERIFIED",
                "honesty_flags": [{"id": "is_oos_drop_gt_50", "triggered": False, "value": -10.0}],
                "mae_mfe_quantiles": {},
                "exit_buckets": [],
                "cost_waterfall_r": {},
                "plateau_grid_dev": {},
            }
            for k in ("XAUUSDm", "USTECm", "BTCUSDm", "USDJPYm")
        },
    }
    summary_path = tmp_path / "data" / "diagnostic_summary.json"
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary_doc), encoding="utf-8")

    strat_doc: dict[str, Any] = {
        "strategy_return_correlation": {
            "daily_all_calendar_days": {
                "labels": ["XAUUSDm", "USTECm", "BTCUSDm"],
                "values": [
                    [1.0, 0.01, 0.01],
                    [0.01, 1.0, -0.002],
                    [0.01, -0.002, 1.0],
                ],
            }
        }
    }
    (tmp_path / "data" / "portfolio_3sleeve_report.json").write_text(
        json.dumps(strat_doc), encoding="utf-8"
    )

    db_path = tmp_path / "data" / "trading.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE system_state (id INT, active_positions_count INT, equity_usd REAL, last_updated_utc TEXT)"
    )
    conn.execute("INSERT INTO system_state VALUES (1, 1, 1000.0, '2026-12-22T00:00:00Z')")
    conn.execute("CREATE TABLE trades (timestamp_entry_utc TEXT, timestamp_exit_utc TEXT)")
    conn.execute("INSERT INTO trades VALUES ('2026-12-21T09:00:00Z', NULL)")
    conn.execute("CREATE TABLE signal_observations (id INT)")
    conn.execute("INSERT INTO signal_observations VALUES (1)")
    conn.commit()
    conn.close()
    return summary_path, db_path


def test_clean_fixture_passes_exit_zero(tmp_path: Path) -> None:
    summary_path, db_path = _write_clean_repo(tmp_path)
    out_path = tmp_path / "data" / "forensic_audit.json"
    rc = main(["--root", str(tmp_path), "--summary", str(summary_path), "--db", str(db_path), "--out", str(out_path)])
    assert rc == 0
    report = json.loads(out_path.read_text(encoding="utf-8"))
    assert report["verdict"] == "PASS"
    assert report["counts"]["critical"] == 0


def test_all_five_checks_catch_critical_defects(tmp_path: Path) -> None:
    summary_path, db_path = _write_clean_repo(tmp_path)
    # 1. Stale M15 report lineage
    (tmp_path / "scripts" / "dashboard" / "sources.py").write_text(
        '"primary_report": "ea/Reports/L06_RealTick_Calibrated_732USD/report.html"\n',
        encoding="utf-8",
    )
    # 2 & 3. USDJPYm NO_DATA, XAUUSDm swap UNKNOWN, IS->OOS drop, corr > 0.35
    doc = json.loads(summary_path.read_text(encoding="utf-8"))
    doc["instruments"]["USDJPYm"] = {"anatomy_status": "NO_DATA", "reason": "missing"}
    doc["instruments"]["XAUUSDm"]["swap_status"] = "UNKNOWN"
    doc["instruments"]["XAUUSDm"]["honesty_flags"] = [
        {"id": "is_oos_drop_gt_50", "triggered": True, "value": -65.0}
    ]
    doc["portfolio"]["correlation"]["values"][1][2] = 0.44
    doc["portfolio"]["correlation"]["values"][2][1] = 0.44
    summary_path.write_text(json.dumps(doc), encoding="utf-8")

    # 4. DB sync mismatch, frozen timestamp, zero equity, zero observations
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE system_state SET active_positions_count=0, equity_usd=0.0, last_updated_utc='2026-11-24T00:00:00Z'")
    conn.execute("DELETE FROM signal_observations")
    conn.commit()
    conn.close()

    # 5. Asymmetric XAU cost_px without swap
    (tmp_path / "scripts" / "calibrate_xau_btc.py").write_text('"cost_px": 0.34\n', encoding="utf-8")

    report = run_forensic_audit(tmp_path, summary_path=summary_path, db_path=db_path, generated_at="2026-12-22T00:00:00Z")
    assert report["verdict"] == "FAIL"
    checks = {f["check"] for f in report["findings"] if f["severity"] == "CRITICAL"}
    assert checks == {"LINEAGE", "COVERAGE", "SPEC_SWAP_CORR", "DB_SYNC", "HARDCODE"}
    assert report["counts"]["critical"] >= 8
    # Raw price correlation > 0.35 MUST be WARN (not CRITICAL)
    raw_corr_findings = [
        f for f in report["findings"] if "Raw H4 price return correlation" in f["title"]
    ]
    assert len(raw_corr_findings) == 1
    assert raw_corr_findings[0]["severity"] == "WARN"


def test_strategy_return_correlation_breach_is_critical(tmp_path: Path) -> None:
    summary_path, db_path = _write_clean_repo(tmp_path)
    # Raw price corr high (WARN) + strategy corr high (CRITICAL)
    doc = json.loads(summary_path.read_text(encoding="utf-8"))
    doc["portfolio"]["correlation"]["values"][1][2] = 0.4403
    doc["portfolio"]["correlation"]["values"][2][1] = 0.4403
    summary_path.write_text(json.dumps(doc), encoding="utf-8")

    strat_p = tmp_path / "data" / "portfolio_3sleeve_report.json"
    sdoc = json.loads(strat_p.read_text(encoding="utf-8"))
    sdoc["strategy_return_correlation"]["daily_all_calendar_days"]["values"][1][2] = 0.42
    sdoc["strategy_return_correlation"]["daily_all_calendar_days"]["values"][2][1] = 0.42
    strat_p.write_text(json.dumps(sdoc), encoding="utf-8")

    report = run_forensic_audit(tmp_path, summary_path=summary_path, db_path=db_path, generated_at="2026-12-22T00:00:00Z")
    assert report["verdict"] == "FAIL"
    raw_warn = [f for f in report["findings"] if "Raw H4 price return correlation" in f["title"]]
    strat_crit = [f for f in report["findings"] if "Strategy daily return correlation" in f["title"]]
    assert len(raw_warn) == 1 and raw_warn[0]["severity"] == "WARN"
    assert len(strat_crit) == 1 and strat_crit[0]["severity"] == "CRITICAL"
