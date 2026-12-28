# pyright: reportPrivateUsage=false, reportMissingTypeStubs=false, reportUnknownMemberType=false
"""Unit tests for scripts/research_falsify_eda_top3.py."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from engine.shared.cost_model import ExecutionProfile, InstrumentCostModel
from scripts.research_falsify_eda_top3 import (
    FP_MASTER_FLAT_SCHEDULE,
    SimpleCostSpec,
    _block_bootstrap_mc_portfolio,
    _downside_stats_when_anchor_neg,
    build_london_session_momentum_signals,
    build_vol_comp_exp_signals,
    compute_fixed_set_cost_stress,
    load_fp_simple_cost_spec,
    simulate_simple_trades,
    simulate_xauusd_anchor,
)


def _zero_cost_spec() -> SimpleCostSpec:
    return SimpleCostSpec(
        symbol="TEST",
        contract_size=100_000.0,
        point=0.001,
        ref_bid=150.0,
        is_24_7=False,
        spread_pts=0.0,
        spread_fixed_px=None,
        spread_bps=0.0,
        commission_usd_per_lot_rt=0.0,
        commission_bps_rt=0.0,
        slippage_bps=0.0,
        slippage_source="TEST_ZERO",
        swap_long_bps_per_night=0.0,
        swap_short_bps_per_night=0.0,
        swap_triple_day=3,
    )


def _zero_xau_model() -> InstrumentCostModel:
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


def test_zero_lookahead_entry_at_open_t_plus_1() -> None:
    """Signal at closed bar t must enter strictly at open[t+1], never close[t]."""
    n = 15
    o = np.full(n, 100.0)
    h = np.full(n, 101.0)
    l = np.full(n, 99.0)
    c = np.full(n, 100.0)
    atr = np.full(n, 2.0)
    base_ep = int(datetime(2024, 2, 5, 8, 0, tzinfo=UTC).timestamp())
    epochs = np.array([base_ep + i * 3600 for i in range(n)], dtype=np.int64)
    signals = np.zeros(n, dtype=int)
    signals[3] = 1
    c[3] = 100.0
    o[4] = 105.0  # Entry MUST be 105.0
    o[5] = 105.0
    o[6] = 106.0
    h[4:7] = 109.5
    l[4:7] = 104.5
    c[6] = 109.0  # Time-stop after 3 bars (idx 4, 5, 6)

    trades = simulate_simple_trades(
        candidate_name="TEST_LA",
        o=o,
        h=h,
        l=l,
        c=c,
        atr=atr,
        epochs=epochs,
        signals=signals,
        spec=_zero_cost_spec(),
        sl_atr=1.5,  # sl_d = 3.0 -> SL=102.0
        tp_atr=None,
        max_hold_bars=3,
        bar_seconds=3600,
        min_entry_epoch=0,
    )
    assert len(trades) == 1
    t = trades[0]
    assert t.entry_bar == 4
    assert t.entry_px == pytest.approx(105.0)
    assert t.exit_bar == 6
    assert t.close_reason == "TIME_STOP"
    assert t.raw_r == pytest.approx((109.0 - 105.0) / 3.0, abs=1e-5)


def test_sl_first_intrabar_long_and_short() -> None:
    """When one bar touches both SL and TP, simulator MUST fill SL first."""
    n = 10
    o = np.full(n, 100.0)
    h = np.full(n, 100.5)
    l = np.full(n, 99.5)
    c = np.full(n, 100.0)
    atr = np.full(n, 1.0)
    base_ep = int(datetime(2024, 2, 5, 8, 0, tzinfo=UTC).timestamp())
    epochs = np.array([base_ep + i * 3600 for i in range(n)], dtype=np.int64)

    # Long: SL=98.5, TP=103.0; bar 2 hits both
    sig_l = np.zeros(n, dtype=int)
    sig_l[1] = 1
    h_l = h.copy()
    l_l = l.copy()
    h_l[3] = 105.0
    l_l[3] = 97.0
    tl = simulate_simple_trades(
        candidate_name="TEST_SL_FIRST_L",
        o=o,
        h=h_l,
        l=l_l,
        c=c,
        atr=atr,
        epochs=epochs,
        signals=sig_l,
        spec=_zero_cost_spec(),
        sl_atr=1.5,
        tp_atr=3.0,
        max_hold_bars=5,
        bar_seconds=3600,
        min_entry_epoch=0,
    )
    assert len(tl) == 1
    assert tl[0].close_reason == "SL"
    assert tl[0].raw_r == pytest.approx(-1.0, abs=1e-5)

    # Short: SL=101.5, TP=97.0; bar 3 hits both
    sig_s = np.zeros(n, dtype=int)
    sig_s[1] = -1
    ts = simulate_simple_trades(
        candidate_name="TEST_SL_FIRST_S",
        o=o,
        h=h_l,
        l=l_l,
        c=c,
        atr=atr,
        epochs=epochs,
        signals=sig_s,
        spec=_zero_cost_spec(),
        sl_atr=1.5,
        tp_atr=3.0,
        max_hold_bars=5,
        bar_seconds=3600,
        min_entry_epoch=0,
    )
    assert len(ts) == 1
    assert ts[0].close_reason == "SL"
    assert ts[0].raw_r == pytest.approx(-1.0, abs=1e-5)


def test_gap_adjusted_sl_fill_long_and_short() -> None:
    """Weekend/bar gap past stop_px MUST fill at min(open, stop_px) / max(open, stop_px)."""
    n = 10
    o = np.full(n, 100.0)
    h = np.full(n, 100.5)
    l = np.full(n, 99.5)
    c = np.full(n, 100.0)
    atr = np.full(n, 1.0)
    base_ep = int(datetime(2024, 2, 2, 16, 0, tzinfo=UTC).timestamp())
    epochs = np.array([base_ep + i * 14400 for i in range(n)], dtype=np.int64)

    # Long: entry=100, sl_d=2.0 -> stop=98.0; bar 3 gaps down to open=94.0
    sig_l = np.zeros(n, dtype=int)
    sig_l[1] = 1
    o_l, h_l, l_l = o.copy(), h.copy(), l.copy()
    o_l[3], h_l[3], l_l[3] = 94.0, 95.0, 93.5
    tl = simulate_simple_trades(
        candidate_name="TEST_GAP_L",
        o=o_l,
        h=h_l,
        l=l_l,
        c=c,
        atr=atr,
        epochs=epochs,
        signals=sig_l,
        spec=_zero_cost_spec(),
        sl_atr=2.0,
        tp_atr=4.0,
        max_hold_bars=6,
        bar_seconds=14400,
        min_entry_epoch=0,
    )
    assert len(tl) == 1
    assert tl[0].close_reason == "SL_GAP"
    assert tl[0].exit_px == pytest.approx(94.0)
    assert tl[0].raw_r == pytest.approx(-3.0, abs=1e-5)
    assert tl[0].gap_slip_r == pytest.approx(2.0, abs=1e-5)

    # Short: entry=100, sl_d=2.0 -> stop=102.0; bar 3 gaps up to open=106.0
    sig_s = np.zeros(n, dtype=int)
    sig_s[1] = -1
    o_s, h_s, l_s = o.copy(), h.copy(), l.copy()
    o_s[3], h_s[3], l_s[3] = 106.0, 107.0, 105.0
    ts = simulate_simple_trades(
        candidate_name="TEST_GAP_S",
        o=o_s,
        h=h_s,
        l=l_s,
        c=c,
        atr=atr,
        epochs=epochs,
        signals=sig_s,
        spec=_zero_cost_spec(),
        sl_atr=2.0,
        tp_atr=4.0,
        max_hold_bars=6,
        bar_seconds=14400,
        min_entry_epoch=0,
    )
    assert len(ts) == 1
    assert ts[0].close_reason == "SL_GAP"
    assert ts[0].exit_px == pytest.approx(106.0)
    assert ts[0].raw_r == pytest.approx(-3.0, abs=1e-5)
    assert ts[0].gap_slip_r == pytest.approx(2.0, abs=1e-5)

    # Anchor XAUUSD H4 gap-fill parity check (before vs after)
    xa_nogap = simulate_xauusd_anchor(
        o=o_l,
        h=h_l,
        l=l_l,
        c=c,
        atr=atr,
        epochs=epochs,
        signals=sig_l,
        model=_zero_xau_model(),
        sl_mult=2.0,
        rr_target=3.0,
        trail_mult=1.5,
        min_entry_epoch=0,
        gap_adjusted_sl=False,
    )
    xa_gap = simulate_xauusd_anchor(
        o=o_l,
        h=h_l,
        l=l_l,
        c=c,
        atr=atr,
        epochs=epochs,
        signals=sig_l,
        model=_zero_xau_model(),
        sl_mult=2.0,
        rr_target=3.0,
        trail_mult=1.5,
        min_entry_epoch=0,
        gap_adjusted_sl=True,
    )
    assert xa_nogap[0].net_r == pytest.approx(-1.0, abs=1e-5)
    assert xa_gap[0].close_reason == "SL_GAP"
    assert xa_gap[0].net_r == pytest.approx(-3.0, abs=1e-5)
    assert xa_gap[0].gap_slip_r == pytest.approx(2.0, abs=1e-5)


@pytest.mark.parametrize(
    ("day_utc", "expected_exit_hour_utc"),
    [
        # Monday July 2024 (EDT): cutoff 20:30 UTC -> 20:00 bar closes 21:00 >= 20:30 -> exit at open 20:00 UTC
        (datetime(2024, 7, 8, 8, 0, tzinfo=UTC), 20),
        # Friday July 2024 (EDT): cutoff 19:30 UTC (-60m) -> 19:00 bar closes 20:00 >= 19:30 -> exit at open 19:00 UTC
        (datetime(2024, 7, 12, 8, 0, tzinfo=UTC), 19),
        # Monday Jan 2024 (EST): cutoff 21:30 UTC -> 21:00 bar closes 22:00 >= 21:30 -> exit at open 21:00 UTC
        (datetime(2024, 1, 8, 8, 0, tzinfo=UTC), 21),
        # Friday Jan 2024 (EST): cutoff 20:30 UTC (-60m) -> 20:00 bar closes 21:00 >= 20:30 -> exit at open 20:00 UTC
        (datetime(2024, 1, 12, 8, 0, tzinfo=UTC), 20),
    ],
)
def test_intraday_flat_iana_dst_and_friday_early_close(
    day_utc: datetime, expected_exit_hour_utc: int
) -> None:
    """Intraday flat cutoff MUST shift with IANA America/New_York DST and -60m on Friday."""
    n = 18
    base_ep = int(day_utc.timestamp())
    epochs = np.array([base_ep + i * 3600 for i in range(n)], dtype=np.int64)
    o = np.full(n, 150.0)
    h = np.full(n, 150.1)
    l = np.full(n, 149.9)
    c = np.full(n, 150.0)
    atr = np.full(n, 1.0)
    signals = np.zeros(n, dtype=int)
    signals[0] = 1  # Entry at 09:00 UTC

    trades = simulate_simple_trades(
        candidate_name="TEST_FLAT",
        o=o,
        h=h,
        l=l,
        c=c,
        atr=atr,
        epochs=epochs,
        signals=signals,
        spec=_zero_cost_spec(),
        sl_atr=2.0,
        tp_atr=None,
        max_hold_bars=None,
        bar_seconds=3600,
        hard_intraday_flat=True,
        flat_schedule=FP_MASTER_FLAT_SCHEDULE,
        force_zero_swap=True,
        min_entry_epoch=0,
    )
    assert len(trades) == 1
    assert trades[0].close_reason == "INTRADAY_FLAT"
    assert trades[0].swap_units == 0
    exit_dt = datetime.fromtimestamp(trades[0].exit_epoch, tz=UTC)
    assert exit_dt.hour == expected_exit_hour_utc


def test_fixed_set_cost_stress_no_refiltering() -> None:
    """Cost stress MUST keep the exact same trade count and scale spread/slip/comm linearly."""
    spec = SimpleCostSpec(
        symbol="USDJPY",
        contract_size=100_000.0,
        point=0.001,
        ref_bid=150.0,
        is_24_7=False,
        spread_pts=1.0,
        spread_fixed_px=None,
        spread_bps=0.5,
        commission_usd_per_lot_rt=10.0,
        commission_bps_rt=1.0,
        slippage_bps=0.2,
        slippage_source="TEST",
        swap_long_bps_per_night=0.0,
        swap_short_bps_per_night=0.0,
        swap_triple_day=3,
    )
    n = 20
    base_ep = int(datetime(2024, 3, 4, 8, 0, tzinfo=UTC).timestamp())
    epochs = np.array([base_ep + i * 3600 for i in range(n)], dtype=np.int64)
    o = np.full(n, 150.0)
    h = np.full(n, 150.1)
    l = np.full(n, 149.9)
    c = np.full(n, 150.0)
    c[5] = 150.6
    atr = np.full(n, 0.2)
    signals = np.zeros(n, dtype=int)
    signals[1] = 1

    trades = simulate_simple_trades(
        candidate_name="TEST_STRESS",
        o=o,
        h=h,
        l=l,
        c=c,
        atr=atr,
        epochs=epochs,
        signals=signals,
        spec=spec,
        sl_atr=2.0,
        tp_atr=None,
        max_hold_bars=4,
        bar_seconds=3600,
        min_entry_epoch=0,
    )
    assert len(trades) == 1
    stress = compute_fixed_set_cost_stress(trades)
    assert stress["base_1_0x"]["oos"]["n"] == 1
    assert stress["spread_2_0x"]["oos"]["n"] == 1
    assert stress["combined_1_5x"]["oos"]["n"] == 1
    assert stress["combined_2_0x"]["oos"]["n"] == 1

    base_cost = stress["base_1_0x"]["oos"]["total_cost_r"]
    comb15_cost = stress["combined_1_5x"]["oos"]["total_cost_r"]
    comb20_cost = stress["combined_2_0x"]["oos"]["total_cost_r"]
    assert comb15_cost == pytest.approx(1.5 * base_cost, abs=1e-3)
    assert comb20_cost == pytest.approx(2.0 * base_cost, abs=1e-3)


def test_swing_10_vs_standard_5_commission_bps_parity() -> None:
    """Swing $10/lot RT MUST equal exactly 2x Standard $5/lot RT commission bps."""
    from pathlib import Path

    probe_json = (
        Path(__file__).resolve().parent.parent
        / "data"
        / "fundingpips_specs_probe_report.json"
    )
    if not probe_json.is_file():
        pytest.skip(f"gitignored probe JSON missing in CI: {probe_json.name}")
    sw_jpy = load_fp_simple_cost_spec("USDJPY", commission_usd_per_lot_rt=10.0)
    st_jpy = load_fp_simple_cost_spec("USDJPY", commission_usd_per_lot_rt=5.0)
    assert sw_jpy.commission_bps_rt == pytest.approx(1.0, abs=1e-6)
    assert st_jpy.commission_bps_rt == pytest.approx(0.5, abs=1e-6)
    assert sw_jpy.commission_bps_rt == pytest.approx(
        2.0 * st_jpy.commission_bps_rt, abs=1e-6
    )

    sw_xau = load_fp_simple_cost_spec("XAUUSD", commission_usd_per_lot_rt=10.0)
    st_xau = load_fp_simple_cost_spec("XAUUSD", commission_usd_per_lot_rt=5.0)
    assert sw_xau.commission_bps_rt == pytest.approx(
        2.0 * st_xau.commission_bps_rt, abs=1e-6
    )

    ndx_160 = load_fp_simple_cost_spec(
        "NAS100",
        commission_usd_per_lot_rt=0.0,
        spread_pts_override=160.0,
        use_fixed_spread_px=True,
    )
    assert ndx_160.commission_bps_rt == pytest.approx(0.0, abs=1e-9)
    assert ndx_160.spread_fixed_px == pytest.approx(1.60, abs=1e-6)


def test_vol_comp_exp_and_london_momentum_causality() -> None:
    """Mutating future bars (> t) must never change signals at bars <= t."""
    rng = np.random.default_rng(123)
    n = 420
    c = 150.0 + np.cumsum(rng.normal(0.0, 0.2, size=n))
    h = c + rng.uniform(0.05, 0.3, size=n)
    l = c - rng.uniform(0.05, 0.3, size=n)
    atr = rng.uniform(0.15, 0.5, size=n)

    s1 = build_vol_comp_exp_signals(h, l, c, atr)
    cut = 360
    h2, l2, c2, atr2 = h.copy(), l.copy(), c.copy(), atr.copy()
    h2[cut + 1 :] *= 3.0
    l2[cut + 1 :] *= 0.3
    c2[cut + 1 :] *= 2.0
    atr2[cut + 1 :] *= 4.0
    s2 = build_vol_comp_exp_signals(h2, l2, c2, atr2)
    np.testing.assert_array_equal(s1[: cut + 1], s2[: cut + 1])

    # London DST check: 07:00 & 08:00 BST (summer) = 06:00 & 07:00 UTC
    idx_summer = pd.date_range("2024-07-08 05:00", periods=6, freq="1h", tz="UTC")
    df_s = pd.DataFrame(
        {
            "ts_utc": idx_summer,
            "open": [150.0, 150.0, 150.5, 151.0, 151.0, 151.0],
            "high": [150.2, 150.6, 151.2, 151.2, 151.2, 151.2],
            "low": [149.9, 149.9, 150.4, 150.9, 150.9, 150.9],
            "close": [150.0, 150.5, 151.0, 151.0, 151.0, 151.0],
        }
    )
    atr_s = np.full(len(df_s), 1.0)
    sig_s = build_london_session_momentum_signals(df_s, atr_s, mom_threshold=0.75)
    # Bar idx 1 = 06:00 UTC = 07:00 BST; bar idx 2 = 07:00 UTC = 08:00 BST; move = +1.0 > 0.75
    assert int(sig_s[2]) == 1
    assert int(np.sum(np.abs(sig_s))) == 1


def test_downside_stats_no_collider_bias() -> None:
    """Conditioning strictly on x < 0 must NOT induce spurious negative correlation on independent zeros."""
    rng = np.random.default_rng(99)
    n = 500
    x = np.where(rng.random(n) < 0.25, rng.normal(0.0, 1.0, size=n), 0.0)
    y = np.where(rng.random(n) < 0.25, rng.normal(0.0, 1.0, size=n), 0.0)
    st = _downside_stats_when_anchor_neg(x, y)
    assert st["n_anchor_neg_days"] == int(np.sum(x < 0.0))
    # Independent series conditioned only on x < 0 should stay near zero, never ~ -0.5
    corr = st["corr_when_anchor_neg"]
    assert corr is None or abs(corr) < 0.30


def test_block_bootstrap_mc_deterministic_and_pass_breach() -> None:
    """MC must be deterministic for fixed seed and cleanly separate passing vs breaching series."""
    win_daily = np.full(100, 0.02)  # +2%/day -> passes P1 (+8%) & P2 (+5%) easily
    m1 = _block_bootstrap_mc_portfolio(win_daily, n_paths=100, seed=42, chunk_paths=50)
    m2 = _block_bootstrap_mc_portfolio(win_daily, n_paths=100, seed=42, chunk_paths=50)
    assert m1 == m2
    assert m1["p_pass_p1_p2_6m_pct"] == pytest.approx(100.0)
    assert m1["p_breach_fp_full_pct"] == pytest.approx(0.0)
    assert m1["median_days_to_pass_p1_p2"] == 7  # 4d P1 (+8%) + 3d P2 (+6% >= +5%)

    lose_daily = np.full(100, -0.06)  # -6%/day -> breaches 5% daily loss immediately
    ml = _block_bootstrap_mc_portfolio(lose_daily, n_paths=100, seed=42, chunk_paths=50)
    assert ml["p_breach_fp_full_pct"] == pytest.approx(100.0)
    assert ml["p_pass_p1_p2_6m_pct"] == pytest.approx(0.0)
