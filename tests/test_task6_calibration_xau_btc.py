# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
"""Unit tests for Task Packet #6 anti-overfitting calibration helpers."""

from __future__ import annotations

import numpy as np
import pandas as pd

from scripts.calibrate_xau_btc import (
    EPOCH_2020,
    CalibConfig,
    learn_regime_matrix_3d,
    monte_carlo_dd_calibration,
    precompute_bars,
    select_plateau_config,
    simulate_config,
)
from scripts.walkforward_long_horizon import TradeSample


def _make_sample(epoch_s: int, net_1x: float, net_3x: float, rate: str = "RATE_FLAT_CUT") -> TradeSample:
    return TradeSample(
        year=2022,
        epoch_s=epoch_s,
        vol_state="HIGH_VOL",
        trend_state="TRENDING",
        rate_state=rate,
        net_r_1x=net_1x,
        net_r_3x=net_3x,
        features=(0.5, 0.2, 1.1, 0.4, 0.55),
    )


def test_plateau_rejects_isolated_peak_with_negative_neighbor() -> None:
    axes_2d = {
        "lookback_dc": (16, 20),
        "sl_mult": (1.75, 2.0),
        "rr_target": (2.5,),
        "hurst_min": (0.0,),
    }
    p_peak = CalibConfig(16, 1.75, 2.5, "FIXED", 32, 0.0)
    p_nb1 = CalibConfig(20, 1.75, 2.5, "FIXED", 32, 0.0)
    p_nb2 = CalibConfig(16, 2.0, 2.5, "FIXED", 32, 0.0)
    p_plat = CalibConfig(20, 2.0, 2.5, "FIXED", 32, 0.0)

    t0 = EPOCH_2020 + 1000
    candidates = {
        p_peak: [_make_sample(t0 + i * 60, 0.80, 0.70) for i in range(25)],
        p_nb1: [_make_sample(t0 + i * 60, -0.05, -0.10) for i in range(25)],
        p_nb2: [_make_sample(t0 + i * 60, 0.15, 0.10) for i in range(25)],
        p_plat: [_make_sample(t0 + i * 60, 0.25, 0.20) for i in range(25)],
    }
    chosen, _score, strict = select_plateau_config(
        candidates, axes_2d, epoch_start=EPOCH_2020, epoch_end=EPOCH_2020 + 10_000, min_samples=20
    )
    # p_peak has negative neighbor p_nb1; p_plat has neighbors p_nb1(-0.05) and p_nb2(+0.15),
    # so only p_nb2 has both neighbors >= 0 (p_peak +0.80 and p_plat +0.25)!
    assert strict is True
    assert chosen == p_nb2


def test_regime_matrix_3d_falls_back_to_2d_when_small_bucket() -> None:
    t0 = EPOCH_2020 + 100
    train = [_make_sample(t0 + i * 60, -0.15, -0.20, rate="RATE_FLAT_CUT") for i in range(18)]
    train.extend([_make_sample(t0 + (20 + i) * 60, 0.30, 0.25, rate="RATE_RISING") for i in range(5)])
    mat = learn_regime_matrix_3d(train, use_rate_dim=True, min_bucket=15)
    assert mat["HIGH_VOL|TRENDING|RATE_FLAT_CUT"] == "BLOCK_0X"
    # RATE_RISING has only 5 samples (<15), so it falls back to 2D (18*-0.15 + 5*0.30)/23 = -0.052 -> HALF_SIZE_0_5X
    assert mat["HIGH_VOL|TRENDING|RATE_RISING"] == "HALF_SIZE_0_5X"


def test_be_trail_exit_runs_cleanly_on_synthetic_bars() -> None:
    n = 260
    ts = pd.date_range("2022-01-01", periods=n, freq="4h", tz="UTC")
    base = 1800.0 + np.cumsum(np.where(np.arange(n) % 7 == 0, -1.5, 2.5))
    df = pd.DataFrame(
        {
            "timestamp_utc": ts,
            "open": base,
            "high": base + 3.0,
            "low": base - 1.0,
            "close": base + 2.0,
        }
    )
    bars = precompute_bars(df, lookbacks=(16,), is_24_7=False, rate_events=[])
    cfg = CalibConfig(16, 2.0, 3.0, "BE_TRAIL_1_5", 32, 0.0)
    samps = simulate_config(bars, cfg, cost_px=0.34)
    assert len(samps) > 0
    assert all(np.isfinite(s.net_r_1x) for s in samps)


def test_monte_carlo_dd_calibration_enforces_6pct_ceiling() -> None:
    rng = np.random.default_rng(7)
    r = rng.choice([-1.0, 2.2], size=250, p=[0.6, 0.4])
    rec, table = monte_carlo_dd_calibration(r, n_boot=300, seed=7, dd_limit_pct=6.0)
    assert rec > 0.0
    assert table[f"{rec:.2f}%"]["p95_max_dd_pct"] < 6.0
