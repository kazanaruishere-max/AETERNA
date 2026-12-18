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
"""Re-export XAUUSDm M15 with explicit server UTC+7 input and compare to old parquet."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

try:
    import MetaTrader5 as mt5
except ImportError:  # pragma: no cover - Windows-only MT5 package
    mt5 = None  # type: ignore[assignment]
import numpy as np
import pandas as pd

SYMBOL = "XAUUSDm"
SERVER_OFFSET_H = 7
START_UTC = datetime(2026, 11, 14, tzinfo=UTC)
END_UTC = datetime(2026, 12, 14, tzinfo=UTC)
OLD_PATH = Path("data/historical/xauusdm_m15.parquet")
NEW_PATH = Path("data/historical/xauusdm_m15_reexport_20261114_20261214.parquet")


def iso(ts: pd.Timestamp) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def load_old() -> pd.DataFrame:
    df = pd.read_parquet(OLD_PATH)
    df["ts"] = pd.to_datetime(df["timestamp_utc"], utc=True)
    df = df[(df["ts"] >= START_UTC) & (df["ts"] < END_UTC)].copy()
    return df.sort_values("ts").reset_index(drop=True)


def export_new() -> tuple[pd.DataFrame, dict[str, object]]:
    server_start = (START_UTC + timedelta(hours=SERVER_OFFSET_H)).replace(tzinfo=None)
    server_end = (END_UTC + timedelta(hours=SERVER_OFFSET_H)).replace(tzinfo=None)
    if not mt5.initialize():
        raise RuntimeError(f"MT5_INIT_FAIL:{mt5.last_error()}")
    try:
        rates = mt5.copy_rates_range(SYMBOL, mt5.TIMEFRAME_M15, server_start, server_end)
    finally:
        mt5.shutdown()
    if rates is None or len(rates) == 0:
        raise RuntimeError("NO_BARS")
    df = pd.DataFrame(rates)
    df["ts"] = pd.to_datetime(df["time"], unit="s", utc=True)
    keep = ["ts", "open", "high", "low", "close"]
    if "spread" in df.columns:
        keep.append("spread")
    df = df[keep].sort_values("ts").reset_index(drop=True)
    NEW_PATH.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(NEW_PATH, index=False)
    meta: dict[str, object] = {
        "server_input_start": server_start.isoformat(),
        "server_input_end": server_end.isoformat(),
        "saved": str(NEW_PATH),
    }
    return df, meta


def compare(old: pd.DataFrame, new: pd.DataFrame) -> dict[str, object]:
    a = old.set_index("ts")[["open", "high", "low", "close"]]
    b = new.set_index("ts")[["open", "high", "low", "close"]]
    common = a.index.intersection(b.index)
    if len(common) == 0:
        return {"overlap": 0, "verdict": "NO_OVERLAP", "shift_hours": None}
    diff = (a.loc[common] - b.loc[common]).abs()
    max_diff = float(np.nanmax(diff.to_numpy())) if len(common) else 0.0
    match = bool(max_diff <= 1e-6 and len(common) == len(a) and len(common) == len(b))
    old_only = len(a.index.difference(b.index))
    new_only = len(b.index.difference(a.index))
    old_first = pd.Timestamp(a.index.min()) if len(a) else None
    new_first = pd.Timestamp(b.index.min()) if len(b) else None
    shift = None
    if not match and old_first is not None and new_first is not None and len(common) < min(len(a), len(b)):
        shift = round((new_first.timestamp() - old_first.timestamp()) / 3600.0, 3)
    return {
        "old_rows": len(a),
        "new_rows": len(b),
        "overlap": len(common),
        "old_only_rows": int(old_only),
        "new_only_rows": int(new_only),
        "old_first": iso(old_first) if len(a) else None,
        "old_last": iso(pd.Timestamp(a.index.max())) if len(a) else None,
        "new_first": iso(new_first) if len(b) else None,
        "new_last": iso(pd.Timestamp(b.index.max())) if len(b) else None,
        "max_ohlc_abs_diff": max_diff,
        "shift_hours": shift,
        "verdict": "MATCH_EXACT" if match else "MISMATCH",
    }


def main() -> int:
    old = load_old()
    new, meta = export_new()
    result = {
        "ok": True,
        "symbol": SYMBOL,
        "server_offset_hours": SERVER_OFFSET_H,
        "window_utc": f"{iso(START_UTC)}..{iso(END_UTC)}",
        "export_meta": meta,
        "comparison": compare(old, new),
    }
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
