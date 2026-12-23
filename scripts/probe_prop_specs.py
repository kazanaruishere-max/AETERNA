# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false
"""Read-only MT5 Prop-Firm Specification Probe (ZERO-DUMMY, fail-closed on Exness / mismatch).

Supports ``--broker fundingpips`` (and ``--broker ftmo``) with auto-resolution of common
broker symbol variations (e.g. ``XAUUSD``, ``NDX100``/``US100``/``USTEC``, ``BTCUSD``,
``USDJPY``) and strict fail-closed server verification so an Exness terminal can never
overwrite a prop-firm config.

Strictly read-only MT5 calls: initialize, shutdown, account_info, symbol_info, symbol_select,
symbol_info_tick, copy_ticks_from, last_error. NEVER calls order_send/order_check/PositionModify.
Fields not exposed by MT5 API (commission, slippage, EA/news/weekend rules, daily break UTC)
stay explicitly marked ``NEEDS_MANUAL_VERIFY``.
"""

from __future__ import annotations

import argparse
import importlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import yaml

from scripts.probe_pull_fx_majors import (
    _compute_proportional_swap_bps,
    _probe_tick_spreads,
)

ROOT = Path(__file__).resolve().parents[1]
NEEDS_MANUAL_VERIFY = "NEEDS_MANUAL_VERIFY"
NEEDS_PROP_PROBE = "NEEDS_PROP_PROBE"


@dataclass(frozen=True)
class PropBrokerSpec:
    """Broker profile for fail-closed server checks and default output paths."""

    broker_id: str
    display_name: str
    server_keywords: tuple[str, ...]
    default_yaml: Path
    default_report: Path


PROP_BROKERS: dict[str, PropBrokerSpec] = {
    "fundingpips": PropBrokerSpec(
        broker_id="fundingpips",
        display_name="FundingPips 50K",
        server_keywords=("fundingpips", "funding pips"),
        default_yaml=ROOT / "config" / "cost_models_fundingpips_50k.yaml",
        default_report=ROOT / "data" / "fundingpips_specs_probe_report.json",
    ),
    "ftmo": PropBrokerSpec(
        broker_id="ftmo",
        display_name="FTMO 50K",
        server_keywords=("ftmo",),
        default_yaml=ROOT / "config" / "cost_models_ftmo_50k.yaml",
        default_report=ROOT / "data" / "ftmo_specs_probe_report.json",
    ),
}

DEFAULT_SYMBOL_CANDIDATES: dict[str, tuple[str, ...]] = {
    "XAUUSD": ("XAUUSD", "GOLD", "XAUUSD.cash", "XAUUSD.pro"),
    "NAS100": (
        "NDX100",
        "US100",
        "USTEC",
        "US100.cash",
        "NAS100",
        "USTEC.cash",
        "NDX100.cash",
    ),
    "BTCUSD": ("BTCUSD", "BTCUSD.cash", "BITCOIN"),
    "USDJPY": ("USDJPY", "USDJPY.cash", "USDJPY.pro"),
}


def _verify_prop_server(
    mt5: Any,
    broker: PropBrokerSpec,
    *,
    allow_non_matching: bool = False,
) -> dict[str, Any]:
    """Fail-closed on Exness or non-matching broker server/company."""
    ai = mt5.account_info()
    if ai is None:
        raise RuntimeError(
            f"Fail-closed: MT5 account_info() returned None ({mt5.last_error()})"
        )
    company = str(getattr(ai, "company", "") or "")
    server = str(getattr(ai, "server", "") or "")
    currency = str(getattr(ai, "currency", "") or "")
    balance = float(getattr(ai, "balance", 0.0) or 0.0)
    equity = float(getattr(ai, "equity", 0.0) or 0.0)
    trade_mode = int(getattr(ai, "trade_mode", -1))

    haystack = f"{company} {server}".lower()
    if "exness" in haystack and not allow_non_matching:
        raise RuntimeError(
            f"Fail-closed: connected MT5 terminal is EXNESS "
            f"(company={company!r}, server={server!r}). Refusing to overwrite "
            f"{broker.display_name} config."
        )
    is_verified = any(kw in haystack for kw in broker.server_keywords)
    if not is_verified and not allow_non_matching:
        raise RuntimeError(
            f"Fail-closed: connected MT5 terminal does NOT match {broker.display_name} "
            f"(company={company!r}, server={server!r}). Expected one of "
            f"{list(broker.server_keywords)}."
        )
    return {
        "broker_id": broker.broker_id,
        "company": company,
        "server": server,
        "currency": currency,
        "balance": balance,
        "equity": equity,
        "trade_mode": trade_mode,
        "is_broker_verified": is_verified,
    }


def _resolve_symbol(
    mt5: Any,
    candidates: tuple[str, ...],
) -> tuple[str | None, Any | None]:
    """Return the first exact MT5 symbol matching ``candidates`` (no fuzzy substitution)."""
    for sym in candidates:
        info = mt5.symbol_info(sym)
        if info is not None:
            return sym, info
    return None, None


def _parse_symbol_overrides(
    raw_overrides: list[str] | None,
) -> dict[str, tuple[str, ...]]:
    out = dict(DEFAULT_SYMBOL_CANDIDATES)
    if not raw_overrides:
        return out
    for item in raw_overrides:
        if "=" not in item:
            raise ValueError(
                f"Invalid --symbol override '{item}' (expected KEY=SYMBOL)"
            )
        key, val = item.split("=", 1)
        k_norm = key.strip().upper()
        v_norm = val.strip()
        if k_norm not in DEFAULT_SYMBOL_CANDIDATES or not v_norm:
            raise ValueError(
                f"Invalid --symbol override '{item}'. Allowed keys: "
                f"{sorted(DEFAULT_SYMBOL_CANDIDATES)}"
            )
        out[k_norm] = (v_norm,)
    return out


def _probe_one_symbol(
    mt5: Any,
    canonical_id: str,
    candidates: tuple[str, ...],
    *,
    now_utc: datetime,
) -> dict[str, Any]:
    resolved, info = _resolve_symbol(mt5, candidates)
    if resolved is None or info is None:
        return {
            "instrument_id": canonical_id,
            "available": False,
            "candidates_tried": list(candidates),
            "error": f"None of candidates found: {list(candidates)}",
        }
    if not mt5.symbol_select(resolved, True):
        return {
            "instrument_id": canonical_id,
            "broker_symbol": resolved,
            "available": False,
            "error": f"symbol_select('{resolved}', True) failed: {mt5.last_error()}",
        }
    info = mt5.symbol_info(resolved)
    if info is None:
        return {
            "instrument_id": canonical_id,
            "broker_symbol": resolved,
            "available": False,
            "error": "symbol_info None after select",
        }

    tick = mt5.symbol_info_tick(resolved)
    ref_bid = (
        float(tick.bid)
        if tick is not None and float(tick.bid) > 0.0
        else float(getattr(info, "bid", 0.0))
    )
    ref_ask = (
        float(tick.ask)
        if tick is not None and float(tick.ask) > 0.0
        else float(getattr(info, "ask", 0.0))
    )
    point = float(info.point)
    spread_info = _probe_tick_spreads(mt5, resolved, point, now_utc=now_utc)
    if spread_info["median_pts"] is None and getattr(info, "spread", None) is not None:
        sp_int = float(info.spread)
        if sp_int > 0.0:
            spread_info = {
                "source": "MT5_SYMBOL_INFO_SPREAD",
                "n_samples": 1,
                "median_pts": round(sp_int, 2),
                "p90_pts": round(sp_int, 2),
                "max_pts": round(sp_int, 2),
            }

    swap_mode = int(getattr(info, "swap_mode", -1))
    swap_long = float(info.swap_long)
    swap_short = float(info.swap_short)
    swap_long_bps, swap_method = _compute_proportional_swap_bps(
        swap_raw=swap_long, swap_mode=swap_mode, point=point, ref_price=ref_bid
    )
    swap_short_bps, _ = _compute_proportional_swap_bps(
        swap_raw=swap_short, swap_mode=swap_mode, point=point, ref_price=ref_bid
    )
    med_pts = spread_info["median_pts"]
    spread_bps = (
        round(((float(med_pts) * point) / ref_bid) * 10_000.0, 4)
        if (med_pts is not None and ref_bid > 0.0 and point > 0.0)
        else None
    )

    return {
        "instrument_id": canonical_id,
        "broker_symbol": resolved,
        "available": True,
        "digits": int(info.digits),
        "point": point,
        "tick_size": float(info.trade_tick_size),
        "tick_value": float(info.trade_tick_value),
        "contract_size": float(info.trade_contract_size),
        "volume_min": float(info.volume_min),
        "volume_step": float(info.volume_step),
        "trade_stops_level": int(getattr(info, "trade_stops_level", 0)),
        "currency_profit": str(getattr(info, "currency_profit", "")),
        "ref_bid": ref_bid,
        "ref_ask": ref_ask,
        "spread": spread_info,
        "spread_bps": spread_bps,
        "swap_mode": swap_mode,
        "swap_long": swap_long,
        "swap_short": swap_short,
        "swap_rollover3days": int(info.swap_rollover3days),
        "swap_long_bps_per_night": swap_long_bps,
        "swap_short_bps_per_night": swap_short_bps,
        "swap_bps_method": swap_method,
        "commission_bps_rt": NEEDS_MANUAL_VERIFY,
        "slippage_bps": NEEDS_MANUAL_VERIFY,
        "probed_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _update_prop_yaml(
    yaml_path: Path,
    broker: PropBrokerSpec,
    account_meta: dict[str, Any],
    symbols_out: dict[str, Any],
    *,
    now_utc: datetime,
) -> None:
    """Update prop-firm YAML with verified MT5 fields only; manual fields stay unfilled."""
    raw: Any = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError(f"Invalid prop YAML: {yaml_path}")
    doc = cast(dict[str, Any], raw)
    doc["broker_id"] = broker.broker_id
    doc["probe_status"] = "PARTIAL_MT5_PROBED_MANUAL_FIELDS_PENDING"
    doc["probed_utc"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    doc["account_type"] = NEEDS_MANUAL_VERIFY
    doc["mt5_server_verified"] = account_meta["server"]
    doc["mt5_company_verified"] = account_meta["company"]

    rules_raw = doc.get("challenge_rules_50k")
    if isinstance(rules_raw, dict):
        rules = cast(dict[str, Any], rules_raw)
        for rk in (
            "ea_allowed_rule",
            "news_trading_rule",
            "weekend_holding_rule",
            "rollover_daily_break_utc",
        ):
            if rk in rules:
                rules[rk] = NEEDS_MANUAL_VERIFY

    inst_raw = doc.get("instruments")
    if not isinstance(inst_raw, dict):
        raise TypeError(f"Missing instruments block in {yaml_path}")
    inst_map = cast(dict[str, Any], inst_raw)

    for cid, spec in symbols_out.items():
        if not spec.get("available"):
            continue
        blk_raw = inst_map.get(cid)
        if not isinstance(blk_raw, dict):
            continue
        blk = cast(dict[str, Any], blk_raw)
        blk["broker_symbol"] = spec["broker_symbol"]
        blk["tick_size"] = float(spec["tick_size"])
        blk["contract_size"] = float(spec["contract_size"])
        blk["spread_bps"] = (
            spec["spread_bps"]
            if spec["spread_bps"] is not None
            else NEEDS_MANUAL_VERIFY
        )
        # Preserve manually/live-fill verified fields on re-probe.
        comm_status = str(blk.get("commission_status", "")).strip()
        if comm_status not in ("VERIFIED_TRIAL_FILL", "VERIFIED_LIVE_FILL"):
            blk["commission_bps_rt"] = NEEDS_MANUAL_VERIFY
        slip_status = str(blk.get("slippage_status", "")).strip()
        if slip_status not in ("VERIFIED_TRIAL_FILL", "VERIFIED_LIVE_FILL"):
            blk["slippage_bps"] = NEEDS_MANUAL_VERIFY
        blk["swap_long_bps_per_night"] = (
            spec["swap_long_bps_per_night"]
            if spec["swap_long_bps_per_night"] is not None
            else NEEDS_MANUAL_VERIFY
        )
        blk["swap_short_bps_per_night"] = (
            spec["swap_short_bps_per_night"]
            if spec["swap_short_bps_per_night"] is not None
            else NEEDS_MANUAL_VERIFY
        )
        blk["swap_triple_day"] = int(spec["swap_rollover3days"])
        blk["swap_source"] = (
            f"{broker.display_name} MT5 probe {spec['probed_utc'][:10]} "
            f"(server={account_meta['server']}, ref_bid={spec['ref_bid']}, "
            f"swap_mode={spec['swap_mode']}, method={spec['swap_bps_method']})"
        )

    header = (
        f"# {broker.display_name} Audit Schema (partially populated by scripts/probe_prop_specs.py).\n"
        "# Commission, slippage, account_type, and EA/news/weekend rules remain\n"
        "# NEEDS_MANUAL_VERIFY until verified from official contract terms & real fills.\n\n"
    )
    yaml_path.write_text(
        header + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def run_prop_probe(
    *,
    broker_id: str = "fundingpips",
    prop_yaml: Path | None = None,
    symbol_overrides: dict[str, tuple[str, ...]] | None = None,
    mt5_module: Any | None = None,
    now_utc: datetime | None = None,
    allow_non_matching: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Connect read-only to MT5, verify prop broker server, probe 4 portfolio symbols."""
    key = broker_id.strip().lower()
    if key not in PROP_BROKERS:
        raise ValueError(
            f"Unsupported broker '{broker_id}'. Allowed: {sorted(PROP_BROKERS)}"
        )
    broker = PROP_BROKERS[key]
    target_yaml = prop_yaml if prop_yaml is not None else broker.default_yaml
    ts_now = now_utc if now_utc is not None else datetime.now(UTC)
    mt5 = (
        mt5_module if mt5_module is not None else importlib.import_module("MetaTrader5")
    )
    if not mt5.initialize():
        raise RuntimeError(f"MT5 initialize() failed: {mt5.last_error()}")

    candidates_map = (
        symbol_overrides if symbol_overrides is not None else DEFAULT_SYMBOL_CANDIDATES
    )
    symbols_out: dict[str, Any] = {}
    try:
        account_meta = _verify_prop_server(
            mt5, broker, allow_non_matching=allow_non_matching
        )
        for cid, cands in candidates_map.items():
            symbols_out[cid] = _probe_one_symbol(mt5, cid, cands, now_utc=ts_now)
    finally:
        mt5.shutdown()

    if not dry_run and target_yaml.is_file():
        _update_prop_yaml(
            target_yaml, broker, account_meta, symbols_out, now_utc=ts_now
        )

    return {
        "meta": {
            "generated_utc": ts_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generator": "scripts/probe_prop_specs.py",
            "broker_id": broker.broker_id,
            "read_only_mt5": True,
            "dry_run": dry_run,
        },
        "account": account_meta,
        "manual_verify_required": [
            "account_type",
            "commission_bps_rt per instrument",
            "slippage_bps per instrument (from fills)",
            "challenge_rules_50k.ea_allowed_rule",
            "challenge_rules_50k.news_trading_rule",
            "challenge_rules_50k.weekend_holding_rule",
            "challenge_rules_50k.rollover_daily_break_utc",
        ],
        "symbols": symbols_out,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only prop-firm MT5 specification probe (FundingPips / FTMO)."
    )
    parser.add_argument(
        "--broker",
        choices=sorted(PROP_BROKERS),
        default="fundingpips",
        help="Target prop broker profile (default: fundingpips)",
    )
    parser.add_argument("--prop-yaml", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument(
        "--symbol",
        action="append",
        dest="symbols",
        help="Optional override KEY=SYMBOL (repeatable), e.g. --symbol NAS100=NDX100",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-non-matching", action="store_true")
    args = parser.parse_args(argv)

    broker = PROP_BROKERS[args.broker]
    out_path = args.out if args.out is not None else broker.default_report
    overrides = _parse_symbol_overrides(args.symbols)
    report = run_prop_probe(
        broker_id=args.broker,
        prop_yaml=args.prop_yaml,
        symbol_overrides=overrides,
        allow_non_matching=bool(args.allow_non_matching),
        dry_run=bool(args.dry_run),
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")

    acct = report["account"]
    print(
        f"ACCOUNT ({broker.display_name}): company={acct['company']!r} "
        f"server={acct['server']!r} eq={acct['equity']} {acct['currency']}"
    )
    for cid, sp in report["symbols"].items():
        if not sp.get("available"):
            print(f"  {cid:6s} | UNAVAILABLE | {sp.get('error')}")
            continue
        print(
            f"  {cid:6s} ({sp['broker_symbol']}) | ref={sp['ref_bid']} pt={sp['point']} "
            f"tv={sp['tick_value']} sp_med={sp['spread']['median_pts']}pts ({sp['spread_bps']}bps) "
            f"swap=({sp['swap_long']}/{sp['swap_short']}, mode={sp['swap_mode']}, "
            f"3x={sp['swap_rollover3days']}, bps={sp['swap_long_bps_per_night']}/{sp['swap_short_bps_per_night']})"
        )
    print(f"MANUAL_VERIFY_REQUIRED={report['manual_verify_required']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
