# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false
"""Unit tests for Tahap 1-3 floating DD, throttling, CSMOM, and TOTM research scripts."""

from __future__ import annotations

from datetime import UTC, date, datetime

import numpy as np
import pandas as pd
import pytest

from scripts.research_edge_classes_xsmom_totm import (
    build_totm_windows,
    compute_csmom_scores_causal,
    compute_daily_atr_causal,
    count_totm_swap_nights,
    round_lot_floor,
)
from scripts.research_floating_dd_and_throttle import (
    MTMTrade,
    filter_watchdog_symbol_conflicts,
    ny_trading_day_key,
    simulate_h1_floating_mtm,
)


def _ep(y: int, m: int, d: int, hh: int = 0, mm: int = 0) -> int:
    return int(datetime(y, m, d, hh, mm, tzinfo=UTC).timestamp())


class TestNYTradingDayReset:
    def test_summer_edt_17_00_reset(self) -> None:
        # 2026-07-01 20:59 UTC == 16:59 EDT (still 20260701)
        assert ny_trading_day_key(_ep(2026, 7, 1, 20, 59)) == 20260701
        # 2026-07-01 21:00 UTC == 17:00 EDT (rolls to 20260702)
        assert ny_trading_day_key(_ep(2026, 7, 1, 21, 0)) == 20260702

    def test_winter_est_17_00_reset(self) -> None:
        # 2026-01-15 21:59 UTC == 16:59 EST (still 20260115)
        assert ny_trading_day_key(_ep(2026, 1, 15, 21, 59)) == 20260115
        # 2026-01-15 22:00 UTC == 17:00 EST (rolls to 20260116)
        assert ny_trading_day_key(_ep(2026, 1, 15, 22, 0)) == 20260116


class TestH1FloatingMTM:
    def test_long_and_short_worst_intrabar_and_balance_parity(self) -> None:
        t0 = _ep(2026, 1, 5, 0)
        timeline = np.array([t0 + i * 3600 for i in range(4)], dtype=np.int64)
        # Long entry 100, sl_dist 10. Bar 0: dip low=90 (-1R), close=95 (-0.5R).
        # Bar 1: close=110 (+1R), exits at bar 1 at 110 (+1R).
        h_a = np.array([102.0, 112.0, 110.0, 110.0])
        l_a = np.array([90.0, 99.0, 108.0, 108.0])
        c_a = np.array([95.0, 110.0, 110.0, 110.0])

        # Short entry 200, sl_dist 10. Bar 0: spike high=215 (-1.5R), close=205 (-0.5R).
        # Bar 1: exits at 195 (+0.5R).
        h_b = np.array([215.0, 202.0, 196.0, 196.0])
        l_b = np.array([199.0, 194.0, 194.0, 194.0])
        c_b = np.array([205.0, 195.0, 195.0, 195.0])

        trades = [
            MTMTrade(
                trade_id="L1",
                sleeve="S_L",
                symbol="A",
                tf_sec=3600,
                entry_epoch=int(timeline[0]),
                exit_epoch=int(timeline[1]),
                direction=1,
                entry_px=100.0,
                exit_px=110.0,
                sl_dist=10.0,
                close_reason="TIME_STOP",
                entry_fee_r=0.0,
                swap_total_r=0.0,
                swap_units_total=0,
                triple_py_dow=2,
                raw_r=1.0,
                net_r=1.0,
            ),
            MTMTrade(
                trade_id="S1",
                sleeve="S_S",
                symbol="B",
                tf_sec=3600,
                entry_epoch=int(timeline[0]),
                exit_epoch=int(timeline[1]),
                direction=-1,
                entry_px=200.0,
                exit_px=195.0,
                sl_dist=10.0,
                close_reason="TIME_STOP",
                entry_fee_r=0.0,
                swap_total_r=0.0,
                swap_units_total=0,
                triple_py_dow=2,
                raw_r=0.5,
                net_r=0.5,
            ),
        ]
        res = simulate_h1_floating_mtm(
            trades=trades,
            timeline=timeline,
            price_map={"A": (h_a, l_a, c_a), "B": (h_b, l_b, c_b)},
            risk_pct_map={"S_L": 1.0, "S_S": 1.0},  # $500 risk each on $50k
            initial_equity=50_000.0,
            compounding=False,
        )
        # Bar 0 close unrealized: (-0.5R - 0.5R) * $500 = -$500 -> -1.00% DD
        assert res["floating_close_h1"]["max_peak_to_trough_dd_pct"] == pytest.approx(
            1.00, abs=0.01
        )
        # Bar 0 worst intrabar unrealized: (-1.0R - 1.5R) * $500 = -$1,250 -> -2.50% DD
        assert res["floating_worst_intrabar_h1"][
            "max_peak_to_trough_dd_pct"
        ] == pytest.approx(2.50, abs=0.01)
        # Trade-close DD is 0% (both win)
        assert res["trade_close"]["max_peak_to_trough_dd_pct"] == 0.0
        # Final balance parity matches to machine precision: +1.5R * $500 = +$750
        assert res["final_balance_usd"] == pytest.approx(50_750.0, abs=1e-6)
        assert res["balance_parity_diff_usd"] == pytest.approx(0.0, abs=1e-8)

    def test_dd_throttle_is_strictly_causal_previous_bar(self) -> None:
        t0 = _ep(2026, 2, 2, 0)
        timeline = np.array([t0 + i * 3600 for i in range(4)], dtype=np.int64)
        # Trade 1 opens bar 0, dips to -4% on bar 0 close, closes bar 1 at -4%
        # Trade 2 opens bar 0 simultaneously -> MUST NOT be throttled (prev_dd == 0%)
        # Trade 3 opens bar 1 -> MUST be throttled to 0.5x (prev_dd from bar 0 == 4% >= 3%)
        h = np.array([100.0, 100.0, 100.0, 100.0])
        l = np.array([96.0, 96.0, 100.0, 100.0])
        c = np.array([96.0, 96.0, 100.0, 100.0])

        def _mk(tid: str, en: int, ex: int, nr: float) -> MTMTrade:
            return MTMTrade(
                trade_id=tid,
                sleeve="S",
                symbol="X",
                tf_sec=3600,
                entry_epoch=int(timeline[en]),
                exit_epoch=int(timeline[ex]),
                direction=1,
                entry_px=100.0,
                exit_px=100.0 + nr,
                sl_dist=1.0,
                close_reason="SL" if nr < 0 else "TP",
                entry_fee_r=0.0,
                swap_total_r=0.0,
                swap_units_total=0,
                triple_py_dow=2,
                raw_r=nr,
                net_r=nr,
            )

        trades = [_mk("T1", 0, 1, -4.0), _mk("T2", 0, 1, 0.0), _mk("T3", 1, 2, 2.0)]
        res = simulate_h1_floating_mtm(
            trades=trades,
            timeline=timeline,
            price_map={"X": (h, l, c)},
            risk_pct_map={"S": 1.0},  # 1% risk per 1R
            initial_equity=50_000.0,
            throttle_dd_on_pct=3.0,
            throttle_dd_off_pct=1.5,
            throttle_mult=0.5,
            throttle_basis="close",
            compounding=False,
        )
        # Only T3 (opening bar 1) should be throttled -> 1 of 3 trades
        assert res["trades_throttled"] == 1
        assert res["throttle_episodes"] == 1
        # Final PnL: T1 = -4% (-$2000), T2 = 0, T3 throttled 0.5x = +1% (+$500) -> $48,500
        assert res["final_balance_usd"] == pytest.approx(48_500.0, abs=1e-6)

    def test_watchdog_conflict_fcfs_vs_h4_priority(self) -> None:
        t0 = _ep(2026, 3, 2, 0)
        h1_a = MTMTrade(
            "H1_A",
            "USDJPY_H1",
            "USDJPY",
            3600,
            t0,
            t0 + 10800,
            1,
            150.0,
            151.0,
            0.5,
            "EOD",
            0.0,
            0.0,
            0,
            2,
            2.0,
            2.0,
        )
        h4_b = MTMTrade(
            "H4_B",
            "USDJPY_H4",
            "USDJPY",
            14400,
            t0 + 3600,
            t0 + 28800,
            1,
            150.2,
            151.0,
            0.5,
            "TP",
            0.0,
            0.0,
            0,
            2,
            1.6,
            1.6,
        )
        _, s_none = filter_watchdog_symbol_conflicts([h1_a, h4_b], mode="none")
        assert s_none["overlap_entries_usdjpy_or_same_sym"] == 1
        assert s_none["usdjpy_h4_arrived_during_open_h1"] == 1

        k_fcfs, s_fcfs = filter_watchdog_symbol_conflicts([h1_a, h4_b], mode="fcfs")
        assert [t.trade_id for t in k_fcfs] == ["H1_A"]
        assert s_fcfs["skipped_total"] == 1

        k_pri, _ = filter_watchdog_symbol_conflicts([h1_a, h4_b], mode="h4_priority")
        assert [t.trade_id for t in k_pri] == ["H1_A", "H4_B"]


class TestCSMOMAndTOTM:
    def test_csmom_scores_zero_lookahead(self) -> None:
        dates = pd.date_range("2025-01-01", periods=50, freq="B").date
        base = pd.DataFrame(
            {
                "A": np.linspace(100.0, 150.0, 50),
                "B": np.linspace(100.0, 80.0, 50),
            },
            index=dates,
        )
        mutated = base.copy()
        # Shock row 35 and everything after it
        mutated.iloc[35:, 0] = 999.0
        mutated.iloc[35:, 1] = 1.0

        s1 = compute_csmom_scores_causal(base, lookback=10)
        s2 = compute_csmom_scores_causal(mutated, lookback=10)
        # Score at row 35 MUST depend only on rows <= 34 -> strictly identical
        pd.testing.assert_series_equal(s1.iloc[35], s2.iloc[35])
        # Row 36 SHOULD differ (it sees shocked row 35)
        assert not np.allclose(s1.iloc[36].to_numpy(), s2.iloc[36].to_numpy())

    def test_daily_atr_zero_lookahead(self) -> None:
        dates = pd.date_range("2025-01-01", periods=40, freq="B").date
        hi = pd.DataFrame({"X": np.full(40, 102.0)}, index=dates)
        lo = pd.DataFrame({"X": np.full(40, 98.0)}, index=dates)
        cl = pd.DataFrame({"X": np.full(40, 100.0)}, index=dates)

        hi_m, lo_m = hi.copy(), lo.copy()
        hi_m.iloc[25, 0] = 500.0
        lo_m.iloc[25, 0] = 1.0

        a1 = compute_daily_atr_causal(hi, lo, cl, period=10)
        a2 = compute_daily_atr_causal(hi_m, lo_m, cl, period=10)
        assert a1.iloc[25, 0] == pytest.approx(a2.iloc[25, 0], abs=1e-12)
        assert a2.iloc[26, 0] > a1.iloc[26, 0]

    def test_totm_window_detection_and_year_rollover(self) -> None:
        wins_s = build_totm_windows((2023, 12), (2024, 2), tail_days=1, head_days=3)
        # Dec 2023 last weekday = Fri 2023-12-29; 3rd weekday Jan 2024 = Wed 2024-01-03
        assert wins_s[0] == (date(2023, 12, 29), date(2024, 1, 3), "2024-01")
        # Feb 2024 leap year: last weekday Thu 2024-02-29; 3rd weekday Mar 2024 = Tue 2024-03-05
        assert wins_s[2] == (date(2024, 2, 29), date(2024, 3, 5), "2024-03")

        wins_c = build_totm_windows((2023, 12), (2023, 12), tail_days=4, head_days=3)
        # Last 4 weekdays Dec 2023: 26, 27, 28, 29 -> T-4 = Tue 2023-12-26
        assert wins_c[0] == (date(2023, 12, 26), date(2024, 1, 3), "2024-01")

    def test_totm_swap_counts_friday_triple_rollover(self) -> None:
        # Index triple day is Friday (python weekday=4)
        # Thu 2026-10-29 00:00 -> Wed 2026-11-04 22:00 UTC crosses Thu(1) + Fri(3) + Mon(1) + Tue(1) = 6 nights
        en = _ep(2026, 10, 29, 0)
        ex = _ep(2026, 11, 4, 22)
        assert count_totm_swap_nights(en, ex, triple_py_dow=4) == 6
        # Single Mon -> Tue rollover = 1 night
        assert (
            count_totm_swap_nights(
                _ep(2026, 11, 2, 0), _ep(2026, 11, 3, 0), triple_py_dow=4
            )
            == 1
        )

    def test_min_lot_rounding(self) -> None:
        assert round_lot_floor(0.0099) == 0.0
        assert round_lot_floor(0.01) == 0.01
        assert round_lot_floor(0.0299) == 0.02
        assert round_lot_floor(-0.5) == 0.0
