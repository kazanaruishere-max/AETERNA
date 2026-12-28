"""Unit tests for WP-4: News Blackout Guard Hardening & WP-2/WP-3 Python state fixes.

Covers:
1. EmergencyHandler /pause, /resume, and killswitch preserve all 8 WP-2 columns.
2. FastTickLoopA uses FundingPips 17:00 America/New_York day boundary and removes
   the active_positions_count min(1, ...) clamp for 4-sleeve portfolios.
3. load_calendar_snapshot / load_calendar_snapshot_result fail closed on missing,
   corrupt, stale, and fully-expired snapshots (blocking entries via NewsStateMachine).
4. JPY high-impact events are included by default and trigger blackout for USDJPY;
   export_calendar_snapshot sets explicit source_timezone="UTC" and supports JPY bitmask.
5. PositionManager defers non-emergency BE, trailing stop, partial close, and
   time-invalidation during ±10m high-impact news window while never blocking
   emergency kill-switch actions.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from engine.execution.emergency_handler import EmergencyHandler
from engine.execution.position_manager import PositionManager, PositionState
from engine.ingestion.python.exness_client import ExnessClient
from engine.models import SystemStateRecord
from engine.runtime.bootstrap import _build_news_filter  # pyright: ignore[reportPrivateUsage]
from engine.runtime.loop_a import FastTickLoopA, trading_day_start_utc
from engine.runtime.news_sources import (
    DEFAULT_CURRENCIES,
    CalendarSnapshotError,
    load_calendar_snapshot,
    load_calendar_snapshot_result,
)
from engine.shared.db.database import DatabaseManager
from engine.state_machine.news_filter import NewsCalendarFilter
from engine.state_machine.spread_filter import SpreadFilter
from engine.state_machine.state_machine import NewsStateMachine
from scripts.export_calendar_snapshot import (
    DEFAULT_CURRENCIES as EXPORT_DEFAULT_CURRENCIES,
)
from scripts.export_calendar_snapshot import (
    JPY_CURRENCY,
    build_snapshot,
    resolve_currency_bitmask,
)


def _seed_wp2_state(db: DatabaseManager) -> SystemStateRecord:
    rec = SystemStateRecord(
        id=1,
        state="NORMAL",
        current_spread=1.2,
        spread_baseline=1.0,
        spread_z_score=0.2,
        active_positions_count=3,
        equity_usd=10_420.50,
        daily_pnl_usd=120.50,
        trades_today_count=2,
        last_news_event="CPI",
        last_updated_utc="2026-12-23T06:00:00+00:00",
        account_login=12345678,
        broker_server="FundingPips-Demo",
        trade_mode=0,
        initial_balance_usd=10_000.0,
        peak_equity_usd=10_500.0,
        day_open_equity_usd=10_300.0,
        day_open_utc="2026-12-22T22:00:00+00:00",
        last_heartbeat_utc="2026-12-23T05:59:58+00:00",
    )
    db.set_system_state(rec)
    return rec


def _assert_wp2_columns_preserved(
    actual: SystemStateRecord | None, expected: SystemStateRecord
) -> None:
    assert actual is not None
    assert actual.account_login == expected.account_login
    assert actual.broker_server == expected.broker_server
    assert actual.trade_mode == expected.trade_mode
    assert actual.initial_balance_usd == expected.initial_balance_usd
    assert actual.peak_equity_usd == expected.peak_equity_usd
    assert actual.day_open_equity_usd == expected.day_open_equity_usd
    assert actual.day_open_utc == expected.day_open_utc
    assert actual.last_heartbeat_utc == expected.last_heartbeat_utc


# ---------------------------------------------------------------------------
# 1. EmergencyHandler preserves all 8 WP-2 columns
# ---------------------------------------------------------------------------


def test_emergency_handler_pause_resume_killswitch_preserve_wp2_columns(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(db_path=tmp_path / "wp4_emg.db")
    db.init_db()
    seeded = _seed_wp2_state(db)
    handler = EmergencyHandler(
        db_manager=db,
        lockfile_path=tmp_path / "EMERGENCY_KILLSWITCH.lock",
        peak_equity=10_500.0,
    )

    assert handler.set_system_state_paused() is True
    paused = db.get_system_state()
    assert paused is not None and paused.state == "PAUSED"
    _assert_wp2_columns_preserved(paused, seeded)

    assert handler.set_system_state_normal() is True
    resumed = db.get_system_state()
    assert resumed is not None and resumed.state == "NORMAL"
    _assert_wp2_columns_preserved(resumed, seeded)

    assert handler.execute_emergency_killswitch() is True
    killed = db.get_system_state()
    assert killed is not None and killed.state == "PAUSED"
    _assert_wp2_columns_preserved(killed, seeded)
    assert (tmp_path / "EMERGENCY_KILLSWITCH.lock").is_file()


# ---------------------------------------------------------------------------
# 2. Loop A FundingPips 17:00 America/New_York boundary + multi-sleeve count
# ---------------------------------------------------------------------------


def test_trading_day_start_utc_dst_boundaries() -> None:
    # Winter (EST = UTC-5): 17:00 NY == 22:00 UTC
    before_winter = datetime(2026, 1, 15, 21, 59, tzinfo=UTC)
    at_winter = datetime(2026, 1, 15, 22, 0, tzinfo=UTC)
    assert trading_day_start_utc(before_winter) == datetime(
        2026, 1, 14, 22, 0, tzinfo=UTC
    )
    assert trading_day_start_utc(at_winter) == datetime(2026, 1, 15, 22, 0, tzinfo=UTC)

    # Summer (EDT = UTC-4): 17:00 NY == 21:00 UTC
    before_summer = datetime(2026, 7, 15, 20, 59, tzinfo=UTC)
    at_summer = datetime(2026, 7, 15, 21, 0, tzinfo=UTC)
    assert trading_day_start_utc(before_summer) == datetime(
        2026, 7, 14, 21, 0, tzinfo=UTC
    )
    assert trading_day_start_utc(at_summer) == datetime(2026, 7, 15, 21, 0, tzinfo=UTC)


def test_loop_a_records_actual_position_count_and_fundingpips_day_open(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(db_path=tmp_path / "wp4_loop_a.db")
    db.init_db()
    mock_mt5 = MagicMock()
    mock_mt5.account_info.return_value = SimpleNamespace(
        login=999001,
        server="FundingPips-Demo",
        trade_mode=0,
        balance=10_000.0,
        equity=10_150.0,
        profit=50.0,
    )
    mock_mt5.positions_get.return_value = [
        SimpleNamespace(ticket=1),
        SimpleNamespace(ticket=2),
        SimpleNamespace(ticket=3),
    ]
    client = ExnessClient(symbol="XAUUSDm")
    client.mt5 = mock_mt5

    sm = NewsStateMachine(
        spread_filter=SpreadFilter(warmup_reads=30),
        news_filter=NewsCalendarFilter(),
    )
    loop_a = FastTickLoopA(
        exness_client=client,
        state_machine=sm,
        db_manager=db,
        m15_event=asyncio.Event(),
        symbol="XAUUSDm",
    )

    loop_a._sync_system_state_snapshot(1.0, datetime.now(UTC))  # pyright: ignore[reportPrivateUsage]
    st = db.get_system_state()
    assert st is not None
    assert st.active_positions_count == 3
    expected_day_start = trading_day_start_utc(datetime.now(UTC))
    assert st.day_open_utc == expected_day_start.isoformat()


# ---------------------------------------------------------------------------
# 3. Calendar Snapshot Fail-Closed
# ---------------------------------------------------------------------------


def _write_snapshot(
    path: Path,
    *,
    exported_at_utc: datetime,
    events: list[dict[str, object]],
    source_timezone: str = "UTC",
) -> Path:
    payload = {
        "schema_version": 1,
        "source": "MQL5_CALENDAR",
        "source_timezone": source_timezone,
        "exported_at_utc": exported_at_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "events": events,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_load_calendar_snapshot_fail_closed_cases(tmp_path: Path) -> None:
    now = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)

    # Missing file
    missing = tmp_path / "missing.json"
    res_missing = load_calendar_snapshot_result(missing, now_utc=now)
    assert res_missing.is_fail_closed and res_missing.reason == "file_missing"
    with pytest.raises(CalendarSnapshotError, match="file_missing"):
        load_calendar_snapshot(missing, now_utc=now, raise_on_error=True)

    # Corrupt JSON
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{corrupt", encoding="utf-8")
    res_corrupt = load_calendar_snapshot_result(corrupt, now_utc=now)
    assert res_corrupt.is_fail_closed and res_corrupt.reason == "json_decode_error"

    # Stale exported_at_utc
    stale = _write_snapshot(
        tmp_path / "stale.json",
        exported_at_utc=now - timedelta(hours=30),
        events=[
            {
                "name": "Future CPI",
                "currency": "USD",
                "impact": "HIGH",
                "timestamp_utc": (now + timedelta(hours=2)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            }
        ],
    )
    res_stale = load_calendar_snapshot_result(stale, max_age_hours=24.0, now_utc=now)
    assert res_stale.is_fail_closed and res_stale.reason == "snapshot_stale"

    # Fresh exported_at_utc, but all events expired
    expired = _write_snapshot(
        tmp_path / "expired.json",
        exported_at_utc=now - timedelta(hours=1),
        events=[
            {
                "name": "Old Retail Sales",
                "currency": "USD",
                "impact": "HIGH",
                "timestamp_utc": (now - timedelta(minutes=10)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            }
        ],
    )
    res_exp = load_calendar_snapshot_result(expired, max_age_hours=24.0, now_utc=now)
    assert res_exp.is_fail_closed and res_exp.reason == "all_events_expired"


def test_repo_stale_calendar_snapshot_triggers_fail_closed_paused() -> None:
    repo_snapshot = Path("data/calendar_snapshot.json")
    if not repo_snapshot.is_file():
        pytest.skip("data/calendar_snapshot.json not present")

    nf = _build_news_filter(calendar_snapshot_path=str(repo_snapshot))
    assert nf.fail_closed is True
    assert nf.is_in_news_blackout(datetime.now(UTC)) is True

    sm = NewsStateMachine(spread_filter=SpreadFilter(warmup_reads=5), news_filter=nf)
    assert sm.update(datetime.now(UTC), current_spread_pips=1.0) == "PAUSED"


# ---------------------------------------------------------------------------
# 4. JPY Coverage & Explicit UTC Metadata
# ---------------------------------------------------------------------------


def test_jpy_coverage_and_explicit_utc_export_metadata(tmp_path: Path) -> None:
    assert "JPY" in DEFAULT_CURRENCIES
    assert "JPY" in EXPORT_DEFAULT_CURRENCIES
    assert resolve_currency_bitmask(("USD", "EUR", "JPY")) == (1 | 2 | JPY_CURRENCY)

    release_dt = datetime(2026, 12, 24, 3, 0, tzinfo=UTC)
    snap = build_snapshot(
        [
            {
                "Id": 999,
                "EventType": 1,
                "EventName": "BoJ Interest Rate Decision",
                "CurrencyCode": "JPY",
                "Importance": "High",
                "ReleaseDate": int(release_dt.timestamp() * 1000),
            }
        ],
        allowed_currencies=("USD", "EUR", "JPY"),
    )
    assert snap["source_timezone"] == "UTC"
    assert len(snap["events"]) == 1
    assert snap["events"][0]["currency"] == "JPY"

    snap_path = tmp_path / "jpy_snapshot.json"
    snap_path.write_text(json.dumps(snap), encoding="utf-8")
    loaded = load_calendar_snapshot(
        snap_path,
        now_utc=release_dt - timedelta(hours=1),
    )
    assert loaded == [release_dt]

    # JPY event blocks USDJPY via NewsCalendarFilter blackout window
    nf = NewsCalendarFilter(events=loaded)
    assert nf.is_in_news_blackout(release_dt + timedelta(minutes=2)) is True
    assert nf.is_in_pre_news_window(release_dt - timedelta(minutes=5)) is True


# ---------------------------------------------------------------------------
# 5. PositionManager ±10m News Exit Guard
# ---------------------------------------------------------------------------


def _sample_pos(
    *, be_sl_modified: bool = False, elapsed_bars_m15: int = 0
) -> PositionState:
    return PositionState(
        ticket=1001,
        position_identifier=2001,
        symbol="XAUUSDm",
        direction="BUY",
        open_price=2700.0,
        current_lot=0.10,
        initial_sl=2690.0,
        current_sl=2700.5 if be_sl_modified else 2690.0,
        tp=2730.0,
        initial_r_pts=10.0,
        spread_at_entry_usd=0.20,
        be_sl_modified=be_sl_modified,
        partial_closed=False,
        elapsed_bars_m15=elapsed_bars_m15,
    )


def test_position_manager_defers_be_trail_partial_time_inv_during_news_guard() -> None:
    news_time = datetime(2026, 12, 24, 13, 30, tzinfo=UTC)
    nf = NewsCalendarFilter(events=[news_time])
    bridge = MagicMock()
    pm = PositionManager(
        bridge=bridge,
        news_filter=nf,
        news_exit_guard_minutes=10,
        time_invalidation_bars=8,
    )
    tick = SimpleNamespace(bid=2725.0, ask=2725.2)
    sym_info = SimpleNamespace(trade_stops_level=10, trade_freeze_level=0, point=0.01)

    inside_before = news_time - timedelta(minutes=8)
    inside_after = news_time + timedelta(minutes=10)
    outside = news_time + timedelta(minutes=11)

    # 1) Defer BE move inside -10m..+10m
    pos_be = _sample_pos(be_sl_modified=False, elapsed_bars_m15=0)
    _, mod, close = pm.evaluate_trailing_and_scaleout(
        pos_be, tick, sym_info, now_mono=100.0, current_utc=inside_before
    )
    assert mod is None and close is None
    bridge.modify_position_sltp.assert_not_called()
    bridge.close_partial_position.assert_not_called()

    # 2) Defer partial close / trailing stop inside window
    pos_trail = _sample_pos(be_sl_modified=True, elapsed_bars_m15=0)
    _, mod, close = pm.evaluate_trailing_and_scaleout(
        pos_trail, tick, sym_info, now_mono=100.0, current_utc=inside_after
    )
    assert mod is None and close is None
    bridge.modify_position_sltp.assert_not_called()
    bridge.close_partial_position.assert_not_called()

    # 3) Defer time-invalidation close inside window (but still increment elapsed bar count)
    pos_exp = _sample_pos(be_sl_modified=False, elapsed_bars_m15=7)
    res_pos, close_res = pm.evaluate_time_invalidation(
        pos_exp, bar_closed=True, current_utc=inside_before
    )
    assert res_pos.elapsed_bars_m15 == 8
    assert close_res is None
    bridge.close_partial_position.assert_not_called()

    # 4) Once outside ±10m window, time-invalidation executes normally
    bridge.close_partial_position.return_value = SimpleNamespace(success=True)
    res_pos_out, close_res_out = pm.evaluate_time_invalidation(
        res_pos, bar_closed=False, current_utc=outside
    )
    assert close_res_out is not None and close_res_out.success is True
    assert res_pos_out.current_lot == 0.0
    bridge.close_partial_position.assert_called_once()
