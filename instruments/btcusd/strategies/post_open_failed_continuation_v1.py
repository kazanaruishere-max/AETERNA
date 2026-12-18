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
"""BTCUSDm post-open failed-continuation candidate (research-only).

HYPOTHESIS / NO_GO. Definisi beku TASK-CRYPTO-PAYER-02:
- bar sinyal [14:00,16:00) UTC, range >=2*ATR14;
- klimaks atas -> SHORT thesis, bawah -> LONG thesis;
- 3 close sesudahnya gagal melanjutkan (konfirmasi);
- entry hanya SETELAH konfirmasi, open bar i+4.
"""
# ponytail: detector murni; ledger ada di script falsifier

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from engine.analysis_engine.python.indicators import calculate_atr

SIGNAL_START_MIN = 14 * 60
SIGNAL_END_MIN = 16 * 60
EXPANSION_MULT = 2.0
CONFIRM_BARS = 3
ATR_PERIOD = 14
SL_ATR_MULT = 1.5
MIN_RR = 2.0
MAX_HOLD_BARS = 32


@dataclass(frozen=True)
class FailedContinuationCandidate:
    signal_index: int
    entry_index: int
    direction: str


def prepare_m15(m15: pd.DataFrame) -> dict[str, object]:
    df = m15.copy()
    df["ts"] = pd.to_datetime(df["timestamp_utc"], utc=True)
    df = df.sort_values("ts").reset_index(drop=True)
    df["atr14"] = calculate_atr(df["high"], df["low"], df["close"], period=ATR_PERIOD)
    df["minute"] = df["ts"].dt.hour * 60 + df["ts"].dt.minute
    df["hour"] = df["ts"].dt.hour
    df["date"] = df["ts"].dt.date
    return {
        "open": df["open"].to_numpy(dtype=float),
        "high": df["high"].to_numpy(dtype=float),
        "low": df["low"].to_numpy(dtype=float),
        "close": df["close"].to_numpy(dtype=float),
        "atr": df["atr14"].to_numpy(dtype=float),
        "minute": df["minute"].to_numpy(dtype=int),
        "hour": df["hour"].to_numpy(dtype=int),
        "date": df["date"].to_numpy(),
        "n": len(df),
    }


def generate_candidates(a: dict[str, object]) -> list[FailedContinuationCandidate]:
    """Kandidat tradable: satu per jam kalender, entry setelah konfirmasi 3 bar."""
    out: list[FailedContinuationCandidate] = []
    used_hours: set[tuple[object, int]] = set()
    n = int(a["n"])  # type: ignore[arg-type]
    minute = a["minute"]
    hour = a["hour"]
    dates = a.get("date")
    high = a["high"]
    low = a["low"]
    close = a["close"]
    open_ = a["open"]
    atr = a["atr"]
    for i in range(ATR_PERIOD, n - CONFIRM_BARS - 1):
        m = int(minute[i])  # type: ignore[index]
        h = int(hour[i])  # type: ignore[index]
        d = dates[i] if dates is not None else (i // 96)  # type: ignore[index]
        key = (d, h)
        if m < SIGNAL_START_MIN or m >= SIGNAL_END_MIN or key in used_hours:
            continue
        a14 = float(atr[i])  # type: ignore[index]
        hi, lo, ci, oi = float(high[i]), float(low[i]), float(close[i]), float(open_[i])  # type: ignore[index]
        rng = hi - lo
        if not np.isfinite(a14) or a14 <= 0 or rng < EXPANSION_MULT * a14:
            continue
        direction: str | None = None
        if ci > oi and ci >= lo + 0.75 * rng:
            direction = "SHORT"
        elif ci < oi and ci <= lo + 0.25 * rng:
            direction = "LONG"
        if direction is None:
            continue
        forward = [float(close[i + k]) for k in range(1, CONFIRM_BARS + 1)]  # type: ignore[index]
        failed = all(x <= ci for x in forward) if direction == "SHORT" else all(x >= ci for x in forward)
        if not failed:
            continue
        entry_i = i + CONFIRM_BARS + 1
        if entry_i >= n:
            continue
        entry = float(open_[entry_i])  # type: ignore[index]
        # batal bila entry sudah melewati extreme sinyal ke arah lawan (sudah terkonfirmasi habis)
        if direction == "LONG" and entry >= hi:
            continue
        if direction == "SHORT" and entry <= lo:
            continue
        used_hours.add(key)
        out.append(FailedContinuationCandidate(i, entry_i, direction))
    return out
