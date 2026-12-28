"""Unit tests for `scripts.research_eval_profile_mc`.

Covers:
1. IS-only `is_inverse_vol` parity & zero-lookahead invariance when OOS trades are mutated.
2. Probability conservation: `P(pass_max) + P(breach_daily) + P(breach_max_loss) + P(timeout) == 100.0%`.
3. Additive haircut anti-shrink-loss property (`r_degraded < r` for losses; `sum_after == 0.75 * sum_raw`).
4. `P1 -> P2` reset back to `$50,000` balance, static `$45,000` floor, and `max(day_open_bal, day_open_eq)` daily loss base at `17:00 America/New_York`.
5. `1-Step` no-weekend-hold variant strictly excludes `XAUUSD_H4`.
6. Fee EV & payback horizon (`1 / P(pass)` and effect of `refund_fee_on_payout`).
"""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pytest

from scripts.research_eval_profile_mc import (
    BASELINE_4_SLEEVES,
    PARITY_REF_018_PCT,
    THREE_SLEEVE_NO_WEEKEND,
    DailySeries,
    EvalRules,
    apply_additive_haircut,
    apply_cost_stress,
    build_daily_joint_series,
    compute_fee_and_payback,
    compute_is_inverse_vol_multipliers,
    drop_phantom_weekend_bars,
    run_rolling_monthly_starts,
    run_unified_eval_mc,
)
from scripts.research_floating_dd_and_throttle import (
    MTMTrade,
    _load_simple_csv_trades,  # pyright: ignore[reportPrivateUsage]
    _recover_xauusd_anchor_trades,  # pyright: ignore[reportPrivateUsage]
)


def _make_trade(
    trade_id: str,
    sleeve: str,
    entry_iso: str,
    exit_iso: str,
    net_r: float,
    *,
    entry_fee_r: float = 0.02,
    direction: int = 1,
    entry_px: float = 100.0,
    exit_px: float = 101.0,
    sl_dist: float = 1.0,
    close_reason: str = "TP",
) -> MTMTrade:
    ep_in = int(datetime.fromisoformat(entry_iso).replace(tzinfo=UTC).timestamp())
    ep_out = int(datetime.fromisoformat(exit_iso).replace(tzinfo=UTC).timestamp())
    return MTMTrade(
        trade_id=trade_id,
        sleeve=sleeve,
        symbol="USDJPY",
        tf_sec=3600,
        entry_epoch=ep_in,
        exit_epoch=ep_out,
        direction=direction,
        entry_px=entry_px,
        exit_px=exit_px,
        sl_dist=sl_dist,
        close_reason=close_reason,
        entry_fee_r=entry_fee_r,
        swap_total_r=0.0,
        swap_units_total=0,
        triple_py_dow=2,
        raw_r=net_r + entry_fee_r,
        net_r=net_r,
    )


def _make_constant_series(
    n_days: int,
    *,
    realized_r: np.ndarray | None = None,
    adverse_basis_r: np.ndarray | None = None,
    trough_vs_start_bal_r: np.ndarray | None = None,
    peak_close_vs_start_bal_r: np.ndarray | None = None,
    open_unreal_pos_r: np.ndarray | None = None,
    opened_trades: np.ndarray | None = None,
    td_per_mo: float = 21.5,
) -> DailySeries:
    day_keys = np.array([20200101 + i for i in range(n_days)], dtype=np.int32)
    z = np.zeros(n_days, dtype=np.float64)
    return DailySeries(
        day_keys=day_keys,
        realized_r=realized_r if realized_r is not None else z.copy(),
        adverse_basis_r=adverse_basis_r if adverse_basis_r is not None else z.copy(),
        floating_adverse_gap_r=z.copy(),
        trough_vs_start_bal_r=trough_vs_start_bal_r
        if trough_vs_start_bal_r is not None
        else z.copy(),
        peak_close_vs_start_bal_r=peak_close_vs_start_bal_r
        if peak_close_vs_start_bal_r is not None
        else z.copy(),
        open_unreal_pos_r=open_unreal_pos_r
        if open_unreal_pos_r is not None
        else z.copy(),
        opened_trades=opened_trades
        if opened_trades is not None
        else np.ones(n_days, dtype=np.int32),
        closed_trades=np.ones(n_days, dtype=np.int32),
        span_months=n_days / td_per_mo,
        trading_days_per_month=td_per_mo,
    )


def test_is_inverse_vol_zero_lookahead_and_parity() -> None:
    """IS weights must match `42095fb` at avg=0.18% and remain invariant to OOS mutation."""
    from pathlib import Path

    anchor_csv = (
        Path(__file__).resolve().parent.parent
        / "data"
        / "research_falsify_eda_top3"
        / "xauusd_h4_anchor_gap_adjusted_trades.csv"
    )
    if not anchor_csv.is_file():
        pytest.skip(f"gitignored research trade CSV missing in CI: {anchor_csv.name}")
    all_trades: list[MTMTrade] = []
    xau_trs, _ = _recover_xauusd_anchor_trades()
    all_trades.extend(xau_trs)
    for s in THREE_SLEEVE_NO_WEEKEND:
        trs, _ = _load_simple_csv_trades(s)
        all_trades.extend(trs)

    mult_base, meta_base = compute_is_inverse_vol_multipliers(
        all_trades, BASELINE_4_SLEEVES
    )
    for s in BASELINE_4_SLEEVES:
        assert meta_base["parity_018_pct"][s] == pytest.approx(
            PARITY_REF_018_PCT[s], abs=0.0005
        )
    assert meta_base["is_calendar_days"] == 1461

    # Wildly mutate all OOS (>= 2024-01-01) trades; IS weights must be bit-identical
    oos_cutoff = int(datetime(2024, 1, 1, 0, 0, tzinfo=UTC).timestamp())
    mutated: list[MTMTrade] = []
    for t in all_trades:
        if t.exit_epoch >= oos_cutoff:
            mutated.append(
                _make_trade(
                    t.trade_id,
                    t.sleeve,
                    "2025-05-01T00:00:00",
                    "2025-05-02T00:00:00",
                    net_r=99.0
                    if t.sleeve == "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8"
                    else -50.0,
                )
            )
        else:
            mutated.append(t)

    mult_mut, _ = compute_is_inverse_vol_multipliers(mutated, BASELINE_4_SLEEVES)
    for s in BASELINE_4_SLEEVES:
        assert mult_mut[s] == pytest.approx(mult_base[s], abs=1e-12)


def test_probability_conservation_2step_and_1step() -> None:
    """Every MC run must satisfy pass + breach_daily + breach_max_loss + timeout == 100%."""
    rng = np.random.default_rng(7)
    n = 300
    real_r = rng.normal(loc=0.08, scale=1.2, size=n)
    adv_b = np.maximum(0.0, -real_r) + rng.uniform(0.0, 2.5, size=n)
    trough = np.maximum(0.0, -real_r) + rng.uniform(0.0, 1.5, size=n)
    peak_c = np.maximum(0.0, real_r) + rng.uniform(0.0, 1.0, size=n)
    ds = _make_constant_series(
        n,
        realized_r=real_r,
        adverse_basis_r=adv_b,
        trough_vs_start_bal_r=trough,
        peak_close_vs_start_bal_r=peak_c,
    )

    for mode, trailing in (("2step", False), ("1step", False), ("1step", True)):
        rules = EvalRules(
            initial_equity_usd=50_000.0,
            mode=mode,
            p1_target_pct=8.0 if mode == "2step" else 10.0,
            p2_target_pct=5.0 if mode == "2step" else 0.0,
            daily_loss_limit_pct=5.0 if mode == "2step" else 4.0,
            max_loss_limit_pct=10.0 if mode == "2step" else 6.0,
            trailing_max_loss=trailing,
            min_trading_days=3,
            max_months=24,
            sizing_basis="static",
        )
        res = run_unified_eval_mc(
            ds, avg_risk_pct=1.0, rules=rules, n_paths=1000, block_days=5, seed=42
        )
        total = (
            res["p_pass_max_pct"]
            + res["p_breach_daily_pct"]
            + res["p_breach_max_loss_pct"]
            + res["p_timeout_pct"]
        )
        assert total == pytest.approx(100.0, abs=0.03)
        assert res["prob_sum_pct"] == pytest.approx(100.0, abs=1e-5)


def test_additive_haircut_worsens_losses_and_retains_75pct() -> None:
    """Additive haircut must hurt losing trades (`r_degraded < r`) and keep 75% of positive sum."""
    trades = [
        _make_trade("t1", "S_POS", "2022-01-03T08:00:00", "2022-01-03T12:00:00", 2.0),
        _make_trade("t2", "S_POS", "2022-01-04T08:00:00", "2022-01-04T12:00:00", -1.0),
        _make_trade("t3", "S_POS", "2022-01-05T08:00:00", "2022-01-05T12:00:00", 1.0),
        _make_trade("t4", "S_NEG", "2022-01-06T08:00:00", "2022-01-06T12:00:00", -1.0),
    ]
    degraded, meta = apply_additive_haircut(trades, haircut_frac=0.25)

    # S_POS raw sum = 2.0, mean = 2/3, drag = 0.25 * 2/3 = 1/6
    pos_raw = [t.net_r for t in trades if t.sleeve == "S_POS"]
    pos_deg = [t.net_r for t in degraded if t.sleeve == "S_POS"]
    assert sum(pos_deg) == pytest.approx(0.75 * sum(pos_raw), abs=1e-9)
    # Specifically the losing trade (-1.0) must become STRICTLY WORSE (-1.1667 < -1.0)
    assert pos_deg[1] < pos_raw[1]
    assert degraded[1].entry_fee_r > trades[1].entry_fee_r
    # Negative-mean sleeve receives zero negative drag (never improved!)
    assert degraded[3].net_r == pytest.approx(trades[3].net_r, abs=1e-12)
    assert meta["anti_shrink_loss"] is True

    # Cost stress 1.5x adds strictly +0.5 * entry_fee_r
    stressed, _ = apply_cost_stress(trades, fee_multiplier=1.5)
    assert stressed[1].net_r == pytest.approx(
        trades[1].net_r - 0.5 * trades[1].entry_fee_r
    )


def test_p1_to_p2_reset_and_1700_et_daily_basis() -> None:
    """Verify P1->P2 resets balance to $50k, floor to $45k, and 17:00 ET uses max(bal, open_eq)."""
    # Part A: Build H1 bars crossing 17:00 America/New_York (22:00 UTC in EST, January)
    # Day 1 (2022-01-04 NY): trade opens 2022-01-04 18:00 UTC, ends bar 21:00 UTC with +2R unrealized close
    # Day 2 (2022-01-05 NY): starts 2022-01-04 22:00 UTC (17:00 EST); drops to 0R intrabar -> adverse vs max(bal, open_eq) = 2R
    t_start = int(datetime(2022, 1, 4, 18, 0, tzinfo=UTC).timestamp())
    timeline = np.array([t_start + 3600 * k for k in range(6)], dtype=np.int64)
    # Prices: entry 100.0, sl_dist 1.0, LONG.
    # Bars 0..3 (18..21 UTC = Day 1): close reaches 102.0 (+2R unrealized!)
    # Bar 4 (22:00 UTC = Day 2 open after 17:00 EST reset): low drops to 100.0 (0R) then closes 101.0 (+1R)
    # Bar 5 (23:00 UTC = Day 2 exit): exit_px = 101.0 (+1R net)
    hi = np.array([101.0, 101.5, 102.0, 102.2, 102.0, 101.5], dtype=float)
    lo = np.array([99.8, 100.2, 100.8, 101.5, 100.0, 100.8], dtype=float)
    cl = np.array([100.5, 101.0, 101.8, 102.0, 101.0, 101.0], dtype=float)
    tr = _make_trade(
        "reset_test",
        "S1",
        "2022-01-04T18:00:00",
        "2022-01-04T23:00:00",
        net_r=1.0,
        entry_fee_r=0.0,
        entry_px=100.0,
        exit_px=101.0,
        sl_dist=1.0,
        close_reason="TIME_STOP",
    )
    ds = build_daily_joint_series(
        trades=[tr],
        timeline=timeline,
        price_map={"USDJPY": (hi, lo, cl)},
        rel_weights={"S1": 1.0},
    )
    assert len(ds.day_keys) == 2
    assert ds.day_keys[0] == 20220104
    assert ds.day_keys[1] == 20220105
    # On Day 2, open_unreal_pos_r must reflect carried +2.0R from 21:00 UTC close
    assert ds.open_unreal_pos_r[1] == pytest.approx(2.0, abs=1e-9)
    # Adverse excursion vs max(bal, open_eq) = +2.0R - 0.0R = 2.0R
    assert ds.adverse_basis_r[1] == pytest.approx(2.0, abs=1e-9)
    # Trough vs start balance (0.0R) = 0.0R (never dipped below balance!)
    assert ds.trough_vs_start_bal_r[1] == pytest.approx(0.0, abs=1e-9)

    # Part B: Verify P1 -> P2 reset in state machine
    # Day 0..2: +3R each day (+9R total => P1 +8% passed on day 2 at 1% risk = +9%)
    # After reset, balance is back to $50,000 (NOT $54,500) and floor is $45,000.
    # Day 3: +1R (+1%), Day 4: +1R (+1%), Day 5: +3R (+3% -> cumulative P2 = +5%, min_days=3 => PASS on day 5!)
    # If P1 balance had NOT reset, P2 would have passed early (already above $52.5k on day 3).
    real_seq = np.array([3.0, 3.0, 3.0, 1.0, 1.0, 3.0, 0.0, 0.0], dtype=float)
    ds_reset = _make_constant_series(8, realized_r=real_seq, td_per_mo=8.0)
    rules = EvalRules(
        initial_equity_usd=50_000.0,
        mode="2step",
        p1_target_pct=8.0,
        p2_target_pct=5.0,
        daily_loss_limit_pct=5.0,
        max_loss_limit_pct=10.0,
        trailing_max_loss=False,
        min_trading_days=3,
        max_months=1,
        sizing_basis="static",
    )
    roll = run_rolling_monthly_starts(ds_reset, avg_risk_pct=1.0, rules=rules)
    w0 = roll["windows"][0]
    assert w0["outcome"] == "PASSED"
    # Day index 2 -> P1 elapsed = 3 days; Day index 5 -> total elapsed = 6 days
    assert w0["p1_months"] == pytest.approx(3.0 / 8.0, abs=0.02)
    assert w0["months_elapsed"] == pytest.approx(6.0 / 8.0, abs=0.02)


def test_one_step_no_weekend_excludes_xauusd_h4() -> None:
    """3-Sleeve variant without weekend hold must strictly exclude XAUUSD_H4."""
    assert "XAUUSD_H4" not in THREE_SLEEVE_NO_WEEKEND
    assert set(THREE_SLEEVE_NO_WEEKEND) == {
        "USDJPY_H4_VOL_COMP_EXP",
        "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD",
        "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8",
    }
    assert len(BASELINE_4_SLEEVES) == 4


def test_fee_ev_and_payback_with_refund() -> None:
    """Verify `1 / P(pass)` expected fee and refund-on-first-payout subtraction."""
    res = compute_fee_and_payback(
        fee_usd=300.0,
        expected_attempts=1.0 / 0.80,  # 1.25 attempts
        refund_fee_on_payout=True,
        master_monthly_net_usd=150.0,
    )
    assert res["expected_attempts"] == pytest.approx(1.25, abs=1e-6)
    assert res["expected_fee_no_refund_usd"] == pytest.approx(375.0, abs=1e-6)
    assert res["expected_fee_with_refund_usd"] == pytest.approx(75.0, abs=1e-6)
    assert res["expected_fee_active_usd"] == pytest.approx(75.0, abs=1e-6)
    assert res["payback_months_no_refund"] == pytest.approx(2.5, abs=1e-6)
    assert res["payback_months_with_refund"] == pytest.approx(0.5, abs=1e-6)


def test_drop_phantom_weekend_bars_keeps_mon_fri_only() -> None:
    """Sat/Sun NY-day bars from pre-2022-09 H4->H1 expansion must be removed cleanly."""
    # 2022-09-02 20:00 UTC (Fri 16:00 EDT = Fri NY day)
    # 2022-09-02 22:00 UTC (Fri 18:00 EDT = Sat NY day — phantom)
    # 2022-09-04 20:00 UTC (Sun 16:00 EDT = Sun NY day — phantom)
    # 2022-09-04 21:00 UTC (Sun 17:00 EDT = Mon NY day — real open)
    eps = np.array(
        [
            int(datetime(2022, 9, 2, 20, 0, tzinfo=UTC).timestamp()),
            int(datetime(2022, 9, 2, 22, 0, tzinfo=UTC).timestamp()),
            int(datetime(2022, 9, 4, 20, 0, tzinfo=UTC).timestamp()),
            int(datetime(2022, 9, 4, 21, 0, tzinfo=UTC).timestamp()),
        ],
        dtype=np.int64,
    )
    arr = np.array([1.0, 2.0, 3.0, 4.0], dtype=float)
    tl_clean, pm_clean, dropped = drop_phantom_weekend_bars(
        eps, {"XAUUSD": (arr, arr, arr)}
    )
    assert dropped == 2
    assert list(tl_clean) == [int(eps[0]), int(eps[3])]
    assert list(pm_clean["XAUUSD"][0]) == [1.0, 4.0]
