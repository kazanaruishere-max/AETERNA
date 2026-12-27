"""100% read-only FundingPips-Trial MT5 `symbol_info` & `order_calc_profit` probe.

ZERO order sending (`order_send` / `PositionModify` strictly absent).
Omits sensitive account login/server/balance fields from output.
Exits gracefully with non-zero code when MT5 terminal is offline or unavailable.
"""

from __future__ import annotations

import argparse
import importlib
import json
from typing import Any

TARGET_SYMBOLS: tuple[str, ...] = ("XAUUSD", "USDJPY", "NDX100")
CANDIDATE_SYMBOLS: tuple[str, ...] = ("EURUSD", "GBPUSD", "SPX500", "US500")


def probe_symbol_specs(
    mt5: Any,
    symbols: tuple[str, ...] = TARGET_SYMBOLS + CANDIDATE_SYMBOLS,
) -> dict[str, Any]:
    """Read symbol contract specs, swap, spread, bar counts, and sample order_calc_profit."""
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

        results[sym] = {
            "available": True,
            "trade_contract_size": float(
                getattr(info, "trade_contract_size", 0.0) or 0.0
            ),
            "volume_min": vol_min,
            "volume_step": float(getattr(info, "volume_step", 0.0) or 0.0),
            "volume_max": float(getattr(info, "volume_max", 0.0) or 0.0),
            "trade_tick_size": float(getattr(info, "trade_tick_size", 0.0) or 0.0),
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
        }
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only MT5 symbol_info & order_calc_profit probe (no orders)."
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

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
        report = probe_symbol_specs(mt5)
    finally:
        if hasattr(mt5, "shutdown"):
            mt5.shutdown()

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(
            "SYMBOL  | AVAIL | CS       | V_MIN | V_STEP | STOPS | SPREAD | H4_BARS | H1_BARS | OCP_100P"
        )
        print("-" * 92)
        for sym, row in report.items():
            if not row.get("available"):
                print(f"{sym:7s} | False |")
                continue
            print(
                f"{sym:7s} | True  | {row['trade_contract_size']:8.2f} | "
                f"{row['volume_min']:5.2f} | {row['volume_step']:6.2f} | "
                f"{row['trade_stops_level']:5d} | {row['spread_pts']!s:>6s} | "
                f"{row['h4_bars_available']:7d} | {row['h1_bars_available']:7d} | "
                f"{row['sample_order_calc_profit_100pts_usd']!s:>8s}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
