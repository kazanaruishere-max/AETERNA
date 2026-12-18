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
"""XAUUSD overlap expansion fade candidate (deterministic, research-only).

Status: HYPOTHESIS / NO_GO for demo/live/canary. No runtime wiring.
BUKAN varian R1/R2/#10. Berasal dari character profile: volatilitas
terkonsentrasi 13:00-15:00 UTC, tetapi drift arah tidak stabil.

Definisi beku TASK-STRATEGY-FALSIFY-04:
- jendela bar trigger [13:00, 16:00) UTC; entry next M15 open < 16:00 UTC.
- ekspansi high-low >= 2.0*ATR14(signal).
- klimaks atas (close>open, close >= low+0.75*range) -> SHORT fade.
- klimaks bawah (close<open, close <= low+0.25*range) -> LONG fade.
- satu event pertama per jam kalender; SL 1.5*ATR lawan extreme; TP 2R.
"""
# ponytail: detector murni tanpa state ledger; ledger ada di script falsifier

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from engine.analysis_engine.python.indicators import calculate_atr

SESSION_START_MIN = 13 * 60
SESSION_END_MIN = 16 * 60
EXPANSION_MULT = 2.0
UPPER_CLOSE_FRAC = 0.75
LOWER_CLOSE_FRAC = 0.25
ATR_PERIOD = 14
SL_ATR_MULT = 1.5
MIN_RR = 2.0


@dataclass(frozen=True)
class FadeCandidate:
    index: int
    direction: str  # LONG | SHORT
    deadline_hour: int


def prepare_m15(m15: pd.DataFrame) -> dict[str, object]:
    """Normalisasi M15 dan ATR14 dari bar tertutup (tanpa lookahead)."""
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


def generate_overlap_candidates(a: dict[str, object]) -> list[FadeCandidate]:
    """Satu kandidat pertama per jam di jendela overlap 13:00-16:00 UTC."""
    out: list[FadeCandidate] = []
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
    for i in range(ATR_PERIOD, n - 1):
        m = int(minute[i])  # type: ignore[index]
        h = int(hour[i])  # type: ignore[index]
        d = dates[i] if dates is not None else (i // 96)  # type: ignore[index]
        key = (d, h)
        if m < SESSION_START_MIN or m >= SESSION_END_MIN or key in used_hours:
            continue
        if int(minute[i + 1]) >= SESSION_END_MIN:  # type: ignore[index]
            continue
        a14 = float(atr[i])  # type: ignore[index]
        hi, lo, ci, oi = float(high[i]), float(low[i]), float(close[i]), float(open_[i])  # type: ignore[index]
        rng = hi - lo
        if not np.isfinite(a14) or a14 <= 0 or rng < EXPANSION_MULT * a14:
            continue
        direction = None
        if ci > oi and ci >= lo + UPPER_CLOSE_FRAC * rng:
            direction = "SHORT"
        elif ci < oi and ci <= lo + LOWER_CLOSE_FRAC * rng:
            direction = "LONG"
        if direction is None:
            continue
        entry = float(open_[i + 1])  # type: ignore[index]
        if direction == "LONG" and entry >= hi:
            continue
        if direction == "SHORT" and entry <= lo:
            continue
        used_hours.add(key)
        out.append(FadeCandidate(i, direction, h))
    return out
