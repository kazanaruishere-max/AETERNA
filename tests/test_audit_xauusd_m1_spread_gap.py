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
"""Offline tests for M1 spread/gap audit (no MT5)."""
from __future__ import annotations

import pandas as pd

from scripts.audit_xauusd_m1_spread_gap import audit_frame


def _sample() -> pd.DataFrame:
    ts = pd.date_range("2026-09-03", periods=200, freq="min", tz="UTC")
    return pd.DataFrame(
        {
            "timestamp_utc": [str(t) for t in ts],
            "open": 2300.0,
            "high": 2300.5,
            "low": 2299.5,
            "close": 2300.0,
            "spread": [200] * 199 + [900],
        }
    )


def test_audit_hourly_and_basic_gaps() -> None:
    out = audit_frame(_sample())
    assert out["ok"] is True
    assert out["rows"] == 200
    assert len(out["hourly_spread"]) == 24  # type: ignore[arg-type]
    assert out["gap_counts"]["900"] == 0  # type: ignore[index]


def test_missing_spread_blocked() -> None:
    df = _sample().drop(columns=["spread"])
    out = audit_frame(df)
    assert out["ok"] is False
    assert out["error"] == "BLOCKED_SPREAD_COLUMN"
