"""Contract normalization tests for adapter-driven universal sizing."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from engine.risk_gate.adapter_contract import (
    AdapterContract,
    AdapterContractError,
    normalize_adapter_contract,
)


def _base_payload() -> dict[str, object]:
    return {
        "metadata": {"instrument_id": "TEST", "venue_symbol": "TESTM"},
        "binding": {"exact_symbol_match_required": True},
        "contract_spec": {
            "contract_size": 100,
            "tick_size": 0.001,
            "tick_value_usd_per_lot_per_tick": 0.1,
            "volume_min": 0.01,
            "volume_step": 0.01,
            "volume_max": 100,
        },
        "session_rollover": {"session_pin_status": "PINNED"},
        "cost_model_ref": {"commission_usd_per_lot": 0, "slippage_points": 0},
        "risk_profile_ref": {
            "risk_per_trade_pct_max": 0.5,
            "max_daily_loss_pct": 2.0,
            "max_drawdown_killswitch_pct": 10.0,
            "max_concurrent_positions": 1,
            "max_trades_per_day": 5,
            "min_rr": 2.0,
        },
    }


def test_normalizes_base_payload_to_decimal_contract() -> None:
    result = normalize_adapter_contract(_base_payload())
    assert isinstance(result, AdapterContract)
    assert result.instrument_id == "TEST"
    assert result.venue_symbol == "TESTM"
    assert result.contract_size == Decimal(100)
    assert result.tick_size == Decimal("0.001")
    assert result.tick_value == Decimal("0.1")
    assert result.min_lot == Decimal("0.01")
    assert result.risk_cap_pct == Decimal("0.005")
    assert result.session_verified is True
    assert result.cost_model_complete is True


@pytest.mark.parametrize(
    ("path", "expected_id", "expected_symbol"),
    [
        ("instruments/xauusd/adapter.yaml", "XAUUSD", "XAUUSDm"),
        ("instruments/nas100/adapter.yaml", "NAS100", "USTECm"),
        ("instruments/eurusd/adapter.yaml", "EURUSD", "EURUSDm"),
    ],
)
def test_real_adapters_normalize_without_hardcoded_engine_branches(
    path: str, expected_id: str, expected_symbol: str
) -> None:
    p = Path(path)
    if not p.exists():
        pytest.skip(f"adapter not present: {path}")
    payload = yaml.safe_load(p.read_text(encoding="utf-8"))
    result = normalize_adapter_contract(payload)
    assert isinstance(result, AdapterContract), result
    assert result.instrument_id == expected_id
    assert result.venue_symbol == expected_symbol
    assert result.tick_value is not None and result.tick_value > 0
    assert result.min_lot is not None and result.min_lot > 0
    # Current real adapters are evidence artifacts: session/cost not fully complete.
    assert result.session_verified is False or result.cost_model_complete is False


def test_canonical_contract_fields_win_over_legacy_aliases() -> None:
    payload = _base_payload()
    spec: dict[str, object] = payload["contract_spec"]  # type: ignore[assignment]
    assert isinstance(spec, dict)
    spec.update(
        {
            "contract_size": 200,
            "contract_size_oz_per_lot": 100,
            "tick_value": 0.2,
            "tick_value_usd_per_lot_per_tick": 0.1,
            "min_lot": 0.02,
            "volume_min": 0.01,
            "lot_step": 0.02,
            "volume_step": 0.01,
            "max_lot": 300,
            "volume_max": 100,
        }
    )
    risk: dict[str, object] = payload["risk_profile_ref"]  # type: ignore[assignment]
    assert isinstance(risk, dict)
    risk.update({"max_drawdown_pct": 8.0, "max_drawdown_killswitch_pct": 10.0})
    risk.update({"max_positions": 1, "max_concurrent_positions": 5})

    result = normalize_adapter_contract(payload)
    assert isinstance(result, AdapterContract)
    assert result.contract_size == Decimal(200)
    assert result.tick_value == Decimal("0.2")
    assert result.min_lot == Decimal("0.02")
    assert result.lot_step == Decimal("0.02")
    assert result.max_lot == Decimal(300)
    assert result.max_drawdown_pct == Decimal("0.08")
    assert result.max_concurrent_positions == 1


def test_unknown_commission_is_not_coerced_to_zero() -> None:
    payload = _base_payload()
    cost = payload["cost_model_ref"]
    assert isinstance(cost, dict)
    cost["commission_usd_per_lot"] = "UNKNOWN"
    result = normalize_adapter_contract(payload)
    assert isinstance(result, AdapterContract)
    assert result.cost_model_complete is False


def test_partial_session_is_not_verified() -> None:
    payload = _base_payload()
    session = payload["session_rollover"]
    assert isinstance(session, dict)
    session["session_pin_status"] = "PARTIAL_PINNED_POLICY_AND_EMPIRICAL"
    result = normalize_adapter_contract(payload)
    assert isinstance(result, AdapterContract)
    assert result.session_verified is False


def test_alias_enabled_is_rejected() -> None:
    payload = _base_payload()
    binding = payload["binding"]
    assert isinstance(binding, dict)
    binding["exact_symbol_match_required"] = False
    result = normalize_adapter_contract(payload)
    assert isinstance(result, AdapterContractError)
    assert result.args[0] == "adapter_alias_allowed"


def test_missing_contract_field_fails_closed() -> None:
    payload = _base_payload()
    spec: dict[str, object] = payload["contract_spec"]  # type: ignore[assignment]
    assert isinstance(spec, dict)
    spec.pop("tick_value_usd_per_lot_per_tick")
    result = normalize_adapter_contract(payload)
    assert isinstance(result, AdapterContractError)
    assert result.args[0].startswith("invalid_contract_field")


def test_hostile_risk_fields_do_not_become_silent_defaults() -> None:
    payload = _base_payload()
    risk: dict[str, object] = payload["risk_profile_ref"]  # type: ignore[assignment]
    assert isinstance(risk, dict)
    risk["max_daily_loss_pct"] = "UNKNOWN"
    result = normalize_adapter_contract(payload)
    assert isinstance(result, AdapterContractError)
