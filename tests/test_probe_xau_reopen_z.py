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
"""Tests for XAU-REOPEN-Z probe (deterministic, anti-lookahead)."""
from __future__ import annotations

import numpy as np
import pandas as pd

from scripts.probe_xau_reopen_z import K_STABLE, detect_events, prepare


def _synthetic() -> pd.DataFrame:
    rows = []
    base = pd.Timestamp("2024-01-02 05:00:00", tz="UTC")
    closes: list[float] = []
    price = 2300.0
    for i in range(120):
        if i < 40:
            price += 0.2
        elif i == 40:
            price += 15.0
        elif i <= 52:
            price -= 0.5
        else:
            price += 0.1
        closes.append(price)
    for i, c in enumerate(closes):
        spread = 1200 if i == 40 else 200
        rows.append(
            {
                "timestamp_utc": str(base + pd.Timedelta(minutes=15 * i)),
                "open": c - 0.5,
                "high": c + 1.0,
                "low": c - 1.0,
                "close": c,
                "spread": spread,
            }
        )
    return pd.DataFrame(rows)


def test_recovery_event_is_short_and_after_k_calm_bars() -> None:
    a = prepare(_synthetic())
    events, funnel = detect_events(a)
    assert funnel["recovery_episodes"] >= 1
    assert len(events) == 1
    sig_i, direction = events[0]
    assert direction == "SHORT"
    assert sig_i >= 40 + K_STABLE


def test_missing_spread_z_is_nan() -> None:
    df = _synthetic().drop(columns=["spread"])
    a = prepare(df)
    z = a["z"]
    assert np.isnan(z).all()  # type: ignore[arg-type]
