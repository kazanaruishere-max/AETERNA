"""Unit tests for WP-2: DB Broker/Account Isolation, Safe WAL Snapshot & Live system_state."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from engine.execution.pipeline import ExecutionCandidate, TradeReconciliationRecorder
from engine.models import CandleRecord, SystemStateRecord, TradeRecord
from engine.runtime.loop_a import FastTickLoopA
from engine.shared.db.database import DatabaseManager, format_trade_id
from scripts.reconcile_trading_db import reconcile_trading_db, safe_sqlite_backup


def _seed_model(db: DatabaseManager, version: str = "deterministic-quant-v1") -> None:
    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO model_registry (
                model_version, training_date_utc, data_range, hyperparameters,
                backtest_metrics, status
            ) VALUES (?, '2026-12-23T00:00:00Z', '2020-2026', '{}', '{}', 'active')
            """,
            (version,),
        )


def test_idempotent_legacy_migration_and_fundingpips_candle_source(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE model_registry (
            model_version TEXT PRIMARY KEY,
            training_date_utc TEXT NOT NULL,
            data_range TEXT NOT NULL,
            hyperparameters TEXT NOT NULL,
            backtest_metrics TEXT NOT NULL,
            forward_test_metrics TEXT,
            deployed_at_utc TEXT,
            status TEXT NOT NULL CHECK (status IN ('candidate', 'active', 'archived', 'rejected'))
        );
        INSERT INTO model_registry VALUES (
            'v1.0.0-rulebased', '2026-10-30T00:00:00Z', 'hist', '{}', '{}', NULL, NULL, 'active'
        );
        CREATE TABLE trades (
            trade_id TEXT PRIMARY KEY,
            timestamp_entry_utc TEXT NOT NULL,
            timestamp_exit_utc TEXT,
            pair TEXT NOT NULL,
            direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
            data_tag TEXT NOT NULL CHECK (data_tag IN ('training', 'validation', 'forward_test', 'live_production')),
            state_machine_state TEXT NOT NULL,
            regime_detected TEXT NOT NULL,
            strategy_selected TEXT NOT NULL,
            confidence_score REAL NOT NULL,
            hypothesis TEXT NOT NULL,
            entry_price REAL NOT NULL,
            exit_price REAL,
            sl REAL NOT NULL,
            tp REAL NOT NULL,
            lot_size REAL NOT NULL,
            exit_reason TEXT,
            pnl_usd REAL,
            pnl_pips REAL,
            spread_at_entry REAL NOT NULL,
            slippage_realized REAL,
            model_version_id TEXT NOT NULL
        );
        INSERT INTO trades VALUES (
            'MT5-999', '2026-12-20T00:00:00Z', NULL, 'USTECm', 'LONG', 'forward_test',
            'NORMAL', 'TRENDING', 'nas100', 70.0, 'legacy', 21000.0, NULL, 20900.0, 21200.0,
            0.01, NULL, NULL, NULL, 1.0, NULL, 'v1.0.0-rulebased'
        );
        CREATE TABLE market_candles (
            pair TEXT NOT NULL,
            timeframe TEXT NOT NULL CHECK (timeframe IN ('M1', 'M15', 'H1', 'H4')),
            timestamp_utc TEXT NOT NULL,
            source TEXT NOT NULL CHECK (source IN ('exness_mt5', 'oanda_v20')),
            open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL,
            tick_volume INTEGER NOT NULL,
            PRIMARY KEY (pair, timeframe, timestamp_utc, source)
        );
        INSERT INTO market_candles VALUES (
            'XAUUSDm', 'H4', '2026-12-20T00:00:00Z', 'exness_mt5', 2600, 2610, 2590, 2605, 100
        );
        CREATE TABLE system_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            state TEXT NOT NULL,
            current_spread REAL NOT NULL,
            spread_baseline REAL NOT NULL,
            spread_z_score REAL NOT NULL,
            active_positions_count INTEGER NOT NULL CHECK (active_positions_count IN (0, 1)),
            equity_usd REAL NOT NULL,
            daily_pnl_usd REAL NOT NULL,
            trades_today_count INTEGER NOT NULL,
            last_news_event TEXT,
            last_updated_utc TEXT NOT NULL
        );
        INSERT INTO system_state VALUES (1, 'NORMAL', 0.2, 0.2, 0.0, 1, 1000.0, 0.0, 1, NULL, '2026-12-20T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    db = DatabaseManager(db_path)
    db.init_db()
    # Second call must remain completely idempotent.
    db.init_db()

    with db.get_connection() as c:
        assert c.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert int(c.execute("PRAGMA synchronous;").fetchone()[0]) == 2  # FULL
        legacy_trade = c.execute(
            "SELECT trade_id, account_login, broker_server FROM trades WHERE trade_id='MT5-999'"
        ).fetchone()
        assert legacy_trade is not None
        assert legacy_trade["account_login"] is None

    # Both legacy exness_mt5 and new fundingpips_mt5 candles coexist.
    db.insert_candle(
        CandleRecord(
            pair="BTCUSD",
            timeframe="H4",
            timestamp_utc="2026-12-23T00:00:00Z",
            source="fundingpips_mt5",
            open=47000.0,
            high=47200.0,
            low=46900.0,
            close=47100.0,
            tick_volume=500,
        )
    )
    assert len(db.get_candles("XAUUSDm", "H4", "exness_mt5")) == 1
    assert len(db.get_candles("BTCUSD", "H4", "fundingpips_mt5")) == 1


def test_two_brokers_same_ticket_do_not_collide(tmp_path: Path) -> None:
    db = DatabaseManager(tmp_path / "multi.db")
    db.init_db()
    _seed_model(db)
    recorder = TradeReconciliationRecorder(db)

    cand_exness = ExecutionCandidate(
        signal_id="s1",
        symbol="XAUUSDm",
        direction="BUY",
        entry_price=2650.0,
        sl_price=2635.0,
        tp_price=2695.0,
        strategy_id="xau_h4",
        regime_detected="TRENDING",
        confidence_score=75.0,
        hypothesis="h1",
        spread_at_entry=0.3,
        account_login=11111,
        broker_server="Exness-MT5Trial",
        trade_mode=0,
    )
    cand_fp = ExecutionCandidate(
        signal_id="s2",
        symbol="XAUUSD",
        direction="BUY",
        entry_price=2650.0,
        sl_price=2635.0,
        tp_price=2695.0,
        strategy_id="xau_h4",
        regime_detected="TRENDING",
        confidence_score=75.0,
        hypothesis="h2",
        spread_at_entry=0.3,
        account_login=22222,
        broker_server="FundingPips-Trial",
        trade_mode=0,
    )
    r1 = recorder.record_open(
        ticket=777, candidate=cand_exness, lot_size=0.05, executed_price=2650.0
    )
    r2 = recorder.record_open(
        ticket=777, candidate=cand_fp, lot_size=0.05, executed_price=2650.0
    )
    assert r1.trade_id == "exness-mt5trial-11111-777"
    assert r2.trade_id == "fundingpips-trial-22222-777"
    assert format_trade_id(777) == "MT5-777"
    assert (
        len(db.get_open_trades(account_login=11111, broker_server="Exness-MT5Trial"))
        == 1
    )
    assert (
        len(db.get_open_trades(account_login=22222, broker_server="FundingPips-Trial"))
        == 1
    )


def test_safe_backup_and_offline_closed_deal_reconciliation(tmp_path: Path) -> None:
    db_path = tmp_path / "wal_reconcile.db"
    db = DatabaseManager(db_path)
    db.init_db()
    _seed_model(db)
    db.set_system_state(
        SystemStateRecord(
            state="NORMAL",
            current_spread=0.2,
            spread_baseline=0.2,
            spread_z_score=0.0,
            active_positions_count=1,
            equity_usd=50000.0,
            daily_pnl_usd=0.0,
            trades_today_count=1,
            last_updated_utc="2026-12-22T00:00:00Z",
            account_login=22222,
            broker_server="FundingPips-Trial",
            trade_mode=0,
        )
    )
    db.insert_trade(
        TradeRecord(
            trade_id="fundingpips-trial-22222-501",
            timestamp_entry_utc="2026-12-22T08:00:00Z",
            pair="NDX100",
            direction="LONG",
            data_tag="forward_test",
            state_machine_state="NORMAL",
            regime_detected="TRENDING",
            strategy_selected="nas_h1",
            confidence_score=70.0,
            hypothesis="offline close test",
            entry_price=27000.0,
            sl=26900.0,
            tp=27250.0,
            lot_size=0.05,
            spread_at_entry=0.5,
            model_version_id="deterministic-quant-v1",
            account_login=22222,
            broker_server="FundingPips-Trial",
            trade_mode=0,
        )
    )

    backup_file = tmp_path / "manual_backup.db"
    safe_sqlite_backup(db_path, backup_file)
    assert backup_file.is_file()

    class _FakeReconcileMt5:
        def initialize(self) -> bool:
            return True

        def shutdown(self) -> None:
            return None

        def last_error(self) -> tuple[int, str]:
            return (0, "ok")

        def account_info(self) -> SimpleNamespace:
            return SimpleNamespace(
                equity=50125.0,
                balance=50125.0,
                login=22222,
                server="FundingPips-Trial",
                trade_mode=0,
                currency="USD",
            )

        def positions_get(self) -> list[object]:
            return []  # Position 501 closed while laptop was offline

        def history_deals_get(self, position: int) -> list[SimpleNamespace]:
            if position == 501:
                return [
                    SimpleNamespace(
                        ticket=1,
                        entry=0,
                        price=27000.0,
                        profit=0.0,
                        swap=0.0,
                        commission=-0.5,
                        reason=0,
                        time=1797926400,
                    ),
                    SimpleNamespace(
                        ticket=2,
                        entry=1,
                        price=27250.0,
                        profit=126.0,
                        swap=-0.5,
                        commission=0.0,
                        reason=5,
                        time=1797930000,
                    ),
                ]
            return []

    res = reconcile_trading_db(
        db_path,
        account_login=22222,
        broker_server="FundingPips-Trial",
        mt5_module=_FakeReconcileMt5(),
    )
    assert res["active_positions_count"] == 0
    assert res["equity_usd"] == 50125.0
    assert len(res["reconciled_offline_closed_deals"]) == 1
    assert res["reconciled_offline_closed_deals"][0]["exit_reason"] == "tp_hit"
    assert res["reconciled_offline_closed_deals"][0]["pnl_usd"] == 125.0
    assert res["unreconciled_missing_deals"] == []


def test_loop_a_sync_persists_live_equity_peak_day_open_and_heartbeat(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(tmp_path / "loopa.db")
    db.init_db()
    _seed_model(db)

    today_utc = datetime.now(UTC).strftime("%Y-%m-%d")
    db.insert_trade(
        TradeRecord(
            trade_id="fundingpips-trial-22222-888",
            timestamp_entry_utc=f"{today_utc}T01:00:00Z",
            timestamp_exit_utc=f"{today_utc}T02:00:00Z",
            pair="BTCUSD",
            direction="LONG",
            data_tag="forward_test",
            state_machine_state="NORMAL",
            regime_detected="TRENDING",
            strategy_selected="btc_h4",
            confidence_score=70.0,
            hypothesis="closed today",
            entry_price=47000.0,
            exit_price=47500.0,
            sl=46500.0,
            tp=48500.0,
            lot_size=0.01,
            exit_reason="manual_emergency",
            pnl_usd=-120.0,
            pnl_pips=0.0,
            spread_at_entry=4.0,
            model_version_id="deterministic-quant-v1",
            account_login=22222,
            broker_server="FundingPips-Trial",
            trade_mode=0,
        )
    )

    class _FakeLock:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *_args: object) -> None:
            return None

    fake_client = SimpleNamespace(
        lock=_FakeLock(),
        login=22222,
        server="FundingPips-Trial",
        expected_trade_mode=0,
        mt5=SimpleNamespace(
            account_info=lambda: SimpleNamespace(
                equity=50400.0,
                balance=50200.0,
                profit=200.0,
                login=22222,
                server="FundingPips-Trial",
                trade_mode=0,
            ),
            positions_get=lambda: [SimpleNamespace(ticket=999)],
        ),
    )
    loop_a = FastTickLoopA(
        exness_client=fake_client,  # type: ignore[arg-type]
        state_machine=SimpleNamespace(
            state="PRE_NEWS_WATCH", baseline=0.2, z_score=0.0
        ),  # type: ignore[arg-type]
        db_manager=db,
        m15_event=asyncio.Event(),
        symbol="BTCUSD",
    )
    loop_a._sync_system_state_snapshot(4.0, datetime(2026, 12, 23, 5, 0, tzinfo=UTC))  # pyright: ignore[reportPrivateUsage]
    st = db.get_system_state()
    assert st is not None
    # Per-instrument spread/news state lives in instrument_state; singleton stays neutral.
    assert st.state == "NORMAL"
    assert st.equity_usd == 50400.0
    assert st.daily_pnl_usd == 80.0  # -120 closed + 200 floating
    assert st.trades_today_count == 1
    assert st.active_positions_count == 1
    assert st.account_login == 22222
    assert st.broker_server == "FundingPips-Trial"
    assert st.trade_mode == 0
    assert st.peak_equity_usd == 50400.0
    assert st.day_open_equity_usd == 50320.0
    assert st.last_heartbeat_utc is not None
    assert st.last_heartbeat_utc != st.last_updated_utc

    # Lower equity later must preserve high-watermark peak_equity_usd.
    fake_client.mt5.account_info = lambda: SimpleNamespace(
        equity=49900.0,
        balance=50200.0,
        profit=-300.0,
        login=22222,
        server="FundingPips-Trial",
        trade_mode=0,
    )
    loop_a._sync_system_state_snapshot(4.0, datetime(2026, 12, 23, 5, 5, tzinfo=UTC))  # pyright: ignore[reportPrivateUsage]
    st2 = db.get_system_state()
    assert st2 is not None
    assert st2.peak_equity_usd == 50400.0
    assert st2.day_open_equity_usd == 50320.0


def test_wp3_system_state_active_positions_check_migration_is_idempotent(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wp3_legacy_state.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE system_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            state TEXT NOT NULL,
            current_spread REAL NOT NULL,
            spread_baseline REAL NOT NULL,
            spread_z_score REAL NOT NULL,
            active_positions_count INTEGER NOT NULL CHECK (active_positions_count IN (0, 1)),
            equity_usd REAL NOT NULL,
            daily_pnl_usd REAL NOT NULL,
            trades_today_count INTEGER NOT NULL,
            last_news_event TEXT,
            last_updated_utc TEXT NOT NULL
        );
        INSERT INTO system_state VALUES (
            1, 'NORMAL', 0.2, 0.2, 0.0, 1, 50000.0, 0.0, 1, NULL, '2026-12-22T00:00:00Z'
        );
        """
    )
    conn.commit()
    conn.close()

    db = DatabaseManager(db_path)
    db.init_db()
    # Second call must be a clean idempotent no-op.
    db.init_db()

    st = db.get_system_state()
    assert st is not None
    assert st.active_positions_count == 1
    assert st.equity_usd == 50000.0

    # Values 2, 3, 4 (4-sleeve concurrency) must succeed.
    for count in (2, 3, 4):
        with db.get_connection() as c:
            c.execute(
                "UPDATE system_state SET active_positions_count = ? WHERE id = 1",
                (count,),
            )
        assert db.get_system_state() is not None
        assert db.get_system_state().active_positions_count == count  # type: ignore[union-attr]

    # Negative count must still be rejected by CHECK constraint.
    with db.get_connection() as c:
        try:
            c.execute(
                "UPDATE system_state SET active_positions_count = -1 WHERE id = 1"
            )
            raise AssertionError("Expected IntegrityError for active_positions_count=-1")
        except sqlite3.IntegrityError:
            pass

    # Verify table schema DDL reflects >= 0.
    with db.get_connection() as c:
        ddl = c.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='system_state'"
        ).fetchone()[0]
        assert "active_positions_count >= 0" in ddl
        assert "IN (0, 1)" not in ddl

