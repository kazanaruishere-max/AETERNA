"""Offline unit tests for scripts/probe_fp_trial_specs.py (zero live MT5 calls)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.probe_fp_trial_specs import (
    CANDIDATE_SYMBOLS,
    TARGET_SYMBOLS,
    evaluate_order_calc_profit_parity,
    load_symbols_from_config,
    main,
    probe_symbol_specs,
    resolve_symbols,
)

_EXPECTED_SYMBOLS_FIXTURE: list[str] = [
    "XAUUSD",
    "USDJPY",
    "NDX100",
    "SPX500",
    "GER40",
    "EURJPY",
    "GBPJPY",
    "GBPUSD",
    "EURUSD",
    "AUDUSD",
    "USDCAD",
    "USOIL",
    "UKOIL",
    "DJI30",
    "AUDJPY",
    "EURGBP",
    "XAGUSD",
]


def _write_audit_config_fixture(tmp_path: Path) -> Path:
    cfg_path = tmp_path / "audit_config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "audit_id": "EXP7_BREADTH_AUDIT",
                "mode": "READ_ONLY_ZERO_M_TAX",
                "probe_fp_symbols_expected_override": _EXPECTED_SYMBOLS_FIXTURE,
            }
        ),
        encoding="utf-8",
    )
    return cfg_path

REQUIRED_11_ADDITIONAL = (
    "GER40",
    "EURJPY",
    "GBPJPY",
    "AUDUSD",
    "USDCAD",
    "USOIL",
    "UKOIL",
    "DJI30",
    "AUDJPY",
    "EURGBP",
    "XAGUSD",
)


class _FakeMT5:
    TIMEFRAME_H4 = 16388
    TIMEFRAME_H1 = 16385
    ORDER_TYPE_BUY = 0

    def __init__(
        self,
        *,
        specs: dict[str, dict[str, Any]],
        ocp_values: dict[str, float | None],
        bars_len: int = 250,
    ) -> None:
        self._specs = specs
        self._ocp_values = ocp_values
        self._bars_len = bars_len
        self.shutdown_called = False

    def initialize(self) -> bool:
        return True

    def shutdown(self) -> None:
        self.shutdown_called = True

    def last_error(self) -> tuple[int, str]:
        return (0, "OK")

    def symbol_select(self, sym: str, enable: bool) -> bool:
        del enable
        return sym in self._specs

    def symbol_info(self, sym: str) -> SimpleNamespace | None:
        raw = self._specs.get(sym)
        if raw is None:
            return None
        return SimpleNamespace(**raw["info"])

    def symbol_info_tick(self, sym: str) -> SimpleNamespace | None:
        raw = self._specs.get(sym)
        if raw is None:
            return None
        return SimpleNamespace(**raw["tick"])

    def copy_rates_from_pos(
        self, sym: str, timeframe: int, start_pos: int, count: int
    ) -> list[dict[str, float]] | None:
        del timeframe, start_pos, count
        if sym not in self._specs:
            return None
        return [{"close": 1.0}] * self._bars_len

    def order_calc_profit(
        self,
        action: int,
        sym: str,
        volume: float,
        price_open: float,
        price_close: float,
    ) -> float | None:
        del action, volume, price_open, price_close
        return self._ocp_values.get(sym)


def _mk_spec(
    *,
    bid: float,
    ask: float,
    point: float,
    digits: int,
    contract_size: float,
    tick_size: float,
    tick_value: float,
    volume_min: float = 0.01,
    volume_step: float = 0.01,
    volume_max: float = 100.0,
    swap_long: float = -1.5,
    swap_short: float = 0.5,
    swap_mode: int = 1,
    currency_profit: str = "USD",
    trade_calc_mode: int = 0,
) -> dict[str, Any]:
    return {
        "info": {
            "digits": digits,
            "point": point,
            "currency_profit": currency_profit,
            "trade_calc_mode": trade_calc_mode,
            "trade_contract_size": contract_size,
            "volume_min": volume_min,
            "volume_step": volume_step,
            "volume_max": volume_max,
            "trade_tick_size": tick_size,
            "trade_tick_value": tick_value,
            "trade_tick_value_loss": tick_value,
            "trade_stops_level": 10,
            "trade_freeze_level": 0,
            "swap_long": swap_long,
            "swap_short": swap_short,
            "swap_mode": swap_mode,
        },
        "tick": {"bid": bid, "ask": ask},
    }


def test_resolve_symbols_defaults_backward_compatible() -> None:
    assert resolve_symbols() == TARGET_SYMBOLS + CANDIDATE_SYMBOLS


def test_resolve_symbols_cli_comma_and_multi_arg_dedup() -> None:
    resolved = resolve_symbols(
        symbols_args=["eurgbp, GER40,EURJPY", "ger40", "XAGUSD"]
    )
    assert resolved == ("EURGBP", "GER40", "EURJPY", "XAGUSD")


def test_load_symbols_from_exp7_audit_config_contains_all_11_additional(
    tmp_path: Path,
) -> None:
    cfg_path = _write_audit_config_fixture(tmp_path)
    symbols = load_symbols_from_config(cfg_path)
    for req in REQUIRED_11_ADDITIONAL:
        assert req in symbols, f"Missing required symbol {req} from audit_config.json"
    assert "XAUUSD" in symbols
    assert "USDJPY" in symbols
    assert "NDX100" in symbols


def test_load_symbols_from_config_yaml_and_json_errors(tmp_path: Path) -> None:
    yaml_cfg = tmp_path / "syms.yaml"
    yaml_cfg.write_text("symbols:\n  - eurgbp\n  - ger40\n  - EURGBP\n", encoding="utf-8")
    assert load_symbols_from_config(yaml_cfg) == ("EURGBP", "GER40")

    bad_ext = tmp_path / "syms.txt"
    bad_ext.write_text("EURUSD\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported symbols config format"):
        load_symbols_from_config(bad_ext)

    with pytest.raises(FileNotFoundError):
        load_symbols_from_config(tmp_path / "missing.json")


def test_parity_classification_ok_deviation_and_unavailable() -> None:
    ok_res = evaluate_order_calc_profit_parity(
        bid=1.08000,
        point=0.00001,
        ref_lot=0.01,
        tick_size=0.00001,
        tick_value=1.0,
        contract_size=100000.0,
        raw_order_calc_profit=-1.0,
    )
    assert ok_res["status"] == "OK"
    assert ok_res["deviation_pct"] == pytest.approx(0.0)

    xau_dev = evaluate_order_calc_profit_parity(
        bid=3585.21,
        point=0.01,
        ref_lot=0.01,
        tick_size=0.01,
        tick_value=0.01,
        contract_size=100.0,
        raw_order_calc_profit=-1.0,
    )
    assert xau_dev["status"] == "DEVIATION"
    assert xau_dev["deviation_pct"] == pytest.approx(-99.0)

    xag_dev = evaluate_order_calc_profit_parity(
        bid=30.0,
        point=0.001,
        ref_lot=0.01,
        tick_size=0.001,
        tick_value=0.5,
        contract_size=5000.0,
        raw_order_calc_profit=-5.0,
    )
    assert xag_dev["status"] == "DEVIATION"
    assert xag_dev["deviation_pct"] == pytest.approx(-90.0)

    usoil_dev = evaluate_order_calc_profit_parity(
        bid=70.0,
        point=0.001,
        ref_lot=0.01,
        tick_size=0.001,
        tick_value=0.001,
        contract_size=1000.0,
        raw_order_calc_profit=-1.0,
    )
    assert usoil_dev["status"] == "DEVIATION"
    assert usoil_dev["deviation_pct"] == pytest.approx(-99.9)

    unavail = evaluate_order_calc_profit_parity(
        bid=1.08,
        point=0.00001,
        ref_lot=0.01,
        tick_size=0.00001,
        tick_value=1.0,
        contract_size=100000.0,
        raw_order_calc_profit=None,
    )
    assert unavail["status"] == "UNAVAILABLE"
    assert unavail["deviation_pct"] is None


def test_main_json_with_mocked_mt5_and_symbols_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = _write_audit_config_fixture(tmp_path)
    fake = _FakeMT5(
        specs={
            "EURGBP": _mk_spec(
                bid=0.85000,
                ask=0.85012,
                point=0.00001,
                digits=5,
                contract_size=100000.0,
                tick_size=0.00001,
                tick_value=1.25,
            ),
            "XAUUSD": _mk_spec(
                bid=3585.21,
                ask=3585.54,
                point=0.01,
                digits=2,
                contract_size=100.0,
                tick_size=0.01,
                tick_value=0.01,
            ),
            "USOIL": _mk_spec(
                bid=70.000,
                ask=70.030,
                point=0.001,
                digits=3,
                contract_size=1000.0,
                tick_size=0.001,
                tick_value=0.001,
            ),
        },
        ocp_values={"EURGBP": -1.25, "XAUUSD": -1.0, "USOIL": -1.0},
    )
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake)

    rc = main(["--json", "--symbols-config", str(cfg_path)])
    assert rc == 0
    assert fake.shutdown_called is True

    payload = json.loads(capsys.readouterr().out)
    for req in REQUIRED_11_ADDITIONAL:
        assert req in payload
    assert payload["EURGBP"]["available"] is True
    assert payload["EURGBP"]["order_calc_profit_parity"]["status"] == "OK"
    assert payload["XAUUSD"]["order_calc_profit_parity"]["status"] == "DEVIATION"
    assert payload["XAUUSD"]["order_calc_profit_parity"]["deviation_pct"] == pytest.approx(
        -99.0
    )
    assert payload["USOIL"]["order_calc_profit_parity"]["status"] == "DEVIATION"
    assert payload["USOIL"]["order_calc_profit_parity"]["deviation_pct"] == pytest.approx(
        -99.9
    )
    assert payload["GER40"]["available"] is False


def test_probe_symbol_specs_handles_missing_order_calc_profit() -> None:
    fake = _FakeMT5(
        specs={
            "EURUSD": _mk_spec(
                bid=1.08000,
                ask=1.08001,
                point=0.00001,
                digits=5,
                contract_size=100000.0,
                tick_size=0.00001,
                tick_value=1.0,
            ),
        },
        ocp_values={"EURUSD": None},
    )
    res = probe_symbol_specs(fake, symbols=("EURUSD",))
    assert res["EURUSD"]["sample_order_calc_profit_100pts_usd"] is None
    assert res["EURUSD"]["order_calc_profit_parity"]["status"] == "UNAVAILABLE"


def test_main_json_default_backward_compatible_and_help(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _FakeMT5(specs={}, ocp_values={})
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake)
    rc = main(["--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert tuple(payload.keys()) == TARGET_SYMBOLS + CANDIDATE_SYMBOLS

    with pytest.raises(SystemExit) as exc_info:
        main(["--help"])
    assert exc_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "--symbols" in help_text
    assert "--symbols-config" in help_text
