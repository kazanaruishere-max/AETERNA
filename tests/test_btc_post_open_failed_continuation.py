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
"""Tests for BTC post-open failed continuation (deterministic, offline)."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from instruments.btcusd.strategies.post_open_failed_continuation_v1 import (
    CONFIRM_BARS,
    generate_candidates,
    prepare_m15,
)
from scripts.falsify_btc_post_open_failed_continuation import load_arrays, run_falsifier

M15_PATH = Path("data/historical/btcusdm_m15_probe.parquet")


def _synthetic() -> pd.DataFrame:
    rows = []
    base = pd.Timestamp("2026-01-01", tz="UTC")
    price = 42000.0
    # bar 56 = 14:00 klimaks atas besar; 57-59 gagal lanjut (close turun); entry hanya sesudahnya
    for slot in range(96):
        ts = base + pd.Timedelta(minutes=15 * slot)
        if slot == 56:
            o, h, l, c = price, price + 300, price - 50, price + 280
        elif slot in (57, 58, 59):
            o, h, l, c = price, price + 40, price - 40, price - 60
        else:
            o, h, l, c = price, price + 12, price - 12, price + 3
        rows.append({"timestamp_utc": str(ts), "open": o, "high": h, "low": l, "close": c, "spread": 1400})
        price = c
    return pd.DataFrame(rows)


def test_entry_only_after_confirmation() -> None:
    a = prepare_m15(_synthetic())
    cand = generate_candidates(a)
    assert len(cand) == 1
    assert cand[0].direction == "SHORT"
    assert cand[0].entry_index == cand[0].signal_index + CONFIRM_BARS + 1


@pytest.mark.skipif(not M15_PATH.exists(), reason="local BTC data not present")
def test_run_deterministic_real_data() -> None:
    a = load_arrays(M15_PATH)
    r1 = run_falsifier(a)
    r2 = run_falsifier(a)
    for k in ("generated", "opened", "net_mean_r", "net_median_r", "cost_r_median", "verdict"):
        assert r1[k] == r2[k]
    assert int(r1["generated"]) >= int(r1["opened"]) >= 0  # type: ignore[arg-type]
    atr = a["atr"]
    assert np.isfinite(atr[200:]).all()  # type: ignore[index]
