# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportAttributeAccessIssue=false, reportArgumentType=false
"""Unit tests for M15 intraday research engine parity, DST, embargo, and 2-Step MC."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from scripts.research_asian_sweep_m15 import (
    AsianSweepParams,
    precompute_asian_ranges,
    simulate_asian_sweep,
)
from scripts.research_intraday_m15_common import (
    CostMultipliers,
    M15Dataset,
    StandardSymbolSpec,
    TradeRecord,
    compute_rt_costs,
    compute_wilder_atr,
    load_fundingpips_standard_spec,
    london_time_utc_ns,
    ny_hard_flat_utc_ns,
    run_fundingpips_2step_mc,
    run_walk_forward,
    simulate_intraday_trade,
)
from scripts.research_vwap_reversion_m15 import (
    VwapParams,
    precompute_session_vwap,
    simulate_vwap_reversion,
)


def _make_eur_spec(
    *, med_spread_pts: float = 1.0, slip_bps: float = 0.2, comm_usd: float = 5.0
) -> StandardSymbolSpec:
    return StandardSymbolSpec(
        symbol="EURUSD",
        digits=5,
        point=0.00001,
        pip_size=0.0001,
        contract_size=100_000.0,
        commission_usd_per_lot_rt=comm_usd,
        probe_median_spread_pts=med_spread_pts,
        probe_p90_spread_pts=med_spread_pts + 2.0,
        slippage_bps_baseline=slip_bps,
        slippage_source="TEST",
        ref_price=1.10000,
        tick_value_warning=None,
    )


def _make_ds(
    start_iso: str,
    opens: list[float],
    highs: list[float],
    lows: list[float],
    closes: list[float],
    *,
    symbol: str = "EURUSD",
    spread_pts: list[float] | None = None,
    tv: list[float] | None = None,
) -> M15Dataset:
    n = len(closes)
    ts_idx = pd.date_range(start_iso, periods=n, freq="15min", tz="UTC")
    o = np.array(opens, dtype=np.float64)
    h = np.array(highs, dtype=np.float64)
    lo = np.array(lows, dtype=np.float64)
    c = np.array(closes, dtype=np.float64)
    sp = np.array(spread_pts if spread_pts is not None else [1.0] * n, dtype=np.float64)
    tvol = np.array(tv if tv is not None else [100.0] * n, dtype=np.float64)
    return M15Dataset(
        symbol=symbol,
        source_path="synthetic_unit_test",
        ts_ns=ts_idx.as_unit("ns").asi8.astype(np.int64),
        ts_utc=ts_idx,
        open=o,
        high=h,
        low=lo,
        close=c,
        tick_volume=tvol,
        spread_pts=sp,
        atr14=compute_wilder_atr(h, lo, c, 14),
        audit={"rows": n},
    )


def test_ssot_loader_uses_standard_5usd_rt() -> None:
    from pathlib import Path

    probe_json = (
        Path(__file__).resolve().parent.parent
        / "data"
        / "fundingpips_fx_candidates_probe.json"
    )
    if not probe_json.is_file():
        pytest.skip(f"gitignored probe JSON missing in CI: {probe_json.name}")
    xau = load_fundingpips_standard_spec("XAUUSD")
    eur = load_fundingpips_standard_spec("EURUSD")
    gbp = load_fundingpips_standard_spec("GBPUSD")
    assert xau.commission_usd_per_lot_rt == 5.0
    assert eur.commission_usd_per_lot_rt == 5.0
    assert gbp.commission_usd_per_lot_rt == 5.0
    assert xau.probe_median_spread_pts > 0.0
    with pytest.raises(KeyError):
        load_fundingpips_standard_spec("DOESNOTEXIST")


def test_dst_cutoffs_ny_and_london() -> None:
    # America/New_York: 16:30 EST (winter) == 21:30 UTC; 16:30 EDT (summer) == 20:30 UTC.
    win_ns = ny_hard_flat_utc_ns(datetime(2025, 1, 15, 12, 0, tzinfo=UTC))
    sum_ns = ny_hard_flat_utc_ns(datetime(2025, 7, 15, 12, 0, tzinfo=UTC))
    win_dt = datetime.fromtimestamp(win_ns / 1e9, tz=UTC)
    sum_dt = datetime.fromtimestamp(sum_ns / 1e9, tz=UTC)
    assert (win_dt.hour, win_dt.minute) == (21, 30)
    assert (sum_dt.hour, sum_dt.minute) == (20, 30)

    # Europe/London: 11:30 GMT (winter) == 11:30 UTC; 11:30 BST (summer) == 10:30 UTC.
    lon_win = datetime.fromtimestamp(
        london_time_utc_ns(date(2025, 1, 15), (11, 30)) / 1e9, tz=UTC
    )
    lon_sum = datetime.fromtimestamp(
        london_time_utc_ns(date(2025, 7, 15), (11, 30)) / 1e9, tz=UTC
    )
    assert (lon_win.hour, lon_win.minute) == (11, 30)
    assert (lon_sum.hour, lon_sum.minute) == (10, 30)


def test_intrabar_sl_first_pessimistic() -> None:
    spec = _make_eur_spec()
    # Entry at 1.10000, SL 1.09900 (-10 pips), TP 1.10200 (+20 pips).
    # Single entry bar touches BOTH 1.09850 (below SL) and 1.10250 (above TP) -> SL must win!
    ds = _make_ds(
        "2025-01-15T10:00:00Z",
        opens=[1.10000, 1.10000],
        highs=[1.10250, 1.10050],
        lows=[1.09850, 1.09950],
        closes=[1.10100, 1.10000],
    )
    flat_ns = ny_hard_flat_utc_ns(datetime(2025, 1, 15, 10, 0, tzinfo=UTC))
    rec, exit_idx, rej = simulate_intraday_trade(
        ds=ds,
        spec=spec,
        mults=CostMultipliers(),
        strategy_id="TEST",
        strategy_version="1.0",
        session_id="S1",
        trade_seq=1,
        entry_idx=0,
        direction="LONG",
        sl_price=1.09900,
        tp_price=1.10200,
        hard_flat_utc_ns=flat_ns,
        max_hold_bars=6,
        min_planned_rr=1.2,
    )
    assert rej is None and rec is not None and exit_idx == 0
    assert rec.entry_ts.startswith("2025-01-15T10:00:00Z")
    assert rec.close_reason == "SL"
    assert rec.gross_r == pytest.approx(-1.0, abs=1e-4)
    assert rec.net_r < -1.0


def test_be_includes_rt_cost_compensation() -> None:
    spec = _make_eur_spec(med_spread_pts=10.0, slip_bps=0.5, comm_usd=5.0)
    _, _, _, cost_px = compute_rt_costs(1.10000, 10.0, spec, CostMultipliers())
    # Bar 0: LONG entry 1.10000, SL 1.09700 (30 pips, cost_to_sl ~ 6.7%), TP 1.10600. Bar 0 closes at 1.10330 (+1.1R) -> arms BE.
    # Bar 1: pulls back to 1.09990 (below entry + cost_px) -> hits BE stop at entry + cost_px -> net_r ~ 0.0!
    ds = _make_ds(
        "2025-01-15T10:00:00Z",
        opens=[1.10000, 1.10330, 1.10000],
        highs=[1.10350, 1.10340, 1.10050],
        lows=[1.09950, 1.09990, 1.09950],
        closes=[1.10330, 1.10010, 1.10020],
        spread_pts=[10.0, 10.0, 10.0],
    )
    flat_ns = ny_hard_flat_utc_ns(datetime(2025, 1, 15, 10, 0, tzinfo=UTC))
    rec, exit_idx, rej = simulate_intraday_trade(
        ds=ds,
        spec=spec,
        mults=CostMultipliers(),
        strategy_id="TEST",
        strategy_version="1.0",
        session_id="S1",
        trade_seq=1,
        entry_idx=0,
        direction="LONG",
        sl_price=1.09700,
        tp_price=1.10600,
        hard_flat_utc_ns=flat_ns,
        max_hold_bars=6,
        be_trigger_r=1.0,
        min_planned_rr=1.2,
    )
    assert rej is None and rec is not None and exit_idx == 1
    assert rec.close_reason == "BE"
    assert rec.gross_r > 0.0  # Gross covers RT costs
    assert rec.gross_r == pytest.approx(cost_px / 0.00300, abs=1e-4)
    assert rec.net_r == pytest.approx(0.0, abs=1e-4)


def test_cost_to_sl_filter_rejects_above_10pct() -> None:
    spec = _make_eur_spec(med_spread_pts=20.0, slip_bps=2.0, comm_usd=10.0)
    # Tight SL of 2 pips (0.00020) against >2 pips spread+comm+slip -> >100% cost_to_sl -> REJECT!
    ds = _make_ds(
        "2025-01-15T10:00:00Z",
        opens=[1.10000, 1.10000],
        highs=[1.10010, 1.10010],
        lows=[1.09990, 1.09990],
        closes=[1.10005, 1.10005],
        spread_pts=[20.0, 20.0],
    )
    flat_ns = ny_hard_flat_utc_ns(datetime(2025, 1, 15, 10, 0, tzinfo=UTC))
    rec, _, rej = simulate_intraday_trade(
        ds=ds,
        spec=spec,
        mults=CostMultipliers(),
        strategy_id="TEST",
        strategy_version="1.0",
        session_id="S1",
        trade_seq=1,
        entry_idx=0,
        direction="LONG",
        sl_price=1.09980,
        tp_price=1.10060,
        hard_flat_utc_ns=flat_ns,
        max_cost_to_sl_pct=10.0,
        min_planned_rr=1.2,
    )
    assert rec is None
    assert rej == "COST_TO_SL_REJECT"


def test_anti_lookahead_closed_bar_vwap_and_asian() -> None:
    spec = _make_eur_spec()
    # Construct 60 M15 bars (15h) starting 00:00 UTC with an Asian range + spike reclaim.
    n = 60
    closes = [1.1000 + 0.0001 * np.sin(k / 2.0) for k in range(n)]
    opens = list(closes)
    highs = [c + 0.0003 for c in closes]
    lows = [c - 0.0003 for c in closes]
    # Perturb bar 32 (sweep bar) and bar 33 (confirm bar) in London exec window (08:00 & 08:15 UTC).
    highs[32] = 1.1025
    lows[32] = 1.0998
    closes[32] = 1.1000
    closes[33] = 1.0995
    highs[33] = 1.1005
    lows[33] = 1.0993
    opens[34] = 1.0995

    ds1 = _make_ds("2025-01-15T00:00:00Z", opens, highs, lows, closes)
    pre1 = precompute_asian_ranges(ds1)
    p_as = AsianSweepParams(use_tv_ratio_filter=False, min_planned_rr=1.0)
    r1 = simulate_asian_sweep(ds1, spec, pre1, p_as)

    # Mutate far-future bars (index >= 45) drastically; entry at index 34 must remain identical!
    o2, h2, l2, c2 = list(opens), list(highs), list(lows), list(closes)
    for k in range(45, n):
        o2[k] = 1.2500
        h2[k] = 1.2600
        l2[k] = 1.2400
        c2[k] = 1.2550
    ds2 = _make_ds("2025-01-15T00:00:00Z", o2, h2, l2, c2)
    pre2 = precompute_asian_ranges(ds2)
    r2 = simulate_asian_sweep(ds2, spec, pre2, p_as)
    assert [t.entry_ts for t in r1.trades] == [t.entry_ts for t in r2.trades]
    assert [t.net_r for t in r1.trades] == [t.net_r for t in r2.trades]

    # Also verify VWAP precompute is strictly causal (future shock doesn't alter past Z-score).
    pv1 = precompute_session_vwap(ds1)
    pv2 = precompute_session_vwap(ds2)
    np.testing.assert_allclose(
        pv1.z_score[:45], pv2.z_score[:45], rtol=0.0, atol=1e-12, equal_nan=True
    )
    # Smoke call simulate_vwap_reversion with altered future yields same early trades.
    vp = VwapParams(use_er_filter=False, use_slope_filter=False)
    vr1 = simulate_vwap_reversion(ds1, spec, pv1, vp)
    vr2 = simulate_vwap_reversion(ds2, spec, pv2, vp)
    early1 = [t for t in vr1.trades if t.exit_ts < "2025-01-15T11:00:00Z"]
    early2 = [t for t in vr2.trades if t.exit_ts < "2025-01-15T11:00:00Z"]
    assert early1 == early2


def test_wfa_embargo_purges_boundary_trade() -> None:
    def _tr(tid: str, en: str, ex: str, r: float) -> TradeRecord:
        return TradeRecord(
            trade_id=tid,
            strategy_id="T",
            strategy_version="1",
            symbol="EURUSD",
            timeframe="M15",
            direction="LONG",
            session_id="S",
            entry_ts=en,
            exit_ts=ex,
            hold_minutes=60,
            sl_price=1.09,
            tp_price=1.11,
            sl_pips=10.0,
            tp_pips=20.0,
            realized_pips=10.0,
            planned_rr=2.0,
            realized_rr=r,
            spread_bps=0.1,
            comm_bps=0.5,
            slippage_bps=0.2,
            swap_r=0.0,
            gross_r=r,
            net_r=r,
            cost_to_sl_pct=5.0,
            mae_r=-0.2,
            mfe_r=1.2,
            close_reason="TP",
        )

    start = datetime(2023, 1, 1, tzinfo=UTC)
    end = datetime(2025, 1, 1, tzinfo=UTC)
    # IS ends 2024-07-01 (18m). Embargo = 24h -> IS cutoff is 2024-06-30 00:00Z.
    trades = [
        _tr("keep", "2024-06-20T10:00:00Z", "2024-06-20T11:00:00Z", 1.0),
        _tr(
            "purge", "2024-06-30T10:00:00Z", "2024-06-30T12:00:00Z", 1.0
        ),  # inside 24h embargo!
        _tr("oos", "2024-07-02T10:00:00Z", "2024-07-02T11:00:00Z", 1.0),
    ]
    wfa = run_walk_forward(
        trades,
        data_start_utc=start,
        data_end_utc=end,
        is_months=18,
        oos_months=6,
        step_months=6,
        max_hold_minutes=90,
    )
    assert wfa["n_folds"] == 1
    assert wfa["embargo_minutes"] == 1440
    assert wfa["folds"][0]["is_n"] == 1  # 'purge' excluded!
    assert wfa["folds"][0]["oos_n"] == 1


def test_mc_2step_baseline_reset_and_passers_only_time() -> None:
    # Construct deterministic winning daily sequence: +2.0R every weekday for 30 days.
    start = datetime(2025, 1, 1, tzinfo=UTC)
    end = datetime(2025, 2, 15, tzinfo=UTC)
    trades: list[TradeRecord] = []
    cur = start
    seq = 0
    while cur <= end:
        if cur.weekday() < 5:
            seq += 1
            trades.append(
                TradeRecord(
                    trade_id=f"W{seq}",
                    strategy_id="T",
                    strategy_version="1",
                    symbol="EURUSD",
                    timeframe="M15",
                    direction="LONG",
                    session_id="S",
                    entry_ts=(cur + timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    exit_ts=(cur + timedelta(hours=9)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    hold_minutes=60,
                    sl_price=1.09,
                    tp_price=1.11,
                    sl_pips=10.0,
                    tp_pips=20.0,
                    realized_pips=20.0,
                    planned_rr=2.0,
                    realized_rr=2.0,
                    spread_bps=0.1,
                    comm_bps=0.5,
                    slippage_bps=0.2,
                    swap_r=0.0,
                    gross_r=1.5,
                    net_r=1.5,
                    cost_to_sl_pct=4.0,
                    mae_r=-0.1,
                    mfe_r=1.5,
                    close_reason="TP",
                )
            )
        cur += timedelta(days=1)

    # At risk=1.0% per trade -> +1.5% per day!
    # P1 (+8%) needs ceil(8/1.5)=6 days (balance hits +9%, HARD reset to $50k discards +1%!)
    # P2 (+5%) needs ceil(5/1.5)=4 days -> total = 10 days (without reset, 13/1.5 = 9 days!).
    mc = run_fundingpips_2step_mc(
        trades,
        data_start_utc=start,
        data_end_utc=end,
        risk_levels_pct=(1.0,),
        daily_loss_caps_pct=(3.0, 5.0),
        n_paths=200,
        block_days=5,
        seed=42,
    )
    c5 = mc["by_risk"]["risk_1.00pct"]["caps"]["daily_5pct"]
    assert c5["p_pass_p1_pct"] == 100.0
    assert c5["p_pass_p1_p2_pct"] == 100.0
    assert c5["p_breach_static_10pct"] == 0.0
    assert c5["p_breach_daily_pct"] == 0.0
    assert c5["median_time_to_pass_months_passers_only"] == pytest.approx(
        10.0 / 21.0, abs=0.01
    )
    assert c5["passers_count"] == 200


def test_fixed_set_cost_stress_monotonic_no_selection_bias() -> None:
    from scripts.research_intraday_m15_common import (
        SimResult,
        evaluate_cost_sensitivity,
    )

    base_trade = TradeRecord(
        trade_id="T1",
        strategy_id="T",
        strategy_version="1",
        symbol="EURUSD",
        timeframe="M15",
        direction="LONG",
        session_id="S1",
        entry_ts="2025-01-15T10:00:00Z",
        exit_ts="2025-01-15T11:00:00Z",
        hold_minutes=60,
        sl_price=1.0990,
        tp_price=1.1015,
        sl_pips=10.0,
        tp_pips=15.0,
        realized_pips=10.0,
        planned_rr=1.5,
        realized_rr=0.92,
        spread_bps=0.2,
        comm_bps=0.4,
        slippage_bps=0.2,
        swap_r=0.0,
        gross_r=1.0,
        net_r=0.92,
        cost_to_sl_pct=8.0,
        mae_r=-0.2,
        mfe_r=1.0,
        close_reason="TP",
    )

    # Re-filtered callback intentionally drops T1 when spread_mult > 1.0 to mimic 10% gate pruning.
    def _mock_run(mults: CostMultipliers) -> SimResult:
        if mults.spread_mult > 1.0:
            return SimResult(trades=[], diagnostics={"COST_TO_SL_REJECT": 1})
        return SimResult(trades=[base_trade], diagnostics={"COST_TO_SL_REJECT": 0})

    res = evaluate_cost_sensitivity(
        _mock_run,
        base_oos_trades=[base_trade],
        oos_start_iso="2025-01-01T00:00:00Z",
        oos_end_iso="2025-12-31T00:00:00Z",
    )
    assert res["base_1x"]["n_trades"] == 1
    assert res["combined_1_5x"]["n_trades"] == 1  # Fixed set preserved!
    assert (
        res["combined_1_5x"]["refiltered_n_trades"] == 0
    )  # Secondary shows rejection!
    assert res["combined_1_5x"]["fixed_exceed_10pct_count"] == 1
    assert (
        res["base_1x"]["mean_net_r"]
        > res["combined_1_5x"]["mean_net_r"]
        > res["combined_2_0x"]["mean_net_r"]
    )
