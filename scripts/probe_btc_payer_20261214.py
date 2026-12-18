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
"""BTCUSDm payer frequency gate probe (descriptive, no strategy module)."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

PATH = Path("data/historical/btcusdm_m15_probe.parquet")
POINT = 0.01
TICK_VALUE = 0.01
VOL_MULT = 2.0
ENTRY_BARS = 3
HORIZONS = (2, 4, 8)  # 30/60/120 menit


def load() -> pd.DataFrame:
    df = pd.read_parquet(PATH)
    df["ts"] = pd.to_datetime(df["timestamp_utc"], utc=True)
    df = df.sort_values("ts").reset_index(drop=True)
    prev = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1).max(axis=1)
    df["atr14"] = tr.rolling(14).mean()
    df["minute"] = df["ts"].dt.hour * 60 + df["ts"].dt.minute
    df["year"] = df["ts"].dt.year
    return df


def outcome_rr(df: pd.DataFrame, i: int, direction: str) -> float | None:
    a = float(df.at[i, "atr14"])
    entry = float(df.at[i + 1, "open"]) if i + 1 < len(df) else float("nan")
    if not np.isfinite(a) or a <= 0 or not np.isfinite(entry):
        return None
    hi_sig, lo_sig = float(df.at[i, "high"]), float(df.at[i, "low"])
    sl = lo_sig - 1.5 * a if direction == "LONG" else hi_sig + 1.5 * a
    risk = abs(entry - sl)
    if risk <= 0:
        return None
    tp = entry + 2.0 * risk if direction == "LONG" else entry - 2.0 * risk
    for j in range(i + 1, min(i + 1 + 32, len(df))):
        hi, lo = float(df.at[j, "high"]), float(df.at[j, "low"])
        if direction == "LONG":
            if lo <= sl:
                return -1.0
            if hi >= tp:
                return 2.0
        else:
            if hi >= sl:
                return -1.0
            if lo <= tp:
                return 2.0
    return None


def main() -> None:
    df = load()
    events: list[dict[str, object]] = []
    for i in range(14, len(df) - ENTRY_BARS - 1):
        m = int(df.at[i, "minute"])
        if not (14 * 60 <= m < 16 * 60):
            continue
        a = float(df.at[i, "atr14"])
        if not np.isfinite(a) or a <= 0:
            continue
        o, h, l, c = (float(df.at[i, k]) for k in ("open", "high", "low", "close"))
        rng = h - l
        if rng < VOL_MULT * a:
            continue
        direction = None
        if c > o and c >= l + 0.75 * rng:
            direction = "SHORT"
        elif c < o and c <= l + 0.25 * rng:
            direction = "LONG"
        if direction is None:
            continue
        forward = [float(df.at[i + k, "close"]) for k in range(1, ENTRY_BARS + 1)]
        failed = all(x < c for x in forward) if direction == "SHORT" else all(x > c for x in forward)
        if not failed:
            continue
        drifts: dict[str, float] = {}
        for hz in HORIZONS:
            j = i + hz
            if j >= len(df):
                break
            d = float(df.at[j, "close"]) - c
            drifts[f"{hz * 15}m_atr"] = d / a * (-1 if direction == "SHORT" else 1)
        rr = outcome_rr(df, i, direction)
        events.append({
            "year": int(df.at[i, "year"]),
            "direction": direction,
            "drifts": drifts,
            "rr": rr,
            "spread_points": float(df.at[i, "spread"]) if "spread" in df.columns else 1400.0,
        })
    n = len(events)
    out: dict[str, object] = {
        "symbol": "BTCUSDm",
        "bars": len(df),
        "n_events": n,
        "frequency_gate": "PASS" if n >= 100 else "FAIL",
        "direction_long": sum(e["direction"] == "LONG" for e in events),
        "direction_short": sum(e["direction"] == "SHORT" for e in events),
    }
    for hz in HORIZONS:
        vals = [float(e["drifts"][f"{hz * 15}m_atr"]) for e in events if f"{hz * 15}m_atr" in e["drifts"]]  # type: ignore[index]
        out[f"drift_{hz * 15}m_median_atr"] = float(np.median(vals)) if vals else None
        out[f"drift_{hz * 15}m_mean_atr"] = float(np.mean(vals)) if vals else None
        out[f"drift_{hz * 15}m_frac_positive"] = float(np.mean(np.array(vals) > 0)) if vals else None
    rrs = [float(e["rr"]) for e in events if e["rr"] is not None]
    out["rr_n"] = len(rrs)
    out["rr_mean"] = float(np.mean(rrs)) if rrs else None
    out["rr_median"] = float(np.median(rrs)) if rrs else None
    out["rr_win"] = float(np.mean(np.array(rrs) > 0)) if rrs else None
    out["median_spread_points"] = float(np.median([float(e["spread_points"]) for e in events])) if events else None
    out["verdict"] = "PASS_DESCRIPTIVE" if n >= 100 and float(out["drift_120m_median_atr"] or 0) > 0 and float(out["rr_median"] or 0) > 0 else "REJECT_DESCRIPTIVE"
    print(json.dumps(out, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
