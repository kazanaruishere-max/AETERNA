# pyright: reportMissingTypeStubs=false, reportPrivateUsage=false, reportUnknownMemberType=false
"""Verification tests for Anti-Hardcode SSOT configs, risk fixes & symmetrical cost/swap."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import yaml

from engine.execution.position_manager import PositionManager
from engine.risk_gate.adapter_contract import (
    AdapterContractError,
    normalize_adapter_contract,
)
from engine.risk_gate.universal_sizer import (
    AdapterContract,
    LedgerSnapshot,
    SizingRequest,
    calculate_lot,
)
from engine.shared.cost_model import (
    ConfigurationError,
    compute_symmetrical_cost_r,
    count_business_rollovers,
    is_at_or_after_intraday_flat_open,
    is_intraday_flat_bar_close,
    load_cost_model,
    parse_intraday_flat_schedule,
    timeframe_seconds,
)
from scripts.falsifier_gate import evaluate_falsifier_gate
from scripts.forensic_audit import scan_ast_hardcodes


def _ep(y: int, m: int, d: int, hh: int = 12) -> int:
    return int(datetime(y, m, d, hh, 0, tzinfo=UTC).timestamp())


def test_dynamic_four_profiles_without_engine_changes(tmp_path: Path) -> None:
    cfg: dict[str, Any] = {
        "instruments": {
            "EURUSDm": {
                "instrument_id": "EURUSD",
                "asset_class": "fx_major",
                "tick_size": 0.00001,
                "contract_size": 100000.0,
                "is_24_7": False,
                "spread_bps": 0.7,
                "slippage_bps": 0.2,
                "swap_long_bps_per_night": -0.5,
                "swap_short_bps_per_night": 0.0,
                "swap_triple_day": 3,
                "execution_profile": {
                    "exit_policy": "FIXED",
                    "trail_atr_mult": 0.0,
                    "min_rr": 1.2,
                    "max_hold_bars": 24,
                    "time_invalidation_bars": 96,
                    "atr_trailing_timeframe": "TIMEFRAME_H1",
                    "max_positions_per_instrument": 1,
                    "risk_per_trade_pct": 0.002,
                },
            },
            "BTCUSDm": {
                "instrument_id": "BTCUSD",
                "asset_class": "crypto",
                "tick_size": 0.01,
                "contract_size": 1.0,
                "is_24_7": True,
                "spread_bps": 6.0,
                "slippage_bps": 4.0,
                "swap_long_bps_per_night": -2.2,
                "swap_short_bps_per_night": 0.0,
                "swap_triple_day": 5,
                "execution_profile": {
                    "exit_policy": "FIXED",
                    "trail_atr_mult": 0.0,
                    "min_rr": 2.0,
                    "max_hold_bars": 36,
                    "time_invalidation_bars": 144,
                    "atr_trailing_timeframe": "TIMEFRAME_H4",
                    "max_positions_per_instrument": 1,
                    "risk_per_trade_pct": 0.0015,
                },
            },
            "XAUUSDm": {
                "instrument_id": "XAUUSD",
                "asset_class": "commodity",
                "tick_size": 0.001,
                "contract_size": 100.0,
                "is_24_7": False,
                "spread_bps": 0.56,
                "slippage_bps": 0.38,
                "swap_long_bps_per_night": -1.3,
                "swap_short_bps_per_night": 0.0,
                "swap_triple_day": 3,
                "execution_profile": {
                    "exit_policy": "BE_TRAIL_1_5",
                    "trail_atr_mult": 1.5,
                    "min_rr": 2.0,
                    "max_hold_bars": 48,
                    "time_invalidation_bars": 192,
                    "atr_trailing_timeframe": "TIMEFRAME_H4",
                    "max_positions_per_instrument": 1,
                    "risk_per_trade_pct": 0.0025,
                },
            },
            "USTECm": {
                "instrument_id": "NAS100",
                "asset_class": "index",
                "tick_size": 0.01,
                "contract_size": 1.0,
                "is_24_7": False,
                "spread_bps": 0.42,
                "slippage_bps": 0.18,
                "swap_long_bps_per_night": -2.2,
                "swap_short_bps_per_night": 0.0,
                "swap_triple_day": 5,
                "execution_profile": {
                    "exit_policy": "INTRADAY_FLAT",
                    "trail_atr_mult": 0.0,
                    "min_rr": 1.8,
                    "max_hold_bars": 7,
                    "time_invalidation_bars": 28,
                    "atr_trailing_timeframe": "TIMEFRAME_H1",
                    "max_positions_per_instrument": 1,
                    "risk_per_trade_pct": 0.0015,
                },
            },
        }
    }
    cfg_path = tmp_path / "cost_models.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    assert PositionManager.resolve_exit_profile_from_config(
        "EURUSDm", config_path=cfg_path
    ) == ("FIXED", 0.0, 96)
    assert PositionManager.resolve_exit_profile_from_config(
        "BTCUSDm", config_path=cfg_path
    ) == ("FIXED", 0.0, 144)
    assert PositionManager.resolve_exit_profile_from_config(
        "XAUUSDm", config_path=cfg_path
    ) == ("BE_TRAIL_1_5", 1.5, 192)
    assert PositionManager.resolve_exit_profile_from_config(
        "USTECm", config_path=cfg_path
    ) == ("INTRADAY_FLAT", 0.0, 28)

    # FX min_rr=1.2 succeeds cleanly in UniversalSizer without engine changes
    fx_res = calculate_lot(
        SizingRequest(
            adapter=AdapterContract(
                instrument_id="EURUSD",
                venue_symbol="EURUSDm",
                contract_size=Decimal(100000),
                tick_size=Decimal("0.00001"),
                tick_value=Decimal(1),
                min_lot=Decimal("0.01"),
                lot_step=Decimal("0.01"),
                max_lot=Decimal(100),
                risk_cap_pct=Decimal("0.005"),
                min_rr=Decimal("1.2"),
                session_verified=True,
                cost_model_complete=True,
            ),
            ledger=LedgerSnapshot(
                equity_usd=Decimal(1000), day_open_equity_usd=Decimal(1000)
            ),
            entry_price=Decimal("1.10000"),
            sl_price=Decimal("1.09700"),
            tp_price=Decimal("1.10360"),  # exact 1.2R
            multiplier=Decimal(1),
            news_state="NORMAL",
            spread_state="NORMAL",
        )
    )
    assert fx_res.allowed is True
    assert fx_res.reason_code == "ok"


def test_missing_ssot_field_fails_fast(tmp_path: Path) -> None:
    cfg_path = tmp_path / "bad.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"instruments": {"XAUUSDm": {"instrument_id": "XAUUSD"}}}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError):
        load_cost_model("XAUUSDm", config_path=cfg_path)
    with pytest.raises(ConfigurationError):
        load_cost_model("MISSINGm", config_path=cfg_path)


def test_weekend_rollover_no_double_count_and_proportional_swap() -> None:
    # Friday 2026-12-18 -> Monday 2026-12-21 (3 calendar nights)
    # Non-24/7 with Friday triple swap (weekday=4): exact 3 units (NOT 3+1+1=5!)
    assert (
        count_business_rollovers(_ep(2026, 12, 18), _ep(2026, 12, 21), 4, is_24_7=False)
        == 3
    )
    # 24/7 crypto with Friday triple swap: Fri(3) + Sat(1) + Sun(1) = 5 units
    assert (
        count_business_rollovers(_ep(2026, 12, 18), _ep(2026, 12, 21), 4, is_24_7=True)
        == 5
    )

    # Proportional swap is scale-invariant across 10x price regimes (fixes 10-year distortion)
    btc = load_cost_model("BTCUSDm")
    s1, sw1, t1 = compute_symmetrical_cost_r(
        entry_px=5_000.0,
        sl_dist=200.0,
        entry_epoch=_ep(2026, 12, 14),
        exit_epoch=_ep(2026, 12, 16),
        direction=1,
        model=btc,
    )
    s2, sw2, t2 = compute_symmetrical_cost_r(
        entry_px=50_000.0,
        sl_dist=2_000.0,
        entry_epoch=_ep(2026, 12, 14),
        exit_epoch=_ep(2026, 12, 16),
        direction=1,
        model=btc,
    )
    assert pytest.approx(s1, rel=1e-9) == s2
    assert pytest.approx(sw1, rel=1e-9) == sw2
    assert pytest.approx(t1, rel=1e-9) == t2


def test_adapter_contract_blocks_unverified_and_bypass_flags() -> None:
    base: dict[str, Any] = {
        "metadata": {"instrument_id": "TEST", "venue_symbol": "TESTm"},
        "binding": {"exact_symbol_match_required": True},
        "contract_spec": {
            "contract_size": 100,
            "tick_size": 0.001,
            "tick_value": 0.1,
            "min_lot": 0.01,
            "lot_step": 0.01,
            "max_lot": 100,
        },
        "session_rollover": {
            "fail_closed_when_session_unverified": False,
            "session_pin_status": "UNVERIFIED",
        },
        "cost_model_ref": {"commission_usd_per_lot": 0, "slippage_points": 0},
        "risk_profile_ref": {
            "risk_per_trade_pct_max": 0.5,
            "max_daily_loss_pct": 2.0,
            "max_drawdown_pct": 10.0,
            "max_concurrent_positions": 1,
            "max_trades_per_day": 5,
            "min_rr": 2.0,
        },
    }
    norm = normalize_adapter_contract(base)
    assert not isinstance(norm, AdapterContractError)
    assert (
        norm.session_verified is False
    )  # Neither bypass flag nor UNVERIFIED substring passes!

    base["session_rollover"]["session_pin_status"] = "NOT_VERIFIED"
    norm2 = normalize_adapter_contract(base)
    assert not isinstance(norm2, AdapterContractError)
    assert norm2.session_verified is False

    base["risk_profile_ref"]["max_concurrent_positions"] = 0
    assert isinstance(normalize_adapter_contract(base), AdapterContractError)


def test_universal_sizer_zero_liquidity_falsy_and_negative_caps() -> None:
    adapter = AdapterContract(
        instrument_id="XAUUSD",
        venue_symbol="XAUUSDm",
        contract_size=Decimal(100),
        tick_size=Decimal("0.001"),
        tick_value=Decimal("0.1"),
        min_lot=Decimal("0.01"),
        lot_step=Decimal("0.01"),
        max_lot=Decimal(100),
        session_verified=True,
        cost_model_complete=True,
    )
    led = LedgerSnapshot(equity_usd=Decimal(1000), day_open_equity_usd=Decimal(1000))
    res = calculate_lot(
        SizingRequest(
            adapter=adapter,
            ledger=led,
            entry_price=Decimal(2000),
            sl_price=Decimal(1997),
            tp_price=Decimal(2006),
            multiplier=Decimal(1),
            liquidity_scale=Decimal(0),
            news_state="NORMAL",
            spread_state="NORMAL",
        )
    )
    assert res.allowed is False
    assert res.reason_code == "liquidity_extreme_or_rollover"

    neg_adapter = AdapterContract(
        instrument_id="XAUUSD",
        venue_symbol="XAUUSDm",
        contract_size=Decimal(100),
        tick_size=Decimal("0.001"),
        tick_value=Decimal("0.1"),
        min_lot=Decimal("0.01"),
        lot_step=Decimal("0.01"),
        max_lot=Decimal(100),
        risk_cap_pct=Decimal("-0.001"),
        session_verified=True,
        cost_model_complete=True,
    )
    res_neg = calculate_lot(
        SizingRequest(
            adapter=neg_adapter,
            ledger=led,
            entry_price=Decimal(2000),
            sl_price=Decimal(1997),
            tp_price=Decimal(2006),
            multiplier=Decimal(1),
            news_state="NORMAL",
            spread_state="NORMAL",
        )
    )
    assert res_neg.allowed is False
    assert res_neg.reason_code == "adapter_contract_invalid"


def test_falsifier_gate_portfolio_sleeve_mode() -> None:
    net_r = np.array([0.18 if i % 2 == 0 else 0.12 for i in range(60)], dtype=float)
    net_3x = np.array([0.08 if i % 2 == 0 else 0.04 for i in range(60)], dtype=float)
    years = np.array([2021 + (i % 5) for i in range(60)], dtype=int)
    standalone = evaluate_falsifier_gate(
        net_r, years, mode="STANDALONE_GATE", net_3x_r=net_3x, span_years=3.0
    )
    sleeve = evaluate_falsifier_gate(
        net_r, years, mode="PORTFOLIO_SLEEVE_GATE", net_3x_r=net_3x, span_years=3.0
    )
    assert standalone["verdict"] == "RUN_EVIDENCE_REJECT_n_lt_100"
    assert sleeve["verdict"] == "SLEEVE_CANDIDATE_PASS"


def test_forensic_ast_detects_inline_hardcodes(tmp_path: Path) -> None:
    bad_file = tmp_path / "engine" / "bad_mod.py"
    bad_file.parent.mkdir(parents=True)
    bad_file.write_text('SYM = "XAUUSDm"\ncost_px = 0.34\n', encoding="utf-8")
    hits = scan_ast_hardcodes(tmp_path)
    assert len(hits) == 2
    assert any("broker symbol literal" in h["title"] for h in hits)
    assert any("instrument parameter assignment" in h["title"] for h in hits)


def test_intraday_flat_schedule_ssot_dst_and_friday_early_close() -> None:
    nas = load_cost_model("USTECm")
    sched = nas.execution_profile.intraday_flat
    assert sched is not None
    bar_s = timeframe_seconds(nas.execution_profile.atr_trailing_timeframe)
    assert bar_s == 3600

    # Summer (EDT, July 2024): Mon-Thu cutoff 20:45 UTC; Fri cutoff 19:45 UTC
    assert (
        is_intraday_flat_bar_close(_ep(2024, 7, 15, 19), bar_s, sched) is False
    )  # Mon closes 20:00
    assert (
        is_intraday_flat_bar_close(_ep(2024, 7, 15, 20), bar_s, sched) is True
    )  # Mon closes 21:00
    assert (
        is_intraday_flat_bar_close(_ep(2024, 7, 19, 18), bar_s, sched) is False
    )  # Fri closes 19:00
    assert (
        is_intraday_flat_bar_close(_ep(2024, 7, 19, 19), bar_s, sched) is True
    )  # Fri closes 20:00
    assert is_at_or_after_intraday_flat_open(_ep(2024, 7, 19, 19), sched) is False
    assert is_at_or_after_intraday_flat_open(_ep(2024, 7, 19, 20), sched) is True

    # Winter (EST, Jan 2024): Mon-Thu cutoff 21:45 UTC; Fri cutoff 20:45 UTC
    assert (
        is_intraday_flat_bar_close(_ep(2024, 1, 15, 20), bar_s, sched) is False
    )  # Mon closes 21:00
    assert (
        is_intraday_flat_bar_close(_ep(2024, 1, 15, 21), bar_s, sched) is True
    )  # Mon closes 22:00
    assert (
        is_intraday_flat_bar_close(_ep(2024, 1, 19, 19), bar_s, sched) is False
    )  # Fri closes 20:00
    assert (
        is_intraday_flat_bar_close(_ep(2024, 1, 19, 20), bar_s, sched) is True
    )  # Fri closes 21:00

    # Fail-fast validation on malformed SSOT schedule
    with pytest.raises(ConfigurationError):
        parse_intraday_flat_schedule(
            {
                "timezone": "Invalid/Zone",
                "weekday_cutoff_edt_utc": "20:45",
                "weekday_cutoff_est_utc": "21:45",
                "friday_early_close_minutes": 60,
            },
            "test",
        )
    with pytest.raises(ConfigurationError):
        parse_intraday_flat_schedule(
            {
                "timezone": "America/New_York",
                "weekday_cutoff_edt_utc": "25:99",
                "weekday_cutoff_est_utc": "21:45",
                "friday_early_close_minutes": 60,
            },
            "test",
        )
    with pytest.raises(ConfigurationError):
        parse_intraday_flat_schedule(
            {
                "timezone": "America/New_York",
                "weekday_cutoff_edt_utc": "20:45",
                "weekday_cutoff_est_utc": "21:45",
                "friday_early_close_minutes": -10,
            },
            "test",
        )


def test_falsifier_gate_enforces_3x_positive_and_min_freq(tmp_path: Path) -> None:
    net_r = np.array([0.12 if i % 2 == 0 else 0.08 for i in range(60)], dtype=float)
    neg_3x = np.full(60, -0.01, dtype=float)
    pos_3x = np.full(60, 0.03, dtype=float)
    years = np.array([2021 + (i % 5) for i in range(60)], dtype=int)

    bad_3x = evaluate_falsifier_gate(
        net_r, years, mode="PORTFOLIO_SLEEVE_GATE", net_3x_r=neg_3x, span_years=3.0
    )
    assert bad_3x["verdict"] == "REJECT_3X_NON_POSITIVE"

    low_freq = evaluate_falsifier_gate(
        net_r, years, mode="PORTFOLIO_SLEEVE_GATE", net_3x_r=pos_3x, span_years=5.0
    )
    assert low_freq["verdict"] == "REJECT_LOW_FREQ"  # 60 / 5 = 12.0 < 15.0

    passing = evaluate_falsifier_gate(
        net_r, years, mode="PORTFOLIO_SLEEVE_GATE", net_3x_r=pos_3x, span_years=3.0
    )
    assert passing["verdict"] == "SLEEVE_CANDIDATE_PASS"

    # Custom config_path must override default thresholds
    custom_gates = tmp_path / "gates.yaml"
    custom_gates.write_text(
        yaml.safe_dump(
            {
                "modes": {
                    "PORTFOLIO_SLEEVE_GATE": {
                        "min_trades": 50,
                        "min_trades_per_year": 10.0,
                        "min_mean_r": 0.50,
                        "min_annual_pos_frac": 0.55,
                        "require_ci95_low_gt_zero": False,
                        "require_3x_positive": True,
                        "max_daily_corr": 0.35,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    strict = evaluate_falsifier_gate(
        net_r,
        years,
        mode="PORTFOLIO_SLEEVE_GATE",
        config_path=custom_gates,
        net_3x_r=pos_3x,
        span_years=3.0,
    )
    assert strict["verdict"] == "REJECT"


def test_ustec_friday_cutoff_eliminates_normal_friday_weekend_leaks() -> None:
    import math

    import pandas as pd

    from scripts.calibrate_eur_nas import precompute_asset_bars
    from scripts.recalibrate_symmetrical import _simulate_trades

    parquet = Path("data/historical/ustecm_2016_2026_h1.parquet")
    if not parquet.exists():
        pytest.skip("ustecm_2016_2026_h1.parquet missing")
    model = load_cost_model("USTECm")
    df_nas = pd.read_parquet(parquet)
    nbars = precompute_asset_bars(
        df_nas, dc_periods=(20,), ema_periods=(20,), rate_events=[]
    )
    up, lo = nbars.donchian[20]
    sig = np.zeros(len(nbars.c), dtype=int)
    for i in range(140, len(nbars.c)):
        if (
            13 <= int(nbars.hours[i]) <= 20
            and math.isfinite(nbars.adx[i])
            and float(nbars.adx[i]) >= 18.0
        ):
            if np.isfinite(up[i]) and nbars.c[i] > up[i]:
                sig[i] = 1
            elif np.isfinite(lo[i]) and nbars.c[i] < lo[i]:
                sig[i] = -1
    trades = _simulate_trades(
        o=nbars.o,
        h=nbars.h,
        l=nbars.l,
        c=nbars.c,
        atr=nbars.atr,
        epochs=nbars.epochs,
        signals=sig,
        sl_mult=2.25,
        rr_target=2.5,
        exit_mode="BE_TRAIL_1_5",
        max_hold=model.execution_profile.max_hold_bars,
        model=model,
        hard_intraday_flat=True,
    )
    fri_swaps = [t for t in trades if t["swap_units"] > 0 and t["entry_weekday"] == 4]
    # Normal Fridays must drop from 235 -> 0 (only genuine US half-day holidays like Black Friday allowed)
    assert len(fri_swaps) <= 5
    for t in fri_swaps:
        assert t["exit_reason"] == "INTRADAY_FLAT_GAP"
