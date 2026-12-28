"""Unit tests for the fail-closed ledger provider wiring in engine.main.

Module: tests.test_ledger_provider_wiring
Owner: aeterna-verifier
Tier: A
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

from engine.main import build_ledger_snapshot, make_ledger_provider


def _account(equity: float, profit: float = 0.0) -> SimpleNamespace:
    return SimpleNamespace(equity=equity, profit=profit)


def _position(symbol: str, ticket: int) -> SimpleNamespace:
    return SimpleNamespace(symbol=symbol, ticket=ticket)


def test_valid_account_with_one_position() -> None:
    snap = build_ledger_snapshot(
        _account(50000.0, 250.0),
        [_position("XAUUSDm", 1)],
        trades_today=2,
    )
    assert snap.equity_usd == Decimal("50000.0")
    assert snap.day_open_equity_usd == Decimal("49750.0")
    assert snap.active_positions == 1
    assert snap.trades_today == 2
    assert snap.drawdown_pct == Decimal(0)


def test_none_account_info_is_fail_closed() -> None:
    snap = build_ledger_snapshot(None, [])
    assert snap.equity_usd is None
    assert snap.day_open_equity_usd is None


def test_non_positive_equity_is_fail_closed() -> None:
    snap = build_ledger_snapshot(_account(-10.0), [])
    assert snap.equity_usd is None
    assert build_ledger_snapshot(_account(0.0), []).equity_usd is None


def test_active_positions_counted_account_wide() -> None:
    positions = [_position("XAUUSDm", 1), _position("USTECm", 2)]
    snap = build_ledger_snapshot(_account(50000.0), positions)
    assert snap.active_positions == 2


def test_drawdown_proxy_from_day_open_equity() -> None:
    snap = build_ledger_snapshot(
        _account(47000.0),
        [],
        day_open_equity_usd=Decimal(50000),
    )
    assert snap.drawdown_pct == Decimal("0.06")


def test_realized_loss_from_negative_daily_pnl() -> None:
    snap = build_ledger_snapshot(
        _account(49500.0, -500.0),
        [],
        realized_loss_usd_today=Decimal(500),
    )
    assert snap.realized_loss_usd_today == Decimal(500)
    assert snap.day_open_equity_usd == Decimal("50000.0")


class _FakeMt5:
    def __init__(self, account: SimpleNamespace | None, positions: list[SimpleNamespace]) -> None:
        self._account = account
        self._positions = positions

    def account_info(self) -> SimpleNamespace | None:
        return self._account

    def positions_get(self) -> list[SimpleNamespace]:
        return self._positions


class _FakeDb:
    def __init__(self, state: SimpleNamespace | None) -> None:
        self._state = state

    def get_system_state(self) -> SimpleNamespace | None:
        return self._state


def test_provider_reads_mt5_and_system_state() -> None:
    exness = SimpleNamespace(mt5=_FakeMt5(_account(50000.0), [_position("XAUUSDm", 7)]))
    db = _FakeDb(SimpleNamespace(trades_today_count=3, daily_pnl_usd=-400.0))
    provider = make_ledger_provider(cast(Any, exness), cast(Any, db))
    snap = provider()
    assert snap.active_positions == 1
    assert snap.trades_today == 3
    assert snap.realized_loss_usd_today == Decimal(400)


def test_provider_without_mt5_is_fail_closed() -> None:
    provider = make_ledger_provider(cast(Any, SimpleNamespace(mt5=None)), cast(Any, _FakeDb(None)))
    assert provider().equity_usd is None
