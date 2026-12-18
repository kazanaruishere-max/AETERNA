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
"""Offline tests for BTC empirical study helpers."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.study_btc_empirical_20261215 import (
    audit_db,
    event_diagnostics,
    fee_only_cost_stats,
    session_name,
)


def _synthetic() -> pd.DataFrame:
    n = 2200
    ts = pd.date_range("2025-01-01", periods=n, freq="min", tz="UTC")
    close = 60000 + np.cumsum(np.sin(np.arange(n) / 50.0))
    return pd.DataFrame(
        {
            "ts": ts,
            "open": close - 1,
            "high": close + 2,
            "low": close - 2,
            "close": close,
            "volume": np.full(n, 1.0),
            "trade_count": np.full(n, 10),
            "taker_buy_qty": np.full(n, 0.6),
            "taker_sell_qty": np.full(n, 0.4),
            "cvd_qty": np.full(n, 0.2),
        }
    )


def test_fee_floor_math() -> None:
    out = fee_only_cost_stats(np.array([0.001]))
    assert abs(float(out["median_cost_r_fee_only"]) - (0.0010 / 0.0015)) < 1e-12  # type: ignore[arg-type]
    assert out["floor_pass_median_le_0.20"] is False


def test_session_name_buckets() -> None:
    assert session_name(2) == "ASIA"
    assert session_name(9) == "EU"
    assert session_name(14) == "US"
    assert session_name(22) == "LATE"


def test_event_diagnostics_keys() -> None:
    df = _synthetic()
    out = event_diagnostics(df)
    assert set(out) == {
        "burst_cont", "burst_fade", "absorption_fade",
        "compression_break_cont", "compression_break_fade",
    }
    for v in out.values():
        assert "n" in v  # type: ignore[operator]


def test_audit_db_empty_temp(tmp_path: Path) -> None:
    db = tmp_path / "empty.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.commit()
    out = audit_db(db)
    assert out["ok"] is True
    assert out["m1_rows"] == 0
