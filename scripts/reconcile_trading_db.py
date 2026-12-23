"""Reconcile data/trading.db system_state & signal_observations with safe WAL backup & live MT5 read-only.

Root cause audited 2026-12-22:
  - ``trades`` contains real open trades keyed by broker/account-scoped trade_id.
  - ``system_state`` stayed frozen when local engine stopped or restarted.
  - ``signal_observations`` may lag behind direct ``trades`` rows.

Creates a WAL-safe snapshot via ``sqlite3.Connection.backup(...)`` before ANY write,
reads live equity & open/closed deal history from MT5 (read-only) when available
(failing closed if unavailable unless explicitly supplied), scopes reconciliation by
``(account_login, broker_server)``, updates ``system_state`` and offline-closed deals
honestly (marking missing deal history explicitly without fabricating figures), and
inserts traceable reconciliation rows into ``signal_observations``.
"""

from __future__ import annotations

import argparse
import importlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "trading.db"
DEFAULT_LOG = ROOT / "data" / "trading_db_reconcile_log.json"

_DEAL_ENTRY_OUT_VALUES = {1, 2}  # DEAL_ENTRY_OUT, DEAL_ENTRY_INOUT
_DEAL_REASON_MAP: dict[int, str] = {
    4: "sl_hit",  # DEAL_REASON_SL
    5: "tp_hit",  # DEAL_REASON_TP
}


def safe_sqlite_backup(
    src_db: Path, backup_path: Path, *, busy_timeout_ms: int = 5000
) -> None:
    """Create a WAL-consistent SQLite backup using sqlite3.Connection.backup()."""
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(str(src_db), timeout=busy_timeout_ms / 1000.0)
    dst_conn = sqlite3.connect(str(backup_path), timeout=busy_timeout_ms / 1000.0)
    try:
        src_conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)};")
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def _extract_ticket(trade_id: str) -> int | None:
    tail = trade_id.rsplit("-", 1)[-1]
    if tail.isdigit():
        return int(tail)
    return None


def _fetch_mt5_snapshot_readonly(
    mt5_module: Any | None = None,
) -> tuple[dict[str, Any] | None, str]:
    mt5: Any
    if mt5_module is not None:
        mt5 = mt5_module
    else:
        try:
            mt5 = importlib.import_module("MetaTrader5")
        except ImportError:
            return None, "MT5_PACKAGE_MISSING"
    if not mt5.initialize():
        return None, f"MT5_INIT_FAILED:{mt5.last_error()}"
    try:
        ai = mt5.account_info()
        if ai is None:
            return None, "MT5_ACCOUNT_INFO_NONE"
        open_tickets: set[int] = set()
        if hasattr(mt5, "positions_get"):
            for pos in mt5.positions_get() or []:
                t = getattr(pos, "ticket", None)
                if isinstance(t, int) and not isinstance(t, bool):
                    open_tickets.add(t)
        return (
            {
                "equity_usd": float(ai.equity),
                "balance_usd": float(getattr(ai, "balance", ai.equity)),
                "login": int(getattr(ai, "login", 0))
                if getattr(ai, "login", None) is not None
                else None,
                "server": str(getattr(ai, "server", "") or "").strip() or None,
                "trade_mode": int(getattr(ai, "trade_mode", -1)),
                "open_tickets": open_tickets,
                "currency": str(getattr(ai, "currency", "UNKNOWN")),
            },
            f"MT5_LIVE_READONLY(trade_mode={int(getattr(ai, 'trade_mode', -1))},currency={getattr(ai, 'currency', 'UNKNOWN')})",
        )
    except Exception:
        mt5.shutdown()
        raise


def _reconcile_offline_closed_deals(
    conn: sqlite3.Connection,
    open_trades: list[dict[str, Any]],
    *,
    live_open_tickets: set[int] | None,
    mt5_module: Any | None,
    dry_run: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Close trades missing from MT5 live positions using honest deal history only."""
    closed_deals: list[dict[str, Any]] = []
    missing_deals: list[str] = []
    if live_open_tickets is None or mt5_module is None:
        return closed_deals, missing_deals
    if not hasattr(mt5_module, "history_deals_get"):
        for tr in open_trades:
            ticket = _extract_ticket(str(tr["trade_id"]))
            if ticket is not None and ticket not in live_open_tickets:
                missing_deals.append(str(tr["trade_id"]))
        return closed_deals, missing_deals

    for tr in open_trades:
        tid = str(tr["trade_id"])
        ticket = _extract_ticket(tid)
        if ticket is None or ticket in live_open_tickets:
            continue
        deals = mt5_module.history_deals_get(position=ticket) or []
        out_deals = [
            d for d in deals if int(getattr(d, "entry", -1)) in _DEAL_ENTRY_OUT_VALUES
        ]
        if not out_deals:
            missing_deals.append(tid)
            continue
        last_deal = max(out_deals, key=lambda d: int(getattr(d, "time", 0)))
        exit_px = float(getattr(last_deal, "price", 0.0))
        if exit_px <= 0.0:
            missing_deals.append(tid)
            continue
        deal_time_s = int(getattr(last_deal, "time", 0))
        exit_ts = datetime.fromtimestamp(deal_time_s, tz=UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        total_pnl = sum(
            float(getattr(d, "profit", 0.0))
            + float(getattr(d, "swap", 0.0))
            + float(getattr(d, "commission", 0.0))
            for d in deals
        )
        deal_reason_int = int(getattr(last_deal, "reason", -1))
        exit_reason = _DEAL_REASON_MAP.get(deal_reason_int, "manual_emergency")
        if not dry_run:
            conn.execute(
                """
                UPDATE trades
                SET timestamp_exit_utc = ?,
                    exit_price = ?,
                    exit_reason = ?,
                    pnl_usd = ?
                WHERE trade_id = ? AND (timestamp_exit_utc IS NULL OR timestamp_exit_utc = '')
                """,
                (exit_ts, exit_px, exit_reason, round(total_pnl, 4), tid),
            )
        closed_deals.append(
            {
                "trade_id": tid,
                "deal_ticket": int(getattr(last_deal, "ticket", 0)),
                "exit_price": exit_px,
                "pnl_usd": round(total_pnl, 4),
                "exit_reason": exit_reason,
                "timestamp_exit_utc": exit_ts,
            }
        )
    return closed_deals, missing_deals


def _scope_trades_query(
    *,
    open_only: bool,
    account_login: int | None,
    broker_server: str | None,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if open_only:
        clauses.append("(timestamp_exit_utc IS NULL OR timestamp_exit_utc = '')")
    if account_login is not None:
        clauses.append("account_login = ?")
        params.append(int(account_login))
    if broker_server is not None and broker_server.strip():
        clauses.append("broker_server = ?")
        params.append(broker_server.strip())
    where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return f"SELECT * FROM trades{where_sql}", params


def reconcile_trading_db(
    db_path: Path = DEFAULT_DB,
    *,
    equity_override: float | None = None,
    dry_run: bool = False,
    account_login: int | None = None,
    broker_server: str | None = None,
    mt5_module: Any | None = None,
    busy_timeout_ms: int = 5000,
) -> dict[str, Any]:
    if not db_path.is_file():
        raise FileNotFoundError(f"Runtime DB not found: {db_path}")

    now_dt = datetime.now(UTC)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%S+00:00")
    mt5_snap: dict[str, Any] | None = None
    active_mt5: Any | None = mt5_module
    eq_val: float
    eq_src: str
    if equity_override is not None:
        if equity_override <= 0.0:
            raise ValueError("equity_override must be strictly positive")
        eq_val = float(equity_override)
        eq_src = "EXPLICIT_CLI_OVERRIDE"
        if mt5_module is not None:
            mt5_snap, _ = _fetch_mt5_snapshot_readonly(mt5_module)
    else:
        if active_mt5 is None:
            try:
                active_mt5 = importlib.import_module("MetaTrader5")
            except ImportError:
                raise RuntimeError(
                    "Fail-closed: unable to read positive equity from MT5 (MT5_PACKAGE_MISSING)"
                )
        mt5_snap, eq_src = _fetch_mt5_snapshot_readonly(active_mt5)
        if mt5_snap is None or mt5_snap["equity_usd"] <= 0.0:
            raise RuntimeError(
                f"Fail-closed: unable to read positive equity from MT5 ({eq_src})"
            )
        eq_val = float(mt5_snap["equity_usd"])

    backup_path: Path | None = None
    if not dry_run:
        stamp = now_dt.strftime("%Y%m%d_%H%M%S")
        backup_path = db_path.with_suffix(f".db.bak.{stamp}")
        safe_sqlite_backup(db_path, backup_path, busy_timeout_ms=busy_timeout_ms)

    conn = sqlite3.connect(str(db_path), timeout=busy_timeout_ms / 1000.0)
    reconciled_obs: list[str] = []
    closed_deals: list[dict[str, Any]] = []
    missing_deals: list[str] = []
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)};")
        conn.execute("PRAGMA foreign_keys = ON;")

        open_sql, open_params = _scope_trades_query(
            open_only=True,
            account_login=account_login,
            broker_server=broker_server,
        )
        open_trades = [dict(r) for r in conn.execute(open_sql, open_params).fetchall()]

        closed_deals, missing_deals = _reconcile_offline_closed_deals(
            conn,
            open_trades,
            live_open_tickets=mt5_snap["open_tickets"] if mt5_snap else None,
            mt5_module=active_mt5,
            dry_run=dry_run,
        )

        # Recompute open count after reconciling offline-closed deals.
        closed_ids = {d["trade_id"] for d in closed_deals}
        remaining_open = [
            tr for tr in open_trades if str(tr["trade_id"]) not in closed_ids
        ]
        active_cnt = len(remaining_open)
        if active_cnt not in (0, 1):
            raise RuntimeError(
                f"Fail-closed: system_state CHECK allows active_positions_count in (0,1), found {active_cnt}"
            )

        all_sql, all_params = _scope_trades_query(
            open_only=False,
            account_login=account_login,
            broker_server=broker_server,
        )
        all_trades = [dict(r) for r in conn.execute(all_sql, all_params).fetchall()]

        if not dry_run:
            s_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(system_state);").fetchall()
            }
            if "last_heartbeat_utc" in s_cols:
                conn.execute(
                    """
                    UPDATE system_state
                    SET active_positions_count = ?,
                        equity_usd = ?,
                        last_updated_utc = ?,
                        last_heartbeat_utc = ?
                    WHERE id = 1
                    """,
                    (active_cnt, eq_val, now_iso, now_iso),
                )
            else:
                conn.execute(
                    """
                    UPDATE system_state
                    SET active_positions_count = ?,
                        equity_usd = ?,
                        last_updated_utc = ?
                    WHERE id = 1
                    """,
                    (active_cnt, eq_val, now_iso),
                )

            for tr in all_trades:
                tid = str(tr["trade_id"])
                exists = conn.execute(
                    "SELECT 1 FROM signal_observations WHERE signal_id = ?", (tid,)
                ).fetchone()
                if exists is not None:
                    continue
                bar_ts = int(
                    datetime.fromisoformat(str(tr["timestamp_entry_utc"])).timestamp()
                )
                state = "OPEN" if tr["timestamp_exit_utc"] in (None, "") else "CLOSED"
                order_type = "BUY" if str(tr["direction"]).upper() == "LONG" else "SELL"
                conn.execute(
                    """
                    INSERT INTO signal_observations (
                        signal_id, symbol, bar_ts, strategy_id, order_type, state,
                        entry_px, sl_px, tp_px, lot_virtual, partial_skipped_min_lot,
                        r_realized_net, exit_reason, origin, replay_id, regime
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0.0, ?, 'REPLAY', ?, ?)
                    """,
                    (
                        tid,
                        str(tr["pair"]),
                        bar_ts,
                        str(tr["strategy_selected"]),
                        order_type,
                        state,
                        float(tr["entry_price"]),
                        float(tr["sl"]),
                        float(tr["tp"]),
                        float(tr["lot_size"]),
                        tr["exit_reason"],
                        f"RECONCILED_FROM_TRADES_{tid}",
                        str(tr["regime_detected"]),
                    ),
                )
                reconciled_obs.append(tid)
            conn.commit()
    finally:
        conn.close()
        if active_mt5 is not None and mt5_module is None:
            active_mt5.shutdown()

    return {
        "generated_utc": now_iso,
        "db_path": str(db_path),
        "backup_path": str(backup_path) if backup_path else None,
        "dry_run": dry_run,
        "account_login": account_login,
        "broker_server": broker_server,
        "equity_usd": eq_val,
        "equity_source": eq_src,
        "active_positions_count": active_cnt,
        "reconciled_offline_closed_deals": closed_deals,
        "unreconciled_missing_deals": missing_deals,
        "reconciled_signal_observations": reconciled_obs,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reconcile runtime data/trading.db honestly."
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG)
    parser.add_argument("--equity-override", type=float, default=None)
    parser.add_argument("--account-login", type=int, default=None)
    parser.add_argument("--broker-server", type=str, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    res = reconcile_trading_db(
        args.db,
        equity_override=args.equity_override,
        dry_run=bool(args.dry_run),
        account_login=args.account_login,
        broker_server=args.broker_server,
    )
    args.log.parent.mkdir(parents=True, exist_ok=True)
    args.log.write_text(json.dumps(res, indent=2), encoding="utf-8")
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
