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
"""XAUUSDm M1 depth probe (read-only, chunked monthly).

Input naive server = UTC + 7h (terminal ini, dari TASK-MT5-TIMEBASE-01).
Output parquet lokal gitignored; tidak ada order/strategi.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

try:
    import MetaTrader5 as mt5
except ImportError:  # pragma: no cover - Windows-only MT5 package
    mt5 = None  # type: ignore[assignment]
import pandas as pd

SYMBOL = "XAUUSDm"
SERVER_OFFSET_H = 7
START_YEAR = 2022
OUT_PATH = Path("data/historical/xauusdm_m1_probe.parquet")


def month_windows(now_utc: datetime) -> list[tuple[datetime, datetime]]:
    windows: list[tuple[datetime, datetime]] = []
    start = datetime(START_YEAR, 1, 1, tzinfo=UTC)
    cur = start
    while cur < now_utc:
        nxt = datetime(cur.year + (1 if cur.month == 12 else 0), 1 if cur.month == 12 else cur.month + 1, 1, tzinfo=UTC)
        windows.append((cur, nxt))
        cur = nxt
    return windows


def to_server_naive(utc_dt: datetime) -> datetime:
    return (utc_dt + timedelta(hours=SERVER_OFFSET_H)).replace(tzinfo=None)


def main() -> int:
    if not mt5.initialize():
        print(json.dumps({"ok": False, "error": "INIT_FAIL", "last_error": mt5.last_error()}, indent=2))
        return 2
    try:
        mt5.symbol_select(SYMBOL, True)
        now = datetime.now(UTC)
        frames: list[pd.DataFrame] = []
        per_month: dict[str, int] = {}
        empty_streak = 0
        for start_utc, end_utc in month_windows(now):
            s_naive = to_server_naive(start_utc)
            e_naive = to_server_naive(min(end_utc, now))
            rates = mt5.copy_rates_range(SYMBOL, mt5.TIMEFRAME_M1, s_naive, e_naive)
            n = 0 if rates is None else len(rates)
            key = start_utc.strftime("%Y-%m")
            per_month[key] = int(n)
            if n == 0:
                empty_streak += 1
                if frames and empty_streak >= 2:
                    break
                continue
            empty_streak = 0
            frames.append(pd.DataFrame(rates))
        if not frames:
            print(json.dumps({"ok": False, "error": "NO_M1_BARS", "per_month": per_month}, indent=2))
            return 2
        df = pd.concat(frames, ignore_index=True)
        df["timestamp_utc"] = pd.to_datetime(df["time"], unit="s", utc=True)
        keep = ["timestamp_utc", "open", "high", "low", "close", "tick_volume"]
        if "spread" in df.columns:
            keep.append("spread")
        has_real = "real_volume" in df.columns
        if has_real:
            keep.append("real_volume")
        df = df[keep].sort_values("timestamp_utc").drop_duplicates("timestamp_utc").reset_index(drop=True)
        OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(OUT_PATH, index=False)
        gaps = df["timestamp_utc"].diff().dt.total_seconds()
        print(json.dumps({
            "ok": True,
            "symbol": SYMBOL,
            "rows": len(df),
            "first_utc": str(df["timestamp_utc"].min()),
            "last_utc": str(df["timestamp_utc"].max()),
            "has_spread": "spread" in df.columns,
            "has_real_volume": has_real,
            "max_gap_seconds": float(gaps.max()) if len(df) > 1 else None,
            "per_month": per_month,
            "saved": str(OUT_PATH),
        }, indent=2, sort_keys=True))
        return 0
    finally:
        mt5.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
