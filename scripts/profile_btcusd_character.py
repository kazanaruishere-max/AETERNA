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
"""Runner offline CharacterProfile BTCUSDm (MT5 read-only export)."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import MetaTrader5 as mt5
import pandas as pd

from instruments.btcusd.instrument_character import build_profile

DAYS = 400
SYMBOL = "BTCUSDm"
RAW_PATH = Path("data/historical/btcusdm_m15_probe.parquet")


def main() -> int:
    if not mt5.initialize():
        print(json.dumps({"ok": False, "error": "MT5_INIT_FAIL", "last_error": mt5.last_error()}, indent=2))
        return 2
    try:
        info = mt5.symbol_info(SYMBOL)
        if info is None:
            print(json.dumps({"ok": False, "error": "SYMBOL_NOT_FOUND", "symbol": SYMBOL}))
            return 2
        mt5.symbol_select(SYMBOL, True)
        end = datetime.now(UTC).replace(tzinfo=None)
        start = end - timedelta(days=DAYS)
        rates = mt5.copy_rates_range(SYMBOL, mt5.TIMEFRAME_M15, start, end)
        if rates is None or len(rates) == 0:
            print(json.dumps({"ok": False, "error": "NO_BARS", "symbol": SYMBOL}))
            return 2
        df = pd.DataFrame(rates)
        df["timestamp_utc"] = pd.to_datetime(df["time"], unit="s", utc=True)
        keep = ["timestamp_utc", "open", "high", "low", "close", "tick_volume"]
        if "spread" in df.columns:
            keep.append("spread")
        df = df[keep]
        RAW_PATH.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(RAW_PATH, index=False)
        print(json.dumps({"ok": True, "symbol": SYMBOL, "rows": len(df), "saved": str(RAW_PATH)}, indent=2))
    finally:
        mt5.shutdown()

    prof = build_profile(pd.read_parquet(RAW_PATH), "BTCUSD")
    print(f"instrument={prof.instrument_id} bars={prof.n_bars} range={prof.start_utc}..{prof.end_utc} years={prof.years}")
    print("hour_utc n_bars median_range median_spread p90_spread fallback")
    for r in prof.hourly:
        print(f"{r.hour_utc:02d} {r.n_bars} {r.median_range:.2f} {r.median_spread_pts:.0f} {r.p90_spread_pts:.0f} {r.spread_fallback}")
    print("mark horizon n median_drift_atr mean_drift_atr frac_pos years_same/present")
    for d in prof.drifts:
        print(f"{d.mark_hour_utc:02d}:00 {d.horizon_min}m n={d.n_events} med={d.median_drift_atr:+.3f} mean={d.mean_drift_atr:+.3f} pos={d.frac_positive:.2f} {d.years_same_sign}/{d.years_present}")
    print("CATATAN: deskriptif saja; bukan strategi, bukan izin entry.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
