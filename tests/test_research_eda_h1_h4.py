# pyright: reportPrivateUsage=false
"""Unit tests for research_audit_xauusd_h4 and research_eda_h1_h4_sweep."""

from __future__ import annotations

import numpy as np
import pytest

from engine.shared.cost_model import ExecutionProfile, InstrumentCostModel
from scripts.research_audit_xauusd_h4 import simulate_xauusd_h4_detailed
from scripts.research_eda_h1_h4_sweep import (
    FpCostSpec,
    _causal_vol_comp_exp_signals,
    _evaluate_forward_trades,
    compute_cost_to_atr,
    compute_variance_ratio,
)


def _dummy_cost_spec() -> FpCostSpec:
    return FpCostSpec(
        symbol="TEST",
        spread_bps=0.5,
        comm_std_bps_rt=0.5,
        comm_swing_bps_rt=1.0,
        slippage_bps=0.2,
        swap_long_bps=0.0,
        swap_short_bps=0.0,
        swap_triple_day=3,
        is_24_7=False,
    )


def _dummy_instrument_model() -> InstrumentCostModel:
    return InstrumentCostModel(
        symbol="XAUUSD",
        instrument_id="XAUUSD",
        asset_class="commodity",
        tick_size=0.01,
        contract_size=100.0,
        is_24_7=False,
        spread_bps=0.0,
        slippage_bps=0.0,
        swap_long_bps_per_night=0.0,
        swap_short_bps_per_night=0.0,
        swap_triple_day=3,
        execution_profile=ExecutionProfile(
            exit_policy="BE_TRAIL_1_5",
            trail_atr_mult=1.5,
            min_rr=2.0,
            max_hold_bars=48,
            time_invalidation_bars=192,
            atr_trailing_timeframe="TIMEFRAME_H4",
            max_positions_per_instrument=1,
            risk_per_trade_pct=0.0025,
        ),
    )


def test_forward_trades_zero_lookahead_entry_open_t_plus_1() -> None:
    """Entry must occur at open[t+1] and exit at close[t+1+H]; signal uses closed bar t."""
    n = 30
    o = np.full(n, 100.0)
    c = np.full(n, 100.0)
    atr = np.full(n, 2.0)
    epochs = np.array(
        [1_704_067_200 + i * 3600 for i in range(n)], dtype=np.int64
    )  # 2024-01-01+
    signals = np.zeros(n, dtype=int)
    signals[5] = 1
    o[6] = 105.0  # Entry at open[6], NOT close[5]=100.0
    c[10] = 115.0  # Exit at close[6+4] = close[10]

    res = _evaluate_forward_trades(
        o=o,
        c=c,
        atr=atr,
        epochs=epochs,
        signals=signals,
        horizon=4,
        cost_spec=_dummy_cost_spec(),
        xau_daily={},
        force_zero_swap=True,
    )
    assert res["n_oos"] == 1
    # raw_atr = (115 - 105) / 2 = 5.0; cost_1x_atr = (105 * 1.2e-4) / 2 = 0.0063
    expected_raw = (115.0 - 105.0) / 2.0
    expected_cost = (105.0 * (1.2 / 10_000.0)) / 2.0
    assert res["mean_net_atr_oos"] == pytest.approx(
        expected_raw - expected_cost, abs=1e-4
    )
    assert res["mean_net_atr_1_5x_oos"] == pytest.approx(
        expected_raw - 1.5 * expected_cost, abs=1e-4
    )


def test_causal_vol_comp_exp_no_future_leak() -> None:
    """Mutating future bars (> t) must never change signal at bar <= t."""
    rng = np.random.default_rng(7)
    n = 450
    base = 100.0 + np.cumsum(rng.normal(0.0, 0.5, size=n))
    h = base + rng.uniform(0.1, 0.8, size=n)
    l = base - rng.uniform(0.1, 0.8, size=n)
    atr = rng.uniform(0.5, 2.0, size=n)

    sig_orig = _causal_vol_comp_exp_signals(h, l, base, atr)

    cutoff = 380
    h2, l2, c2, atr2 = h.copy(), l.copy(), base.copy(), atr.copy()
    h2[cutoff + 1 :] *= 5.0
    l2[cutoff + 1 :] *= 0.2
    c2[cutoff + 1 :] *= 3.0
    atr2[cutoff + 1 :] *= 10.0

    sig_mut = _causal_vol_comp_exp_signals(h2, l2, c2, atr2)
    np.testing.assert_array_equal(sig_orig[: cutoff + 1], sig_mut[: cutoff + 1])


def test_compute_cost_to_atr_exact() -> None:
    """Cost-to-ATR ratios must match rt_cost_bps / (mult * median_atr_bps)."""
    cs = _dummy_cost_spec()  # rt_cost_std_bps = 1.2 bps
    close = np.full(20, 100.0)
    atr = np.full(20, 0.20)  # 20 bps
    res = compute_cost_to_atr(close=close, atr=atr, cost_spec=cs)
    assert res["rt_cost_std_bps"] == pytest.approx(1.2)
    assert res["median_atr_bps"] == pytest.approx(20.0)
    assert res["cost_to_1_0_atr_pct"] == pytest.approx(6.0)
    assert res["cost_to_1_5_atr_pct"] == pytest.approx(4.0)
    assert res["cost_to_2_0_atr_pct"] == pytest.approx(3.0)


def test_compute_variance_ratio_regimes() -> None:
    """Trending series must yield VR > 1 and alternating series must yield VR < 1."""
    # Positively autocorrelated trend steps (AR(1) phi=+0.6)
    rng = np.random.default_rng(42)
    n = 1000
    e = rng.normal(0.0, 0.01, size=n)
    r_trend = np.zeros(n)
    r_mr = np.zeros(n)
    for i in range(1, n):
        r_trend[i] = 0.6 * r_trend[i - 1] + e[i]
        r_mr[i] = -0.6 * r_mr[i - 1] + e[i]

    vr_trend = compute_variance_ratio(np.cumsum(r_trend), ks=(2, 4, 8))
    vr_mr = compute_variance_ratio(np.cumsum(r_mr), ks=(2, 4, 8))
    assert vr_trend["2"] > 1.2
    assert vr_trend["4"] > 1.5
    assert vr_mr["2"] < 0.8
    assert vr_mr["4"] < 0.6


def test_audit_simulator_close_reason_sl_and_tp() -> None:
    """Detailed XAUUSD simulator distinguishes SL and TP cleanly with open[i+1] entry."""
    n = 20
    o = np.full(n, 100.0)
    h = np.full(n, 100.5)
    l = np.full(n, 99.5)
    c = np.full(n, 100.0)
    atr = np.full(n, 1.0)
    epochs = np.array(
        [1_577_923_200 + i * 14400 for i in range(n)], dtype=np.int64
    )  # 2020-01-02+
    signals = np.zeros(n, dtype=int)
    signals[2] = 1
    o[3] = 100.0  # sl_d = 2.25, tp_d = 6.75 -> sl=97.75, tp=106.75
    l[4] = 97.0  # hits SL

    trades_sl = simulate_xauusd_h4_detailed(
        o=o,
        h=h,
        l=l,
        c=c,
        atr=atr,
        epochs=epochs,
        signals=signals,
        model=_dummy_instrument_model(),
        min_entry_epoch=0,
    )
    assert len(trades_sl) == 1
    assert trades_sl[0].close_reason == "SL"
    assert trades_sl[0].net_r == pytest.approx(-1.0, abs=1e-4)

    # TP case
    l2 = np.full(n, 99.8)
    h2 = np.full(n, 100.5)
    h2[4] = 107.0
    trades_tp = simulate_xauusd_h4_detailed(
        o=o,
        h=h2,
        l=l2,
        c=c,
        atr=atr,
        epochs=epochs,
        signals=signals,
        model=_dummy_instrument_model(),
        min_entry_epoch=0,
    )
    assert len(trades_tp) == 1
    assert trades_tp[0].close_reason == "TP"
    assert trades_tp[0].net_r == pytest.approx(3.0, abs=1e-4)
