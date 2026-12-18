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
"""Offline tests for BTC CVD dislocation falsifier (no DB/network dependency beyond fixtures)."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from scripts.falsify_btc_cvd_dislocation import THRESH, first_event, run


def _synthetic() -> dict[str, object]:
    n = 300
    ts = pd.date_range("2025-01-01", periods=n, freq="min", tz="UTC")
    close = 60000 + np.linspace(0, 100, n)
    return {
        "ts": ts,
        "open": close - 1,
        "high": close + 2,
        "low": close - 2,
        "close": close,
        "volume": np.full(n, 10.0),
        "buy": np.where(np.arange(n) % 2 == 0, 10.0, 0.0),
        "sell": np.where(np.arange(n) % 2 == 0, 0.0, 10.0),
        "cvd": np.where(np.arange(n) % 2 == 0, 10.0, -10.0),
        "atr": np.full(n, 20.0),
        "minute": ts.hour * 60 + ts.minute,
        "date": np.array([str(d) for d in ts.date]),
        "hour": ts.hour.to_numpy(dtype=int),
        "n": n,
    }


def test_threshold_constant() -> None:
    assert THRESH == 0.20


def test_first_event_anti_lookahead_shape() -> None:
    a = _synthetic()
    from scripts.falsify_btc_cvd_dislocation import signal_index

    _, imb = signal_index(a)
    events = first_event(a, imb)
    # alternating CVD gives imbalance ~0, so no extreme events expected
    assert events == []


@pytest.mark.skipif(
    not __import__("pathlib").Path("data/market_data.db").exists(),
    reason="local market_data.db not present",
)
def test_run_real_db_deterministic() -> None:
    from scripts.falsify_btc_cvd_dislocation import load_bars

    a = load_bars()
    r1 = run(a)
    r2 = run(a)
    assert r1["treatment"] == r2["treatment"]
    assert r1["verdict"] == r2["verdict"]
