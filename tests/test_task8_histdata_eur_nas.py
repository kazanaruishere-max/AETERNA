# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
"""Unit tests for Task Packet #8 HistData parity & EURUSD/NAS100 calibration helpers."""

from __future__ import annotations

import numpy as np
import pandas as pd

from scripts.calibrate_eur_nas import (
    EurNasSpec,
    asset_trade_cost,
    evaluate_asset_sensitivity,
    precompute_asset_bars,
    simulate_asset_spec,
)
from scripts.fetch_histdata_eur_nas import resample_ohlcv, verify_parity_2023


def test_resample_and_parity_check_pass_on_aligned_series() -> None:
    ts = pd.date_range("2023-01-02 00:00", periods=400 * 4, freq="1h", tz="UTC")
    rng = np.random.default_rng(7)
    px = 1.07 + np.cumsum(rng.normal(0.0, 0.0005, size=len(ts)))
    df_h1 = pd.DataFrame(
        {
            "timestamp_utc": ts,
            "open": px,
            "high": px + 0.0004,
            "low": px - 0.0004,
            "close": px + 0.0001,
            "tick_volume": np.full(len(ts), 100.0),
        }
    )
    h4 = resample_ohlcv(df_h1, "4h")
    parity = verify_parity_2023(h4, h4, is_fx=True)
    assert parity["passed"] is True
    assert parity["return_corr"] > 0.999
    assert parity["median_abs_diff"] == 0.0


def test_nas100_proportional_cost_scales_with_index_level() -> None:
    c1_low, c3_low = asset_trade_cost("NAS100", 5000.0)
    assert c1_low == 0.85
    assert c3_low == 2.55

    c1_high, c3_high = asset_trade_cost("NAS100", 25000.0)
    assert c1_high == 1.5
    assert c3_high == 4.5


def test_eur_and_nas_simulations_and_sensitivity_run() -> None:
    n = 360
    ts = pd.date_range("2022-01-01", periods=n, freq="4h", tz="UTC")
    rng = np.random.default_rng(9)
    px = 1.10 + np.cumsum(0.0002 + rng.normal(0.0, 0.001, size=n))
    df = pd.DataFrame(
        {
            "timestamp_utc": ts,
            "open": px,
            "high": px + 0.0015,
            "low": px - 0.0010,
            "close": px + 0.0008,
        }
    )
    bars = precompute_asset_bars(
        df, dc_periods=(13, 16, 19), ema_periods=(13, 16, 19, 20), rate_events=[]
    )
    spec = EurNasSpec("EURUSD", "EUR_DONCHIAN_TREND_V1", 16, 2.0, 2.5, "FIXED", 24)
    samps = simulate_asset_spec(bars, spec)
    assert all(np.isfinite(s.net_r_1x) and np.isfinite(s.net_r_3x) for s in samps)
    sens = evaluate_asset_sensitivity(bars, spec, epoch_min=0)
    assert sens["n_neighbors"] > 0
