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
"""Tests for XAUUSD InstrumentCharacterProfile (deskriptif, deterministik)."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from instruments.xauusd.instrument_character import SESSION_MARKS_UTC, build_profile


def _synthetic(n_days: int = 40) -> pd.DataFrame:
    rows = []
    base = pd.Timestamp("2024-01-01", tz="UTC")
    price = 2000.0
    rng = np.random.default_rng(42)
    for d in range(n_days):
        day = base + pd.Timedelta(days=d)
        for slot in range(96):
            ts = day + pd.Timedelta(minutes=15 * slot)
            price += float(rng.normal(0, 0.5))
            rows.append(
                {
                    "timestamp_utc": str(ts),
                    "open": price,
                    "high": price + 0.8,
                    "low": price - 0.8,
                    "close": price + 0.1,
                    "spread": 200,
                }
            )
    return pd.DataFrame(rows)


def test_profile_shape_and_determinism() -> None:
    df = _synthetic(40)
    a = build_profile(df)
    b = build_profile(df)
    assert a == b
    assert len(a.hourly) == 24
    assert a.instrument_id == "XAUUSD"
    assert a.n_bars == 40 * 96
    assert a.years == (2024,)


def test_drift_marks_and_horizons() -> None:
    df = _synthetic(60)
    prof = build_profile(df)
    assert {d.mark_hour_utc for d in prof.drifts} == set(SESSION_MARKS_UTC)
    assert {d.horizon_min for d in prof.drifts} == {30, 60, 120}
    for d in prof.drifts:
        assert 0.0 <= d.frac_positive <= 1.0
        assert d.years_same_sign <= max(d.years_present, 0)


def test_empty_frame_fails_soft() -> None:
    empty = pd.DataFrame(columns=["timestamp_utc", "open", "high", "low", "close", "spread"])
    prof = build_profile(empty)
    assert prof.n_bars == 0
    assert len(prof.hourly) == 24


@pytest.mark.skipif(
    not pd.io.common.file_exists("data/historical/xauusdm_m15.parquet"),
    reason="local XAUUSD data not present",
)
def test_real_parquet_profile() -> None:
    df = pd.read_parquet("data/historical/xauusdm_m15.parquet")
    prof = build_profile(df)
    assert prof.n_bars == len(df)
    assert len(prof.years) >= 2
    # jam sibuk harus punya bar
    assert prof.hourly[10].n_bars > 1000
