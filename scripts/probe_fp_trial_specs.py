"""100% read-only FundingPips-Trial MT5 `symbol_info` & `order_calc_profit` probe.

ZERO order sending (`order_send` / `PositionModify` strictly absent).
Omits sensitive account login/server/balance fields from output.
Exits gracefully with non-zero code when MT5 terminal is offline or unavailable.
"""

from __future__ import annotations

import argparse
import importlib
import json
from pathlib import Path
from typing import Any

import yaml

TARGET_SYMBOLS: tuple[str, ...] = ("XAUUSD", "USDJPY", "NDX100")
CANDIDATE_SYMBOLS: tuple[str, ...] = ("EURUSD", "GBPUSD", "SPX500", "US500")
PARITY_DEVIATION_TOL_PCT: float = 1.0


def _dedup_symbols(raw_items: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for item in raw_items:
        sym = str(item).strip().upper()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        out.append(sym)
    return tuple(out)


def _split_symbol_tokens(values: list[str]) -> list[str]:
    tokens: list[str] = []
    for raw in values:
        for part in str(raw).split(","):
            cleaned = part.strip()
            if cleaned:
                tokens.append(cleaned)
    return tokens


def load_symbols_from_config(config_path: Path) -> tuple[str, ...]:
    """Load symbol list declaratively from a JSON or YAML config file."""
    if not config_path.exists():
        raise FileNotFoundError(f"Symbols config not found: {config_path}")

    suffix = config_path.suffix.lower()
    text = config_path.read_text(encoding="utf-8")
    if suffix == ".json":
        doc = json.loads(text)
    elif suffix in {".yaml", ".yml"}:
        doc = yaml.safe_load(text)
    else:
        raise ValueError(
            f"Unsupported symbols config format '{config_path.suffix}'; use .json, .yaml, or .yml"
        )

    if not isinstance(doc, dict):
        raise TypeError(f"Symbols config must be a mapping: {config_path}")

    extracted: list[str] = []
    if isinstance(doc.get("probe_fp_symbols_expected_override"), list):
        extracted.extend(str(s) for s in doc["probe_fp_symbols_expected_override"])
    elif isinstance(doc.get("symbols"), list):
        extracted.extend(str(s) for s in doc["symbols"])
    else:
        baseline = doc.get("baseline_instruments")
        if isinstance(baseline, dict):
            for key, meta in baseline.items():
                alias = meta.get("broker_alias_fp") if isinstance(meta, dict) else None
                extracted.append(str(alias or key))
        for list_key in ("candidates_primary", "candidates_discovered_extra"):
            entries = doc.get(list_key)
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict):
                        alias = entry.get("broker_alias_fp") or entry.get(
                            "canonical_id"
                        )
                        if alias:
                            extracted.append(str(alias))
                    elif isinstance(entry, str):
                        extracted.append(entry)
        if not extracted:
            for map_key in (
                "instruments",
                "baseline4_sleeves",
                "candidate_research_instruments",
            ):
                mapping = doc.get(map_key)
                if isinstance(mapping, dict):
                    for key, meta in mapping.items():
                        alias = (
                            meta.get("broker_symbol")
                            if isinstance(meta, dict)
                            else None
                        )
                        extracted.append(str(alias or key))

    symbols = _dedup_symbols(extracted)
    if not symbols:
        raise ValueError(f"No symbols found in config: {config_path}")
    return symbols


def resolve_symbols(
    symbols_args: list[str] | None = None,
    symbols_config: Path | None = None,
) -> tuple[str, ...]:
    """Resolve probe symbols from config/CLI, falling back to default tuple."""
    if not symbols_args and symbols_config is None:
        return TARGET_SYMBOLS + CANDIDATE_SYMBOLS

    combined: list[str] = []
    if symbols_config is not None:
        combined.extend(load_symbols_from_config(symbols_config))
    if symbols_args:
        combined.extend(_split_symbol_tokens(symbols_args))

    resolved = _dedup_symbols(combined)
    if not resolved:
        raise ValueError("Resolved symbol list is empty")
    return resolved


def evaluate_order_calc_profit_parity(
    *,
    bid: float,
    point: float,
    ref_lot: float,
    tick_size: float,
    tick_value: float,
    contract_size: float,
    raw_order_calc_profit: float | None,
    deviation_tol_pct: float = PARITY_DEVIATION_TOL_PCT,
) -> dict[str, Any]:
    """Compare MT5 order_calc_profit() loss against tick/contract formula (fail-closed)."""
    sl_dist = (100.0 * point) if point > 0.0 else None
    mt5_loss_usd = (
        abs(float(raw_order_calc_profit))
        if raw_order_calc_profit is not None
        else None
    )
    formula_tick_loss_usd = (
        (sl_dist / tick_size) * tick_value * ref_lot
        if (
            sl_dist is not None
            and tick_size > 0.0
            and tick_value > 0.0
            and ref_lot > 0.0
        )
        else None
    )
    formula_contract_loss_usd = (
        sl_dist * contract_size * ref_lot
        if (sl_dist is not None and contract_size > 0.0 and ref_lot > 0.0)
        else None
    )

    if (
        bid <= 0.0
        or ref_lot <= 0.0
        or sl_dist is None
        or mt5_loss_usd is None
        or mt5_loss_usd <= 0.0
        or formula_tick_loss_usd is None
    ):
        return {
            "status": "UNAVAILABLE",
            "sl_dist": sl_dist,
            "ref_lot": ref_lot,
            "mt5_order_calc_loss_usd": (
                round(mt5_loss_usd, 6) if mt5_loss_usd is not None else None
            ),
            "formula_tick_loss_usd": (
                round(formula_tick_loss_usd, 6)
                if formula_tick_loss_usd is not None
                else None
            ),
            "formula_contract_loss_usd": (
                round(formula_contract_loss_usd, 6)
                if formula_contract_loss_usd is not None
                else None
            ),
            "deviation_pct": None,
            "deviation_tol_pct": deviation_tol_pct,
        }

    deviation_pct = (
        (formula_tick_loss_usd - mt5_loss_usd) / mt5_loss_usd
    ) * 100.0
    status = "DEVIATION" if abs(deviation_pct) > deviation_tol_pct else "OK"
    return {
        "status": status,
        "sl_dist": round(sl_dist, 10),
        "ref_lot": ref_lot,
        "mt5_order_calc_loss_usd": round(mt5_loss_usd, 6),
        "formula_tick_loss_usd": round(formula_tick_loss_usd, 6),
        "formula_contract_loss_usd": (
            round(formula_contract_loss_usd, 6)
            if formula_contract_loss_usd is not None
            else None
        ),
        "deviation_pct": round(deviation_pct, 4),
        "deviation_tol_pct": deviation_tol_pct,
    }


def probe_symbol_specs(
    mt5: Any,
    symbols: tuple[str, ...] = TARGET_SYMBOLS + CANDIDATE_SYMBOLS,
) -> dict[str, Any]:
    """Read symbol contract specs, swap, spread, bar counts, and order_calc_profit parity."""
    results: dict[str, Any] = {}
    tf_h4 = getattr(mt5, "TIMEFRAME_H4", 16388)
    tf_h1 = getattr(mt5, "TIMEFRAME_H1", 16385)
    order_buy = getattr(mt5, "ORDER_TYPE_BUY", 0)

    for sym in symbols:
        info = mt5.symbol_info(sym) if hasattr(mt5, "symbol_info") else None
        if info is None:
            results[sym] = {"available": False}
            continue
        if hasattr(mt5, "symbol_select"):
            mt5.symbol_select(sym, True)
        tick = mt5.symbol_info_tick(sym) if hasattr(mt5, "symbol_info_tick") else None
        bid = float(getattr(tick, "bid", 0.0) or 0.0) if tick is not None else 0.0
        ask = float(getattr(tick, "ask", 0.0) or 0.0) if tick is not None else 0.0
        point = float(getattr(info, "point", 0.0) or 0.0)
        digits = int(getattr(info, "digits", 0) or 0)
        contract_size = float(getattr(info, "trade_contract_size", 0.0) or 0.0)
        tick_size = float(getattr(info, "trade_tick_size", 0.0) or 0.0)
        tick_value = float(getattr(info, "trade_tick_value", 0.0) or 0.0)
        tick_value_loss = float(getattr(info, "trade_tick_value_loss", 0.0) or 0.0)
        spread_pts = (
            round((ask - bid) / point, 2)
            if (bid > 0.0 and ask >= bid and point > 0.0)
            else None
        )
        rates_h4 = (
            mt5.copy_rates_from_pos(sym, tf_h4, 0, 1000)
            if hasattr(mt5, "copy_rates_from_pos")
            else None
        )
        rates_h1 = (
            mt5.copy_rates_from_pos(sym, tf_h1, 0, 1000)
            if hasattr(mt5, "copy_rates_from_pos")
            else None
        )
        vol_min = float(getattr(info, "volume_min", 0.0) or 0.0)
        sample_profit: float | None = None
        if (
            bid > 0.0
            and vol_min > 0.0
            and point > 0.0
            and hasattr(mt5, "order_calc_profit")
        ):
            sl_px = bid - (100.0 * point)
            raw_p = mt5.order_calc_profit(order_buy, sym, vol_min, bid, sl_px)
            sample_profit = float(raw_p) if raw_p is not None else None

        parity = evaluate_order_calc_profit_parity(
            bid=bid,
            point=point,
            ref_lot=vol_min,
            tick_size=tick_size,
            tick_value=tick_value,
            contract_size=contract_size,
            raw_order_calc_profit=sample_profit,
        )

        results[sym] = {
            "available": True,
            "digits": digits,
            "point": point,
            "currency_profit": str(getattr(info, "currency_profit", "") or ""),
            "trade_calc_mode": int(getattr(info, "trade_calc_mode", -1)),
            "trade_contract_size": contract_size,
            "volume_min": vol_min,
            "volume_step": float(getattr(info, "volume_step", 0.0) or 0.0),
            "volume_max": float(getattr(info, "volume_max", 0.0) or 0.0),
            "trade_tick_size": tick_size,
            "trade_tick_value": tick_value,
            "trade_tick_value_loss": tick_value_loss,
            "trade_stops_level": int(getattr(info, "trade_stops_level", 0) or 0),
            "trade_freeze_level": int(getattr(info, "trade_freeze_level", 0) or 0),
            "spread_pts": spread_pts,
            "swap_long": float(getattr(info, "swap_long", 0.0) or 0.0),
            "swap_short": float(getattr(info, "swap_short", 0.0) or 0.0),
            "swap_mode": int(getattr(info, "swap_mode", -1)),
            "h4_bars_available": len(rates_h4) if rates_h4 is not None else 0,
            "h1_bars_available": len(rates_h1) if rates_h1 is not None else 0,
            "sample_order_calc_profit_ref_lot": vol_min,
            "sample_order_calc_profit_100pts_usd": sample_profit,
            "order_calc_profit_parity": parity,
        }
    return results


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only MT5 symbol_info & order_calc_profit probe (no orders)."
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=None,
        help="Optional symbol list (comma-separated or space-separated, e.g. EURGBP,GER40 EURJPY).",
    )
    parser.add_argument(
        "--symbols-config",
        type=Path,
        default=None,
        help="Optional JSON/YAML config path providing symbol list dynamically.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        symbols = resolve_symbols(
            symbols_args=args.symbols,
            symbols_config=args.symbols_config,
        )
    except (
        FileNotFoundError,
        TypeError,
        ValueError,
        json.JSONDecodeError,
        yaml.YAMLError,
    ) as exc:
        print(f"INVALID_SYMBOLS_CONFIG: {exc}")
        return 4

    try:
        mt5: Any = importlib.import_module("MetaTrader5")
    except ImportError:
        print("MT5_UNAVAILABLE: MetaTrader5 package not installed")
        return 2

    if not mt5.initialize():
        err = mt5.last_error() if hasattr(mt5, "last_error") else "unknown"
        print(f"MT5_OFFLINE: initialize() failed ({err})")
        return 3

    try:
        report = probe_symbol_specs(mt5, symbols=symbols)
    finally:
        if hasattr(mt5, "shutdown"):
            mt5.shutdown()

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(
            "SYMBOL  | AVAIL | CS       | V_MIN | V_STEP | STOPS | SPREAD | H4_BARS | H1_BARS | OCP_100P | PARITY"
        )
        print("-" * 105)
        for sym, row in report.items():
            if not row.get("available"):
                print(f"{sym:7s} | False |")
                continue
            parity_status = str(
                (row.get("order_calc_profit_parity") or {}).get("status", "UNAVAILABLE")
            )
            print(
                f"{sym:7s} | True  | {row['trade_contract_size']:8.2f} | "
                f"{row['volume_min']:5.2f} | {row['volume_step']:6.2f} | "
                f"{row['trade_stops_level']:5d} | {row['spread_pts']!s:>6s} | "
                f"{row['h4_bars_available']:7d} | {row['h1_bars_available']:7d} | "
                f"{row['sample_order_calc_profit_100pts_usd']!s:>8s} | {parity_status}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
