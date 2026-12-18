"""Golden math tests for adapter-driven universal ProbabilitySizer."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from engine.risk_gate.universal_sizer import (
    AdapterContract,
    LedgerSnapshot,
    SizingRequest,
    calculate_lot,
)


def _adapter(**overrides: object) -> AdapterContract:
    base: dict[str, Any] = {
        "instrument_id": "XAUUSD",
        "venue_symbol": "XAUUSDm",
        "contract_size": Decimal(100),
        "tick_size": Decimal("0.001"),
        "tick_value": Decimal("0.1"),
        "min_lot": Decimal("0.01"),
        "lot_step": Decimal("0.01"),
        "max_lot": Decimal(100),
        "session_verified": True,
        "cost_model_complete": True,
    }
    base.update(overrides)
    return AdapterContract(**base)  # type: ignore[arg-type]


def _ledger(**overrides: object) -> LedgerSnapshot:
    base: dict[str, Any] = {
        "equity_usd": Decimal(1000),
        "day_open_equity_usd": Decimal(1000),
        "realized_loss_usd_today": Decimal(0),
        "active_positions": 0,
        "trades_today": 0,
    }
    base.update(overrides)
    return LedgerSnapshot(**base)  # type: ignore[arg-type]


def _request(**overrides: object) -> SizingRequest:
    base: dict[str, Any] = {
        "adapter": _adapter(),
        "ledger": _ledger(),
        "entry_price": Decimal(2000),
        "sl_price": Decimal(1997),
        "tp_price": Decimal(2006),
        "multiplier": Decimal(1),
        "news_state": "NORMAL",
        "spread_state": "NORMAL",
    }
    base.update(overrides)
    return SizingRequest(**base)  # type: ignore[arg-type]


def test_xauusd_tick_formula_floor_step_and_risk_cap() -> None:
    res = calculate_lot(_request())
    assert res.allowed is True
    # 3.000 price distance / 0.001 tick * 0.1 USD = 300 USD/lot; budget 5 USD -> raw 0.01666 -> floor 0.01
    assert res.loss_per_lot_usd == Decimal(300)
    assert res.lot_size == Decimal("0.01")
    assert res.risk_usd == Decimal(3)
    assert res.risk_pct <= Decimal("0.005")


def test_nas100_min_lot_forcing_is_blocked() -> None:
    req = _request(
        adapter=_adapter(
            instrument_id="NAS100",
            venue_symbol="USTECm",
            contract_size=Decimal(1),
            tick_size=Decimal("0.01"),
            tick_value=Decimal("0.01"),
            min_lot=Decimal("0.05"),
            lot_step=Decimal("0.01"),
        ),
        entry_price=Decimal(20000),
        sl_price=Decimal(19700),
        tp_price=Decimal(20600),
    )
    res = calculate_lot(req)
    # 300 price / 0.01 * 0.01 = 300 USD/lot; budget 5 -> raw 0.0167 < 0.05 min
    assert res.allowed is False
    assert res.reason_code == "insufficient_equity_for_min_lot"
    assert res.lot_size == Decimal(0)


def test_eurusd_tick_value_normalization_changes_lot_only_by_contract_fields() -> None:
    res = calculate_lot(
        _request(
            adapter=_adapter(
                instrument_id="EURUSD",
                venue_symbol="EURUSDm",
                contract_size=Decimal(100000),
                tick_size=Decimal("0.00001"),
                tick_value=Decimal(1),
                min_lot=Decimal("0.01"),
            ),
            entry_price=Decimal("1.10000"),
            sl_price=Decimal("1.09700"),
            tp_price=Decimal("1.10600"),
        )
    )
    assert res.allowed is True
    # 0.003 / 0.00001 * 1 = 300 USD/lot; same economics as XAU example -> 0.01 lot
    assert res.loss_per_lot_usd == Decimal(300)
    assert res.lot_size == Decimal("0.01")


@pytest.mark.parametrize(
    ("bad_multiplier", "reason"),
    [
        (Decimal("1.25"), "score_missing_or_invalid_multiplier"),
        (None, "score_missing_or_invalid_multiplier"),
        (Decimal(0), "probability_bucket_no_trade"),
    ],
)
def test_probability_multiplier_is_fail_closed(
    bad_multiplier: Decimal | None, reason: str
) -> None:
    res = calculate_lot(_request(multiplier=bad_multiplier))
    assert res.allowed is False
    assert res.reason_code == reason


def test_remaining_daily_budget_caps_before_entry() -> None:
    res = calculate_lot(
        _request(
            ledger=_ledger(realized_loss_usd_today=Decimal("19.5")),
            multiplier=Decimal(1),
        )
    )
    # remaining daily budget 0.5 USD => loss_per_lot 300 => raw 0.00167 < min
    assert res.allowed is False
    assert res.reason_code == "insufficient_equity_for_min_lot"


def test_state_and_ledger_fail_closed() -> None:
    cases = [
        _request(news_state="UNKNOWN"),
        _request(spread_state="PAUSED"),
        _request(ledger=_ledger(active_positions=1)),
        _request(ledger=_ledger(trades_today=5)),
        _request(adapter=_adapter(session_verified=False)),
        _request(adapter=_adapter(cost_model_complete=False)),
        _request(adapter=_adapter(risk_cap_pct=Decimal("0.01"))),
    ]
    for req in cases:
        res = calculate_lot(req)
        assert res.allowed is False
        assert res.lot_size == Decimal(0)
        assert res.reason_code != "ok"


def test_round_up_never_happens() -> None:
    res = calculate_lot(
        _request(
            adapter=_adapter(lot_step=Decimal("0.1"), min_lot=Decimal("0.01")),
            multiplier=Decimal("0.25"),
        )
    )
    # scaled raw = 5*0.25/300 = 0.00417 -> floor to 0.1 = 0 -> block
    assert res.allowed is False
    assert res.reason_code == "insufficient_equity_for_min_lot"
    assert res.lot_size == Decimal(0)
