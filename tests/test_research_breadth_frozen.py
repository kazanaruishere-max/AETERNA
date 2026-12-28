# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false
"""Unit tests for Breadth Expansion #1 — Frozen-Rule Cross-Instrument Falsification."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from instruments.xauusd.strategies.h4_calibrated import XauusdH4CalibratedStrategy
from scripts.research_breadth_frozen_sweep import (
    FROZEN_RULES,
    _verify_fundingpips_server_strict,
    build_donchian_signals,
    build_ny_session_momentum_signals,
    compute_bar_spread_stats,
    compute_is_inverse_vol_weights,
    convert_fundingpips_server_to_utc,
    select_non_duplicate_candidates,
)
from scripts.research_falsify_eda_top3 import SimpleCostSpec, simulate_simple_trades


def _dummy_spec() -> SimpleCostSpec:
    return SimpleCostSpec(
        symbol="TEST",
        contract_size=100_000.0,
        point=0.0001,
        ref_bid=1.0,
        is_24_7=False,
        spread_pts=1.0,
        spread_fixed_px=0.0001,
        spread_bps=1.0,
        commission_usd_per_lot_rt=0.0,
        commission_bps_rt=0.0,
        slippage_bps=0.0,
        slippage_source="TEST",
        swap_long_bps_per_night=0.0,
        swap_short_bps_per_night=0.0,
        swap_triple_day=3,
    )


def test_frozen_rule_parity_with_aeafd4b_and_h4_calibrated() -> None:
    """Frozen parameters MUST match commit `aeafd4b` and `h4_calibrated.py` exactly."""
    ra = FROZEN_RULES["RULE_A_VOL_COMP_EXP_H4_TP3"]
    assert (ra["med_win"], ra["pct_win"], ra["pct_q"], ra["breakout_lb"]) == (
        100,
        252,
        0.25,
        10,
    )
    assert (ra["sl_atr"], ra["tp_atr"], ra["max_hold_bars"]) == (1.5, 3.0, 4)

    rb = FROZEN_RULES["RULE_B_VOL_COMP_EXP_H4_NOTP"]
    assert (rb["sl_atr"], rb["tp_atr"], rb["max_hold_bars"]) == (1.5, None, 4)
    assert rb["n_free_exit_params"] < ra["n_free_exit_params"]

    rc = FROZEN_RULES["RULE_C_VOL_COMP_EXP_H1_NOTP"]
    assert (rc["sl_atr"], rc["tp_atr"], rc["max_hold_bars"]) == (1.5, None, 8)

    rd = FROZEN_RULES["RULE_D_SESSION_MOMENTUM_H1_NOTP"]
    assert rd["mom_threshold"] == 0.75
    assert rd["sl_atr"] == 1.5
    assert rd["tp_atr"] is None
    assert rd["hard_intraday_flat"] is True
    assert rd["force_zero_swap"] is True

    strat = XauusdH4CalibratedStrategy()
    re_ = FROZEN_RULES["RULE_E_DONCHIAN16_BE_TRAIL_H4"]
    assert re_["lookback_dc"] == strat.lookback_dc == 16
    assert re_["sl_atr"] == strat.sl_atr_mult == 2.25
    assert re_["rr_target"] == strat.tp_rr == 3.0
    assert re_["trail_mult"] == 1.5
    assert re_["max_hold_bars"] == 48


def test_zero_lookahead_open_t_plus_1_and_gap_adjusted_stop_fill() -> None:
    """Entry fills at `open[t+1]`; SL fills at `min(open, stop)` Long / `max(open, stop)` Short."""
    # Construct 6 H4 bars starting 2024-01-02 (after EPOCH_2020)
    base_ep = int(datetime(2024, 1, 2, 0, 0, tzinfo=UTC).timestamp())
    epochs = np.array([base_ep + i * 14400 for i in range(6)], dtype=np.int64)
    atr = np.full(6, 1.0, dtype=float)

    # Long signal at bar 0 -> enters at open[1] = 100.0, stop_px = 98.5.
    # Bar 2 gaps down to open[2] = 96.0 (< 98.5) -> must fill at 96.0 (gap_slip_r = 2.5 / 1.5).
    o = np.array([99.0, 100.0, 96.0, 97.0, 98.0, 99.0], dtype=float)
    h = np.array([100.0, 100.5, 97.5, 98.0, 99.0, 100.0], dtype=float)
    l = np.array([98.5, 99.5, 95.5, 96.5, 97.5, 98.5], dtype=float)
    c = np.array([99.5, 100.0, 96.5, 97.5, 98.5, 99.5], dtype=float)
    sig_long = np.array([1, 0, 0, 0, 0, 0], dtype=int)

    trades_l = simulate_simple_trades(
        candidate_name="TEST_L",
        o=o,
        h=h,
        l=l,
        c=c,
        atr=atr,
        epochs=epochs,
        signals=sig_long,
        spec=_dummy_spec(),
        sl_atr=1.5,
        tp_atr=3.0,
        max_hold_bars=4,
        bar_seconds=14400,
        hard_intraday_flat=False,
        force_zero_swap=True,
    )
    assert len(trades_l) == 1
    tl = trades_l[0]
    assert tl.entry_bar == 1
    assert tl.entry_px == pytest.approx(100.0)
    assert tl.stop_px_initial == pytest.approx(98.5)
    assert tl.exit_px == pytest.approx(96.0)
    assert tl.close_reason == "SL_GAP"
    assert tl.gap_slip_r == pytest.approx(2.5 / 1.5, abs=1e-5)

    # Short signal at bar 0 -> enters at open[1] = 100.0, stop_px = 101.5.
    # Bar 2 gaps up to open[2] = 104.0 (> 101.5) -> must fill at 104.0.
    o_s = np.array([101.0, 100.0, 104.0, 103.0, 102.0, 101.0], dtype=float)
    h_s = np.array([101.5, 100.5, 104.5, 103.5, 102.5, 101.5], dtype=float)
    l_s = np.array([100.0, 99.5, 103.0, 102.0, 101.0, 100.0], dtype=float)
    c_s = np.array([100.5, 100.0, 103.5, 102.5, 101.5, 100.5], dtype=float)
    sig_short = np.array([-1, 0, 0, 0, 0, 0], dtype=int)

    trades_s = simulate_simple_trades(
        candidate_name="TEST_S",
        o=o_s,
        h=h_s,
        l=l_s,
        c=c_s,
        atr=atr,
        epochs=epochs,
        signals=sig_short,
        spec=_dummy_spec(),
        sl_atr=1.5,
        tp_atr=3.0,
        max_hold_bars=4,
        bar_seconds=14400,
        hard_intraday_flat=False,
        force_zero_swap=True,
    )
    assert len(trades_s) == 1
    ts = trades_s[0]
    assert ts.entry_bar == 1
    assert ts.exit_px == pytest.approx(104.0)
    assert ts.close_reason == "SL_GAP"
    assert ts.gap_slip_r == pytest.approx(2.5 / 1.5, abs=1e-5)


def test_bar_spread_stats_separates_zero_bars() -> None:
    """Zero-spread bars must NOT dilute positive-bar median/p90 or double-count."""
    s = pd.Series([0, 0, 10, 12, 14, 20, 100])
    stats = compute_bar_spread_stats(s)
    assert stats["n_bars"] == 7
    assert stats["n_positive"] == 5
    assert stats["n_zero"] == 2
    assert stats["median_pts"] == pytest.approx(14.0)
    assert stats["p90_pts"] == pytest.approx(68.0)


def test_convert_fundingpips_server_to_utc_handles_ny7_and_ny8() -> None:
    """Weekly Monday-open detector shifts 2024 (Mon 01:00 -> NY+8h) vs 2026 (Mon 00:00 -> NY+7h)."""
    # 2024-01-08 Monday 01:00 raw (winter NY+8h = UTC+3) -> 2024-01-07 22:00 UTC
    # 2026-01-12 Monday 00:00 raw (winter NY+7h = UTC+2) -> 2026-01-11 22:00 UTC
    dt_2024 = pd.date_range("2024-01-08 01:00", periods=5, freq="1h", tz="UTC")
    dt_2026 = pd.date_range("2026-01-12 00:00", periods=5, freq="1h", tz="UTC")
    epoch_origin = pd.Timestamp("1970-01-01", tz=UTC)
    raw_epochs = np.concatenate(
        [
            ((dt_2024 - epoch_origin) // pd.Timedelta("1s")).to_numpy(dtype=np.int64),
            ((dt_2026 - epoch_origin) // pd.Timedelta("1s")).to_numpy(dtype=np.int64),
        ]
    )
    ts_utc, meta = convert_fundingpips_server_to_utc(raw_epochs, asset_class="fx")
    assert meta["shifted_plus1h_weeks"] == 1
    assert ts_utc.iloc[0].isoformat() == "2024-01-07T22:00:00+00:00"
    assert ts_utc.iloc[5].isoformat() == "2026-01-11T22:00:00+00:00"


def test_select_non_duplicate_prefers_simpler_rule_b_over_rule_a() -> None:
    """Rule A vs Rule B dedup must prefer Rule B (fewer free params), ignoring higher OOS meanR."""
    evaluated = {
        "GBPJPY__RULE_A_VOL_COMP_EXP_H4_TP3": {
            "symbol": "GBPJPY",
            "rule_id": "RULE_A_VOL_COMP_EXP_H4_TP3",
            "timeframe": "H4",
            "gate5_verdict": {"verdict": "GO_STRONG"},
            "gate1_oos_wfa": {
                "oos_2024_2026": {"mean_net_r": 0.99}
            },  # artificially huge!
        },
        "GBPJPY__RULE_B_VOL_COMP_EXP_H4_NOTP": {
            "symbol": "GBPJPY",
            "rule_id": "RULE_B_VOL_COMP_EXP_H4_NOTP",
            "timeframe": "H4",
            "gate5_verdict": {"verdict": "GO_STRONG"},
            "gate1_oos_wfa": {"oos_2024_2026": {"mean_net_r": 0.12}},
        },
        "GBPJPY__RULE_C_VOL_COMP_EXP_H1_NOTP": {
            "symbol": "GBPJPY",
            "rule_id": "RULE_C_VOL_COMP_EXP_H1_NOTP",
            "timeframe": "H1",
            "gate5_verdict": {"verdict": "GO"},
            "gate1_oos_wfa": {"oos_2024_2026": {"mean_net_r": 0.10}},
        },
    }
    selected_s, dedup_s = select_non_duplicate_candidates(
        evaluated, allowed_verdicts=frozenset({"GO_STRONG"})
    )
    assert selected_s == ["GBPJPY__RULE_B_VOL_COMP_EXP_H4_NOTP"]
    assert len(dedup_s) == 1
    assert dedup_s[0]["kept"] == "GBPJPY__RULE_B_VOL_COMP_EXP_H4_NOTP"
    assert dedup_s[0]["dropped"] == ["GBPJPY__RULE_A_VOL_COMP_EXP_H4_TP3"]

    selected_all, _ = select_non_duplicate_candidates(
        evaluated, allowed_verdicts=frozenset({"GO_STRONG", "GO"})
    )
    assert set(selected_all) == {
        "GBPJPY__RULE_B_VOL_COMP_EXP_H4_NOTP",
        "GBPJPY__RULE_C_VOL_COMP_EXP_H1_NOTP",
    }


def test_is_inverse_vol_weights_strictly_ignores_oos_data() -> None:
    """Altering OOS (`>= 2024-01-01`) returns MUST NOT change inverse-vol weights."""
    dates = (
        pd.date_range("2020-01-01", "2026-12-01", freq="D")
        .strftime("%Y-%m-%d")
        .tolist()
    )
    rng = np.random.default_rng(7)
    s1 = rng.normal(0.0, 0.5, size=len(dates))
    s2 = rng.normal(0.0, 1.5, size=len(dates))

    w1, meta1 = compute_is_inverse_vol_weights(
        {"S1": s1.copy(), "S2": s2.copy()}, dates, avg_target_risk=0.0010
    )
    # Corrupt OOS massively
    oos_idx = np.array([d >= "2024-01-01" for d in dates])
    s1_mut, s2_mut = s1.copy(), s2.copy()
    s1_mut[oos_idx] = rng.normal(0.0, 50.0, size=int(oos_idx.sum()))
    s2_mut[oos_idx] = rng.normal(0.0, 0.001, size=int(oos_idx.sum()))

    w2, _ = compute_is_inverse_vol_weights(
        {"S1": s1_mut, "S2": s2_mut}, dates, avg_target_risk=0.0010
    )
    assert meta1["lookahead_free"] is True
    assert w1["S1"] == pytest.approx(w2["S1"], abs=1e-12)
    assert w1["S2"] == pytest.approx(w2["S2"], abs=1e-12)
    assert w1["S1"] > w1["S2"]  # lower IS vol -> higher weight
    assert (w1["S1"] + w1["S2"]) / 2.0 == pytest.approx(0.0010, abs=1e-12)


def test_ny_session_momentum_is_causal_and_single_signal_per_day() -> None:
    """NY momentum signal fires strictly at close of 10:00 ET bar and ignores future bars."""
    ts = pd.date_range(
        "2025-01-06 13:00", periods=8, freq="1h", tz="UTC"
    )  # 08:00..15:00 EST
    df = pd.DataFrame(
        {
            "ts_utc": ts,
            "open": [100.0, 100.0, 101.0, 102.0, 103.0, 104.0, 105.0, 106.0],
            "close": [100.0, 101.0, 102.5, 103.0, 104.0, 105.0, 106.0, 107.0],
        }
    )
    atr = np.full(len(df), 2.0, dtype=float)
    sig = build_ny_session_momentum_signals(df, atr, mom_threshold=0.75)
    # 09:00 EST = index 1 (14:00 UTC), 10:00 EST = index 2 (15:00 UTC); move = 102.5 - 100 = 2.5 > 1.5
    assert list(sig) == [0, 0, 1, 0, 0, 0, 0, 0]

    # Mutate future bar (index 3+) -> signal at index 2 must stay identical
    df_fut = df.copy()
    df_fut.loc[3:, "close"] = 9999.0
    sig_fut = build_ny_session_momentum_signals(df_fut, atr, mom_threshold=0.75)
    assert list(sig_fut) == list(sig)


def test_donchian_signals_strictly_shifted_no_self_inclusion() -> None:
    """`build_donchian_signals` must compare `close[i]` strictly against prior bars."""
    h = np.array([10.0] * 25 + [100.0], dtype=float)
    l = np.array([5.0] * 25 + [5.0], dtype=float)
    c = np.array([8.0] * 25 + [50.0], dtype=float)
    sig = build_donchian_signals(h, l, c, lookback_dc=16, warmup_bar=20)
    # Bar 25 closes at 50 > prior 16-bar high (10) even though its own high is 100
    assert sig[25] == 1
    assert np.all(sig[:25] == 0)


def test_verify_fundingpips_server_strict_fails_closed() -> None:
    """Any MT5 server other than `FundingPips-Trial` must fail closed immediately."""
    fake_exness = SimpleNamespace(
        account_info=lambda: SimpleNamespace(
            server="Exness-MT5Real7",
            company="Exness",
            currency="USD",
            trade_mode=2,
            balance=1000.0,
        ),
        last_error=lambda: (0, "ok"),
    )
    with pytest.raises(RuntimeError, match="FAIL_CLOSED"):
        _verify_fundingpips_server_strict(fake_exness)

    fake_fp = SimpleNamespace(
        account_info=lambda: SimpleNamespace(
            server="FundingPips-Trial",
            company="FundingPips Corp",
            currency="USD",
            trade_mode=0,
            balance=50000.0,
        ),
        last_error=lambda: (0, "ok"),
    )
    info = _verify_fundingpips_server_strict(fake_fp)
    assert info["server"] == "FundingPips-Trial"
