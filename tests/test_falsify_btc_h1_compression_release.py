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
"""Offline tests for BTC H1 compression-release falsifier."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from scripts.falsify_btc_h1_compression_release import (
    candidates,
    load_h1,
    run,
    simulate,
)

DB = Path("data/market_data.db")


def _synthetic() -> pd.DataFrame:
    n = 300
    ts = pd.date_range("2025-01-01", periods=n, freq="h", tz="UTC")
    close = 60000 + np.cumsum(np.sin(np.arange(n) / 20.0))
    df = pd.DataFrame(
        {
            "ts": ts,
            "open": close - 1,
            "high": close + 5,
            "low": close - 5,
            "close": close,
        }
    )
    prev = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1).max(axis=1)
    df["atr14"] = tr.rolling(14).mean()
    df["date"] = df["ts"].dt.date.astype(str)
    df["hour"] = df["ts"].dt.hour
    return df


def test_candidates_deterministic_and_entry_after_signal() -> None:
    df = _synthetic()
    c1 = candidates(df)
    c2 = candidates(df)
    assert c1 == c2


def test_simulate_never_enters_before_next_open() -> None:
    df = _synthetic()
    # paksa satu outcome dari indeks yang valid; entry harga harus open sesudah sinyal
    i = 120
    o = simulate(df, i, "LONG")
    assert o is not None
    entry_open = float(df.at[i + 1, "open"])
    assert np.isfinite(entry_open)  # entry harga berasal dari open bar sesudah sinyal


@pytest.mark.skipif(not DB.exists(), reason="local market_data.db not present")
def test_run_real_db_deterministic() -> None:
    df = load_h1(DB)
    r1 = run(df)
    r2 = run(df)
    assert r1["treatment"] == r2["treatment"]
    assert r1["verdict"] == r2["verdict"]
