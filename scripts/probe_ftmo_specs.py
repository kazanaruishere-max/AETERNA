# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false
"""Read-only MT5 FTMO 50K Specification Probe (ZERO-DUMMY, fail-closed on non-FTMO server).

Verifies the connected MT5 terminal belongs to an FTMO server/company before probing any
symbols or writing ``config/cost_models_ftmo_50k.yaml``. Supports flexible candidate symbol
auto-resolution and CLI overrides without hardcoding Exness names.

Strictly read-only MT5 calls: initialize, shutdown, account_info, symbol_info, symbol_select,
symbol_info_tick, copy_ticks_from, last_error. NEVER calls order_send/order_check/PositionModify.
Fields not exposed by MT5 API (commission, news/weekend rules, daily break UTC) stay
explicitly marked ``NEEDS_MANUAL_VERIFY``.
"""

from __future__ import annotations

import argparse
import importlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import yaml

from scripts.probe_pull_fx_majors import (
    _compute_proportional_swap_bps,
    _probe_tick_spreads,
)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FTMO_YAML = ROOT / "config" / "cost_models_ftmo_50k.yaml"
DEFAULT_REPORT = ROOT / "data" / "ftmo_specs_probe_report.json"

DEFAULT_SYMBOL_CANDIDATES: dict[str, tuple[str, ...]] = {
    "XAUUSD": ("XAUUSD", "GOLD", "XAUUSD.cash"),
    "NAS100": ("US100.cash", "USTEC", "NAS100", "US100", "NDX100"),
    "BTCUSD": ("BTCUSD", "BTCUSD.cash", "BITCOIN"),
    "USDJPY": ("USDJPY", "USDJPY.cash"),
}
NEEDS_MANUAL_VERIFY = "NEEDS_MANUAL_VERIFY"


def _verify_ftmo_server(mt5: Any, *, allow_non_ftmo: bool = False) -> dict[str, Any]:
    """Fail-closed unless connected MT5 account company/server clearly matches FTMO."""
    ai = mt5.account_info()
    if ai is None:
        raise RuntimeError(f"Fail-closed: MT5 account_info() returned None ({mt5.last_error()})")
    company = str(getattr(ai, "company", "") or "")
    server = str(getattr(ai, "server", "") or "")
    currency = str(getattr(ai, "currency", "") or "")
    balance = float(getattr(ai, "balance", 0.0) or 0.0)
    equity = float(getattr(ai, "equity", 0.0) or 0.0)
    trade_mode = int(getattr(ai, "trade_mode", -1))

    is_ftmo = ("ftmo" in company.lower()) or ("ftmo" in server.lower())
    if not is_ftmo and not allow_non_ftmo:
        raise RuntimeError(
            f"Fail-closed: connected MT5 terminal is NOT FTMO "
            f"(company={company!r}, server={server!r}). "
            f"Open your FTMO Free Trial terminal before running this probe."
        )
    return {
        "company": company,
        "server": server,
        "currency": currency,
        "balance": balance,
        "equity": equity,
        "trade_mode": trade_mode,
        "is_ftmo_verified": is_ftmo,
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


def _parse_symbol_overrides(raw_overrides: list[str] | None) -> dict[str, tuple[str, ...]]:
    out = dict(DEFAULT_SYMBOL_CANDIDATES)
    if not raw_overrides:
        return out
    for item in raw_overrides:
        if "=" not in item:
            raise ValueError(f"Invalid --symbol override '{item}' (expected KEY=SYMBOL)")
        key, val = item.split("=", 1)
        k_norm = key.strip().upper()
        v_norm = val.strip()
        if k_norm not in DEFAULT_SYMBOL_CANDIDATES or not v_norm:
            raise ValueError(
                f"Invalid --symbol override '{item}'. Allowed keys: {sorted(DEFAULT_SYMBOL_CANDIDATES)}"
            )
        out[k_norm] = (v_norm,)
    return out


def _probe_one_ftmo_symbol(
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
            "ftmo_symbol": resolved,
            "available": False,
            "error": f"symbol_select('{resolved}', True) failed: {mt5.last_error()}",
        }
    info = mt5.symbol_info(resolved)
    if info is None:
        return {
            "instrument_id": canonical_id,
            "ftmo_symbol": resolved,
            "available": False,
            "error": "symbol_info None after select",
        }

    tick = mt5.symbol_info_tick(resolved)
    ref_bid = float(tick.bid) if tick is not None and float(tick.bid) > 0.0 else float(getattr(info, "bid", 0.0))
    ref_ask = float(tick.ask) if tick is not None and float(tick.ask) > 0.0 else float(getattr(info, "ask", 0.0))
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
        "ftmo_symbol": resolved,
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


def _update_ftmo_yaml(
    yaml_path: Path,
    account_meta: dict[str, Any],
    symbols_out: dict[str, Any],
    *,
    now_utc: datetime,
) -> None:
    """Update ``config/cost_models_ftmo_50k.yaml`` with verified MT5 fields only."""
    raw: Any = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError(f"Invalid FTMO YAML: {yaml_path}")
    doc = cast(dict[str, Any], raw)
    doc["probe_status"] = "PARTIAL_MT5_PROBED_MANUAL_FIELDS_PENDING"
    doc["probed_utc"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    doc["account_type"] = NEEDS_MANUAL_VERIFY
    doc["mt5_server_verified"] = account_meta["server"]
    doc["mt5_company_verified"] = account_meta["company"]

    rules_raw = doc.get("challenge_rules_50k")
    if isinstance(rules_raw, dict):
        rules = cast(dict[str, Any], rules_raw)
        rules["news_trading_rule"] = NEEDS_MANUAL_VERIFY
        rules["weekend_holding_rule"] = NEEDS_MANUAL_VERIFY
        rules["rollover_daily_break_utc"] = NEEDS_MANUAL_VERIFY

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
        blk["ftmo_symbol"] = spec["ftmo_symbol"]
        blk["tick_size"] = float(spec["tick_size"])
        blk["contract_size"] = float(spec["contract_size"])
        blk["spread_bps"] = spec["spread_bps"] if spec["spread_bps"] is not None else NEEDS_MANUAL_VERIFY
        blk["commission_bps_rt"] = NEEDS_MANUAL_VERIFY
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
            f"FTMO MT5 probe {spec['probed_utc'][:10]} "
            f"(server={account_meta['server']}, ref_bid={spec['ref_bid']}, "
            f"swap_mode={spec['swap_mode']}, method={spec['swap_bps_method']})"
        )

    header = (
        "# FTMO 50K Audit Schema (partially populated by scripts/probe_ftmo_specs.py).\n"
        "# Commission, slippage, account_type (Standard vs Swing), and news/weekend rules\n"
        "# remain NEEDS_MANUAL_VERIFY until verified from FTMO contract terms & real fills.\n\n"
    )
    yaml_path.write_text(
        header + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def run_ftmo_probe(
    *,
    ftmo_yaml: Path = DEFAULT_FTMO_YAML,
    symbol_overrides: dict[str, tuple[str, ...]] | None = None,
    mt5_module: Any | None = None,
    now_utc: datetime | None = None,
    allow_non_ftmo: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Connect read-only to MT5, verify FTMO server, probe 4 portfolio symbols."""
    ts_now = now_utc if now_utc is not None else datetime.now(UTC)
    mt5 = mt5_module if mt5_module is not None else importlib.import_module("MetaTrader5")
    if not mt5.initialize():
        raise RuntimeError(f"MT5 initialize() failed: {mt5.last_error()}")

    candidates_map = symbol_overrides if symbol_overrides is not None else DEFAULT_SYMBOL_CANDIDATES
    symbols_out: dict[str, Any] = {}
    try:
        account_meta = _verify_ftmo_server(mt5, allow_non_ftmo=allow_non_ftmo)
        for cid, cands in candidates_map.items():
            symbols_out[cid] = _probe_one_ftmo_symbol(mt5, cid, cands, now_utc=ts_now)
    finally:
        mt5.shutdown()

    if not dry_run and ftmo_yaml.is_file():
        _update_ftmo_yaml(ftmo_yaml, account_meta, symbols_out, now_utc=ts_now)

    return {
        "meta": {
            "generated_utc": ts_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generator": "scripts/probe_ftmo_specs.py",
            "read_only_mt5": True,
            "dry_run": dry_run,
        },
        "account": account_meta,
        "manual_verify_required": [
            "account_type (Standard vs Swing)",
            "commission_bps_rt per instrument",
            "slippage_bps per instrument (from fills)",
            "challenge_rules_50k.news_trading_rule",
            "challenge_rules_50k.weekend_holding_rule",
            "challenge_rules_50k.rollover_daily_break_utc",
        ],
        "symbols": symbols_out,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only FTMO 50K MT5 specification probe.")
    parser.add_argument("--ftmo-yaml", type=Path, default=DEFAULT_FTMO_YAML)
    parser.add_argument("--out", type=Path, default=DEFAULT_REPORT)
    parser.add_argument(
        "--symbol",
        action="append",
        dest="symbols",
        help="Optional override KEY=SYMBOL (repeatable), e.g. --symbol NAS100=US100.cash",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-non-ftmo", action="store_true")
    args = parser.parse_args(argv)

    overrides = _parse_symbol_overrides(args.symbols)
    report = run_ftmo_probe(
        ftmo_yaml=args.ftmo_yaml,
        symbol_overrides=overrides,
        allow_non_ftmo=bool(args.allow_non_ftmo),
        dry_run=bool(args.dry_run),
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")

    acct = report["account"]
    print(f"ACCOUNT: company={acct['company']!r} server={acct['server']!r} eq={acct['equity']} {acct['currency']}")
    for cid, sp in report["symbols"].items():
        if not sp.get("available"):
            print(f"  {cid:6s} | UNAVAILABLE | {sp.get('error')}")
            continue
        print(
            f"  {cid:6s} ({sp['ftmo_symbol']}) | ref={sp['ref_bid']} pt={sp['point']} tv={sp['tick_value']} "
            f"sp_med={sp['spread']['median_pts']}pts ({sp['spread_bps']}bps) "
            f"swap=({sp['swap_long']}/{sp['swap_short']}, mode={sp['swap_mode']}, 3x={sp['swap_rollover3days']}, "
            f"bps={sp['swap_long_bps_per_night']}/{sp['swap_short_bps_per_night']})"
        )
    print(f"MANUAL_VERIFY_REQUIRED={report['manual_verify_required']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
