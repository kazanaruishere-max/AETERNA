"""Adapter YAML normalization for the universal ProbabilitySizer.

Pure and deterministic: takes already-loaded YAML dictionaries and returns the
shared AdapterContract from engine.risk_gate.universal_sizer. It does not read
files, call MT5, wire runtime, or place orders.

Fail-closed rules:
- canonical field names win; legacy aliases are fallback only
- identity/contract fields must be present and valid
- session/cost booleans are explicit; `PARTIAL` is not verified
- `UNKNOWN` strings are never coerced to numeric values
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any, cast

from engine.risk_gate.universal_sizer import AdapterContract

_CONTRACT_SIZE_KEYS = (
    "contract_size",
    "contract_size_oz_per_lot",
    "contract_size_units_per_lot",
    "trade_contract_size",
)
_TICK_VALUE_KEYS = (
    "tick_value",
    "tick_value_usd_per_lot_per_tick",
    "trade_tick_value",
)
_MIN_LOT_KEYS = ("min_lot", "volume_min")
_LOT_STEP_KEYS = ("lot_step", "volume_step")
_MAX_LOT_KEYS = ("max_lot", "volume_max")
_RISK_CAP_KEYS = ("risk_per_trade_pct_max", "risk_per_trade_pct", "risk_cap_pct")
_DAILY_KEYS = ("max_daily_loss_pct", "max_daily_loss")
_DD_KEYS = ("max_drawdown_pct", "max_drawdown_killswitch_pct", "max_drawdown")
_MAX_POS_KEYS = ("max_positions", "max_concurrent_positions")
_MAX_TRADES_KEYS = ("max_trades_per_day", "max_trades")
_MIN_RR_KEYS = ("min_rr", "min_reward_risk_ratio", "min_reward_to_risk_ratio")
_SESSION_PIN_VERIFIED = {"PINNED", "VERIFIED", "PINNED_DST_AUTHORITY"}
_SESSION_PIN_PARTIAL = {"PARTIAL", "IN_PROGRESS"}


class AdapterContractError(ValueError):
    """Raised when an adapter payload cannot be safely normalized."""


def _section(payload: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = payload.get(name, {})
    if not isinstance(value, Mapping):
        raise AdapterContractError(f"invalid_section:{name}")
    return cast(Mapping[str, Any], value)


def _first(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


def _dec(value: Any, *, percent: bool = False) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    out: Decimal | None = None
    try:
        parsed = Decimal(str(value))
        if parsed.is_finite():
            out = parsed
    except (InvalidOperation, ValueError):
        out = None
    if out is not None:
        if percent and out > Decimal(1):
            return out / Decimal(100)
        return out
    return None


def _required_dec(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> Decimal:
    value = _dec(_first(mapping, keys))
    if value is None or value <= 0:
        raise AdapterContractError("invalid_contract_field:" + "/".join(keys))
    return value


def _percent_cap(
    mapping: Mapping[str, Any],
    keys: tuple[str, ...],
    default: Decimal,
) -> Decimal:
    matched_key: str | None = None
    raw: Any = None
    for key in keys:
        if key in mapping and mapping[key] is not None:
            matched_key = key
            raw = mapping[key]
            break
    if matched_key is None:
        return default
    value = _dec(raw, percent=False)
    if value is None or value < 0:
        raise AdapterContractError("invalid_risk_field:" + "/".join(keys))
    # Explicit unit handling by field name (no magic 0.05 heuristic jump):
    # `risk_cap_pct` in adapter.yaml is stored as a fraction (0.005 = 0.5%);
    # all other `*_pct*` keys (e.g. risk_per_trade_pct_max: 0.5, max_daily_loss_pct: 2.0) are percent points.
    if matched_key == "risk_cap_pct":
        return value / Decimal(100) if value > Decimal(1) else value
    if value > Decimal(1) or matched_key.endswith(("_pct", "_pct_max")):
        return value / Decimal(100)
    return value


def _int_field(
    mapping: Mapping[str, Any],
    keys: tuple[str, ...],
    default: int,
) -> int:
    raw = _first(mapping, keys)
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise AdapterContractError("invalid_risk_field:" + "/".join(keys))
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        raise AdapterContractError("invalid_risk_field:" + "/".join(keys)) from None
    if parsed <= 0:
        raise AdapterContractError("invalid_risk_field:" + "/".join(keys))
    return parsed


def _session_verified(session: Mapping[str, Any]) -> bool:
    for key in ("session_pin_status", "dst_source_pin_status", "status"):
        raw = session.get(key)
        if isinstance(raw, str):
            upper = raw.strip().upper()
            if upper in _SESSION_PIN_VERIFIED:
                return True
            if any(token in upper for token in _SESSION_PIN_PARTIAL):
                return False
    return False


def _cost_complete(cost: Mapping[str, Any]) -> bool:
    commission = _dec(_first(cost, ("commission_usd_per_lot", "commission")))
    slippage = _dec(_first(cost, ("slippage_points", "slippage_pips", "slippage")))
    return commission is not None and slippage is not None


def normalize_adapter_contract(
    payload: Mapping[str, Any],
) -> AdapterContractError | AdapterContract:
    """Normalize one loaded adapter YAML mapping into AdapterContract.

    Returns AdapterContractError instead of raising for predictable fail-closed
    caller handling. Missing risk fields use invariant defaults; hostile values
    above invariant caps are rejected by universal_sizer validation.
    """
    try:
        meta = _section(payload, "metadata")
        binding = _section(payload, "binding")
        spec = _section(payload, "contract_spec")
        session = _section(payload, "session_rollover")
        cost = _section(payload, "cost_model_ref")
        risk = _section(payload, "risk_profile_ref")

        instrument_id = str(meta.get("instrument_id") or "").strip()
        symbol = str(
            binding.get("required_symbol")
            or spec.get("venue_symbol_expected")
            or meta.get("venue_symbol")
            or ""
        ).strip()
        if not instrument_id or not symbol:
            raise AdapterContractError("adapter_missing_or_symbol_mismatch")
        if binding.get("exact_symbol_match_required") is False:
            raise AdapterContractError("adapter_alias_allowed")

        return AdapterContract(
            instrument_id=instrument_id,
            venue_symbol=symbol,
            contract_size=_required_dec(spec, _CONTRACT_SIZE_KEYS),
            tick_size=_required_dec(spec, ("tick_size", "point")),
            tick_value=_required_dec(spec, _TICK_VALUE_KEYS),
            min_lot=_required_dec(spec, _MIN_LOT_KEYS),
            lot_step=_required_dec(spec, _LOT_STEP_KEYS),
            max_lot=_required_dec(spec, _MAX_LOT_KEYS),
            risk_cap_pct=_percent_cap(risk, _RISK_CAP_KEYS, Decimal("0.005")),
            max_daily_loss_pct=_percent_cap(risk, _DAILY_KEYS, Decimal("0.02")),
            max_drawdown_pct=_percent_cap(risk, _DD_KEYS, Decimal("0.10")),
            max_concurrent_positions=_int_field(risk, _MAX_POS_KEYS, 1),
            max_trades_per_day=_int_field(risk, _MAX_TRADES_KEYS, 5),
            min_rr=_required_dec(risk, _MIN_RR_KEYS),
            session_verified=_session_verified(session),
            cost_model_complete=_cost_complete(cost),
        )
    except AdapterContractError as exc:
        return exc
    except (TypeError, ValueError, ArithmeticError):
        return AdapterContractError("adapter_contract_invalid")
