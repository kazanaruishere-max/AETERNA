# pyright: reportMissingTypeStubs=false, reportPrivateUsage=false
"""Tests for append-only lab history recorder, auto-rebuild hooks, and upgraded HTML lab."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

import pytest

from scripts import lab_history


def _extract_inline_lab_data(html: str) -> dict[str, Any]:
    match = re.search(
        r"window\.__AETERNA_LAB_DATA__\s*=\s*(\{.*?\});\s*</script>",
        html,
        flags=re.DOTALL,
    )
    assert match is not None, "Missing inline window.__AETERNA_LAB_DATA__"
    return json.loads(match.group(1).replace("<\\/", "</"))


def _sample_compare_report(
    *, ts: str, fp_cagr: float, fp_pf: float, fp_p95: float
) -> dict[str, Any]:
    return {
        "meta": {
            "generated_utc": ts,
            "generator": "scripts/compare_exness_vs_prop_4sleeve.py",
            "broker_id": "fundingpips",
            "exness_yaml": "config/cost_models.yaml",
            "prop_yaml": "config/cost_models_fundingpips_50k.yaml",
        },
        "status": "PROP_READY_PASS",
        "exness": {
            "sleeves": {
                "XAUUSDm": {
                    "symbol": "XAUUSDm",
                    "rt_bps": 0.94,
                    "n_trades": 412,
                    "mean_swap_r": -0.02,
                    "mean_net_1x_r": 0.1715,
                    "sum_net_1x_r": 70.676,
                    "pf_1x": 1.413,
                    "win_rate_pct": 58.01,
                }
            },
            "profiles": {
                "adjusted_012_cons": {
                    "total_trades": 412,
                    "trades_per_week": 1.2,
                    "cagr_pct": 4.3,
                    "net_profit_pct": 33.96,
                    "profit_factor_trade": 1.284,
                    "recovery_factor": 9.76,
                    "max_empirical_dd_pct": 3.0,
                    "mc_p95_max_dd_pct": 4.7,
                    "mc_p99_daily_loss_pct": 0.31,
                    "green_months_all": {"pct_green": 67.86},
                    "pass_p95_dd_lt_6": True,
                    "pass_daily_loss_lt_2": True,
                }
            },
        },
        "prop_50k": {
            "sleeves": {
                "XAUUSDm": {
                    "symbol": "XAUUSD",
                    "rt_bps": 1.58,
                    "n_trades": 412,
                    "mean_swap_r": -0.021,
                    "mean_net_1x_r": 0.1654,
                    "sum_net_1x_r": 68.128,
                    "pf_1x": 1.396,
                    "win_rate_pct": 58.01,
                }
            },
            "profiles": {
                "adjusted_012_cons": {
                    "total_trades": 412,
                    "trades_per_week": 1.2,
                    "cagr_pct": fp_cagr,
                    "net_profit_pct": 30.79,
                    "profit_factor_trade": fp_pf,
                    "recovery_factor": 8.86,
                    "max_empirical_dd_pct": 3.04,
                    "mc_p95_max_dd_pct": fp_p95,
                    "mc_p99_daily_loss_pct": 0.31,
                    "green_months_all": {"pct_green": 67.86},
                    "pass_p95_dd_lt_6": fp_p95 < 6.0,
                    "pass_daily_loss_lt_2": True,
                }
            },
        },
    }


def test_append_only_preserves_prior_runs_and_metadata(tmp_path: Path) -> None:
    r1 = _sample_compare_report(
        ts="2026-12-22T05:00:00Z", fp_cagr=3.5, fp_pf=1.22, fp_p95=5.1
    )
    r2 = _sample_compare_report(
        ts="2026-12-23T05:00:00Z", fp_cagr=3.94, fp_pf=1.258, fp_p95=4.96
    )

    res1 = lab_history.record_lab_run(
        root=tmp_path,
        script_name="scripts/compare_exness_vs_prop_4sleeve.py",
        strategy_id="PORTFOLIO_4SLEEVE",
        broker_venue="fundingpips_50k",
        report=r1,
        source_artifact="data/r1.json",
        git_commit="aaa1111",
        git_branch="main",
    )
    res2 = lab_history.record_lab_run(
        root=tmp_path,
        script_name="scripts/compare_exness_vs_prop_4sleeve.py",
        strategy_id="PORTFOLIO_4SLEEVE",
        broker_venue="fundingpips_50k",
        report=r2,
        source_artifact="data/r2.json",
        git_commit="bbb2222",
        git_branch="main",
    )
    assert len(res1) == 2 and all(added for _, added in res1)
    assert len(res2) == 2 and all(added for _, added in res2)

    runs = lab_history.load_runs(tmp_path)
    assert len(runs) == 4  # 2 venues x 2 runs, zero overwrite
    assert runs[0]["timestamp_utc"] == "2026-12-22T05:00:00Z"
    assert runs[0]["timestamp_wib"] == "2026-12-22T12:00:00+07:00"
    assert runs[0]["git_commit"] == "aaa1111"
    assert runs[0]["git_branch"] == "main"
    assert runs[0]["schema_version"] == lab_history.SCHEMA_VERSION
    assert runs[2]["timestamp_utc"] == "2026-12-23T05:00:00Z"
    assert runs[2]["timestamp_wib"] == "2026-12-23T12:00:00+07:00"
    assert runs[2]["git_commit"] == "bbb2222"
    # Verify run 1 detail JSON file still intact and distinct from run 2
    d1 = tmp_path / str(runs[1]["detail_file"])
    d2 = tmp_path / str(runs[3]["detail_file"])
    assert d1.exists() and d2.exists() and d1 != d2


def test_idempotent_backfill_and_rebuild(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    report = _sample_compare_report(
        ts="2026-12-23T05:42:21Z", fp_cagr=3.94, fp_pf=1.258, fp_p95=4.96
    )
    (data_dir / "exness_vs_fundingpips_4sleeve_report.json").write_text(
        json.dumps(report), encoding="utf-8"
    )
    (data_dir / "forensic_audit.json").write_text(
        json.dumps(
            {
                "meta": {
                    "generated_utc": "2026-12-23T14:33:08Z",
                    "generator": "scripts/forensic_audit.py",
                },
                "verdict": "PASS",
                "counts": {"critical": 0, "warn": 1, "total": 1},
                "findings": [
                    {
                        "check": "HARDCODE",
                        "severity": "WARN",
                        "title": "w",
                        "evidence": "e",
                        "detail": "d",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    bf1 = lab_history.backfill_existing_reports(tmp_path)
    bf2 = lab_history.backfill_existing_reports(tmp_path)
    assert bf1["appended"] == 3  # exness + fundingpips_50k + forensic
    assert bf2["appended"] == 0
    assert bf2["skipped_duplicates"] == 3

    out1 = lab_history.rebuild_lab_html(tmp_path, generated_at="2026-12-23T15:00:00Z")
    out2 = lab_history.rebuild_lab_html(tmp_path, generated_at="2026-12-23T15:00:00Z")
    assert out1 == out2
    assert len(lab_history.load_runs(tmp_path)) == 3


def test_anti_dummy_missing_fields_stay_none_and_render_na(tmp_path: Path) -> None:
    incomplete = {
        "meta": {"generated_utc": "2026-12-22T14:49:39Z"},
        "status": "NEEDS_FTMO_PROBE",
        "missing_fields_count": 39,
    }
    lab_history.record_lab_run(
        root=tmp_path,
        script_name="scripts/compare_exness_vs_ftmo_4sleeve.py",
        strategy_id="PORTFOLIO_4SLEEVE_FTMO",
        broker_venue="ftmo_50k",
        report=incomplete,
        source_artifact="data/exness_vs_ftmo_4sleeve_report.json",
    )
    runs = lab_history.load_runs(tmp_path)
    assert len(runs) == 1
    assert runs[0]["verdict"] == "NEEDS_FTMO_PROBE"
    assert runs[0]["metrics"]["portfolio"].get("cagr_pct") is None
    assert runs[0]["metrics"]["series"] is None
    assert "INCOMPLETE_BROKER_SPECS_NO_DUMMY_NUMBERS" in runs[0]["honesty_flags"]

    html_path = lab_history.rebuild_lab_html(
        tmp_path, generated_at="2026-12-23T15:00:00Z"
    )
    html = html_path.read_text(encoding="utf-8")
    assert "N/A" in html
    assert "Synthetic curves are strictly forbidden" in html
    lab_data = _extract_inline_lab_data(html)
    assert lab_data["runs_count"] == 1
    assert lab_data["runs"][0]["metrics"]["series"] is None


def test_hook_failure_logs_warning_and_never_swallows_silently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _boom(**kwargs: Any) -> Any:
        raise RuntimeError("disk full simulated")

    monkeypatch.setattr(lab_history, "record_lab_run", _boom)
    with caplog.at_level(logging.WARNING, logger="aeterna.lab_history"):
        res = lab_history.record_and_rebuild_lab(
            root=tmp_path,
            script_name="scripts/fake.py",
            strategy_id="FAKE",
            broker_venue="exness",
            report={"verdict": "PASS"},
        )
    assert res["ok"] is False
    assert "disk full simulated" in res["error"]
    assert any("disk full simulated" in rec.message for rec in caplog.records)
    assert "[WARN] lab_history hook failed" in capsys.readouterr().err


def test_rendered_html_embeds_both_historical_runs_inline(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "cost_models_fundingpips_50k.yaml").write_text(
        "probe_status: VERIFIED\n"
        "challenge_rules_50k:\n"
        "  internal_p95_dd_target_pct: 6.0\n"
        "  internal_daily_loss_cap_pct: 2.0\n"
        "instruments:\n"
        "  XAUUSD:\n"
        "    slippage_source: ASSUMPTION_EXNESS_BASELINE\n",
        encoding="utf-8",
    )
    r_old = _sample_compare_report(
        ts="2026-12-20T05:00:00Z", fp_cagr=3.1, fp_pf=1.18, fp_p95=5.4
    )
    r_new = _sample_compare_report(
        ts="2026-12-23T05:42:21Z", fp_cagr=3.94, fp_pf=1.258, fp_p95=4.96
    )
    (data_dir / "exness_vs_fundingpips_4sleeve_report.json").write_text(
        json.dumps(r_new), encoding="utf-8"
    )
    lab_history.record_lab_run(
        root=tmp_path,
        script_name="scripts/compare_exness_vs_prop_4sleeve.py",
        strategy_id="PORTFOLIO_4SLEEVE",
        broker_venue="fundingpips_50k",
        report=r_old,
        git_commit="111aaaa",
    )
    lab_history.record_lab_run(
        root=tmp_path,
        script_name="scripts/compare_exness_vs_prop_4sleeve.py",
        strategy_id="PORTFOLIO_4SLEEVE",
        broker_venue="fundingpips_50k",
        report=r_new,
        git_commit="222bbbb",
    )
    html_path = lab_history.rebuild_lab_html(
        tmp_path, generated_at="2026-12-23T15:00:00Z"
    )
    html = html_path.read_text(encoding="utf-8")

    # All required tabs exist in self-contained HTML
    for label in (
        "OVERVIEW",
        "HISTORY &amp; DIFF",
        "PORTFOLIO",
        "STRATEGY",
        "BACKTEST",
    ):
        assert label in html

    lab_data = _extract_inline_lab_data(html)
    assert lab_data["runs_count"] == 4
    commits = {r["git_commit"] for r in lab_data["runs"]}
    assert commits == {"111aaaa", "222bbbb"}
    wib_dates = {r["timestamp_wib"][:10] for r in lab_data["runs"]}
    assert wib_dates == {"2026-12-20", "2026-12-23"}
    assert "ASSUMPTION_EXNESS_BASELINE" in json.dumps(lab_data["runs"])
    assert (
        lab_data["latest_compare"]["prop_50k"]["profiles"]["adjusted_012_cons"][
            "cagr_pct"
        ]
        == 3.94
    )
