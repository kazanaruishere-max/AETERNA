# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownParameterType=false
# pyright: reportArgumentType=false
# pyright: reportAssignmentType=false
# pyright: reportCallIssue=false
# pyright: reportAttributeAccessIssue=false
# pyright: reportUnusedExpression=false
"""Offline S1 capture validator (fail-closed, no MT5/order side effects).

Validates redacted demo deal capture JSON, computes slippage/cost metrics, and
emits a deterministic manifest. Missing requested price or unknown safety state
fails validation.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from typing import Any

REQUIRED_DEAL = {
    "time_utc",
    "type",
    "entry",
    "volume",
    "requested_price",
    "price",
    "commission",
    "swap",
    "fee",
}
ALLOWED_MODES = {"DEMO", "ACCOUNT_TRADE_MODE_DEMO"}
ALLOWED_NEWS = {"NORMAL"}
ALLOWED_SPREAD = {"NORMAL"}
ALLOWED_TYPES = {"BUY", "SELL"}
ALLOWED_ENTRY = {"IN", "OUT", "INOUT"}


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    errors: list[str]
    manifest: dict[str, Any]


def _dec(value: Any, name: str, errors: list[str]) -> Decimal | None:
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        errors.append(f"invalid_decimal:{name}")
        return None
    if not dec.is_finite():
        errors.append(f"invalid_decimal:{name}")
        return None
    return dec


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _load_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError("capture must be a JSON object")
    return data


def _deal_slippage_points(
    deal: dict[str, Any], point: Decimal, errors: list[str], idx: int
) -> Decimal | None:
    side = _text(deal.get("type")).upper()
    req = _dec(deal.get("requested_price"), f"deals[{idx}].requested_price", errors)
    fill = _dec(deal.get("price"), f"deals[{idx}].price", errors)
    if req is None or fill is None:
        return None
    if point <= 0:
        errors.append("invalid_contract:point")
        return None
    if side == "BUY":
        return (fill - req) / point
    if side == "SELL":
        return (req - fill) / point
    errors.append(f"invalid_deal_type:{idx}")
    return None


def validate_capture(data: dict[str, Any]) -> ValidationResult:
    errors: list[str] = []
    symbol = _text(data.get("symbol"))
    mode = _text(data.get("trade_mode")).upper()
    approval = _text(data.get("approval_ref"))
    raw_hash = _text(data.get("raw_export_sha256"))
    captured_utc = _text(data.get("captured_utc"))
    news = _text(data.get("news_state")).upper()
    spread_state = _text(data.get("spread_state")).upper()

    if not symbol:
        errors.append("missing:symbol")
    if mode not in ALLOWED_MODES:
        errors.append("trade_mode_not_demo")
    if not approval:
        errors.append("missing:approval_ref")
    if not raw_hash:
        errors.append("missing:raw_export_sha256")
    if not captured_utc:
        errors.append("missing:captured_utc")
    if data.get("session_window_ok") is not True:
        errors.append("session_window_not_ok")
    if news not in ALLOWED_NEWS:
        errors.append("news_not_normal_or_unknown")
    if spread_state not in ALLOWED_SPREAD:
        errors.append("spread_not_normal_or_unknown")

    snapshot = data.get("contract_snapshot")
    if not isinstance(snapshot, dict):
        errors.append("missing:contract_snapshot")
        snapshot = {}
    point = _dec(snapshot.get("point"), "contract_snapshot.point", errors)
    tick_v = _dec(
        snapshot.get("tick_value_usd_per_point_per_lot"),
        "contract_snapshot.tick_value_usd_per_point_per_lot",
        errors,
    )
    expected_vol = _dec(data.get("expected_volume_lot"), "expected_volume_lot", errors)
    if point is None or point <= 0:
        errors.append("invalid_contract:point")
    if tick_v is None or tick_v <= 0:
        errors.append("invalid_contract:tick_value_usd_per_point_per_lot")
    if expected_vol is None or expected_vol <= 0:
        errors.append("invalid:expected_volume_lot")

    deals = data.get("deals")
    if not isinstance(deals, list) or len(deals) < 2:
        errors.append("deals_lt_2")
        deals = []
    entries = set()
    total_cost = Decimal(0)
    total_spread_usd = Decimal(0)
    total_adverse_slip_usd = Decimal(0)
    deal_rows: list[dict[str, Any]] = []
    for idx, deal in enumerate(deals):
        if not isinstance(deal, dict):
            errors.append(f"invalid_deal:{idx}")
            continue
        missing = sorted(REQUIRED_DEAL - set(deal.keys()))
        for key in missing:
            errors.append(f"missing:deals[{idx}].{key}")
        side = _text(deal.get("type")).upper()
        entry = _text(deal.get("entry")).upper()
        if side not in ALLOWED_TYPES:
            errors.append(f"invalid_deal_type:{idx}")
        if entry not in ALLOWED_ENTRY:
            errors.append(f"invalid_deal_entry:{idx}")
        entries.add(entry)
        vol = _dec(deal.get("volume"), f"deals[{idx}].volume", errors)
        req = _dec(deal.get("requested_price"), f"deals[{idx}].requested_price", errors)
        price = _dec(deal.get("price"), f"deals[{idx}].price", errors)
        commission = _dec(deal.get("commission"), f"deals[{idx}].commission", errors)
        swap = _dec(deal.get("swap"), f"deals[{idx}].swap", errors)
        fee = _dec(deal.get("fee"), f"deals[{idx}].fee", errors)
        spread_raw = deal.get(
            "spread_at_fill_points", deal.get("spread_at_send_points")
        )
        if spread_raw is None:
            errors.append(f"missing:deals[{idx}].spread_points")
            continue
        spread_pts = _dec(spread_raw, f"deals[{idx}].spread_points", errors)
        if vol is None or expected_vol is None or vol != expected_vol:
            errors.append(f"volume_mismatch:{idx}")
        if req is None or price is None:
            errors.append(f"missing_requested_or_price:{idx}")
        slip_pts = _deal_slippage_points(deal, point or Decimal(0), errors, idx)
        if (
            slip_pts is None
            or tick_v is None
            or vol is None
            or commission is None
            or swap is None
            or fee is None
            or spread_pts is None
            or tick_v <= 0
            or vol <= 0
            or expected_vol is None
            or expected_vol <= 0
        ):
            continue
        # Spread is paid once per round-trip (0.5x per IN/OUT half-turn, 1.0x for INOUT)
        spread_weight = Decimal("1.0") if entry == "INOUT" else Decimal("0.5")
        spread_usd = spread_pts * tick_v * vol * spread_weight
        slip_usd = slip_pts * tick_v * vol
        adverse_slip_usd = slip_usd if slip_usd > 0 else Decimal(0)
        row_cost = (
            abs(commission) + abs(fee) + abs(swap) + spread_usd + adverse_slip_usd
        )
        total_spread_usd += spread_usd
        total_adverse_slip_usd += adverse_slip_usd
        total_cost += row_cost
        deal_rows.append(
            {
                "index": idx,
                "side": side,
                "entry": entry,
                "volume": str(vol),
                "slippage_points": str(slip_pts),
                "slippage_usd_signed": str(slip_usd),
                "adverse_slippage_usd": str(adverse_slip_usd),
                "spread_usd": str(spread_usd),
                "row_cost_usd": str(row_cost),
            }
        )
    if deals and not ({"IN", "OUT"} <= entries or "INOUT" in entries):
        errors.append("missing_in_out_pair")

    stop_dist = data.get("intended_stop_distance_price")
    risk_usd = None
    cost_r = None
    illustrative = True
    if stop_dist is not None and point and tick_v and expected_vol:
        stop = _dec(stop_dist, "intended_stop_distance_price", errors)
        if stop is not None and stop > 0:
            risk_usd = (abs(stop) / point) * tick_v * expected_vol
            if risk_usd > 0:
                cost_r = total_cost / risk_usd
                illustrative = False
            else:
                errors.append("invalid:risk_usd")
        else:
            errors.append("invalid:intended_stop_distance_price")

    manifest = {
        "ok": len(errors) == 0,
        "symbol": symbol,
        "trade_mode": mode,
        "approval_ref": approval,
        "captured_utc": captured_utc,
        "raw_export_sha256": raw_hash,
        "deal_count": len(deals),
        "entries_seen": sorted(entries),
        "total_spread_usd": str(total_spread_usd),
        "total_adverse_slippage_usd": str(total_adverse_slip_usd),
        "total_cost_usd": str(total_cost),
        "risk_usd": str(risk_usd) if risk_usd is not None else None,
        "cost_r": str(cost_r) if cost_r is not None else None,
        "cost_r_illustrative_only": illustrative,
        "deals": deal_rows,
        "errors": sorted(set(errors)),
        "manifest_sha256": "",
    }
    payload = json.dumps(
        {k: v for k, v in manifest.items() if k != "manifest_sha256"}, sort_keys=True
    )
    manifest["manifest_sha256"] = sha256(payload.encode("utf-8")).hexdigest()
    return ValidationResult(
        ok=len(errors) == 0, errors=sorted(set(errors)), manifest=manifest
    )


def _invalid_result(errors: list[str]) -> ValidationResult:
    manifest: dict[str, Any] = {
        "ok": False,
        "symbol": "",
        "trade_mode": "",
        "approval_ref": "",
        "captured_utc": "",
        "deal_count": 0,
        "entries_seen": [],
        "total_spread_usd": "0",
        "total_adverse_slippage_usd": "0",
        "total_cost_usd": "0",
        "risk_usd": None,
        "cost_r": None,
        "cost_r_illustrative_only": True,
        "deals": [],
        "errors": sorted(set(errors)),
        "manifest_sha256": "",
    }
    payload = json.dumps(
        {k: v for k, v in manifest.items() if k != "manifest_sha256"}, sort_keys=True
    )
    manifest["manifest_sha256"] = sha256(payload.encode("utf-8")).hexdigest()
    return ValidationResult(ok=False, errors=sorted(set(errors)), manifest=manifest)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate redacted S1 capture JSON.")
    parser.add_argument("capture_json", type=Path, help="Path to redacted capture JSON")
    parser.add_argument(
        "--out", type=Path, default=None, help="Optional manifest JSON output path"
    )
    args = parser.parse_args(argv)
    try:
        result = validate_capture(_load_json(args.capture_json))
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        msg = str(exc).replace("\n", " ").strip()[:240]
        result = _invalid_result([f"invalid_capture_json:{msg}"])
    text = json.dumps(result.manifest, indent=2, sort_keys=True)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if result.ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
