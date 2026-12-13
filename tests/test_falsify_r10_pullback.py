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
"""Tests for #10 falsifier wrapper (strategy dipanggil apa adanya)."""
from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from instruments.xauusd.strategies.day_trade_pullback_v1 import evaluate_day
from scripts.falsify_r10_pullback_xauusd import run_falsifier

M15_PATH = Path("data/historical/xauusdm_m15.parquet")
H4_PATH = Path("data/historical/xauusdm_h4.parquet")


@pytest.mark.skipif(
    not (M15_PATH.exists() and H4_PATH.exists()),
    reason="local XAUUSD data not present",
)
def test_evaluate_day_fail_closed_unchanged() -> None:
    m15 = pd.read_parquet(M15_PATH)
    h4 = pd.read_parquet(H4_PATH)
    assert evaluate_day(m15, h4, "2024-06-17") == []
    assert evaluate_day(m15, h4, "2024-06-17", session_verified=True, news_state="PAUSED") == []


@pytest.mark.skipif(
    not (M15_PATH.exists() and H4_PATH.exists()),
    reason="local XAUUSD data not present",
)
def test_falsifier_deterministic_subset() -> None:
    m15 = pd.read_parquet(M15_PATH)
    h4 = pd.read_parquet(H4_PATH)
    sub_m = m15.head(20000)
    a = run_falsifier(sub_m, h4)
    b = run_falsifier(sub_m, h4)
    assert a["n_opened"] == b["n_opened"]
    assert a["net_mean_r"] == b["net_mean_r"]
    assert a["verdict"] == b["verdict"]
    if int(a["n_opened"]) > 0:  # type: ignore[arg-type]
        assert float(a["cost_r_median"]) >= 0.0  # type: ignore[arg-type]
