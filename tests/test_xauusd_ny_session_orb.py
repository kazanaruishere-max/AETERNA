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
"""Tests for NY-Session ORB (deterministic, offline)."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from instruments.xauusd.strategies.ny_session_orb_v1 import (
    MIN_RR,
    OR_END_MIN,
    OR_START_MIN,
    generate_orb_candidates,
    prepare_m15,
)
from scripts.falsify_ny_session_orb_xauusd import load_arrays, run_orb

M15_PATH = Path("data/historical/xauusdm_m15.parquet")


def test_frozen_constants() -> None:
    assert OR_START_MIN == 13 * 60
    assert OR_END_MIN == 13 * 60 + 30
    assert MIN_RR == 2.0


def _synthetic_or() -> object:
    import pandas as pd

    rows = []
    base = pd.Timestamp("2024-06-17", tz="UTC")
    price = 2300.0
    for slot in range(96):
        ts = base + pd.Timedelta(minutes=15 * slot)
        if 52 <= slot < 54:  # OR 13:00-13:30 UTC (2 bar M15)
            o, h, l, c = price, price + 1.0, price - 1.0, price + 0.2
        elif slot == 54:  # 13:30 break above OR high
            o, h, l, c = price, price + 3.0, price - 0.2, price + 2.5
        else:
            o, h, l, c = price, price + 0.3, price - 0.3, price + 0.1
        rows.append({"timestamp_utc": str(ts), "open": o, "high": h, "low": l, "close": c, "spread": 200})
        price = c
    return pd.DataFrame(rows)


def test_detector_emits_long_after_or_break() -> None:

    a = prepare_m15(_synthetic_or())  # type: ignore[arg-type]
    cand = generate_orb_candidates(a)
    assert len(cand) == 1
    assert cand[0].direction == "LONG"


@pytest.mark.skipif(not M15_PATH.exists(), reason="local XAUUSD data not present")
def test_run_orb_deterministic_real_data() -> None:
    a = load_arrays(M15_PATH)
    r1 = run_orb(a)
    r2 = run_orb(a)
    for k in ("generated", "opened", "net_mean_r", "net_median_r", "cost_r_median", "verdict"):
        assert r1[k] == r2[k]
    assert int(r1["generated"]) >= int(r1["opened"]) >= 0  # type: ignore[arg-type]
    if int(r1["n_opened"]) > 0:  # type: ignore[arg-type]
        assert float(r1["cost_r_median"]) >= 0.0  # type: ignore[arg-type]
    atr = a["atr"]
    assert np.isfinite(atr[200:]).all()  # type: ignore[index]
