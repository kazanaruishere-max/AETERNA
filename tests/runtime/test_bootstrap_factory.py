"""Tests for generic multi-context runtime bootstrap factory (TASK-SEAM-02B1).

Module: tests.runtime.test_bootstrap_factory
Responsibility: Verify build_runtime_bundle composes XAUUSD and EURUSD-shaped
    InstrumentContext instances through the same generic factory path without
    XAUUSD hardcoding in core bootstrap logic.
Owner: aeterna-verifier
Tier: Tier A
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

import engine.runtime.bootstrap as bootstrap_module
from engine.analysis_engine.python.types import CandleDict
from engine.models import InstrumentContext
from engine.runtime.bootstrap import DataFrameStrategyAdapter, build_runtime_bundle


class _StubStrategyEvaluator:
    """Minimal StrategyEvaluator stub for generic factory verification."""

    def __init__(self, marker: str) -> None:
        self.marker = marker

    def evaluate_signals(
        self,
        m15_candles: list[CandleDict],
        h4_candles: list[CandleDict],
        macro: Any = None,
        sentiment: Any = None,
    ) -> list[Any]:
        return []


class _StubDataFrameStrategy:
    """Minimal DataFrame strategy stub returning NO_SIGNAL."""

    def evaluate_signal(self, m15_df: Any, h4_df: Any) -> Any:
        return MagicMock(signal_type="NO_SIGNAL")


def _make_mock_exness(symbol: str) -> MagicMock:
    client = MagicMock()
    client.symbol = symbol
    client.connected = True
    return client


def _make_mock_kronos() -> MagicMock:
    kronos = MagicMock()
    kronos.infer_regime.return_value = MagicMock(regime="RANGING")
    kronos.validate_context_window.return_value = True
    return kronos


def _xauusd_context() -> InstrumentContext:
    return InstrumentContext(
        instrument_id="XAUUSD",
        venue_id="exness_standard_mt5_local",
        venue_symbol="XAUUSDm",
        display_name="Gold vs US Dollar",
        strategy_id="volatility_breakout_v1",
        contract_size=100.0,
        tick_size=0.01,
        tick_value=1.0,
        min_lot=0.01,
        lot_step=0.01,
        pip_size=0.1,
        config_hash="sha256:xauusd_v1_contract",
    )


def _eurusd_context() -> InstrumentContext:
    return InstrumentContext(
        instrument_id="EURUSD",
        venue_id="exness_standard_mt5_local",
        venue_symbol="EURUSDm",
        display_name="Euro vs US Dollar",
        strategy_id="eurusd_stub_v1",
        contract_size=100000.0,
        tick_size=0.00001,
        tick_value=1.0,
        min_lot=0.01,
        lot_step=0.01,
        pip_size=0.0001,
        config_hash="sha256:eurusd_v1_stub",
    )


def test_build_runtime_bundle_xauusd_explicit_binding(tmp_path: Path) -> None:
    """XAUUSD context builds through generic factory with explicit evaluator binding."""
    xauusd = _xauusd_context()
    evaluator = DataFrameStrategyAdapter(_StubDataFrameStrategy())

    bundle = build_runtime_bundle(
        exness_client=_make_mock_exness("XAUUSDm"),
        control_bot=MagicMock(),
        admin_chat_id=123456,
        db_path=str(tmp_path / "xauusd.db"),
        strategy_evaluator=evaluator,  # type: ignore[arg-type]
        kronos_engine=_make_mock_kronos(),  # type: ignore[arg-type]
        instrument=xauusd,
    )

    assert bundle.instrument == xauusd
    assert bundle.execution_enabled is False
    assert bundle.runtime.symbol == "XAUUSDm"
    assert bundle.loop_a.symbol == "XAUUSDm"
    assert bundle.loop_b.symbol == "XAUUSDm"
    assert bundle.tracker.symbol == "XAUUSDm"


def test_build_runtime_bundle_eurusd_context_without_xauusd_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EURUSD-shaped context builds via same factory without importing XAUUSD strategy."""
    eurusd = _eurusd_context()
    monkeypatch.delitem(
        sys.modules, "instruments.xauusd.strategies.volatility_breakout", raising=False
    )

    bundle = build_runtime_bundle(
        exness_client=_make_mock_exness("EURUSDm"),
        control_bot=MagicMock(),
        admin_chat_id=123456,
        db_path=str(tmp_path / "eurusd.db"),
        strategy_factory=lambda: _StubStrategyEvaluator("eurusd"),  # type: ignore[arg-type,return-value]
        kronos_engine=_make_mock_kronos(),  # type: ignore[arg-type]
        instrument=eurusd,
    )

    assert "instruments.xauusd.strategies.volatility_breakout" not in sys.modules
    assert bundle.instrument == eurusd
    assert bundle.execution_enabled is False
    assert bundle.runtime.symbol == "EURUSDm"
    assert bundle.loop_a.symbol == "EURUSDm"
    assert bundle.loop_b.symbol == "EURUSDm"
    assert bundle.tracker.symbol == "EURUSDm"


def test_build_runtime_bundle_fails_closed_without_evaluator_for_context(
    tmp_path: Path,
) -> None:
    """Passing InstrumentContext without evaluator or factory must fail closed."""
    eurusd = _eurusd_context()

    with pytest.raises(ValueError, match="strategy_evaluator or strategy_factory"):
        build_runtime_bundle(
            exness_client=_make_mock_exness("EURUSDm"),
            control_bot=MagicMock(),
            admin_chat_id=123456,
            db_path=str(tmp_path / "fail_closed.db"),
            kronos_engine=_make_mock_kronos(),  # type: ignore[arg-type]
            instrument=eurusd,
        )


@pytest.mark.parametrize("symbol", ["EURUSDm", "XAUUSDm"])
def test_build_runtime_bundle_fails_closed_without_evaluator_for_symbol(
    tmp_path: Path, symbol: str
) -> None:
    """Any symbol without InstrumentContext or explicit evaluator must fail closed."""
    with pytest.raises(ValueError, match="strategy_evaluator or strategy_factory"):
        build_runtime_bundle(
            exness_client=_make_mock_exness(symbol),
            control_bot=MagicMock(),
            admin_chat_id=123456,
            db_path=str(tmp_path / f"fail_{symbol}.db"),
            symbol=symbol,
            kronos_engine=_make_mock_kronos(),  # type: ignore[arg-type]
        )


def test_bootstrap_has_no_xauusd_shim_or_importlib() -> None:
    """Source guard: bootstrap core must remain free of XAUUSD shims and importlib."""
    bootstrap_path = Path(bootstrap_module.__file__ or "").resolve()
    source = bootstrap_path.read_text(encoding="utf-8")

    assert "xauusd" not in source.lower()
    assert "volatility_breakout" not in source
    assert "importlib" not in source


def test_dataframe_strategy_adapter_filters_no_signal() -> None:
    """DataFrameStrategyAdapter converts CandleDicts and filters NO_SIGNAL uniformly."""
    adapter = DataFrameStrategyAdapter(_StubDataFrameStrategy())
    candles = [
        CandleDict(
            timestamp_utc="2026-12-07T00:00:00Z",
            open=1.0850,
            high=1.0860,
            low=1.0840,
            close=1.0855,
            tick_volume=100,
        )
    ]

    assert adapter.evaluate_signals(candles, candles) == []
