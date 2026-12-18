# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
# pyright: reportOperatorIssue=false
# pyright: reportAttributeAccessIssue=false
# pyright: reportArgumentType=false
# pyright: reportCallIssue=false
# pyright: reportUnknownLambdaType=false
# pyright: reportIndexIssue=false
# pyright: reportMissingTypeArgument=false
"""MT5 time-base probe (read-only). No orders, no permanent raw storage."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

try:
    import MetaTrader5 as mt5
except ImportError:  # pragma: no cover - Windows-only MT5 package
    mt5 = None  # type: ignore[assignment]

SYMBOLS = ("XAUUSDm", "BTCUSDm")
CANDIDATE_OFFSETS_H = (0, 2, 3, 7)


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(int(epoch), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def probe_symbol(symbol: str, now_utc: datetime) -> dict[str, object]:
    tick = mt5.symbol_info_tick(symbol)
    live = None
    if tick is not None:
        live = {
            "tick_time_utc": _iso(int(tick.time)),
            "bid": float(tick.bid),
            "ask": float(tick.ask),
            "age_vs_now_s": int(now_utc.timestamp()) - int(tick.time),
        }
    rows: list[dict[str, object]] = []
    for off in CANDIDATE_OFFSETS_H:
        naive_start = (now_utc + timedelta(hours=off) - timedelta(hours=1)).replace(tzinfo=None)
        naive_end = (now_utc + timedelta(hours=off)).replace(tzinfo=None)
        rates = mt5.copy_rates_range(symbol, mt5.TIMEFRAME_M15, naive_start, naive_end)
        ticks = mt5.copy_ticks_range(symbol, naive_start, naive_end, mt5.COPY_TICKS_ALL)
        first_rate = int(rates[0]["time"]) if rates is not None and len(rates) else None
        last_rate = int(rates[-1]["time"]) if rates is not None and len(rates) else None
        first_tick = int(ticks[0][0]) if ticks is not None and len(ticks) else None
        last_tick = int(ticks[-1][0]) if ticks is not None and len(ticks) else None
        rows.append(
            {
                "assumed_offset_h": off,
                "naive_window": f"{naive_start.isoformat()}..{naive_end.isoformat()}",
                "rates_n": len(rates) if rates is not None else 0,
                "ticks_n": len(ticks) if ticks is not None else 0,
                "first_rate_utc": _iso(first_rate) if first_rate else None,
                "last_rate_utc": _iso(last_rate) if last_rate else None,
                "first_tick_utc": _iso(first_tick) if first_tick else None,
                "last_tick_utc": _iso(last_tick) if last_tick else None,
            }
        )
    return {"symbol": symbol, "live_tick": live, "windows": rows}


def main() -> int:
    if not mt5.initialize():
        print(json.dumps({"ok": False, "error": "INIT_FAIL", "last_error": mt5.last_error()}, indent=2))
        return 2
    try:
        acc = mt5.account_info()
        now = datetime.now(UTC)
        out = {
            "ok": True,
            "now_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "trade_mode": int(acc.trade_mode) if acc is not None else None,
            "symbols": [probe_symbol(s, now) for s in SYMBOLS],
        }
        print(json.dumps(out, indent=2, sort_keys=True))
        return 0
    finally:
        mt5.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
