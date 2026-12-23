# pyright: reportPrivateUsage=false
"""Unit tests for WP-1 Critical Wiring & Unit Bug Fixes.

Covers:
1. Go Watchdog IPC port parity (20129 default + SSOT env override).
2. drawdown_pct 0.0-1.0 ratio parity between build_ledger_snapshot and UniversalSizer.
3. Live news_state & spread_state forwarding in RuntimeService + RECOVERY_CHECK block in Loop B.
4. ExnessClient non-sticky connected state + server/trade_mode fail-closed guards.
5. probe_prop_specs preservation of VERIFIED_TRIAL_FILL fields on re-probe.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from engine.execution.pipeline import (
    DEFAULT_WATCHDOG_BIND_ADDR,
    DEFAULT_WATCHDOG_URL,
    resolve_watchdog_url,
)
from engine.ingestion.python.exness_client import ExnessClient, ExnessIngestionError
from engine.main import build_ledger_snapshot
from engine.models import SignalObservationRecord
from engine.risk_gate.universal_sizer import (
    AdapterContract,
    SizingRequest,
    calculate_lot,
)
from engine.runtime.loop_b import AnalysisLoopB
from engine.runtime.runtime_service import RuntimeService
from scripts.probe_prop_specs import NEEDS_MANUAL_VERIFY, run_prop_probe


def _valid_adapter() -> AdapterContract:
    return AdapterContract(
        instrument_id="XAUUSD",
        venue_symbol="XAUUSD",
        contract_size=Decimal(100),
        tick_size=Decimal("0.01"),
        tick_value=Decimal(1),
        min_lot=Decimal("0.01"),
        lot_step=Decimal("0.01"),
        max_lot=Decimal(100),
        risk_cap_pct=Decimal("0.005"),
        max_daily_loss_pct=Decimal("0.02"),
        max_drawdown_pct=Decimal("0.10"),
        session_verified=True,
        cost_model_complete=True,
    )


def test_watchdog_url_default_and_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AETERNA_WATCHDOG_URL", raising=False)
    monkeypatch.delenv("AETERNA_WATCHDOG_BIND_ADDR", raising=False)
    assert DEFAULT_WATCHDOG_BIND_ADDR == "127.0.0.1:20129"
    assert DEFAULT_WATCHDOG_URL == "http://127.0.0.1:20129/v1/validate_order"
    assert resolve_watchdog_url() == DEFAULT_WATCHDOG_URL

    monkeypatch.setenv("AETERNA_WATCHDOG_BIND_ADDR", "127.0.0.1:20222")
    assert resolve_watchdog_url() == "http://127.0.0.1:20222/v1/validate_order"

    monkeypatch.setenv("AETERNA_WATCHDOG_URL", "http://127.0.0.1:20333/custom")
    assert resolve_watchdog_url() == "http://127.0.0.1:20333/custom"


def test_drawdown_ratio_003_allows_and_010_blocks_in_universal_sizer() -> None:
    acc_3pct = SimpleNamespace(equity=48500.0, profit=-1500.0)
    led_3pct = build_ledger_snapshot(acc_3pct, [], day_open_equity_usd=Decimal(50000))
    assert led_3pct.drawdown_pct == Decimal("0.03")
    dec_3pct = calculate_lot(
        SizingRequest(
            adapter=_valid_adapter(),
            ledger=led_3pct,
            entry_price=Decimal(2650),
            sl_price=Decimal(2635),
            tp_price=Decimal(2695),
            multiplier=Decimal(1),
            news_state="NORMAL",
            spread_state="NORMAL",
        )
    )
    assert dec_3pct.allowed is True
    assert dec_3pct.lot_size > Decimal(0)

    acc_10pct = SimpleNamespace(equity=45000.0, profit=-5000.0)
    led_10pct = build_ledger_snapshot(acc_10pct, [], day_open_equity_usd=Decimal(50000))
    assert led_10pct.drawdown_pct == Decimal("0.10")
    dec_10pct = calculate_lot(
        SizingRequest(
            adapter=_valid_adapter(),
            ledger=led_10pct,
            entry_price=Decimal(2650),
            sl_price=Decimal(2635),
            tp_price=Decimal(2695),
            multiplier=Decimal(1),
            news_state="NORMAL",
            spread_state="NORMAL",
        )
    )
    assert dec_10pct.allowed is False
    assert dec_10pct.reason_code == "risk_cap_breached"


def test_loop_b_state_gate_blocks_recovery_check_and_unknown() -> None:
    loop_b = AnalysisLoopB.__new__(AnalysisLoopB)
    loop_b.state_machine = SimpleNamespace(state="NORMAL")  # type: ignore[assignment]
    assert loop_b._state_gate() is None

    loop_b.state_machine = SimpleNamespace(state="PRE_NEWS_WATCH")  # type: ignore[assignment]
    assert loop_b._state_gate() == "state_machine_pre_news"

    loop_b.state_machine = SimpleNamespace(state="PAUSED")  # type: ignore[assignment]
    assert loop_b._state_gate() == "state_machine_paused"

    loop_b.state_machine = SimpleNamespace(state="RECOVERY_CHECK")  # type: ignore[assignment]
    assert loop_b._state_gate() == "state_machine_paused"

    loop_b.state_machine = SimpleNamespace(state="UNKNOWN")  # type: ignore[assignment]
    assert loop_b._state_gate() == "state_machine_paused"


def _make_runtime_service(
    state_machine: object | None, pipeline: MagicMock
) -> RuntimeService:
    return RuntimeService(
        loop_a=SimpleNamespace(state_machine=None),
        loop_b=SimpleNamespace(state_machine=state_machine),
        virtual_tracker=MagicMock(),
        dashboard=MagicMock(),
        db_manager=MagicMock(),
        symbol="XAUUSD",
        execution_enabled=True,
        execution_pipeline=pipeline,
        ledger_provider=lambda: object(),
        spread_provider=lambda: 0.25,
        confidence_provider=lambda _sid: 0.80,
    )


def _sample_obs() -> SignalObservationRecord:
    return SignalObservationRecord(
        signal_id="SIG-WP1-001",
        symbol="XAUUSD",
        bar_ts=1_700_000_000,
        strategy_id="xauusd_h4_donchian16_be_trail_v1",
        order_type="BUY",
        state="OPEN",
        entry_px=2650.0,
        sl_px=2635.0,
        tp_px=2695.0,
        lot_virtual=0.01,
    )


def test_runtime_service_forwards_live_news_and_spread_states() -> None:
    card = SimpleNamespace(regime_bias="TRENDING")
    obs = _sample_obs()

    # Missing state_machine -> fail-closed UNKNOWN
    pipe_missing = MagicMock()
    svc_missing = _make_runtime_service(None, pipe_missing)
    svc_missing._dispatch_optional_downstream(obs, card)  # type: ignore[arg-type]
    _, kwargs = pipe_missing.execute_candidate.call_args
    assert kwargs["news_state"] == "UNKNOWN"
    assert kwargs["spread_state"] == "UNKNOWN"

    # RECOVERY_CHECK forwarded explicitly
    pipe_rec = MagicMock()
    svc_rec = _make_runtime_service(
        SimpleNamespace(state="RECOVERY_CHECK", z_score=0.5, z_threshold_pause=3.0),
        pipe_rec,
    )
    svc_rec._dispatch_optional_downstream(obs, card)  # type: ignore[arg-type]
    args, kwargs = pipe_rec.execute_candidate.call_args
    assert kwargs["news_state"] == "RECOVERY_CHECK"
    assert kwargs["spread_state"] == "RECOVERY_CHECK"
    assert args[0].state_machine_state == "RECOVERY_CHECK"

    # NORMAL news but spread spike Z >= threshold
    pipe_spike = MagicMock()
    svc_spike = _make_runtime_service(
        SimpleNamespace(state="NORMAL", z_score=3.5, z_threshold_pause=3.0),
        pipe_spike,
    )
    svc_spike._dispatch_optional_downstream(obs, card)  # type: ignore[arg-type]
    _, kwargs = pipe_spike.execute_candidate.call_args
    assert kwargs["news_state"] == "NORMAL"
    assert kwargs["spread_state"] == "SPIKE"


def test_exness_client_non_sticky_and_server_trade_mode_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeMt5:
        TIMEFRAME_M15 = 15

        def __init__(
            self,
            *,
            server: str = "FundingPips-Trial",
            trade_mode: int = 0,
            login: int = 12345,
            symbol_ok: bool = True,
            rates: list[object] | None = None,
            terminal_connected: bool = True,
        ) -> None:
            self._server = server
            self._trade_mode = trade_mode
            self._login = login
            self._symbol_ok = symbol_ok
            self._rates = rates
            self._terminal_connected = terminal_connected

        def initialize(self) -> bool:
            return True

        def last_error(self) -> tuple[int, str]:
            return (1, "err")

        def account_info(self) -> SimpleNamespace:
            return SimpleNamespace(
                login=self._login, server=self._server, trade_mode=self._trade_mode
            )

        def symbol_info(self, symbol: str) -> SimpleNamespace | None:
            return SimpleNamespace(name=symbol) if self._symbol_ok else None

        def terminal_info(self) -> SimpleNamespace:
            return SimpleNamespace(connected=self._terminal_connected)

        def copy_rates_from_pos(
            self, symbol: str, tf: int, pos: int, count: int
        ) -> list[object] | None:
            return self._rates

    # Missing symbol must leave connected=False
    fake_missing_sym = _FakeMt5(symbol_ok=False)
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake_missing_sym)
    client = ExnessClient(
        login=12345, server="FundingPips-Trial", symbol="NDX100", expected_trade_mode=0
    )
    assert client.connect() is False
    assert client.connected is False

    # Wrong server must fail closed even when login matches
    fake_wrong_srv = _FakeMt5(server="Exness-MT5Real")
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake_wrong_srv)
    assert client.connect() is False
    assert client.connected is False

    # Wrong trade_mode must fail closed
    fake_wrong_mode = _FakeMt5(server="FundingPips-Trial", trade_mode=2)
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake_wrong_mode)
    assert client.connect() is False
    assert client.connected is False

    # Matching FundingPips-Trial demo connects cleanly, then drops on copy_rates failure
    fake_ok = _FakeMt5(server="FundingPips-Trial", trade_mode=0, rates=None)
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake_ok)
    assert client.connect() is True
    assert client.connected is True

    fake_ok._terminal_connected = False
    assert client.is_terminal_alive() is False
    assert client.connected is False

    # Reconnect and verify copy_rates failure resets connected=False
    fake_ok._terminal_connected = True
    assert client.connect() is True
    with pytest.raises(ExnessIngestionError):
        client.fetch_recent_candles("M15", count=10)
    assert client.connected is False


def test_probe_prop_specs_preserves_verified_trial_fill(tmp_path: Path) -> None:
    prop_yaml = tmp_path / "cost_models_fundingpips_50k.yaml"
    prop_yaml.write_text(
        yaml.safe_dump(
            {
                "version": "1.0.0",
                "broker_id": "fundingpips",
                "challenge_rules_50k": {
                    "ea_allowed_rule": "rule",
                    "news_trading_rule": "rule",
                },
                "instruments": {
                    "BTCUSD": {
                        "broker_symbol": "BTCUSD",
                        "commission_bps_rt": 4.0,
                        "commission_status": "VERIFIED_TRIAL_FILL",
                        "commission_evidence": "deal 21707246/21707279",
                        "slippage_bps": 4.0,
                    },
                    "NAS100": {
                        "broker_symbol": "NDX100",
                        "commission_bps_rt": 0.0,
                        "slippage_bps": 0.18,
                    },
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    def _mk_sym(bid: float, point: float, cs: float) -> SimpleNamespace:
        return SimpleNamespace(
            digits=2,
            point=point,
            trade_tick_size=point,
            trade_tick_value=point * cs,
            trade_contract_size=cs,
            volume_min=0.01,
            volume_step=0.01,
            trade_stops_level=0,
            currency_profit="USD",
            bid=bid,
            ask=bid + point,
            swap_mode=1,
            swap_long=-1.0,
            swap_short=0.5,
            swap_rollover3days=3,
        )

    class _FakeProbeMt5:
        COPY_TICKS_ALL = 1

        def initialize(self) -> bool:
            return True

        def shutdown(self) -> None:
            return None

        def last_error(self) -> tuple[int, str]:
            return (0, "ok")

        def account_info(self) -> SimpleNamespace:
            return SimpleNamespace(
                company="FundingPips Corp",
                server="FundingPips-Trial",
                login=1,
                balance=50000.0,
            )

        def symbol_select(self, _s: str, _sel: bool) -> bool:
            return True

        def symbol_info(self, sym: str) -> SimpleNamespace | None:
            if sym == "BTCUSD":
                return _mk_sym(47000.0, 0.01, 1.0)
            if sym == "NDX100":
                return _mk_sym(27000.0, 0.01, 20.0)
            return None

        def symbol_info_tick(self, sym: str) -> SimpleNamespace | None:
            if sym == "BTCUSD":
                return SimpleNamespace(bid=47000.0, ask=47020.0)
            if sym == "NDX100":
                return SimpleNamespace(bid=27000.0, ask=27001.0)
            return None

        def copy_ticks_from(
            self, sym: str, _dt: object, _cnt: int, _flags: int
        ) -> list[dict[str, float]]:
            if sym == "BTCUSD":
                return [{"bid": 47000.0, "ask": 47020.0}]
            return [{"bid": 27000.0, "ask": 27001.0}]

    run_prop_probe(
        broker_id="fundingpips",
        prop_yaml=prop_yaml,
        mt5_module=_FakeProbeMt5(),
        now_utc=datetime(2026, 12, 23, 6, 0, 0, tzinfo=UTC),
    )
    updated = yaml.safe_load(prop_yaml.read_text(encoding="utf-8"))
    btc = updated["instruments"]["BTCUSD"]
    assert btc["commission_status"] == "VERIFIED_TRIAL_FILL"
    assert btc["commission_bps_rt"] == 4.0
    assert btc["commission_evidence"] == "deal 21707246/21707279"
    assert btc["slippage_bps"] == NEEDS_MANUAL_VERIFY

    nas = updated["instruments"]["NAS100"]
    assert nas["commission_bps_rt"] == NEEDS_MANUAL_VERIFY
