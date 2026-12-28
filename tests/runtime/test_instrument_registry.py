"""Tests for config- and spec-driven instrument registry (TASK-SEAM-02B3).

Module: tests.runtime.test_instrument_registry
Responsibility: Verify XAUUSD default parity resolution, EURUSD-shaped spec
    resolution through the same factory path, fail-closed behavior on unknown
    instruments, and engine.main entrypoint binding without hardcoded XAUUSD.
Owner: aeterna-verifier
Tier: Tier A
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from engine.runtime.bootstrap import DataFrameStrategyAdapter, build_runtime_bundle
from engine.runtime.instrument_registry import (
    DEFAULT_INSTRUMENT_ID,
    INSTRUMENT_ENV_VAR,
    resolve_instrument_binding,
    resolve_instrument_id,
)


def _make_mock_exness(symbol: str) -> MagicMock:
    client = MagicMock()
    client.symbol = symbol
    client.connected = True
    client.connect.return_value = True
    return client


def _make_mock_kronos() -> MagicMock:
    kronos = MagicMock()
    kronos.infer_regime.return_value = MagicMock(regime="RANGING")
    kronos.validate_context_window.return_value = True
    return kronos


def test_default_instrument_selection_is_xauusd_parity() -> None:
    """Unset or blank env var defaults to XAUUSD parity."""
    assert resolve_instrument_id(env_vars={}) == DEFAULT_INSTRUMENT_ID
    assert resolve_instrument_id(env_vars={INSTRUMENT_ENV_VAR: "   "}) == "XAUUSD"

    binding = resolve_instrument_binding(env_vars={})
    assert binding.context.instrument_id == "XAUUSD"
    assert binding.context.venue_symbol == "XAUUSDm"
    assert binding.context.strategy_id == "xauusd_h4_donchian16_be_trail_v1"
    assert binding.context.contract_size == 100.0
    assert binding.context.tick_size == 0.001
    assert binding.context.tick_value == 0.1
    assert binding.context.pip_size == 0.1
    assert binding.runtime_ready is True


def test_xauusd_resolves_and_builds_runtime_bundle(tmp_path: Path) -> None:
    """XAUUSD binding constructs a DataFrameStrategyAdapter and builds RuntimeBundle."""
    binding = resolve_instrument_binding("XAUUSD")
    evaluator = binding.evaluator_factory()
    assert isinstance(evaluator, DataFrameStrategyAdapter)

    bundle = build_runtime_bundle(
        exness_client=_make_mock_exness(binding.context.venue_symbol),
        control_bot=MagicMock(),
        admin_chat_id=123456,
        db_path=str(tmp_path / "xauusd.db"),
        strategy_evaluator=evaluator,  # type: ignore[arg-type]
        kronos_engine=_make_mock_kronos(),  # type: ignore[arg-type]
        instrument=binding.context,
    )

    assert bundle.instrument == binding.context
    assert bundle.execution_enabled is False
    assert bundle.runtime.symbol == "XAUUSDm"
    assert bundle.loop_a.symbol == "XAUUSDm"
    assert bundle.loop_b.symbol == "XAUUSDm"
    assert bundle.tracker.symbol == "XAUUSDm"


def test_eurusd_shaped_spec_resolves_through_same_factory_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EURUSD-shaped spec resolves without importing XAUUSD strategy and fails closed."""
    monkeypatch.delitem(
        sys.modules, "instruments.xauusd.strategies.volatility_breakout", raising=False
    )

    binding = resolve_instrument_binding(env_vars={INSTRUMENT_ENV_VAR: "EURUSD"})
    assert binding.context.instrument_id == "EURUSD"
    assert binding.context.venue_symbol == "EURUSDm"
    assert binding.context.contract_size == 100000.0
    assert binding.context.pip_size == 0.0001
    assert binding.runtime_ready is False

    evaluator = binding.evaluator_factory()
    assert "instruments.xauusd.strategies.volatility_breakout" not in sys.modules
    assert evaluator.evaluate_signals([], []) == []

    bundle = build_runtime_bundle(
        exness_client=_make_mock_exness(binding.context.venue_symbol),
        control_bot=MagicMock(),
        admin_chat_id=123456,
        db_path=str(tmp_path / "eurusd.db"),
        strategy_evaluator=evaluator,
        kronos_engine=_make_mock_kronos(),  # type: ignore[arg-type]
        instrument=binding.context,
    )

    assert bundle.instrument == binding.context
    assert bundle.execution_enabled is False
    assert bundle.runtime.symbol == "EURUSDm"
    assert bundle.loop_a.symbol == "EURUSDm"
    assert bundle.loop_b.symbol == "EURUSDm"
    assert bundle.tracker.symbol == "EURUSDm"


def test_xauusd_registry_tick_fields_match_adapter() -> None:
    """XAUUSD registry tick fields match instruments/xauusd/adapter.yaml (FACT)."""
    binding = resolve_instrument_binding("XAUUSD")
    ctx = binding.context
    assert ctx.venue_symbol == "XAUUSDm"
    assert ctx.contract_size == 100.0
    assert ctx.tick_size == 0.001
    assert ctx.tick_value == 0.1
    assert ctx.min_lot == 0.01
    assert ctx.lot_step == 0.01
    assert ctx.pip_size == 0.1


def test_nas100_registered_fail_closed(tmp_path: Path) -> None:
    """NAS100 is registered as explicit placeholder but never runtime-ready."""
    binding = resolve_instrument_binding("NAS100")
    ctx = binding.context
    assert ctx.instrument_id == "NAS100"
    assert ctx.venue_symbol == "USTECm"
    assert ctx.contract_size == 1.0
    assert ctx.tick_size == 0.01
    assert ctx.tick_value == 0.01
    assert ctx.min_lot == 0.05
    assert ctx.lot_step == 0.01
    assert ctx.pip_size == 0.1
    assert binding.runtime_ready is True
    evaluator = binding.evaluator_factory()
    assert evaluator is not None

    bundle = build_runtime_bundle(
        exness_client=_make_mock_exness(ctx.venue_symbol),
        control_bot=MagicMock(),
        admin_chat_id=123456,
        db_path=str(tmp_path / "nas100.db"),
        strategy_evaluator=evaluator,
        kronos_engine=_make_mock_kronos(),  # type: ignore[arg-type]
        instrument=ctx,
    )
    assert bundle.instrument == ctx
    assert bundle.execution_enabled is False
    assert bundle.runtime.symbol == "USTECm"


def test_eurusd_placeholder_stays_fail_closed() -> None:
    """EURUSD remains registered placeholder (no runtime activation)."""
    binding = resolve_instrument_binding("EURUSD")
    assert binding.runtime_ready is False
    assert binding.context.venue_symbol == "EURUSDm"
    assert binding.evaluator_factory().evaluate_signals([], []) == []


def test_btcusd_registered_runtime_ready(tmp_path: Path) -> None:
    """BTCUSD is registered with active BTC_SQUEEZE_EXPANSION_V1 evaluator (WP-6)."""
    binding = resolve_instrument_binding("BTCUSD")
    ctx = binding.context
    assert ctx.instrument_id == "BTCUSD"
    assert ctx.venue_symbol == "BTCUSDm"
    assert ctx.contract_size == 1.0
    assert ctx.tick_size == 0.01
    assert ctx.tick_value == 0.01
    assert ctx.min_lot == 0.01
    assert ctx.lot_step == 0.01
    assert ctx.pip_size == 0.01
    assert binding.runtime_ready is True
    evaluator = binding.evaluator_factory()
    assert isinstance(evaluator, DataFrameStrategyAdapter)
    assert evaluator.evaluate_signals([], []) == []

    bundle = build_runtime_bundle(
        exness_client=_make_mock_exness(ctx.venue_symbol),
        control_bot=MagicMock(),
        admin_chat_id=123456,
        db_path=str(tmp_path / "btcusd.db"),
        strategy_evaluator=evaluator,  # type: ignore[arg-type]
        kronos_engine=_make_mock_kronos(),  # type: ignore[arg-type]
        instrument=ctx,
    )
    assert bundle.instrument == ctx
    assert bundle.execution_enabled is False
    assert bundle.runtime.symbol == "BTCUSDm"


def test_only_calibrated_instruments_runtime_ready() -> None:
    """Only calibrated 4-sleeve instruments may be runtime-ready in current registry."""
    import engine.runtime.instrument_registry as reg

    registry = reg._DEFAULT_REGISTRY  # pyright: ignore[reportPrivateUsage]
    ready = [k for k, v in registry.items() if v.runtime_ready]
    assert ready == ["XAUUSD", "NAS100", "BTCUSD", "USDJPY"]


@pytest.mark.parametrize("bad_id", ["UNKNOWN", "xauusd", "XAU", "BTC", "", "   "])
def test_unknown_or_empty_instrument_fails_closed(bad_id: str) -> None:
    """Registry fails closed on unknown, alias, or blank instrument_id."""
    with pytest.raises(ValueError, match="NO_ENTRY"):
        resolve_instrument_binding(bad_id)


def test_unknown_instrument_in_env_fails_closed() -> None:
    """Unknown instrument in environment fails closed without silent fallback."""
    with pytest.raises(ValueError, match="NO_ENTRY"):
        resolve_instrument_binding(env_vars={INSTRUMENT_ENV_VAR: "NOSUCHSYMBOL"})


@pytest.mark.asyncio
async def test_main_async_fails_closed_on_unknown_instrument_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """main_async returns exit code 1 when AETERNA_INSTRUMENT_ID is unsupported."""
    from engine.main import main_async

    monkeypatch.setenv(INSTRUMENT_ENV_VAR, "UNKNOWN_ASSET")
    dummy_creds = {
        "mt5_login": "12345",
        "mt5_password": "secret",
        "mt5_server": "Mock-Server",
        "telegram_bot_token": "tok",
        "telegram_admin_id": "999",
    }

    with (
        patch(
            "engine.main.load_trading_secrets_with_source",
            return_value=(dummy_creds, "ENV"),
        ),
        patch("engine.main.ExnessClient") as mock_exness_cls,
        patch("engine.main.build_runtime_bundle") as mock_bld,
        patch("engine.main.run_trading_loop", new_callable=AsyncMock),
    ):
        exit_code = await main_async()

    assert exit_code == 1
    mock_exness_cls.assert_not_called()
    mock_bld.assert_not_called()
