# pyright: reportPrivateUsage=false
"""Unit tests for read-only FTMO 50K MT5 probe (mocked MT5, zero live calls)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from scripts.probe_ftmo_specs import (
    NEEDS_MANUAL_VERIFY,
    _parse_symbol_overrides,
    run_ftmo_probe,
)


class _FakeMT5FTMO:
    COPY_TICKS_INFO = 1

    def __init__(
        self,
        *,
        company: str,
        server: str,
        symbols: dict[str, SimpleNamespace],
        ticks: dict[str, list[dict[str, float]]],
    ) -> None:
        self._company = company
        self._server = server
        self._symbols = symbols
        self._ticks = ticks
        self.shutdown_called = False

    def initialize(self) -> bool:
        return True

    def shutdown(self) -> None:
        self.shutdown_called = True

    def last_error(self) -> tuple[int, str]:
        return (0, "OK")

    def account_info(self) -> SimpleNamespace:
        return SimpleNamespace(
            company=self._company,
            server=self._server,
            currency="USD",
            balance=50000.0,
            equity=50000.0,
            trade_mode=0,
        )

    def symbol_info(self, symbol: str) -> SimpleNamespace | None:
        return self._symbols.get(symbol)

    def symbol_select(self, symbol: str, enable: bool) -> bool:
        del enable
        return symbol in self._symbols

    def symbol_info_tick(self, symbol: str) -> SimpleNamespace | None:
        rows = self._ticks.get(symbol)
        if not rows:
            return None
        return SimpleNamespace(bid=rows[-1]["bid"], ask=rows[-1]["ask"])

    def copy_ticks_from(self, symbol: str, date_from: Any, count: int, flags: int) -> list[dict[str, float]]:
        del date_from, count, flags
        return self._ticks.get(symbol, [])


def _mk_sym(*, digits: int, point: float, bid: float, swap_l: float, swap_s: float, triple: int = 3, tv: float = 1.0, cs: float = 100.0) -> SimpleNamespace:
    return SimpleNamespace(
        digits=digits,
        point=point,
        trade_tick_size=point,
        trade_tick_value=tv,
        trade_contract_size=cs,
        volume_min=0.01,
        volume_step=0.01,
        trade_stops_level=0,
        currency_profit="USD",
        bid=bid,
        ask=bid + 10 * point,
        spread=10,
        swap_mode=1,  # SYMBOL_SWAP_MODE_POINTS
        swap_long=swap_l,
        swap_short=swap_s,
        swap_rollover3days=triple,
    )


def test_fail_closed_when_connected_to_exness_not_ftmo(tmp_path: Path) -> None:
    fake = _FakeMT5FTMO(
        company="Exness Technologies Ltd",
        server="Exness-MT5Trial8",
        symbols={},
        ticks={},
    )
    with pytest.raises(RuntimeError, match="NOT FTMO"):
        run_ftmo_probe(ftmo_yaml=tmp_path / "missing.yaml", mt5_module=fake)
    assert fake.shutdown_called is True


def test_ftmo_auto_resolve_and_yaml_update_keeps_manual_fields_unfilled(tmp_path: Path) -> None:
    ftmo_yaml = tmp_path / "cost_models_ftmo_50k.yaml"
    ftmo_yaml.write_text(
        yaml.safe_dump(
            {
                "version": "1.0.0",
                "venue_id": "ftmo_50k_mt5",
                "account_type": "NEEDS_FTMO_PROBE",
                "challenge_rules_50k": {
                    "news_trading_rule": "NEEDS_FTMO_PROBE",
                    "weekend_holding_rule": "NEEDS_FTMO_PROBE",
                    "rollover_daily_break_utc": "NEEDS_FTMO_PROBE",
                },
                "instruments": {k: {"ftmo_symbol": "NEEDS_FTMO_PROBE"} for k in ("XAUUSD", "NAS100", "BTCUSD", "USDJPY")},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    fake = _FakeMT5FTMO(
        company="FTMO Global Markets",
        server="FTMO-Demo",
        symbols={
            "XAUUSD": _mk_sym(digits=2, point=0.01, bid=2650.0, swap_l=-35.0, swap_s=10.0, triple=3, cs=100.0),
            "US100.cash": _mk_sym(digits=2, point=0.01, bid=21000.0, swap_l=-350.0, swap_s=0.0, triple=5, cs=1.0),
            "BTCUSD": _mk_sym(digits=2, point=0.01, bid=95000.0, swap_l=-1200.0, swap_s=-1200.0, triple=5, cs=1.0),
            "USDJPY": _mk_sym(digits=3, point=0.001, bid=155.0, swap_l=8.0, swap_s=-18.0, triple=3, tv=0.645, cs=100000.0),
        },
        ticks={
            "XAUUSD": [{"bid": 2650.0, "ask": 2650.15}, {"bid": 2650.0, "ask": 2650.25}],
            "US100.cash": [{"bid": 21000.0, "ask": 21001.5}],
            "BTCUSD": [{"bid": 95000.0, "ask": 95035.0}],
            "USDJPY": [{"bid": 155.0, "ask": 155.008}],
        },
    )
    res = run_ftmo_probe(
        ftmo_yaml=ftmo_yaml,
        mt5_module=fake,
        now_utc=datetime(2026, 12, 23, 3, 0, 0, tzinfo=UTC),
    )
    assert fake.shutdown_called is True
    assert res["symbols"]["NAS100"]["ftmo_symbol"] == "US100.cash"
    assert res["symbols"]["USDJPY"]["tick_value"] == 0.645

    updated = yaml.safe_load(ftmo_yaml.read_text(encoding="utf-8"))
    assert updated["account_type"] == NEEDS_MANUAL_VERIFY
    assert updated["challenge_rules_50k"]["news_trading_rule"] == NEEDS_MANUAL_VERIFY
    assert updated["instruments"]["NAS100"]["ftmo_symbol"] == "US100.cash"
    assert updated["instruments"]["NAS100"]["commission_bps_rt"] == NEEDS_MANUAL_VERIFY
    assert updated["instruments"]["NAS100"]["slippage_bps"] == NEEDS_MANUAL_VERIFY
    assert updated["instruments"]["USDJPY"]["swap_short_bps_per_night"] == -1.1613


def test_parse_symbol_overrides_validation() -> None:
    parsed = _parse_symbol_overrides(["NAS100=US100.cash"])
    assert parsed["NAS100"] == ("US100.cash",)
    with pytest.raises(ValueError, match="Invalid --symbol override"):
        _parse_symbol_overrides(["BADKEY=FOO"])
