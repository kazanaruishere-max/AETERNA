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
    load_cost_model,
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

    assert PositionManager.resolve_exit_profile_from_config("EURUSDm", config_path=cfg_path) == ("FIXED", 0.0, 96)
    assert PositionManager.resolve_exit_profile_from_config("BTCUSDm", config_path=cfg_path) == ("FIXED", 0.0, 144)
    assert PositionManager.resolve_exit_profile_from_config("XAUUSDm", config_path=cfg_path) == ("BE_TRAIL_1_5", 1.5, 192)
    assert PositionManager.resolve_exit_profile_from_config("USTECm", config_path=cfg_path) == ("INTRADAY_FLAT", 0.0, 28)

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
            ledger=LedgerSnapshot(equity_usd=Decimal(1000), day_open_equity_usd=Decimal(1000)),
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
    cfg_path.write_text(yaml.safe_dump({"instruments": {"XAUUSDm": {"instrument_id": "XAUUSD"}}}), encoding="utf-8")
    with pytest.raises(ConfigurationError):
        load_cost_model("XAUUSDm", config_path=cfg_path)
    with pytest.raises(ConfigurationError):
        load_cost_model("MISSINGm", config_path=cfg_path)


def test_weekend_rollover_no_double_count_and_proportional_swap() -> None:
    # Friday 2026-12-18 -> Monday 2026-12-21 (3 calendar nights)
    # Non-24/7 with Friday triple swap (weekday=4): exact 3 units (NOT 3+1+1=5!)
    assert count_business_rollovers(_ep(2026, 12, 18), _ep(2026, 12, 21), 4, is_24_7=False) == 3
    # 24/7 crypto with Friday triple swap: Fri(3) + Sat(1) + Sun(1) = 5 units
    assert count_business_rollovers(_ep(2026, 12, 18), _ep(2026, 12, 21), 4, is_24_7=True) == 5

    # Proportional swap is scale-invariant across 10x price regimes (fixes 10-year distortion)
    btc = load_cost_model("BTCUSDm")
    s1, sw1, t1 = compute_symmetrical_cost_r(
        entry_px=5_000.0, sl_dist=200.0, entry_epoch=_ep(2026, 12, 14), exit_epoch=_ep(2026, 12, 16), direction=1, model=btc
    )
    s2, sw2, t2 = compute_symmetrical_cost_r(
        entry_px=50_000.0, sl_dist=2_000.0, entry_epoch=_ep(2026, 12, 14), exit_epoch=_ep(2026, 12, 16), direction=1, model=btc
    )
    assert pytest.approx(s1, rel=1e-9) == s2
    assert pytest.approx(sw1, rel=1e-9) == sw2
    assert pytest.approx(t1, rel=1e-9) == t2


def test_adapter_contract_blocks_unverified_and_bypass_flags() -> None:
    base: dict[str, Any] = {
        "metadata": {"instrument_id": "TEST", "venue_symbol": "TESTm"},
        "binding": {"exact_symbol_match_required": True},
        "contract_spec": {"contract_size": 100, "tick_size": 0.001, "tick_value": 0.1, "min_lot": 0.01, "lot_step": 0.01, "max_lot": 100},
        "session_rollover": {"fail_closed_when_session_unverified": False, "session_pin_status": "UNVERIFIED"},
        "cost_model_ref": {"commission_usd_per_lot": 0, "slippage_points": 0},
        "risk_profile_ref": {"risk_per_trade_pct_max": 0.5, "max_daily_loss_pct": 2.0, "max_drawdown_pct": 10.0, "max_concurrent_positions": 1, "max_trades_per_day": 5, "min_rr": 2.0},
    }
    norm = normalize_adapter_contract(base)
    assert not isinstance(norm, AdapterContractError)
    assert norm.session_verified is False  # Neither bypass flag nor UNVERIFIED substring passes!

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
    years = np.array([2021 + (i % 5) for i in range(60)], dtype=int)
    standalone = evaluate_falsifier_gate(net_r, years, mode="STANDALONE_GATE")
    sleeve = evaluate_falsifier_gate(net_r, years, mode="PORTFOLIO_SLEEVE_GATE")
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
