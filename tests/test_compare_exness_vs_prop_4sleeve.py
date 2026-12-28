# pyright: reportPrivateUsage=false
"""Unit tests for FundingPips 50K schema completeness & generic prop comparator."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from scripts.compare_exness_vs_prop_4sleeve import (
    _build_prop_cost_models,
    audit_prop_config_completeness,
    run_comparison,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_incomplete_prop_schema_fails_closed_as_needs_probe(tmp_path: Path) -> None:
    empty_yaml = tmp_path / "empty_prop.yaml"
    empty_yaml.write_text(
        yaml.safe_dump(
            {
                "version": "1.0.0",
                "broker_id": "fundingpips",
                "challenge_rules_50k": {
                    "ea_allowed_rule": "NEEDS_MANUAL_VERIFY",
                    "news_trading_rule": "NEEDS_MANUAL_VERIFY",
                    "weekend_holding_rule": "NEEDS_MANUAL_VERIFY",
                    "rollover_daily_break_utc": "NEEDS_MANUAL_VERIFY",
                },
                "instruments": {
                    k: {"broker_symbol": "NEEDS_PROP_PROBE"}
                    for k in ("XAUUSD", "NAS100", "BTCUSD", "USDJPY")
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    complete, missing, _doc = audit_prop_config_completeness(empty_yaml)
    assert complete is False
    assert "challenge_rules_50k.ea_allowed_rule" in missing
    assert "instruments.XAUUSD.commission_bps_rt" in missing

    res = run_comparison(root=REPO_ROOT, prop_yaml=empty_yaml, broker_id="fundingpips")
    assert res["status"] == "NEEDS_PROP_PROBE"
    assert res["missing_fields_count"] == len(missing)


def test_default_fundingpips_schema_is_complete_and_valid() -> None:
    prop_yaml = REPO_ROOT / "config" / "cost_models_fundingpips_50k.yaml"
    complete, missing, parsed = audit_prop_config_completeness(prop_yaml)
    assert complete is True, f"Unexpected missing fields: {missing}"
    models = _build_prop_cost_models(parsed, REPO_ROOT / "config" / "cost_models.yaml")
    assert models["USTECm"].symbol == "NDX100"
    assert round(models["BTCUSDm"].total_roundtrip_bps, 4) == 12.2549
    assert round(models["USDJPYm"].total_roundtrip_bps, 4) == 1.2619


def test_populated_fundingpips_schema_folds_commission_into_roundtrip_bps(
    tmp_path: Path,
) -> None:
    prop_doc: dict[str, Any] = {
        "version": "1.0.0",
        "broker_id": "fundingpips",
        "challenge_rules_50k": {
            "ea_allowed_rule": "ALLOWED_WITH_LIMITS",
            "news_trading_rule": "NO_NEWS_TRADING",
            "weekend_holding_rule": "ALLOWED",
            "rollover_daily_break_utc": "21:00",
        },
        "instruments": {
            k: {
                "broker_symbol": "NDX100" if k == "NAS100" else k,
                "tick_size": 0.01 if k != "USDJPY" else 0.001,
                "contract_size": 100.0
                if k == "XAUUSD"
                else (100000.0 if k == "USDJPY" else 1.0),
                "is_24_7": k == "BTCUSD",
                "spread_bps": 0.45,
                "commission_bps_rt": 0.35,
                "slippage_bps": 0.20,
                "swap_long_bps_per_night": -1.1,
                "swap_short_bps_per_night": -0.1,
                "swap_triple_day": 3 if k in ("XAUUSD", "USDJPY") else 5,
            }
            for k in ("XAUUSD", "NAS100", "BTCUSD", "USDJPY")
        },
    }
    prop_path = tmp_path / "fundingpips.yaml"
    prop_path.write_text(yaml.safe_dump(prop_doc, sort_keys=False), encoding="utf-8")

    complete, missing, parsed = audit_prop_config_completeness(prop_path)
    assert complete is True
    assert missing == []

    models = _build_prop_cost_models(parsed, REPO_ROOT / "config" / "cost_models.yaml")
    assert set(models.keys()) == {"XAUUSDm", "USTECm", "BTCUSDm", "USDJPYm"}
    assert models["USTECm"].symbol == "NDX100"
    assert round(models["XAUUSDm"].total_roundtrip_bps, 4) == 1.0
    assert models["USDJPYm"].swap_triple_day == 3
    assert models["BTCUSDm"].is_24_7 is True
