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
"""Tests for Overlap Expansion Fade (deterministic, offline)."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from instruments.xauusd.strategies.overlap_expansion_fade_v1 import (
    EXPANSION_MULT,
    MIN_RR,
    SESSION_END_MIN,
    SESSION_START_MIN,
    generate_overlap_candidates,
    prepare_m15,
)
from scripts.falsify_overlap_expansion_xauusd import (
    S1_ADVERSE_SLIP_PTS_AVG,
    load_arrays,
    run_overlap,
)

M15_PATH = Path("data/historical/xauusdm_m15.parquet")


def test_frozen_constants() -> None:
    assert SESSION_START_MIN == 13 * 60
    assert SESSION_END_MIN == 16 * 60
    assert EXPANSION_MULT == 2.0
    assert MIN_RR == 2.0
    assert abs(S1_ADVERSE_SLIP_PTS_AVG - 253.0 / 6.0) < 1e-9


def _synthetic_overlap() -> pd.DataFrame:
    rows = []
    base = pd.Timestamp("2024-06-17", tz="UTC")
    price = 2300.0
    # warmup 20 bar pagi, lalu jendela overlap dengan satu bar ekspansi di 13:00
    for slot in range(96):
        ts = base + pd.Timedelta(minutes=15 * slot)
        if slot == 52:  # 13:00
            o, h, l, c = price, price + 5.0, price - 1.0, price + 4.8
        else:
            o = price
            h, l, c = price + 0.4, price - 0.4, price + 0.1
        rows.append(
            {"timestamp_utc": str(ts), "open": o, "high": h, "low": l, "close": c, "spread": 200}
        )
        price = c
    return pd.DataFrame(rows)


def test_detector_only_overlap_window() -> None:
    a = prepare_m15(_synthetic_overlap())
    cand = generate_overlap_candidates(a)
    assert len(cand) == 1
    assert cand[0].direction == "SHORT"
    assert cand[0].deadline_hour == 13


@pytest.mark.skipif(not M15_PATH.exists(), reason="local XAUUSD data not present")
def test_run_overlap_deterministic_real_data() -> None:
    a = load_arrays(M15_PATH)
    r1 = run_overlap(a)
    r2 = run_overlap(a)
    for k in ("generated", "opened", "net_mean_r", "net_median_r", "cost_r_median", "verdict"):
        assert r1[k] == r2[k]
    assert int(r1["generated"]) >= int(r1["opened"]) >= 0  # type: ignore[arg-type]
    if int(r1["n_opened"]) > 0:  # type: ignore[arg-type]
        assert float(r1["cost_r_median"]) >= 0.0  # type: ignore[arg-type]
    # ATR terhitung dari bar tertutup setelah warmup
    atr = a["atr"]
    assert np.isfinite(atr[200:]).all()  # type: ignore[index]
