# pyright: reportPrivateUsage=false
"""Unit tests for Task Packet #3B: H4DonchianBreakoutEvaluator and 3B evaluation helpers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from engine.analysis_engine.python.types import CandleDict
from instruments.xauusd.strategies.h4_donchian_breakout_v1 import (
    H4BreakoutSignalType,
    H4DonchianBreakoutEvaluator,
)
from scripts.evaluate_3b_strategies import (
    _compute_equity_stats,
    _in_news_blackout,
    _rolling_ker,
    _rolling_r2,
)


def test_h4_donchian_breakout_evaluator_2_5r() -> None:
    ev = H4DonchianBreakoutEvaluator(donchian_period=20, sl_atr_mult=2.0, rr_target=2.5)
    base = datetime(2025, 1, 1, 0, 0, tzinfo=UTC)
    h4: list[CandleDict] = []
    for i in range(25):
        ts = base + timedelta(hours=4 * i)
        px = 2600.0 + (i % 2) * 1.0
        h4.append(
            {
                "timestamp_utc": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "open": px,
                "high": px + 3.0,
                "low": px - 3.0,
                "close": px,
                "tick_volume": 200,
            }
        )
    # Final H4 bar closes strictly above 20-bar Donchian high
    h4.append(
        {
            "timestamp_utc": (base + timedelta(hours=4 * 25)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "open": 2601.0,
            "high": 2625.0,
            "low": 2600.0,
            "close": 2620.0,
            "tick_volume": 400,
        }
    )
    sigs = ev.evaluate_signals([], h4)
    assert len(sigs) == 1
    sig = sigs[0]
    assert sig.signal_type == H4BreakoutSignalType.BUY
    risk = abs(sig.entry_price - sig.stop_loss)
    reward = abs(sig.take_profit - sig.entry_price)
    assert reward / risk == pytest.approx(2.5)


def test_3b_helpers_blackout_equity_r2_and_ker() -> None:
    news = np.array([1_700_000_000], dtype=np.int64)
    assert _in_news_blackout(1_700_000_060, news, window_s=120) is True
    assert _in_news_blackout(1_700_000_300, news, window_s=120) is False

    net_pct, max_dd = _compute_equity_stats(np.array([2.5, -1.0, -1.0, 2.5]))
    assert net_pct > 0.0
    assert max_dd > 0.0

    trend = np.linspace(100.0, 120.0, 30)
    assert _rolling_r2(trend, 20)[-1] > 0.95
    assert _rolling_ker(trend, 20)[-1] == pytest.approx(1.0)
