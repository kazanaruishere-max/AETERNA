"""Reconcile data/trading.db system_state & signal_observations with backup & live MT5 read-only.

Root cause audited 2026-12-22:
  - ``trades`` contains 1 real open demo canary trade (MT5-4436016139, USTECm LONG, 2026-12-21).
  - ``system_state`` stayed frozen at 2026-11-24 with active_positions_count=0, equity_usd=0.0.
  - ``signal_observations`` had 0 rows because the canary trade wrote directly to ``trades``.

Creates a timestamped backup before ANY write, reads live equity from MT5 (read-only) when
available (failing closed if unavailable unless explicitly supplied), updates ``system_state``,
and inserts a traceable reconciliation row into ``signal_observations`` derived strictly from
the existing real ``trades`` record. ZERO fabricated trades, ZERO fabricated equity.
"""

from __future__ import annotations

import argparse
import importlib
import json
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "trading.db"
DEFAULT_LOG = ROOT / "data" / "trading_db_reconcile_log.json"


def _fetch_mt5_equity_readonly() -> tuple[float | None, str]:
    try:
        mt5: Any = importlib.import_module("MetaTrader5")
    except ImportError:
        return None, "MT5_PACKAGE_MISSING"
    if not mt5.initialize():
        return None, f"MT5_INIT_FAILED:{mt5.last_error()}"
    try:
        ai = mt5.account_info()
        if ai is None:
            return None, "MT5_ACCOUNT_INFO_NONE"
        eq = float(ai.equity)
        mode = int(getattr(ai, "trade_mode", -1))
        return eq, f"MT5_LIVE_READONLY(trade_mode={mode},currency={getattr(ai, 'currency', 'UNKNOWN')})"
    finally:
        mt5.shutdown()


def reconcile_trading_db(
    db_path: Path = DEFAULT_DB,
    *,
    equity_override: float | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not db_path.is_file():
        raise FileNotFoundError(f"Runtime DB not found: {db_path}")

    now_dt = datetime.now(UTC)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%S+00:00")
    eq_val: float | None
    eq_src: str
    if equity_override is not None:
        if equity_override <= 0.0:
            raise ValueError("equity_override must be strictly positive")
        eq_val = float(equity_override)
        eq_src = "EXPLICIT_CLI_OVERRIDE"
    else:
        eq_val, eq_src = _fetch_mt5_equity_readonly()
        if eq_val is None or eq_val <= 0.0:
            raise RuntimeError(f"Fail-closed: unable to read positive equity from MT5 ({eq_src})")

    backup_path: Path | None = None
    if not dry_run:
        stamp = now_dt.strftime("%Y%m%d_%H%M%S")
        backup_path = db_path.with_suffix(f".db.bak.{stamp}")
        shutil.copy2(db_path, backup_path)

    conn = sqlite3.connect(str(db_path))
    reconciled_obs: list[str] = []
    try:
        conn.row_factory = sqlite3.Row
        open_trades = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM trades WHERE timestamp_exit_utc IS NULL OR timestamp_exit_utc = ''"
            ).fetchall()
        ]
        all_trades = [dict(r) for r in conn.execute("SELECT * FROM trades").fetchall()]
        active_cnt = len(open_trades)
        if active_cnt not in (0, 1):
            raise RuntimeError(
                f"Fail-closed: system_state CHECK allows active_positions_count in (0,1), found {active_cnt}"
            )

        if not dry_run:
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
            # Reconcile any real trade missing from signal_observations (traceable as origin='REPLAY')
            for tr in all_trades:
                tid = str(tr["trade_id"])
                exists = conn.execute(
                    "SELECT 1 FROM signal_observations WHERE signal_id = ?", (tid,)
                ).fetchone()
                if exists is not None:
                    continue
                bar_ts = int(datetime.fromisoformat(str(tr["timestamp_entry_utc"])).timestamp())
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

    return {
        "generated_utc": now_iso,
        "db_path": str(db_path),
        "backup_path": str(backup_path) if backup_path else None,
        "dry_run": dry_run,
        "equity_usd": eq_val,
        "equity_source": eq_src,
        "active_positions_count": active_cnt,
        "reconciled_signal_observations": reconciled_obs,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reconcile runtime data/trading.db honestly.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG)
    parser.add_argument("--equity-override", type=float, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    res = reconcile_trading_db(
        args.db, equity_override=args.equity_override, dry_run=bool(args.dry_run)
    )
    args.log.parent.mkdir(parents=True, exist_ok=True)
    args.log.write_text(json.dumps(res, indent=2), encoding="utf-8")
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
