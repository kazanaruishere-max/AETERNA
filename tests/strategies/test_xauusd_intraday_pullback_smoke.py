# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownParameterType=false
# pyright: reportArgumentType=false
# pyright: reportAssignmentType=false
# pyright: reportCallIssue=false
# pyright: reportAttributeAccessIssue=false
# pyright: reportUnusedExpression=false
"""Hardened smoke tests for XAUUSD intraday pullback candidate.

No walk-forward, no S1 cost claim, no runtime wiring.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from instruments.xauusd.strategies.intraday_pullback_v0 import evaluate_day

M15_PATH = Path("data/historical/xauusdm_m15.parquet")
H4_PATH = Path("data/historical/xauusdm_h4.parquet")


@pytest.mark.skipif(
    not (M15_PATH.exists() and H4_PATH.exists()),
    reason="local XAUUSD data not present",
)
def test_verified_day_2026_11_17_is_deterministic_and_non_overlapping() -> None:
    m15 = pd.read_parquet(M15_PATH)
    h4 = pd.read_parquet(H4_PATH)
    kwargs = {"session_verified": True, "news_state": "NORMAL"}
    a = evaluate_day(m15, h4, "2026-11-17", **kwargs)
    b = evaluate_day(m15, h4, "2026-11-17", **kwargs)
    assert a == b
    assert 0 < len(a) <= 5
    prev_exit = ""
    for s in a:
        assert s.signal_type.value in {"BUY", "SELL"}
        if s.signal_type.value == "BUY":
            rr = (s.take_profit - s.entry_price) / (s.entry_price - s.stop_loss)
            assert s.invalidation_level > s.stop_loss
        else:
            rr = (s.entry_price - s.take_profit) / (s.stop_loss - s.entry_price)
            assert s.invalidation_level < s.stop_loss
        assert abs(rr - 2.0) < 1e-3
        assert s.trigger_time_utc >= "2026-11-17 13:00:00+00:00"
        assert s.trigger_time_utc <= "2026-11-17 16:45:00+00:00"
        assert s.entry_time_utc > prev_exit
        assert s.exit_time_utc >= s.entry_time_utc
        prev_exit = s.exit_time_utc


@pytest.mark.skipif(
    not (M15_PATH.exists() and H4_PATH.exists()),
    reason="local XAUUSD data not present",
)
def test_fail_closed_without_verified_session_or_normal_news() -> None:
    m15 = pd.read_parquet(M15_PATH)
    h4 = pd.read_parquet(H4_PATH)
    assert evaluate_day(m15, h4, "2026-11-17") == []
    assert (
        evaluate_day(m15, h4, "2026-11-17", session_verified=True, news_state="PAUSED")
        == []
    )
    assert (
        evaluate_day(
            m15,
            h4,
            "2026-11-17",
            session_verified=True,
            news_state="NORMAL",
            spread_points_max=1,
        )
        == []
    )
