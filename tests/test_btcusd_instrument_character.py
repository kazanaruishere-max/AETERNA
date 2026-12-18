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
"""Tests for BTCUSD character profile (descriptive, deterministic)."""
from __future__ import annotations

import numpy as np
import pandas as pd

from instruments.btcusd.instrument_character import SESSION_MARKS_UTC, build_profile


def _synthetic(days: int = 10) -> pd.DataFrame:
    rows = []
    base = pd.Timestamp("2026-01-01", tz="UTC")
    price = 42000.0
    rng = np.random.default_rng(42)
    for d in range(days):
        for slot in range(96):
            ts = base + pd.Timedelta(days=d, minutes=15 * slot)
            price += float(rng.normal(0, 12))
            rows.append(
                {
                    "timestamp_utc": str(ts),
                    "open": price,
                    "high": price + 8,
                    "low": price - 8,
                    "close": price + 2,
                    "spread": 640,
                }
            )
    return pd.DataFrame(rows)


def test_profile_shape_and_determinism() -> None:
    df = _synthetic()
    a = build_profile(df)
    b = build_profile(df)
    assert a == b
    assert a.instrument_id == "BTCUSD"
    assert a.n_bars == 10 * 96
    assert len(a.hourly) == 24


def test_drift_marks_and_horizons() -> None:
    prof = build_profile(_synthetic(20))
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
