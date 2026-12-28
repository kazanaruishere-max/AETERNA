# pyright: reportMissingTypeStubs=false
"""Tests for the AETERNA Visual Diagnostic Lab generator (read-only dashboard)."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from scripts.dashboard.html import render_html
from scripts.dashboard.mt5_report import (
    LEDGER_COLUMNS,
    block_bootstrap,
    build_report,
    parse_deals,
    parse_summary,
)
from scripts.dashboard.sources import build_payload

REPO_ROOT = Path(__file__).resolve().parents[1]


def _td(text: str) -> str:
    return f"<td>{text}</td>"


def _tr(cells: list[str]) -> str:
    return "<tr>" + "".join(_td(c) for c in cells) + "</tr>"


def _deals_table(deal_rows: list[list[str]]) -> str:
    header = [
        "Time",
        "Deal",
        "Symbol",
        "Type",
        "Direction",
        "Volume",
        "Price",
        "Order",
        "Commission",
        "Swap",
        "Profit",
        "Balance",
        "Comment",
    ]
    rows = [_tr(["Deals"]), _tr(header)]
    rows.extend(_tr(r) for r in deal_rows)
    rows.append(_tr(["Total", "", "", "", "", "55.00"]))
    return "<table>" + "".join(rows) + "</table>"


def _summary_table(
    *,
    total_trades: int,
    net_profit: float,
    profit_factor: float,
) -> str:
    rows = [
        ["Expert:", "AeternaEA", "Symbol:", "TESTm"],
        ["Period:", "M15 (2025.01.01 - 2025.02.01)"],
        ["Initial Deposit:", "10 000.00", "Leverage:", "1:100"],
        ["History Quality:", "100% real ticks"],
        ["Total Net Profit:", f"{net_profit:.2f}", "Profit Factor:", f"{profit_factor:.2f}"],
        ["Total Trades:", str(total_trades)],
        ["Equity Drawdown Maximal:", "300.00 (3.00%)"],
        ["Profit Trades (% of total):", "22 (56.41%)"],
        ["Correlation (Profits,MFE):", "0.88"],
        ["Correlation (Profits,MAE):", "0.92"],
        ["Correlation (MFE,MAE):", "0.8618"],
    ]
    return "<table>" + "".join(_tr(r) for r in rows) + "</table>"


def _synthetic_report_html(n_trades: int) -> str:
    start = datetime(2025, 1, 2, 10, 0, 0)
    balance = 10000.0
    deal_id = 1
    deals: list[list[str]] = [
        [
            "2025.01.01 00:00:00",
            str(deal_id),
            "",
            "balance",
            "",
            "",
            "",
            "",
            "0.00",
            "0.00",
            f"{balance:.2f}",
            f"{balance:.2f}",
            "",
        ]
    ]
    for i in range(n_trades):
        entry_time = start + timedelta(days=i)
        exit_time = entry_time + timedelta(minutes=15 * (i % 5 + 1))
        profit = 25.0 if i % 3 != 0 else -10.0
        balance += profit
        entry_id = deal_id + 1
        exit_id = deal_id + 2
        deal_id += 2
        deals.append(
            [
                entry_time.strftime("%Y.%m.%d %H:%M:%S"),
                str(entry_id),
                "TESTm",
                "buy",
                "in",
                "0.10",
                "100.000",
                str(entry_id),
                "0.00",
                "0.00",
                "0.00",
                f"{balance - profit:.2f}",
                "test",
            ]
        )
        comment = "tp 101.000" if profit > 0 else "sl 99.000"
        deals.append(
            [
                exit_time.strftime("%Y.%m.%d %H:%M:%S"),
                str(exit_id),
                "TESTm",
                "sell",
                "out",
                "0.10",
                "101.000" if profit > 0 else "99.000",
                str(exit_id),
                "0.00",
                "0.00",
                f"{profit:.2f}",
                f"{balance:.2f}",
                comment,
            ]
        )
    net = balance - 10000.0
    return (
        "<html><body>"
        + _summary_table(
            total_trades=n_trades, net_profit=net, profit_factor=1.5 if net > 0 else 0.8
        )
        + _deals_table(deals)
        + "</body></html>"
    )


def _partial_fixture() -> str:
    deals: list[list[str]] = [
        ["2025.01.01 00:00:00", "1", "", "balance", "", "", "", "", "0.00", "0.00", "10 000.00", "10 000.00", ""],
        ["2025.01.02 10:00:00", "2", "XAUUSDm", "buy", "in", "1.0", "100.000", "2", "0.00", "0.00", "0.00", "10 000.00", "ea"],
        ["2025.01.02 11:00:00", "3", "XAUUSDm", "sell", "out", "0.5", "110.000", "3", "0.00", "0.00", "100.00", "10 100.00", "tp 110.000"],
        ["2025.01.02 11:30:00", "4", "XAUUSDm", "sell", "out", "0.5", "105.000", "4", "0.00", "0.00", "50.00", "10 150.00", "tp 105.000"],
        ["2025.01.03 10:00:00", "5", "XAUUSDm", "sell", "in", "0.5", "130.000", "5", "0.00", "0.00", "0.00", "10 150.00", "ea"],
        ["2025.01.03 12:00:00", "6", "XAUUSDm", "buy", "out", "0.5", "131.000", "6", "0.00", "-2.00", "-60.00", "10 088.00", "sl 131.000"],
    ]
    return (
        "<html><body>"
        + _summary_table(total_trades=3, net_profit=88.0, profit_factor=1.62)
        + _deals_table(deals)
        + "</body></html>"
    )


def test_parse_summary_and_partial_exit_reconstruction(tmp_path: Path) -> None:
    report_path = tmp_path / "report.html"
    report_path.write_text(_partial_fixture(), encoding="utf-8")
    raw = report_path.read_text(encoding="utf-8")
    summary = parse_summary(raw)
    assert summary["Symbol"] == "TESTm"
    assert summary["Total Net Profit"] == "88.00"
    deals = parse_deals(raw)
    assert len(deals) == 6
    result = build_report(tmp_path, "report.html", n_paths=100, block=2, seed=1)
    assert result["status"] == "OK"
    assert result["positions_count"] == 2
    assert result["out_deals"] == 3
    assert result["trades_reported"] == 3
    assert result["trades_parity"] is True
    ledger = result["ledger"]
    assert ledger["columns"] == LEDGER_COLUMNS
    first = ledger["rows"][0]
    # partial exits aggregate into one position: entry 100, exit VWAP 107.5, net +150
    assert first[2] == "2025-01-02 10:00:00"
    assert first[3] == "2025-01-02 11:30:00"
    assert first[4] == 100.0
    assert first[5] == 107.5
    assert first[6] == 1.0
    assert first[9] == "TP"
    assert first[13] == 150.0
    second = ledger["rows"][1]
    assert second[1] == "SHORT"
    assert second[9] == "SL"
    assert second[13] == -62.0
    waterfall = result["waterfall"]
    assert waterfall["parity_ok"] is True
    assert waterfall["gross_profit"] == 150.0
    assert waterfall["gross_loss"] == -60.0
    assert waterfall["swap"] == -2.0
    assert waterfall["net"] == 88.0
    assert waterfall["final_balance"] == 10088.0
    assert result["monthly"]["status"] == "OK"
    assert result["bootstrap"]["status"] == "NO_DATA"  # only 2 trades < MC_MIN_TRADES


def test_synthetic_report_bootstrap_is_deterministic(tmp_path: Path) -> None:
    report_path = tmp_path / "report.html"
    report_path.write_text(_synthetic_report_html(45), encoding="utf-8")
    first = build_report(tmp_path, "report.html", n_paths=120, block=3, seed=11)
    second = build_report(tmp_path, "report.html", n_paths=120, block=3, seed=11)
    assert first["status"] == "OK"
    assert first["positions_count"] == 45
    assert first["trades_parity"] is True
    assert first["waterfall"]["parity_ok"] is True
    boot = first["bootstrap"]
    assert boot["status"] == "OK"
    assert boot["params"] == {"paths": 120, "block": 3, "seed": 11, "n_trades": 45}
    assert len(boot["x"]) == len(boot["p50"]) == len(boot["original"])
    assert boot == second["bootstrap"]
    assert boot["dd"]["p95_pct"] >= boot["dd"]["median_pct"]
    assert sum(boot["dd"]["counts"]) == 120
    monthly = first["monthly"]
    assert monthly["status"] == "OK"
    assert monthly["years"] == [2025]
    assert len(monthly["values"][0]) == 12


def test_block_bootstrap_rejects_small_sample() -> None:
    out = block_bootstrap([0.1] * 10, n_paths=50)
    assert out["status"] == "NO_DATA"
    assert out["n_trades"] == 10


def test_payload_zero_dummy_states_and_real_correlation() -> None:
    if not (REPO_ROOT / "data" / "diagnostic_summary.json").is_file():
        pytest.skip("gitignored local data/ artifacts missing in CI")
    payload = build_payload(
        REPO_ROOT,
        generated_at="2026-01-01T00:00:00Z",
        n_paths=80,
        block=3,
        seed=42,
    )
    json.dumps(payload, allow_nan=False)  # no NaN/Infinity persisted
    assert payload["meta"]["instrument_order"] == [
        "XAUUSDm",
        "USTECm",
        "BTCUSDm",
        "USDJPYm",
    ]
    portfolio = payload["portfolio"]
    assert portfolio["real"]["status"] == "NOT_CONNECTED"
    assert "REAL ACCOUNT NOT CONNECTED" in portfolio["real"]["message"]
    assert portfolio["demo"]["equity_curve"]["status"] == "NO_DATA"
    corr = portfolio["correlation"]
    assert corr["status"] == "OK"
    # diagonal is 1.0, pairwise entries are finite or None
    for i, selector in enumerate(corr["labels"]):
        assert corr["values"][i][i] == 1.0
        assert selector in ["XAUUSDm", "USTECm", "BTCUSDm", "USDJPYm"]

    # USTECm has no MT5 report -> report-dependent panels MUST say NO_DATA
    ustec = payload["instruments"]["USTECm"]
    assert ustec["backtest"]["mc_bootstrap"]["status"] == "NO_DATA"
    assert ustec["backtest"]["trade_ledger"]["status"] == "NO_DATA"
    assert ustec["backtest"]["equity_path"]["status"] == "NO_DATA"
    assert ustec["backtest"]["cost_waterfall"]["status"] == "NO_DATA"
    assert ustec["strategy"]["exit_efficiency"]["status"] == "NO_DATA"
    assert ustec["strategy"]["regime_edge_3d"]["status"] == "OK"
    assert ustec["backtest"]["honesty"]["flags"][-1]["id"] == "swap_unknown"
    assert ustec["backtest"]["honesty"]["flags"][-1]["triggered"] is False
    assert payload["instruments"]["USDJPYm"]["backtest"]["honesty"]["flags"][-1]["triggered"] is False

    xau = payload["instruments"]["XAUUSDm"]
    # Stale M15 MT5 report (L06_RealTick_Calibrated_732USD) was intentionally disconnected
    # from H4 XAUUSDm profile to eliminate split-brain lineage.
    assert xau["backtest"]["trade_ledger"]["status"] == "NO_DATA"
    assert xau["backtest"]["mc_bootstrap"]["status"] == "NO_DATA"
    assert xau["strategy"]["mae_mfe_scatter"]["status"] == "OK"
    assert xau["strategy"]["anatomy_exits"]["status"] == "OK"
    assert xau["strategy"]["session"]["status"] == "OK"
    assert xau["strategy"]["rolling_expectancy"]["status"] == "OK"
    assert xau["backtest"]["plateau_surface"]["status"] == "OK"
    assert xau["backtest"]["equity_1x_3x_r"]["status"] == "OK"
    assert xau["backtest"]["cost_waterfall_r"]["status"] == "OK"

    # USDJPYm now has unified ARCH06_LS_BE_TRAIL trade-level anatomy + DEV plateau
    jpy = payload["instruments"]["USDJPYm"]
    assert jpy["anatomy"]["status"] == "OK"
    assert jpy["strategy"]["mae_mfe_scatter"]["status"] == "OK"
    assert jpy["strategy"]["anatomy_exits"]["status"] == "OK"
    assert jpy["strategy"]["session"]["status"] == "OK"
    assert jpy["strategy"]["rolling_expectancy"]["status"] == "OK"
    assert jpy["backtest"]["plateau_surface"]["status"] == "OK"
    assert jpy["backtest"]["trade_ledger"]["status"] == "NO_DATA"


def test_diagnostic_summary_schema_and_exit_parity() -> None:
    if not (REPO_ROOT / "data" / "diagnostic_summary.json").is_file():
        pytest.skip("gitignored local data/ artifacts missing in CI")
    from scripts.dashboard.anatomy import build_diagnostic_summary

    payload = build_payload(
        REPO_ROOT,
        generated_at="2026-01-01T00:00:00Z",
        n_paths=40,
        block=2,
        seed=7,
    )
    summary = build_diagnostic_summary(payload)
    json.dumps(summary, allow_nan=False)
    for key in ("XAUUSDm", "USTECm", "BTCUSDm", "USDJPYm"):
        inst = summary["instruments"][key]
        assert inst["anatomy_status"] == "OK"
        assert sum(b["n_positions"] for b in inst["exit_buckets"]) == inst["n_trades"]
        assert inst["plateau_grid_dev"]["status"] == "OK"
        m3 = inst["runner_chokehold"]["mfe_ge_3r"]
        assert m3["cut_by_be_trail"] + m3["cut_by_max_hold"] <= m3["count"]
    assert summary["portfolio"]["real_status"] == "NOT_CONNECTED"


def test_render_html_embeds_payload_and_requires_no_dummy_nan() -> None:
    payload = build_payload(
        REPO_ROOT,
        generated_at="2026-01-01T00:00:00Z",
        n_paths=40,
        block=2,
        seed=7,
        include_anatomy=False,
    )
    html = render_html(payload)
    assert html.count("<script") >= 3
    assert 'id="payload"' in html
    assert "PORTFOLIO" in html and "STRATEGY" in html and "BACKTEST" in html
    assert "Plotly" in html
    match = re.search(
        r'<script id="payload" type="application/json">(.*?)</script>',
        html,
        flags=re.DOTALL,
    )
    assert match is not None
    embedded = json.loads(match.group(1).replace("<\\/", "</"))
    assert embedded["meta"]["generated_utc"] == "2026-01-01T00:00:00Z"
    assert embedded["portfolio"]["real"]["status"] == "NOT_CONNECTED"
    assert embedded["instruments"]["USTECm"]["backtest"]["mc_bootstrap"]["status"] == "NO_DATA"

    bad_payload: dict[str, Any] = {"meta": {"x": float("nan")}}
    with pytest.raises(ValueError):
        render_html(bad_payload)
