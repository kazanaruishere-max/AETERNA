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
"""Offline tests for re-export comparison logic (no MT5 calls)."""
from __future__ import annotations

import pandas as pd

from scripts.reexport_verify_xauusd_m15 import compare


def _df(shift_min: int = 0) -> pd.DataFrame:
    base = pd.Timestamp("2026-11-14", tz="UTC")
    rows = []
    for i in range(96):
        ts = base + pd.Timedelta(minutes=15 * i + shift_min)
        rows.append({"ts": ts, "open": 2000 + i, "high": 2001 + i, "low": 1999 + i, "close": 2000.5 + i})
    return pd.DataFrame(rows)


def test_compare_exact_match() -> None:
    r = compare(_df(), _df())
    assert r["verdict"] == "MATCH_EXACT"
    assert r["overlap"] == 96
    assert abs(float(r["max_ohlc_abs_diff"])) < 1e-9  # type: ignore[arg-type]


def test_compare_detects_shift() -> None:
    r = compare(_df(), _df(shift_min=15))
    assert r["verdict"] == "MISMATCH"
    assert r["shift_hours"] == 0.25
