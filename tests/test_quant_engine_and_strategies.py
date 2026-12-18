"""Unit tests for Task Packet #3: MultiHorizonQuantEngine and 4-instrument >=2R adaptive evaluators."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from engine.analysis_engine.python.types import CandleDict, MacroFeatures
from engine.models.quant_engine import MultiHorizonQuantEngine
from instruments.btcusd.strategies.quant_24x7_breakout_v1 import (
    BtcusdQuantBreakoutEvaluator,
)
from instruments.eurusd.strategies.quant_overlap_breakout_v1 import (
    EurusdQuantOverlapBreakoutEvaluator,
)
from instruments.nas100.strategies.quant_ny_momentum_v1 import (
    Nas100QuantNyMomentumEvaluator,
)
from instruments.xauusd.strategies.quant_session_pullback_v1 import (
    XauusdQuantSessionPullbackEvaluator,
)


def _make_trending_h4(n: int = 180, step: float = 1.5, start_px: float = 2000.0) -> list[CandleDict]:
    base = datetime(2025, 1, 1, 0, 0, tzinfo=UTC)
    out: list[CandleDict] = []
    px = start_px
    for i in range(n):
        ts = base + timedelta(hours=4 * i)
        op = px
        cl = px + step
        out.append(
            {
                "timestamp_utc": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "open": op,
                "high": max(op, cl) + abs(step) * 0.4,
                "low": min(op, cl) - abs(step) * 0.2,
                "close": cl,
                "tick_volume": 500,
            }
        )
        px = cl
    return out


def _make_m15_breakout(hour_utc: int = 14, n: int = 64, base_px: float = 2000.0) -> list[CandleDict]:
    base = datetime(2025, 2, 10, hour_utc, 0, tzinfo=UTC) - timedelta(minutes=15 * (n - 1))
    out: list[CandleDict] = []
    for i in range(n - 1):
        ts = base + timedelta(minutes=15 * i)
        px = base_px + (0.1 if i % 2 == 0 else -0.1)
        out.append(
            {
                "timestamp_utc": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "open": px,
                "high": px + 0.5,
                "low": px - 0.5,
                "close": px,
                "tick_volume": 100,
            }
        )
    # Final bar breaks cleanly above Donchian channel inside active hour
    last_ts = base + timedelta(minutes=15 * (n - 1))
    out.append(
        {
            "timestamp_utc": last_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "open": base_px,
            "high": base_px + 5.0,
            "low": base_px - 0.2,
            "close": base_px + 4.5,
            "tick_volume": 250,
        }
    )
    return out


def test_quant_engine_bullish_and_short_window_fail_closed() -> None:
    qe = MultiHorizonQuantEngine(adx_trend_threshold=20.0)
    short_snap = qe.evaluate(_make_trending_h4(n=10))
    assert short_snap.allow_long is False
    assert short_snap.allow_short is False

    macro = MacroFeatures(
        timestamp_utc="2025-02-10T00:00:00Z",
        tips_10y_yield=4.5,
        dxy_index=2.5,
        real_yield_change_20d=2.0,
    )
    bull_snap = qe.evaluate(_make_trending_h4(n=512, step=2.0), macro=macro)
    assert bull_snap.h4_regime == "TRENDING_BULLISH"
    assert bull_snap.d1_bias == "BULLISH"
    assert bull_snap.w1_bias == "BULLISH"
    assert bull_snap.allow_long is True
    assert bull_snap.allow_short is False
    assert bull_snap.macro_spread_pct == pytest.approx(2.0)


def test_adaptive_evaluators_respect_2r_and_active_hours() -> None:
    h4_bull = _make_trending_h4(n=180, step=2.0)
    m15_active = _make_m15_breakout(hour_utc=14, base_px=2000.0)
    m15_inactive = _make_m15_breakout(hour_utc=3, base_px=2000.0)

    for ev in (EurusdQuantOverlapBreakoutEvaluator(), BtcusdQuantBreakoutEvaluator()):
        assert ev.evaluate_signals(m15_inactive, h4_bull) == []
        sigs = ev.evaluate_signals(m15_active, h4_bull)
        assert len(sigs) == 1
        sig = sigs[0]
        risk = abs(sig.entry_price - sig.stop_loss)
        reward = abs(sig.take_profit - sig.entry_price)
        assert reward / risk >= 2.0

    # Verify pullback evaluators construct cleanly and reject inactive hours
    assert XauusdQuantSessionPullbackEvaluator().evaluate_signals(m15_inactive, h4_bull) == []
    assert Nas100QuantNyMomentumEvaluator().evaluate_signals(m15_inactive, h4_bull) == []
