# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportAttributeAccessIssue=false, reportArgumentType=false
"""Unit tests for NDX100 NY Opening Range Failed Auction (M15) research runner."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from scripts.research_intraday_m15_common import (
    CostMultipliers,
    M15Dataset,
    StandardSymbolSpec,
    TradeRecord,
    build_lab_report_payload,
    compute_rt_costs,
    compute_trade_metrics,
    compute_wilder_atr,
    simulate_intraday_trade,
)
from scripts.research_ny_or_failed_auction_m15 import (
    NyOrParams,
    compute_causal_h1_er,
    load_ndx100_fundingpips_spec,
    ny_or_hard_flat_utc_ns,
    simulate_ny_or_failed_auction,
)


def _make_ndx_spec(
    *, med_spread_pts: float = 100.0, slip_bps: float = 0.18
) -> StandardSymbolSpec:
    return StandardSymbolSpec(
        symbol="NDX100",
        digits=2,
        point=0.01,
        pip_size=1.0,
        contract_size=20.0,
        commission_usd_per_lot_rt=0.0,
        probe_median_spread_pts=med_spread_pts,
        probe_p90_spread_pts=265.0,
        slippage_bps_baseline=slip_bps,
        slippage_source="TEST",
        ref_price=20000.0,
        tick_value_warning=None,
    )


def _make_ds_from_ny(
    start_ny: str,
    opens: list[float],
    highs: list[float],
    lows: list[float],
    closes: list[float],
    *,
    spread_pts: list[float] | None = None,
    tv: list[float] | None = None,
    atr_override: float | None = None,
) -> M15Dataset:
    n = len(closes)
    ts_ny = pd.date_range(start_ny, periods=n, freq="15min", tz="America/New_York")
    ts_utc = ts_ny.tz_convert("UTC")
    o = np.array(opens, dtype=np.float64)
    h = np.array(highs, dtype=np.float64)
    lo = np.array(lows, dtype=np.float64)
    c = np.array(closes, dtype=np.float64)
    sp = np.array(
        spread_pts if spread_pts is not None else [100.0] * n, dtype=np.float64
    )
    tvol = np.array(tv if tv is not None else [1000.0] * n, dtype=np.float64)
    atr = (
        np.full(n, atr_override, dtype=np.float64)
        if atr_override is not None
        else compute_wilder_atr(h, lo, c, 14)
    )
    return M15Dataset(
        symbol="NDX100",
        source_path="synthetic_unit_test",
        ts_ns=ts_utc.as_unit("ns").asi8.astype(np.int64),
        ts_utc=ts_utc,
        open=o,
        high=h,
        low=lo,
        close=c,
        tick_volume=tvol,
        spread_pts=sp,
        atr14=atr,
        audit={"rows": n},
    )


def test_ndx100_ssot_spec_uses_zero_comm_and_index_pts() -> None:
    from pathlib import Path

    probe_json = (
        Path(__file__).resolve().parent.parent
        / "data"
        / "fundingpips_fx_candidates_probe.json"
    )
    if not probe_json.is_file():
        pytest.skip(f"gitignored probe JSON missing in CI: {probe_json.name}")
    spec = load_ndx100_fundingpips_spec()
    assert spec.symbol == "NDX100"
    assert spec.contract_size == 20.0
    assert spec.commission_usd_per_lot_rt == 0.0
    assert spec.probe_median_spread_pts == 100.0
    assert spec.pip_size == 1.0


def test_dst_and_friday_hard_flat_cutoff() -> None:
    # Summer (EDT = UTC-4):
    # Wed 2025-07-16 -> Mon-Thu cutoff 15:45 EDT == 19:45 UTC
    wed_sum = datetime.fromtimestamp(
        ny_or_hard_flat_utc_ns(datetime(2025, 7, 16, 14, 0, tzinfo=UTC)) / 1e9, tz=UTC
    )
    assert (wed_sum.hour, wed_sum.minute) == (19, 45)
    # Fri 2025-07-18 -> Friday cutoff 15:30 EDT == 19:30 UTC
    fri_sum = datetime.fromtimestamp(
        ny_or_hard_flat_utc_ns(datetime(2025, 7, 18, 14, 0, tzinfo=UTC)) / 1e9, tz=UTC
    )
    assert (fri_sum.hour, fri_sum.minute) == (19, 30)

    # Winter (EST = UTC-5):
    # Wed 2025-01-15 -> Mon-Thu cutoff 15:45 EST == 20:45 UTC
    wed_win = datetime.fromtimestamp(
        ny_or_hard_flat_utc_ns(datetime(2025, 1, 15, 15, 0, tzinfo=UTC)) / 1e9, tz=UTC
    )
    assert (wed_win.hour, wed_win.minute) == (20, 45)
    # Fri 2025-01-17 -> Friday cutoff 15:30 EST == 20:30 UTC
    fri_win = datetime.fromtimestamp(
        ny_or_hard_flat_utc_ns(datetime(2025, 1, 17, 15, 0, tzinfo=UTC)) / 1e9, tz=UTC
    )
    assert (fri_win.hour, fri_win.minute) == (20, 30)


def test_causal_h1_er_no_lookahead() -> None:
    # 5 hours of M15 bars (20 bars: 00:00..04:45 UTC).
    ts = pd.date_range("2025-01-15T00:00:00Z", periods=20, freq="15min", tz="UTC")
    # Hours 0,1,2,3 have closes 100, 110, 100, 110 (choppy: ER_3 = |110-100|/(10+10+10) = 1/3).
    close = np.array(
        [100.0] * 4
        + [110.0] * 4
        + [100.0] * 4
        + [110.0] * 4
        + [200.0, 200.0, 200.0, 999.0],
        dtype=np.float64,
    )
    er = compute_causal_h1_er(ts, close, period=3)
    # At 03:45 bar (closes 04:00 UTC), H1 bar [03:00,04:00) just closed -> ER_3 = 10/30 = 0.3333.
    assert er[15] == pytest.approx(1.0 / 3.0, abs=1e-4)
    # At 04:00, 04:15, 04:30 bars (close at 04:15, 04:30, 04:45), hour 4 H1 bar is NOT closed yet!
    # So huge jump to 200 / 999 inside hour 4 MUST NOT leak into bars 16, 17, 18.
    assert er[16] == pytest.approx(1.0 / 3.0, abs=1e-4)
    assert er[17] == pytest.approx(1.0 / 3.0, abs=1e-4)
    assert er[18] == pytest.approx(1.0 / 3.0, abs=1e-4)
    # At bar 19 (closes 05:00 UTC), hour 4 closes at 999 -> ER_3 jumps sharply above 0.8.
    assert er[19] > 0.8


def test_no_reentry_after_sl_on_second_sweep_same_day() -> None:
    spec = _make_ndx_spec(med_spread_pts=100.0, slip_bps=0.18)
    # Build bars from 09:30 NY to 12:00 NY (10 bars) on a Wednesday (EST).
    # OR [09:30, 10:00): bars 0, 1 -> OR_H = 20050, OR_L = 19950, OR_M = 20000.
    # Sweep #1 (bar 2, 10:00): spikes to 20060 (sweep >= 0.10*20 = 2), closes 20040 (< 20050).
    # Entry SHORT at bar 3 open = 20040, SL = 20060 + 0.15*20 = 20063 (risk = 23), TP = 20000 (reward = 40, RR > 1.30).
    # Bar 3 hits SL (high 20070).
    # Sweep #2 (bar 4, 10:30): spikes again to 20080, closes 20040 (< 20050) -> MUST NOT re-enter!
    opens = [
        20000.0,
        20020.0,
        20045.0,
        20040.0,
        20048.0,
        20038.0,
        20020.0,
        20010.0,
        20005.0,
        20000.0,
    ]
    highs = [
        20050.0,
        20048.0,
        20060.0,
        20070.0,
        20080.0,
        20045.0,
        20030.0,
        20015.0,
        20010.0,
        20005.0,
    ]
    lows = [
        19950.0,
        19960.0,
        20035.0,
        20035.0,
        20035.0,
        20020.0,
        20000.0,
        19995.0,
        19995.0,
        19990.0,
    ]
    closes = [
        20020.0,
        20045.0,
        20040.0,
        20065.0,
        20040.0,
        20025.0,
        20010.0,
        20005.0,
        20000.0,
        19995.0,
    ]

    ds = _make_ds_from_ny(
        "2025-01-15 09:30", opens, highs, lows, closes, atr_override=20.0
    )
    params = NyOrParams(tp_mode="OR_M", use_er_h1_filter=False, min_planned_rr=1.30)
    res = simulate_ny_or_failed_auction(ds, spec, params)
    assert len(res.trades) == 1
    assert res.trades[0].direction == "SHORT"
    assert res.trades[0].close_reason == "SL"
    # Entry bar 3 is 10:15 NY == 15:15 UTC (EST = UTC-5)
    assert res.trades[0].entry_ts == "2025-01-15T15:15:00Z"


def test_or_window_and_dst_entry_time_spring_summer() -> None:
    spec = _make_ndx_spec()
    # Same NY clock setup on Summer date (EDT = UTC-4): 09:30 NY = 13:30 UTC, entry bar 3 (10:15 NY) = 14:15 UTC.
    opens = [20000.0, 20020.0, 20045.0, 20040.0, 20010.0, 20000.0, 20000.0, 20000.0]
    highs = [20050.0, 20048.0, 20060.0, 20045.0, 20015.0, 20005.0, 20005.0, 20005.0]
    lows = [19950.0, 19960.0, 20035.0, 19995.0, 19990.0, 19990.0, 19990.0, 19990.0]
    closes = [20020.0, 20045.0, 20040.0, 20000.0, 19995.0, 19995.0, 19995.0, 19995.0]
    ds = _make_ds_from_ny(
        "2025-07-16 09:30", opens, highs, lows, closes, atr_override=20.0
    )
    params = NyOrParams(tp_mode="OR_M", use_er_h1_filter=False, min_planned_rr=1.30)
    res = simulate_ny_or_failed_auction(ds, spec, params)
    assert len(res.trades) == 1
    assert res.trades[0].entry_ts == "2025-07-16T14:15:00Z"
    assert res.trades[0].close_reason == "TP"


def test_realized_payoff_ratio_distinct_from_mean_net_r() -> None:
    def _tr(seq: int, net_r: float) -> TradeRecord:
        return TradeRecord(
            trade_id=f"T{seq}",
            strategy_id="S",
            strategy_version="1.0",
            symbol="NDX100",
            timeframe="M15",
            direction="LONG",
            session_id="NY",
            entry_ts=f"2025-01-{10 + seq:02d}T15:00:00Z",
            exit_ts=f"2025-01-{10 + seq:02d}T16:00:00Z",
            hold_minutes=60,
            sl_price=19980.0,
            tp_price=20040.0,
            sl_pips=20.0,
            tp_pips=40.0,
            realized_pips=net_r * 20.0,
            planned_rr=2.0,
            realized_rr=net_r,
            spread_bps=0.36,
            comm_bps=0.0,
            slippage_bps=0.18,
            swap_r=0.0,
            gross_r=net_r + 0.05,
            net_r=net_r,
            cost_to_sl_pct=5.0,
            mae_r=-0.5,
            mfe_r=1.5,
            close_reason="TP" if net_r > 0 else "SL",
        )

    trades = [_tr(1, 2.0), _tr(2, 1.6), _tr(3, -1.0), _tr(4, -1.0)]
    m = compute_trade_metrics(trades)
    assert m["avg_win_r"] == pytest.approx(1.8, abs=1e-4)
    assert m["avg_loss_r"] == pytest.approx(-1.0, abs=1e-4)
    assert m["realized_payoff_ratio"] == pytest.approx(1.8, abs=1e-3)
    assert m["mean_net_r"] == pytest.approx(0.4, abs=1e-4)
    assert m["realized_payoff_ratio"] != m["mean_net_r"]

    payload = build_lab_report_payload(
        strategy_id="S",
        symbol="NDX100",
        verdict="WARNING",
        oos_metrics=m,
        wfa_primary={"wfe_expectancy_median": None, "wfe_sharpe_median": None},
        mc_block={},
        cost_sensitivity={},
        honesty_flags=[],
        meta={},
        extra={},
    )
    pf_blk = payload["metrics"]["portfolio"]
    assert pf_blk["realized_rr"] == pytest.approx(1.8, abs=1e-3)
    assert pf_blk["realized_payoff_ratio"] == pytest.approx(1.8, abs=1e-3)
    assert pf_blk["mean_r"] == pytest.approx(0.4, abs=1e-4)
    assert pf_blk["realized_rr"] != pf_blk["mean_r"]


def test_sl_first_and_be_includes_rt_cost_for_ndx100() -> None:
    spec = _make_ndx_spec(med_spread_pts=100.0, slip_bps=0.18)
    _, _, _, cost_px = compute_rt_costs(20000.0, 100.0, spec, CostMultipliers())
    # Bar 0 hits BOTH SL (19980) and TP (20040) -> SL MUST win.
    ds1 = _make_ds_from_ny(
        "2025-01-15 10:15",
        opens=[20000.0, 20000.0],
        highs=[20050.0, 20005.0],
        lows=[19970.0, 19995.0],
        closes=[20010.0, 20000.0],
        atr_override=20.0,
    )
    flat_ns = ny_or_hard_flat_utc_ns(datetime(2025, 1, 15, 15, 15, tzinfo=UTC))
    rec1, _, rej1 = simulate_intraday_trade(
        ds=ds1,
        spec=spec,
        mults=CostMultipliers(),
        strategy_id="TEST",
        strategy_version="1.0",
        session_id="NY",
        trade_seq=1,
        entry_idx=0,
        direction="LONG",
        sl_price=19980.0,
        tp_price=20040.0,
        hard_flat_utc_ns=flat_ns,
    )
    assert rej1 is None and rec1 is not None
    assert rec1.close_reason == "SL"

    # BE test: bar 0 closes at 20025 (+1.25R -> arms BE at entry + cost_px), bar 1 pulls back below BE stop.
    ds2 = _make_ds_from_ny(
        "2025-01-15 10:15",
        opens=[20000.0, 20025.0, 20000.0],
        highs=[20028.0, 20026.0, 20005.0],
        lows=[19995.0, 19999.0, 19995.0],
        closes=[20025.0, 20000.0, 20000.0],
        atr_override=20.0,
    )
    rec2, _, rej2 = simulate_intraday_trade(
        ds=ds2,
        spec=spec,
        mults=CostMultipliers(),
        strategy_id="TEST",
        strategy_version="1.0",
        session_id="NY",
        trade_seq=2,
        entry_idx=0,
        direction="LONG",
        sl_price=19980.0,
        tp_price=20050.0,
        hard_flat_utc_ns=flat_ns,
    )
    assert rej2 is None and rec2 is not None
    assert rec2.close_reason == "BE"
    assert cost_px > 0.0
    assert rec2.net_r == pytest.approx(0.0, abs=1e-3)
