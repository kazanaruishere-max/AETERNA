# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
"""Unit tests for Task Packet #7 BTCUSD 24/7 alpha maturation helpers."""

from __future__ import annotations

import numpy as np
import pandas as pd

from scripts.research_btcusd_alpha import (
    AlphaSpec,
    evaluate_sensitivity_surface,
    monte_carlo_streak_p95,
    precompute_btc_bars,
    proportional_btc_cost,
    simulate_btc_alpha,
)


def test_proportional_btc_cost_scales_with_price() -> None:
    c1_low, c3_low = proportional_btc_cost(5000.0)
    assert c1_low == 12.0
    assert c3_low == 36.0

    c1_high, c3_high = proportional_btc_cost(90000.0)
    assert c1_high == 90.0
    assert c3_high == 270.0


def test_monte_carlo_streak_p95_reasonable_bounds() -> None:
    rng = np.random.default_rng(11)
    r = rng.choice([-1.0, 2.5], size=200, p=[0.6, 0.4])
    streak = monte_carlo_streak_p95(r, n_boot=300, seed=11)
    assert 4 <= streak <= 25


def test_three_alpha_families_and_sensitivity_run_cleanly() -> None:
    n = 360
    ts = pd.date_range("2022-01-01", periods=n, freq="4h", tz="UTC")
    rng = np.random.default_rng(42)
    base = 30000.0 + np.cumsum(120.0 + rng.normal(0.0, 90.0, size=n))
    df = pd.DataFrame(
        {
            "timestamp_utc": ts,
            "open": base,
            "high": base + 220.0,
            "low": base - 120.0,
            "close": base + 120.0,
        }
    )
    bars = precompute_btc_bars(df, dc_periods=(13, 16, 19), ema_periods=(13, 16, 19, 20))
    for fam in ("BTC_TREND_HURST_V1", "BTC_SQUEEZE_EXPANSION_V1", "BTC_EMA_PULLBACK_MOMENTUM_V1"):
        spec = AlphaSpec(fam, 16, 2.0, 2.5, "FIXED", 0.45, 24)
        samps = simulate_btc_alpha(bars, spec)
        assert all(np.isfinite(s.net_r_1x) and np.isfinite(s.net_r_3x) for s in samps)

    sens = evaluate_sensitivity_surface(
        bars, AlphaSpec("BTC_TREND_HURST_V1", 16, 2.0, 2.5, "FIXED", 0.45, 24), epoch_min=0
    )
    assert sens["n_neighbors"] > 0
