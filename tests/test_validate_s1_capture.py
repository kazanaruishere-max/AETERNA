# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
# pyright: reportOperatorIssue=false
# pyright: reportIndexIssue=false
# pyright: reportMissingTypeArgument=false
"""Tests for offline S1 capture validator (fixture-only, no MT5 data)."""

from __future__ import annotations

import copy
from decimal import Decimal
from pathlib import Path

from scripts.validate_s1_capture import main, validate_capture


def _good() -> dict:
    return {
        "symbol": "XAUUSDm",
        "trade_mode": "DEMO",
        "approval_ref": "op-2026-12-14-fixture",
        "raw_export_sha256": "0" * 64,
        "captured_utc": "2026-12-14T13:05:00Z",
        "session_window_ok": True,
        "news_state": "NORMAL",
        "spread_state": "NORMAL",
        "contract_snapshot": {
            "point": "0.001",
            "tick_value_usd_per_point_per_lot": "0.1",
        },
        "expected_volume_lot": "0.01",
        "intended_stop_distance_price": "3.0",
        "deals": [
            {
                "time_utc": "2026-12-14T13:04:02Z",
                "type": "BUY",
                "entry": "IN",
                "volume": "0.01",
                "requested_price": "2340.000",
                "price": "2340.020",
                "commission": "0.00",
                "swap": "0.00",
                "fee": "0.00",
                "spread_at_send_points": "200",
            },
            {
                "time_utc": "2026-12-14T13:04:10Z",
                "type": "SELL",
                "entry": "OUT",
                "volume": "0.01",
                "requested_price": "2340.350",
                "price": "2340.330",
                "commission": "0.00",
                "swap": "0.00",
                "fee": "0.00",
                "spread_at_send_points": "200",
            },
        ],
    }


def test_good_fixture_passes_and_cost_r_matches_formula() -> None:
    result = validate_capture(_good())
    assert result.ok is True
    assert result.errors == []
    # spread: 200 pts * 0.1 * 0.01 = 0.20/RT (0.10/half-turn); slippage: 20 pts * 0.1 * 0.01 = 0.02/deal
    cost = Decimal(result.manifest["total_cost_usd"])
    risk = Decimal(result.manifest["risk_usd"])
    assert cost == Decimal("0.24")
    assert risk == Decimal("3.0")
    assert Decimal(result.manifest["cost_r"]) == Decimal("0.24") / Decimal("3.0")


def test_missing_requested_price_fails_closed() -> None:
    data = _good()
    del data["deals"][0]["requested_price"]
    result = validate_capture(data)
    assert result.ok is False
    assert "missing:deals[0].requested_price" in result.errors


def test_wrong_mode_or_volume_fails_closed() -> None:
    data = copy.deepcopy(_good())
    data["trade_mode"] = "LIVE"
    data["deals"][1]["volume"] = "1.0"
    result = validate_capture(data)
    assert result.ok is False
    assert "trade_mode_not_demo" in result.errors
    assert "volume_mismatch:1" in result.errors


def test_missing_stop_is_illustrative_only() -> None:
    data = _good()
    del data["intended_stop_distance_price"]
    result = validate_capture(data)
    assert result.ok is True
    assert result.manifest["cost_r"] is None
    assert result.manifest["cost_r_illustrative_only"] is True


def test_empty_or_invalid_json_fails_closed_without_traceback(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("", encoding="utf-8")
    assert main([str(bad)]) == 2
    bad2 = tmp_path / "bad2.json"
    bad2.write_text("[1,2,3]", encoding="utf-8")
    assert main([str(bad2)]) == 2
