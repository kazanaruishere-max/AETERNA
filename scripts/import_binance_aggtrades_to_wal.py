# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
# pyright: reportOperatorIssue=false
# pyright: reportAttributeAccessIssue=false
# pyright: reportArgumentType=false
# pyright: reportCallIssue=false
# pyright: reportUnknownLambdaType=false
# pyright: reportIndexIssue=false
# pyright: reportMissingTypeArgument=false
"""Import already-checked Binance aggTrades ZIPs into separate research WAL.

Offline-only: reads data/raw/binance_um/BTCUSDT/*.zip, writes data/market_data.db.
No network, no runtime import, no order.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import sqlite3
import zipfile
from datetime import UTC, datetime
from pathlib import Path

RAW_DIR = Path("data/raw/binance_um/BTCUSDT")
DB_PATH = Path("data/market_data.db")
VENUE = "binance_futures_usdt_m"
SYMBOL = "BTCUSDT"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _ts_minute(raw: str) -> str | None:
    try:
        v = float(raw)
    except ValueError:
        return None
    sec = v / 1000.0 if v > 1e12 else v
    dt = datetime.fromtimestamp(sec, UTC).replace(second=0, microsecond=0)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _maker(value: str) -> bool | None:
    s = value.strip().lower()
    if s in {"true", "1", "yes"}:
        return True
    if s in {"false", "0", "no"}:
        return False
    return None


def create_schema(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS binance_aggtrades_m1 (
                venue TEXT NOT NULL,
                venue_symbol TEXT NOT NULL,
                ts_minute_utc TEXT NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL,
                trade_count INTEGER NOT NULL,
                taker_buy_qty REAL NOT NULL,
                taker_sell_qty REAL NOT NULL,
                cvd_qty REAL NOT NULL,
                source_file TEXT NOT NULL,
                source_sha256 TEXT NOT NULL,
                PRIMARY KEY (venue, venue_symbol, ts_minute_utc)
            ) STRICT
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ingest_manifests (
                source_file TEXT NOT NULL,
                source_sha256 TEXT NOT NULL,
                venue TEXT NOT NULL,
                venue_symbol TEXT NOT NULL,
                rows INTEGER NOT NULL,
                first_ts_utc TEXT,
                last_ts_utc TEXT,
                imported_at_utc TEXT NOT NULL,
                status TEXT NOT NULL,
                PRIMARY KEY (source_file, source_sha256)
            ) STRICT
            """
        )
        conn.commit()


def aggregate_zip(path: Path) -> tuple[dict[str, dict[str, float]], dict[str, object]]:
    with zipfile.ZipFile(path) as zf:
        names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
        if not names:
            raise ValueError("NO_CSV_IN_ZIP")
        text = zf.read(names[0]).decode("utf-8", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    fields = {str(f).strip() for f in (reader.fieldnames or [])}
    maker_key = next((k for k in fields if k.lower() in {"is_buyer_maker", "isbuyermaker"}), None)
    qty_key = next((k for k in fields if k.lower() in {"quantity", "qty"}), None)
    ts_key = next((k for k in fields if k.lower() in {"transact_time", "timestamp", "time"}), None)
    price_key = next((k for k in fields if k.lower() in {"price", "px"}), None)
    if not all((maker_key, qty_key, ts_key, price_key)):
        raise ValueError("MISSING_REQUIRED_COLUMN")

    bars: dict[str, dict[str, float]] = {}
    rows = 0
    buyer = 0
    seller = 0
    first_ts: str | None = None
    last_ts: str | None = None
    prev_id: int | None = None
    monotonic = True
    id_key = next((k for k in fields if k.lower() in {"agg_trade_id", "aggtradeid"}), None)

    for row in reader:
        rows += 1
        ts = _ts_minute(str(row.get(ts_key, "")))
        price = float(str(row.get(price_key, "")))
        qty = float(str(row.get(qty_key, "")))
        is_maker = _maker(str(row.get(maker_key, "")))
        if ts is None or is_maker is None or price <= 0 or qty <= 0:
            raise ValueError("INVALID_ROW")
        if id_key:
            try:
                agg_id = int(float(str(row.get(id_key, ""))))
            except ValueError as exc:
                raise ValueError("INVALID_AGG_ID") from exc
            if prev_id is not None and agg_id < prev_id:
                monotonic = False
            prev_id = agg_id
        if first_ts is None:
            first_ts = ts
        last_ts = ts
        b = bars.setdefault(
            ts,
            {
                "open": price, "high": price, "low": price, "close": price,
                "volume": 0.0, "trade_count": 0.0,
                "taker_buy_qty": 0.0, "taker_sell_qty": 0.0,
            },
        )
        b["high"] = max(b["high"], price)
        b["low"] = min(b["low"], price)
        b["close"] = price
        b["volume"] += qty
        b["trade_count"] += 1
        if is_maker:
            seller += 1
            b["taker_sell_qty"] += qty
        else:
            buyer += 1
            b["taker_buy_qty"] += qty
    if rows == 0 or not monotonic:
        raise ValueError("EMPTY_OR_NON_MONOTONIC")
    return bars, {
        "rows": rows, "maker_true": seller, "maker_false": buyer,
        "first_ts_utc": first_ts, "last_ts_utc": last_ts,
        "csv_member": names[0],
    }


def import_file(path: Path, db_path: Path) -> dict[str, object]:
    bars, meta = aggregate_zip(path)
    digest = sha256_file(path)
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    create_schema(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        for ts, b in bars.items():
            conn.execute(
                """INSERT OR REPLACE INTO binance_aggtrades_m1
                   (venue, venue_symbol, ts_minute_utc, open, high, low, close,
                    volume, trade_count, taker_buy_qty, taker_sell_qty, cvd_qty,
                    source_file, source_sha256)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    VENUE, SYMBOL, ts, b["open"], b["high"], b["low"], b["close"],
                    b["volume"], int(b["trade_count"]), b["taker_buy_qty"],
                    b["taker_sell_qty"], b["taker_buy_qty"] - b["taker_sell_qty"],
                    path.name, digest,
                ),
            )
        conn.execute(
            """INSERT OR REPLACE INTO ingest_manifests
               (source_file, source_sha256, venue, venue_symbol, rows,
                first_ts_utc, last_ts_utc, imported_at_utc, status)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                path.name, digest, VENUE, SYMBOL, int(meta["rows"]),
                meta.get("first_ts_utc"), meta.get("last_ts_utc"), now, "IMPORTED",
            ),
        )
        conn.commit()
    return {"source_file": path.name, "sha256": digest, "bars": len(bars), **meta}


def main() -> int:
    files = sorted(RAW_DIR.glob("BTCUSDT-aggTrades-*.zip"))
    if not files:
        print(json.dumps({"ok": False, "error": "NO_RAW_FILES", "raw_dir": str(RAW_DIR)}, indent=2))
        return 2
    results: list[dict[str, object]] = []
    errors: list[str] = []
    for path in files:
        try:
            results.append(import_file(path, DB_PATH))
        except Exception as exc:  # noqa: BLE001 (fail per file, keep audit honest)
            errors.append(f"{path.name}: {type(exc).__name__}: {exc}")
    with sqlite3.connect(DB_PATH) as conn:
        bar_count = int(conn.execute("SELECT COUNT(*) FROM binance_aggtrades_m1").fetchone()[0])
        manifest_count = int(conn.execute("SELECT COUNT(*) FROM ingest_manifests").fetchone()[0])
        row_sum = int(conn.execute("SELECT COALESCE(SUM(rows),0) FROM ingest_manifests").fetchone()[0])
    out = {
        "ok": len(errors) == 0,
        "db": str(DB_PATH),
        "files": len(files),
        "imported_files": len(results),
        "errors": errors,
        "bar_count": bar_count,
        "manifest_count": manifest_count,
        "row_sum": row_sum,
        "results": results,
    }
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if out["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
