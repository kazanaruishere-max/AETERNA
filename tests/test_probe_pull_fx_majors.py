# pyright: reportMissingTypeStubs=false, reportUnknownMemberType=false, reportPrivateUsage=false
"""Unit tests for read-only MT5 FX Majors probe & pull (mocked MT5, zero network/live calls)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import yaml

from engine.shared.cost_model import load_cost_model
from scripts.probe_pull_fx_majors import (
    _compute_proportional_swap_bps,
    run_probe_and_pull,
)


class _FakeMT5:
    """Minimal read-only MetaTrader5 mock (exposes NO order_send/PositionModify)."""

    TIMEFRAME_H1 = 16385
    TIMEFRAME_H4 = 16388
    COPY_TICKS_INFO = 1

    def __init__(self, symbols: dict[str, SimpleNamespace], ticks: dict[str, list[dict[str, float]]]) -> None:
        self._symbols = symbols
        self._ticks = ticks
        self.shutdown_called = False

    def initialize(self) -> bool:
        return True

    def shutdown(self) -> None:
        self.shutdown_called = True

    def last_error(self) -> tuple[int, str]:
        return (0, "OK")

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

    def copy_rates_range(self, symbol: str, timeframe: int, date_from: datetime, date_to: datetime) -> list[dict[str, Any]]:
        if symbol not in self._symbols:
            return []
        del date_to
        if date_from.year < 2024:
            return []
        base_ts = int(date_from.timestamp())
        step = 3600 if timeframe == self.TIMEFRAME_H1 else 14400
        return [
            {
                "time": base_ts + i * step,
                "open": 1.25 + i * 0.0001,
                "high": 1.251 + i * 0.0001,
                "low": 1.249 + i * 0.0001,
                "close": 1.2505 + i * 0.0001,
                "tick_volume": 100 + i,
                "spread": 10,
                "real_volume": 0,
            }
            for i in range(5)
        ]


def _sym_info(
    *,
    digits: int,
    point: float,
    tick_size: float,
    tick_value: float,
    bid: float,
    swap_long: float,
    swap_short: float,
    triple_day: int = 3,
    currency_profit: str = "USD",
) -> SimpleNamespace:
    return SimpleNamespace(
        visible=True,
        trade_mode=4,
        digits=digits,
        point=point,
        trade_tick_size=tick_size,
        trade_tick_value=tick_value,
        trade_contract_size=100000.0,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=200.0,
        trade_stops_level=0,
        currency_base="USD" if currency_profit != "USD" else "GBP",
        currency_profit=currency_profit,
        currency_margin="USD",
        spread_float=True,
        bid=bid,
        ask=bid + 10 * point,
        spread=10,
        swap_mode=1,  # SYMBOL_SWAP_MODE_POINTS
        swap_long=swap_long,
        swap_short=swap_short,
        swap_rollover3days=triple_day,
    )


def test_proportional_swap_bps_non_usd_quote_currency_invariant() -> None:
    # USDJPYm @ 155.00, point=0.001, swap_short=-24.0 pts (swap_mode=1 = POINTS) -> -1.5484 bps
    bps, method = _compute_proportional_swap_bps(
        swap_raw=-24.0, swap_mode=1, point=0.001, ref_price=155.0
    )
    assert method == "MT5_POINTS_PROPORTIONAL_BPS"
    assert bps == -1.5484

    # Disabled swap mode (0) -> 0.0 bps explicitly
    bps_dis, method_dis = _compute_proportional_swap_bps(
        swap_raw=-99.0, swap_mode=0, point=0.001, ref_price=155.0
    )
    assert bps_dis == 0.0
    assert method_dis == "MT5_SWAP_DISABLED"

    # Unknown swap mode must NOT silently fabricate bps
    bps_unk, method_unk = _compute_proportional_swap_bps(
        swap_raw=-12.0, swap_mode=99, point=0.001, ref_price=155.0
    )
    assert bps_unk is None
    assert method_unk == "UNVERIFIED_SWAP_MODE_99"


def test_run_probe_and_pull_mock_writes_adapters_cost_ssot_and_parquets(tmp_path: Path) -> None:
    cost_dir = tmp_path / "config"
    cost_dir.mkdir(parents=True)
    cost_yaml = cost_dir / "cost_models.yaml"
    cost_yaml.write_text(
        yaml.safe_dump(
            {
                "version": "1.0.0",
                "global_safety_ceilings": {
                    "risk_per_trade_pct_max": 0.005,
                    "max_daily_loss_pct_max": 0.02,
                    "max_drawdown_pct_max": 0.10,
                    "p95_max_dd_pct_target": 6.0,
                },
                "instruments": {},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    syms = {
        "USDJPYm": _sym_info(
            digits=3, point=0.001, tick_size=0.001, tick_value=0.645,
            bid=155.0, swap_long=11.5, swap_short=-24.0, currency_profit="JPY",
        ),
        "GBPUSDm": _sym_info(
            digits=5, point=0.00001, tick_size=0.00001, tick_value=1.0,
            bid=1.25, swap_long=-4.2, swap_short=-1.1, currency_profit="USD",
        ),
        "USDCHFm": _sym_info(
            digits=5, point=0.00001, tick_size=0.00001, tick_value=1.12,
            bid=0.89, swap_long=4.5, swap_short=-12.0, currency_profit="CHF",
        ),
        "AUDUSDm": _sym_info(
            digits=5, point=0.00001, tick_size=0.00001, tick_value=1.0,
            bid=0.65, swap_long=-3.1, swap_short=-1.0, currency_profit="USD",
        ),
        "USDCADm": _sym_info(
            digits=5, point=0.00001, tick_size=0.00001, tick_value=0.71,
            bid=1.41, swap_long=2.2, swap_short=-9.5, currency_profit="CAD",
        ),
        # NZDUSDm intentionally omitted to verify graceful UNAVAILABLE reporting
    }
    ticks = {
        "USDJPYm": [{"bid": 155.0, "ask": 155.010}, {"bid": 155.0, "ask": 155.012}],
        "GBPUSDm": [{"bid": 1.25, "ask": 1.25010}, {"bid": 1.25, "ask": 1.25012}],
        "USDCHFm": [{"bid": 0.89, "ask": 0.89012}],
        "AUDUSDm": [{"bid": 0.65, "ask": 0.65010}],
        "USDCADm": [{"bid": 1.41, "ask": 1.41014}],
    }
    fake_mt5 = _FakeMT5(syms, ticks)
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)

    report = run_probe_and_pull(root=tmp_path, start_year=2023, mt5_module=fake_mt5, now_utc=now)
    assert fake_mt5.shutdown_called is True
    assert report["symbols"]["NZDUSDm"]["spec"]["available"] is False
    assert "instruments/usdjpy/adapter.yaml" in report["adapters_written"]
    assert "instruments/gbpusd/adapter.yaml" in report["adapters_written"]
    assert len(report["cost_models_updated"]) == 5

    # Verify non-USD tick_value preserved (not hardcoded 1.0)
    jpy_adapter = yaml.safe_load((tmp_path / "instruments/usdjpy/adapter.yaml").read_text(encoding="utf-8"))
    assert jpy_adapter["contract_spec"]["tick_value"] == 0.645
    assert jpy_adapter["contract_spec"]["quote_currency"] == "JPY"

    # Verify SSOT loader round-trip succeeds for all 5 available symbols
    jpy_model = load_cost_model("USDJPYm", config_path=cost_yaml)
    assert jpy_model.swap_short_bps_per_night == -1.5484
    assert jpy_model.swap_long_bps_per_night == 0.7419

    # Verify parquets written for pull symbols (not USDJPYm spec-only)
    gbp_h1 = tmp_path / "data/historical/gbpusdm_h1.parquet"
    assert gbp_h1.is_file()
    assert not (tmp_path / "data/historical/usdjpym_h1.parquet").exists()
    df = pd.read_parquet(gbp_h1)
    assert len(df) == 15  # 2024, 2025, 2026 * 5 bars each
    assert list(df.columns) == ["timestamp_utc", "open", "high", "low", "close", "tick_volume", "spread", "real_volume"]
    assert report["symbols"]["GBPUSDm"]["history"]["H1"]["status"] == "SHORT_HISTORY"
