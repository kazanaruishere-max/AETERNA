"""
Module: instruments.eurusd.config.loader
Responsibility: Fail-closed YAML loader and invariant validator for EURUSD adapter and strategy profile configs.
Owner: aeterna-architect
Tier: B
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

import yaml

_EXPECTED_INSTRUMENT_ID = "EURUSD"
_EXPECTED_VENUE_SYMBOL = "EURUSDm"
_EXPECTED_MISMATCH_BEHAVIOR = "FAIL_CLOSED_NO_ENTRY_PAUSED"
_EXPECTED_RISK_PER_TRADE_PCT = 0.5
_EXPECTED_MAX_DAILY_LOSS_PCT = 2.0
_EXPECTED_MAX_DRAWDOWN_PCT = 10.0
_EXPECTED_MAX_POSITIONS = 1
_EXPECTED_MAX_TRADES_PER_DAY = 5
_EXPECTED_MIN_RR = 2.0


@dataclass(frozen=True)
class EURUSDConfig:
    """Immutable, validated EURUSD adapter and strategy profile configuration."""

    adapter: Mapping[str, Any]
    strategy_profile: Mapping[str, Any]
    canary_blocked: bool


def _load_yaml_mapping(path: Path) -> dict[str, Any]:
    """Load a YAML file and ensure its root is a mapping, failing closed with ValueError."""
    if not path.is_file():
        raise ValueError(f"EURUSD configuration file not found: {path}")

    try:
        with path.open("r", encoding="utf-8") as handle:
            raw_data: object = yaml.safe_load(handle)
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"Failed to load YAML configuration '{path}': {exc}") from exc

    if not isinstance(raw_data, dict):
        raise ValueError(  # noqa: TRY004
            f"Invalid YAML root in '{path}': expected mapping, got {type(raw_data).__name__}"
        )
    return cast(dict[str, Any], raw_data)


def _require_mapping(
    parent: Mapping[str, Any], key: str, source: str
) -> Mapping[str, Any]:
    """Extract a required nested mapping or raise ValueError."""
    value = parent.get(key)
    if not isinstance(value, Mapping):
        raise ValueError(f"Missing or invalid mapping '{key}' in {source}")  # noqa: TRY004
    return cast(Mapping[str, Any], value)


def _require_bool(parent: Mapping[str, Any], key: str, source: str) -> bool:
    """Extract a required strict boolean value or raise ValueError."""
    value = parent.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"Missing or non-boolean key '{key}' in {source}")  # noqa: TRY004
    return value


def _require_number(parent: Mapping[str, Any], key: str, source: str) -> float:
    """Extract a required numeric (non-bool) value or raise ValueError."""
    value = parent.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Missing or non-numeric key '{key}' in {source}")  # noqa: TRY004
    return float(value)


def _require_int(parent: Mapping[str, Any], key: str, source: str) -> int:
    """Extract a required strict integer (non-bool) value or raise ValueError."""
    value = parent.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Missing or non-integer key '{key}' in {source}")  # noqa: TRY004
    return value


def _validate_adapter(raw_adapter: Mapping[str, Any]) -> bool:
    """Validate EURUSD adapter identity, exact-symbol binding, and fail-closed flags."""
    meta = _require_mapping(raw_adapter, "metadata", "adapter.yaml")
    binding = _require_mapping(raw_adapter, "binding", "adapter.yaml")
    contract_spec = _require_mapping(raw_adapter, "contract_spec", "adapter.yaml")

    if meta.get("instrument_id") != _EXPECTED_INSTRUMENT_ID:
        raise ValueError(
            f"Invalid instrument_id in adapter.yaml: expected '{_EXPECTED_INSTRUMENT_ID}', got {meta.get('instrument_id')!r}"
        )
    if meta.get("venue_symbol") != _EXPECTED_VENUE_SYMBOL:
        raise ValueError(
            f"Invalid venue_symbol in adapter.yaml: expected '{_EXPECTED_VENUE_SYMBOL}', got {meta.get('venue_symbol')!r}"
        )
    if contract_spec.get("venue_symbol_expected") != _EXPECTED_VENUE_SYMBOL:
        raise ValueError(
            f"Invalid contract_spec.venue_symbol_expected: expected '{_EXPECTED_VENUE_SYMBOL}', got {contract_spec.get('venue_symbol_expected')!r}"
        )

    if (
        _require_bool(binding, "exact_symbol_match_required", "adapter.yaml.binding")
        is not True
    ):
        raise ValueError("binding.exact_symbol_match_required must be True")

    for forbidden_flag in (
        "alias_allowed",
        "prefix_match_allowed",
        "description_match_allowed",
        "fallback_symbol_allowed",
    ):
        if _require_bool(binding, forbidden_flag, "adapter.yaml.binding") is not False:
            raise ValueError(
                f"binding.{forbidden_flag} must be False for fail-closed symbol binding"
            )

    if binding.get("on_symbol_missing_or_mismatch") != _EXPECTED_MISMATCH_BEHAVIOR:
        raise ValueError(
            f"binding.on_symbol_missing_or_mismatch must be '{_EXPECTED_MISMATCH_BEHAVIOR}'"
        )

    return _require_bool(meta, "canary_blocked", "adapter.yaml.metadata")


def _validate_strategy_profile(raw_profile: Mapping[str, Any]) -> bool:
    """Validate EURUSD strategy profile identity and project risk invariants."""
    meta = _require_mapping(raw_profile, "metadata", "strategy_profile.yaml")
    if meta.get("instrument_id") != _EXPECTED_INSTRUMENT_ID:
        raise ValueError(
            f"Invalid instrument_id in strategy_profile.yaml: expected '{_EXPECTED_INSTRUMENT_ID}', got {meta.get('instrument_id')!r}"
        )

    baseline = _require_mapping(
        raw_profile, "baseline_strategy", "strategy_profile.yaml"
    )
    risk = _require_mapping(baseline, "risk", "strategy_profile.yaml.baseline_strategy")

    _assert_close(risk, "risk_per_trade_pct", _EXPECTED_RISK_PER_TRADE_PCT)
    _assert_close(risk, "max_daily_loss_pct", _EXPECTED_MAX_DAILY_LOSS_PCT)
    _assert_close(risk, "max_drawdown_pct", _EXPECTED_MAX_DRAWDOWN_PCT)
    _assert_close(risk, "min_rr", _EXPECTED_MIN_RR)

    if (
        _require_int(risk, "max_positions", "strategy_profile.yaml.risk")
        != _EXPECTED_MAX_POSITIONS
    ):
        raise ValueError(f"risk.max_positions must be {_EXPECTED_MAX_POSITIONS}")
    if (
        _require_int(risk, "max_trades_per_day", "strategy_profile.yaml.risk")
        != _EXPECTED_MAX_TRADES_PER_DAY
    ):
        raise ValueError(
            f"risk.max_trades_per_day must be {_EXPECTED_MAX_TRADES_PER_DAY}"
        )

    return _require_bool(meta, "canary_blocked", "strategy_profile.yaml.metadata")


def _assert_close(risk: Mapping[str, Any], key: str, expected: float) -> None:
    """Assert a numeric risk invariant matches expected within floating tolerance."""
    actual = _require_number(risk, key, "strategy_profile.yaml.risk")
    if not math.isclose(actual, expected, abs_tol=1e-9):
        raise ValueError(
            f"Risk invariant violated for '{key}': expected {expected}, got {actual}"
        )


def load_eurusd_config(
    adapter_path: str | Path | None = None,
    profile_path: str | Path | None = None,
) -> EURUSDConfig:
    """Load and strictly validate EURUSD adapter.yaml and strategy_profile.yaml.

    Fails closed with ValueError on missing files, missing keys, or invariant mismatches.
    """
    package_root = Path(__file__).resolve().parent.parent
    resolved_adapter = (
        Path(adapter_path)
        if adapter_path is not None
        else package_root / "adapter.yaml"
    )
    resolved_profile = (
        Path(profile_path)
        if profile_path is not None
        else package_root / "strategy_profile.yaml"
    )

    raw_adapter = _load_yaml_mapping(resolved_adapter)
    raw_profile = _load_yaml_mapping(resolved_profile)

    adapter_canary_blocked = _validate_adapter(raw_adapter)
    profile_canary_blocked = _validate_strategy_profile(raw_profile)

    meta = raw_adapter["metadata"]
    adapter_view: dict[str, Any] = {
        "instrument_id": meta["instrument_id"],
        "venue_id": meta.get("venue_id"),
        "venue_symbol": meta["venue_symbol"],
        **raw_adapter,
    }

    return EURUSDConfig(
        adapter=MappingProxyType(adapter_view),
        strategy_profile=MappingProxyType(raw_profile),
        canary_blocked=adapter_canary_blocked or profile_canary_blocked,
    )
