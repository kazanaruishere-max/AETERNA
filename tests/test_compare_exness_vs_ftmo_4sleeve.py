# pyright: reportPrivateUsage=false
"""Unit tests for FTMO 50K schema completeness & Exness-vs-FTMO comparator (zero-dummy)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from scripts.compare_exness_vs_ftmo_4sleeve import (
    _build_ftmo_cost_models,
    audit_ftmo_config_completeness,
    run_comparison,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_default_ftmo_schema_fails_closed_as_needs_probe() -> None:
    ftmo_yaml = REPO_ROOT / "config" / "cost_models_ftmo_50k.yaml"
    complete, missing, _doc = audit_ftmo_config_completeness(ftmo_yaml)
    assert complete is False
    assert "challenge_rules_50k.news_trading_rule" in missing
    assert "instruments.XAUUSD.spread_bps" in missing
    assert "instruments.USDJPY.swap_triple_day" in missing

    res = run_comparison(root=REPO_ROOT, ftmo_yaml=ftmo_yaml)
    assert res["status"] == "NEEDS_FTMO_PROBE"
    assert res["missing_fields_count"] == len(missing)


def test_populated_ftmo_schema_folds_commission_into_roundtrip_bps(tmp_path: Path) -> None:
    ftmo_doc: dict[str, Any] = {
        "version": "1.0.0",
        "challenge_rules_50k": {
            "news_trading_rule": "SWING_ALLOWED",
            "weekend_holding_rule": "SWING_ALLOWED",
            "rollover_daily_break_utc": "21:00",
        },
        "instruments": {
            k: {
                "ftmo_symbol": k,
                "tick_size": 0.01 if k != "USDJPY" else 0.001,
                "contract_size": 100.0 if k == "XAUUSD" else (100000.0 if k == "USDJPY" else 1.0),
                "is_24_7": k == "BTCUSD",
                "spread_bps": 0.50,
                "commission_bps_rt": 0.30,
                "slippage_bps": 0.20,
                "swap_long_bps_per_night": -1.0,
                "swap_short_bps_per_night": -0.2,
                "swap_triple_day": 3 if k in ("XAUUSD", "USDJPY") else 5,
            }
            for k in ("XAUUSD", "NAS100", "BTCUSD", "USDJPY")
        },
    }
    ftmo_path = tmp_path / "ftmo.yaml"
    ftmo_path.write_text(yaml.safe_dump(ftmo_doc, sort_keys=False), encoding="utf-8")

    complete, missing, parsed = audit_ftmo_config_completeness(ftmo_path)
    assert complete is True
    assert missing == []

    models = _build_ftmo_cost_models(parsed, REPO_ROOT / "config" / "cost_models.yaml")
    assert set(models.keys()) == {"XAUUSDm", "USTECm", "BTCUSDm", "USDJPYm"}
    assert round(models["XAUUSDm"].total_roundtrip_bps, 4) == 1.0  # 0.50 + 0.30 + 0.20
    assert models["USDJPYm"].swap_triple_day == 3
    assert models["BTCUSDm"].is_24_7 is True
