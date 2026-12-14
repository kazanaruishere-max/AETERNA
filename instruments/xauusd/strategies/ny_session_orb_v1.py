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
"""XAUUSD NY-session ORB candidate (deterministic, research-only).

Status: HYPOTHESIS / NO_GO for demo/live/canary. No runtime wiring.
Bukan varian R1/R2/#10/Overlap Fade. Definisi beku TASK-STRATEGY-FALSIFY-05:
OR 13:00-13:30 UTC; trigger pertama close-break dalam [13:30,16:00) UTC;
satu event per hari; entry next M15 open; SL 1.5*ATR14; TP 2.0R.
"""
# ponytail: detector murni; ledger posisi ada di script falsifier

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

OR_START_MIN = 13 * 60
OR_END_MIN = 13 * 60 + 30
TRIGGER_END_MIN = 16 * 60
ATR_PERIOD = 14
SL_ATR_MULT = 1.5
MIN_RR = 2.0


@dataclass(frozen=True)
class OrbCandidate:
    index: int
    direction: str
    or_high: float
    or_low: float


def prepare_m15(m15: pd.DataFrame) -> dict[str, object]:
    df = m15.copy()
    df["ts"] = pd.to_datetime(df["timestamp_utc"], utc=True)
    df = df.sort_values("ts").reset_index(drop=True)
    prev = df["close"].shift(1)
    tr = pd.concat(
        [df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()],
        axis=1,
    ).max(axis=1)
    df["atr14"] = tr.rolling(ATR_PERIOD).mean()
    df["minute"] = df["ts"].dt.hour * 60 + df["ts"].dt.minute
    df["date"] = df["ts"].dt.date.astype(str)
    return {
        "open": df["open"].to_numpy(dtype=float),
        "high": df["high"].to_numpy(dtype=float),
        "low": df["low"].to_numpy(dtype=float),
        "close": df["close"].to_numpy(dtype=float),
        "atr": df["atr14"].to_numpy(dtype=float),
        "minute": df["minute"].to_numpy(dtype=int),
        "date": df["date"].to_numpy(),
        "n": len(df),
    }


def generate_orb_candidates(a: dict[str, object]) -> list[OrbCandidate]:
    """Satu kandidat pertama per hari dari NY opening range 13:00-13:30 UTC."""
    minute = a["minute"]
    high = a["high"]
    low = a["low"]
    close = a["close"]
    open_ = a["open"]
    dates = a["date"]
    n = int(a["n"])  # type: ignore[arg-type]
    out: list[OrbCandidate] = []
    # batas hari (indeks pertama tiap tanggal) agar OR dihitung dari hari yang sama
    starts: list[int] = [0]
    for i in range(1, n):
        if str(dates[i]) != str(dates[i - 1]):  # type: ignore[index]
            starts.append(i)
    starts.append(n)
    for s_idx in range(len(starts) - 1):
        s, e = starts[s_idx], starts[s_idx + 1]
        or_idx = [j for j in range(s, e) if OR_START_MIN <= int(minute[j]) < OR_END_MIN]  # type: ignore[index]
        if len(or_idx) < 2:
            continue
        or_high = float(np.max([float(high[j]) for j in or_idx]))  # type: ignore[index]
        or_low = float(np.min([float(low[j]) for j in or_idx]))  # type: ignore[index]
        for j in range(s, e - 1):
            m = int(minute[j])  # type: ignore[index]
            if m < OR_END_MIN:
                continue
            if m >= TRIGGER_END_MIN:
                break
            ci, oi = float(close[j]), float(open_[j])  # type: ignore[index]
            if ci > or_high and ci > oi:
                out.append(OrbCandidate(j, "LONG", or_high, or_low))
                break
            if ci < or_low and ci < oi:
                out.append(OrbCandidate(j, "SHORT", or_high, or_low))
                break
    return out
