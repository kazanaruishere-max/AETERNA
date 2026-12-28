# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false
"""Read-only MT5 Prop-Firm Specification Probe (ZERO-DUMMY, fail-closed on Exness / mismatch).

Supports ``--broker fundingpips`` (and ``--broker ftmo``) with auto-resolution of common
broker symbol variations (e.g. ``XAUUSD``, ``NDX100``/``US100``/``USTEC``, ``BTCUSD``,
``USDJPY``) and strict fail-closed server verification so an Exness terminal can never
overwrite a prop-firm config.

Strictly read-only MT5 calls: initialize, shutdown, account_info, symbol_info, symbol_select,
symbol_info_tick, copy_ticks_from, order_calc_profit, last_error. NEVER calls order_send/order_check/PositionModify.
Fields not exposed by MT5 API (commission, slippage, EA/news/weekend rules, daily break UTC,
symbol trading sessions) stay explicitly marked ``NEEDS_MANUAL_VERIFY``.
"""

from __future__ import annotations

import argparse
import importlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import yaml

from engine.risk_gate.adapter_contract import estimate_loss_per_lot_mt5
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

CANDIDATE_RESEARCH_SYMBOLS: dict[str, tuple[str, ...]] = {
    "EURUSD": ("EURUSD", "EURUSD.cash", "EURUSD.pro"),
    "GBPUSD": ("GBPUSD", "GBPUSD.cash", "GBPUSD.pro"),
}

# Deterministic SL distances for read-only OrderCalcProfit parity checks (price units).
ORDER_CALC_SL_DISTANCES: dict[str, float] = {
    "XAUUSD": 6.0,
    "NAS100": 35.0,
    "BTCUSD": 500.0,
    "USDJPY": 0.25,
    "EURUSD": 0.0014,
    "GBPUSD": 0.0016,
}

# Diagnostic Cost-to-SL (%) configurations: (unit_label, sl_distances_in_price_units, pip_or_unit_divisor).
COST_TO_SL_SPECS: dict[str, tuple[str, tuple[float, ...], float]] = {
    "EURUSD": ("pips", (0.0010, 0.0014, 0.0018), 0.0001),
    "GBPUSD": ("pips", (0.0012, 0.0016, 0.0022), 0.0001),
    "XAUUSD": ("usd_px", (3.5, 6.0, 10.0), 1.0),
    "NAS100": ("index_pts", (20.0, 35.0, 45.0), 1.0),
}

PENDING_SENTINELS: frozenset[str] = frozenset(
    {NEEDS_MANUAL_VERIFY, NEEDS_PROP_PROBE, "NEEDS_FTMO_PROBE"}
)


def _is_pending_value(val: Any) -> bool:
    return val is None or str(val).strip().upper() in PENDING_SENTINELS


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
    *,
    include_candidates: bool = False,
) -> dict[str, tuple[str, ...]]:
    out = dict(DEFAULT_SYMBOL_CANDIDATES)
    if include_candidates:
        out.update(CANDIDATE_RESEARCH_SYMBOLS)
    if not raw_overrides:
        return out
    allowed = set(DEFAULT_SYMBOL_CANDIDATES) | set(CANDIDATE_RESEARCH_SYMBOLS)
    for item in raw_overrides:
        if "=" not in item:
            raise ValueError(
                f"Invalid --symbol override '{item}' (expected KEY=SYMBOL)"
            )
        key, val = item.split("=", 1)
        k_norm = key.strip().upper()
        v_norm = val.strip()
        if k_norm not in allowed or not v_norm:
            raise ValueError(
                f"Invalid --symbol override '{item}'. Allowed keys: {sorted(allowed)}"
            )
        out[k_norm] = (v_norm,)
    return out


def _probe_sessions(mt5: Any, symbol: str) -> dict[str, Any]:
    """Check if MT5 Python API exposes daily/Friday trading sessions; mark NEEDS_MANUAL_VERIFY otherwise."""
    fn = getattr(mt5, "symbol_info_session_trade", None)
    if not callable(fn):
        return {
            "status": NEEDS_MANUAL_VERIFY,
            "reason": "MT5 Python API does not expose symbol_info_session_trade",
            "daily": NEEDS_MANUAL_VERIFY,
            "friday": NEEDS_MANUAL_VERIFY,
        }
    return {
        "status": NEEDS_MANUAL_VERIFY,
        "reason": f"symbol_info_session_trade present on {symbol} but parser not yet verified",
        "daily": NEEDS_MANUAL_VERIFY,
        "friday": NEEDS_MANUAL_VERIFY,
    }


def _check_order_calc_profit_parity(
    mt5: Any,
    canonical_id: str,
    spec: dict[str, Any],
) -> dict[str, Any]:
    """Compare read-only MT5 order_calc_profit(1.0 lot) vs adapter_contract formula for BUY & SELL."""
    broker_sym = str(spec["broker_symbol"])
    ref_bid = float(spec["ref_bid"])
    ref_ask = float(spec["ref_ask"])
    tick_size = float(spec["tick_size"])
    tick_value = float(spec["tick_value"])
    tick_value_loss = float(spec.get("trade_tick_value_loss") or 0.0)
    sl_dist = ORDER_CALC_SL_DISTANCES.get(canonical_id)
    if sl_dist is None or tick_size <= 0.0 or ref_bid <= 0.0:
        return {
            "instrument_id": canonical_id,
            "broker_symbol": broker_sym,
            "status": "SKIPPED",
            "reason": "Missing SL distance, tick_size, or bid quote",
        }
    eff_tv = (
        max(tick_value_loss, tick_value)
        if tick_value_loss > 0.0 and tick_value > 0.0
        else (tick_value_loss if tick_value_loss > 0.0 else tick_value)
    )
    formula_loss_usd = (sl_dist / tick_size) * eff_tv
    results: dict[str, Any] = {
        "instrument_id": canonical_id,
        "broker_symbol": broker_sym,
        "sl_distance_px": sl_dist,
        "tick_size": tick_size,
        "trade_tick_value": tick_value,
        "trade_tick_value_loss": tick_value_loss,
        "effective_tick_value_used": eff_tv,
        "formula_loss_1lot_usd": round(formula_loss_usd, 4),
        "directions": {},
        "max_abs_deviation_pct": 0.0,
        "deviation_gt_1pct": False,
    }
    max_dev = 0.0
    any_error = False
    for direction, entry_px, sl_px in (
        (
            "BUY",
            ref_ask if ref_ask > 0.0 else ref_bid,
            (ref_ask if ref_ask > 0.0 else ref_bid) - sl_dist,
        ),
        ("SELL", ref_bid, ref_bid + sl_dist),
    ):
        res = estimate_loss_per_lot_mt5(
            mt5,
            venue_symbol=broker_sym,
            direction=direction,
            entry_price=Decimal(str(round(entry_px, int(spec["digits"])))),
            sl_price=Decimal(str(round(sl_px, int(spec["digits"])))),
            lot=Decimal("1.0"),
        )
        if isinstance(res, Decimal):
            mt5_loss = float(res)
            diff_pct = (
                ((formula_loss_usd - mt5_loss) / mt5_loss) * 100.0
                if mt5_loss > 0.0
                else None
            )
            if diff_pct is not None:
                max_dev = max(max_dev, abs(diff_pct))
            results["directions"][direction] = {
                "status": "OK",
                "entry_price": round(entry_px, int(spec["digits"])),
                "sl_price": round(sl_px, int(spec["digits"])),
                "mt5_order_calc_loss_1lot_usd": round(mt5_loss, 4),
                "formula_minus_mt5_usd": round(formula_loss_usd - mt5_loss, 4),
                "deviation_pct": round(diff_pct, 4) if diff_pct is not None else None,
            }
        else:
            any_error = True
            results["directions"][direction] = {
                "status": "ERROR",
                "error": str(res),
                "entry_price": round(entry_px, int(spec["digits"])),
                "sl_price": round(sl_px, int(spec["digits"])),
            }
    results["max_abs_deviation_pct"] = round(max_dev, 4)
    results["deviation_gt_1pct"] = max_dev > 1.0
    results["status"] = (
        "DEVIATION_GT_1PCT" if max_dev > 1.0 else ("ERROR" if any_error else "OK")
    )
    return results


def compute_cost_to_sl_diagnostics(
    symbols_out: dict[str, Any],
    *,
    slippage_sensitivities_bps: tuple[float, ...] = (0.2, 0.5),
) -> dict[str, list[dict[str, Any]]]:
    """Build Cost-to-SL (%) diagnostic rows using live spread + Standard ($5) vs Swing ($10) comm."""
    diag: dict[str, list[dict[str, Any]]] = {}
    for cid, (unit_label, sl_distances, unit_div) in COST_TO_SL_SPECS.items():
        sp = symbols_out.get(cid)
        if not isinstance(sp, dict) or not sp.get("available"):
            continue
        ref_bid = float(sp.get("ref_bid") or 0.0)
        cs = float(sp.get("contract_size") or 0.0)
        spread_bps = sp.get("spread_bps")
        if ref_bid <= 0.0 or cs <= 0.0 or spread_bps is None:
            continue
        sp_bps = float(spread_bps)
        notional_1lot = ref_bid * cs
        # FundingPips: NDX100 = $0/lot both tiers; FX & Metals = $5 Eval/Std vs $10 Master Swing.
        if cid == "NAS100":
            comm_std_usd, comm_swing_usd = 0.0, 0.0
        else:
            comm_std_usd, comm_swing_usd = 5.0, 10.0
        comm_std_bps = (comm_std_usd / notional_1lot) * 10_000.0
        comm_swing_bps = (comm_swing_usd / notional_1lot) * 10_000.0

        rows: list[dict[str, Any]] = []
        for sl_px in sl_distances:
            sl_bps = (sl_px / ref_bid) * 10_000.0
            base_std_bps = sp_bps + comm_std_bps
            base_swing_bps = sp_bps + comm_swing_bps
            row: dict[str, Any] = {
                "instrument_id": cid,
                "sl_unit": unit_label,
                "sl_value": round(sl_px / unit_div, 2),
                "sl_price_dist": sl_px,
                "sl_bps": round(sl_bps, 4),
                "spread_bps": round(sp_bps, 4),
                "comm_std_5_bps": round(comm_std_bps, 4),
                "comm_swing_10_bps": round(comm_swing_bps, 4),
                "cost_to_sl_std_pct": round((base_std_bps / sl_bps) * 100.0, 2),
                "cost_to_sl_swing_pct": round((base_swing_bps / sl_bps) * 100.0, 2),
                "slippage_sensitivity": {
                    f"+{slip:.1f}bps": {
                        "std_pct": round(((base_std_bps + slip) / sl_bps) * 100.0, 2),
                        "swing_pct": round(
                            ((base_swing_bps + slip) / sl_bps) * 100.0, 2
                        ),
                    }
                    for slip in slippage_sensitivities_bps
                },
            }
            rows.append(row)
        diag[cid] = rows
    return diag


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
    tick_value_loss = float(getattr(info, "trade_tick_value_loss", 0.0) or 0.0)
    volume_max = float(getattr(info, "volume_max", 0.0) or 0.0)

    return {
        "instrument_id": canonical_id,
        "broker_symbol": resolved,
        "available": True,
        "digits": int(info.digits),
        "point": point,
        "tick_size": float(info.trade_tick_size),
        "tick_value": float(info.trade_tick_value),
        "trade_tick_value_loss": tick_value_loss,
        "contract_size": float(info.trade_contract_size),
        "volume_min": float(info.volume_min),
        "volume_step": float(info.volume_step),
        "volume_max": volume_max,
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
        "sessions": _probe_sessions(mt5, resolved),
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
    preserve_verified: bool = True,
) -> None:
    """Update prop-firm YAML with verified MT5 fields while preserving verified manual fields.

    Candidate research symbols (e.g. ``EURUSD``, ``GBPUSD``) are stored exclusively under
    ``candidate_research_instruments`` with ``status: CANDIDATE_RESEARCH`` and NEVER written
    into ``instruments`` or ``portfolio_allocations``.
    """
    raw: Any = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError(f"Invalid prop YAML: {yaml_path}")
    doc = cast(dict[str, Any], raw)
    doc["broker_id"] = broker.broker_id
    if not (
        preserve_verified
        and not _is_pending_value(doc.get("probe_status"))
        and str(doc.get("probe_status", "")).startswith("VERIFIED_")
    ):
        doc["probe_status"] = "PARTIAL_MT5_PROBED_MANUAL_FIELDS_PENDING"
    doc["probed_utc"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    if not (preserve_verified and not _is_pending_value(doc.get("account_type"))):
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
            if rk in rules and not (
                preserve_verified and not _is_pending_value(rules.get(rk))
            ):
                rules[rk] = NEEDS_MANUAL_VERIFY

    inst_raw = doc.get("instruments")
    if not isinstance(inst_raw, dict):
        raise TypeError(f"Missing instruments block in {yaml_path}")
    inst_map = cast(dict[str, Any], inst_raw)

    candidate_updates: dict[str, Any] = {}
    for cid, spec in symbols_out.items():
        if not spec.get("available"):
            continue
        if cid in CANDIDATE_RESEARCH_SYMBOLS:
            ref_bid = float(spec["ref_bid"])
            cs = float(spec["contract_size"])
            notional = ref_bid * cs if ref_bid > 0.0 and cs > 0.0 else 0.0
            comm_std_bps = (
                round((5.0 / notional) * 10_000.0, 4)
                if notional > 0.0
                else NEEDS_MANUAL_VERIFY
            )
            comm_swing_bps = (
                round((10.0 / notional) * 10_000.0, 4)
                if notional > 0.0
                else NEEDS_MANUAL_VERIFY
            )
            candidate_updates[cid] = {
                "instrument_id": cid,
                "status": "CANDIDATE_RESEARCH",
                "broker_symbol": spec["broker_symbol"],
                "digits": int(spec["digits"]),
                "point": float(spec["point"]),
                "tick_size": float(spec["tick_size"]),
                "tick_value": float(spec["tick_value"]),
                "trade_tick_value_loss": float(spec["trade_tick_value_loss"]),
                "contract_size": cs,
                "volume_min": float(spec["volume_min"]),
                "volume_step": float(spec["volume_step"]),
                "volume_max": float(spec["volume_max"]),
                "ref_bid": ref_bid,
                "ref_ask": float(spec["ref_ask"]),
                "spread_pts": spec["spread"]["median_pts"],
                "spread_bps": (
                    spec["spread_bps"]
                    if spec["spread_bps"] is not None
                    else NEEDS_MANUAL_VERIFY
                ),
                "commission_usd_per_lot_rt_standard": 5.0,
                "commission_usd_per_lot_rt_master_swing": 10.0,
                "commission_bps_rt_standard": comm_std_bps,
                "commission_bps_rt_master_swing": comm_swing_bps,
                "commission_note": "Standard non-Swing $5/lot RT vs Master Swing $10/lot RT; NOT live-fill verified",
                "slippage_bps": NEEDS_MANUAL_VERIFY,
                "slippage_source": "ASSUMPTION_EXNESS_BASELINE / NEEDS_TRIAL_FILL_CHECK",
                "swap_mode": int(spec["swap_mode"]),
                "swap_long": float(spec["swap_long"]),
                "swap_short": float(spec["swap_short"]),
                "swap_long_bps_per_night": (
                    spec["swap_long_bps_per_night"]
                    if spec["swap_long_bps_per_night"] is not None
                    else NEEDS_MANUAL_VERIFY
                ),
                "swap_short_bps_per_night": (
                    spec["swap_short_bps_per_night"]
                    if spec["swap_short_bps_per_night"] is not None
                    else NEEDS_MANUAL_VERIFY
                ),
                "swap_triple_day": int(spec["swap_rollover3days"]),
                "sessions": spec["sessions"],
                "swap_source": (
                    f"{broker.display_name} MT5 probe {spec['probed_utc'][:10]} "
                    f"(server={account_meta['server']}, ref_bid={spec['ref_bid']}, "
                    f"swap_mode={spec['swap_mode']}, method={spec['swap_bps_method']})"
                ),
            }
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
        # Preserve verified trial/live fill fields AND previously verified manual values.
        comm_status = str(blk.get("commission_status", "")).strip()
        if comm_status not in ("VERIFIED_TRIAL_FILL", "VERIFIED_LIVE_FILL") and not (
            preserve_verified and not _is_pending_value(blk.get("commission_bps_rt"))
        ):
            blk["commission_bps_rt"] = NEEDS_MANUAL_VERIFY
        slip_status = str(blk.get("slippage_status", "")).strip()
        if slip_status not in ("VERIFIED_TRIAL_FILL", "VERIFIED_LIVE_FILL") and not (
            preserve_verified and not _is_pending_value(blk.get("slippage_bps"))
        ):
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

    if candidate_updates:
        existing_cand_raw = doc.get("candidate_research_instruments")
        existing_cand = (
            cast(dict[str, Any], existing_cand_raw)
            if isinstance(existing_cand_raw, dict)
            else {}
        )
        existing_cand.update(candidate_updates)
        doc["candidate_research_instruments"] = existing_cand

    header = (
        f"# {broker.display_name} Audit Schema (updated by scripts/probe_prop_specs.py).\n"
        "# Verified manual & trial-fill fields (e.g. BTCUSD VERIFIED_TRIAL_FILL) are preserved.\n"
        "# Candidate research FX pairs live strictly under candidate_research_instruments.\n\n"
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
    include_candidates: bool = False,
    check_order_calc_profit: bool = True,
    mt5_module: Any | None = None,
    now_utc: datetime | None = None,
    allow_non_matching: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Connect read-only to MT5, verify prop broker server, probe portfolio & optional candidate symbols."""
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

    if symbol_overrides is not None:
        candidates_map = dict(symbol_overrides)
    else:
        candidates_map = dict(DEFAULT_SYMBOL_CANDIDATES)
    if include_candidates:
        for cid, cands in CANDIDATE_RESEARCH_SYMBOLS.items():
            candidates_map.setdefault(cid, cands)

    symbols_out: dict[str, Any] = {}
    order_calc_out: dict[str, Any] = {}
    try:
        account_meta = _verify_prop_server(
            mt5, broker, allow_non_matching=allow_non_matching
        )
        for cid, cands in candidates_map.items():
            sp = _probe_one_symbol(mt5, cid, cands, now_utc=ts_now)
            symbols_out[cid] = sp
            if check_order_calc_profit and sp.get("available"):
                order_calc_out[cid] = _check_order_calc_profit_parity(mt5, cid, sp)
    finally:
        mt5.shutdown()

    if not dry_run and target_yaml.is_file():
        _update_prop_yaml(
            target_yaml, broker, account_meta, symbols_out, now_utc=ts_now
        )

    cost_to_sl = compute_cost_to_sl_diagnostics(symbols_out)

    return {
        "meta": {
            "generated_utc": ts_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generator": "scripts/probe_prop_specs.py",
            "broker_id": broker.broker_id,
            "read_only_mt5": True,
            "dry_run": dry_run,
            "include_candidates": include_candidates,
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
            "symbol daily/friday sessions (not exposed by MT5 Python API)",
        ],
        "symbols": symbols_out,
        "order_calc_profit_parity": order_calc_out,
        "cost_to_sl_diagnostics": cost_to_sl,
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
    parser.add_argument(
        "--include-candidates",
        action="store_true",
        help="Include FX research candidates (EURUSD, GBPUSD) in probe and candidate_research_instruments YAML block",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-non-matching", action="store_true")
    args = parser.parse_args(argv)

    broker = PROP_BROKERS[args.broker]
    out_path = args.out if args.out is not None else broker.default_report
    overrides = _parse_symbol_overrides(
        args.symbols, include_candidates=bool(args.include_candidates)
    )
    report = run_prop_probe(
        broker_id=args.broker,
        prop_yaml=args.prop_yaml,
        symbol_overrides=overrides,
        include_candidates=bool(args.include_candidates),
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
    parity_map = report.get("order_calc_profit_parity") or {}
    for cid, pr in parity_map.items():
        status = pr.get("status")
        if status in ("DEVIATION_GT_1PCT", "ERROR"):
            print(
                f"  [WARN] ORDER_CALC_PARITY {cid:6s} status={status} "
                f"formula={pr.get('formula_loss_1lot_usd')} max_dev_pct={pr.get('max_abs_deviation_pct')}%"
            )
    print(f"MANUAL_VERIFY_REQUIRED={report['manual_verify_required']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
