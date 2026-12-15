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
"""Backfill 90 days of Binance USD-M BTCUSDT aggTrades into market_data.db.

Offline research only: public HTTPS GET, SHA256 verify, stream-parse ZIP CSV,
aggregate to M1 bars, idempotent WAL insert. No order, no WS, no runtime wiring.
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
import urllib.request
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from scripts.audit_binance_vision_aggtrades import fetch_text, parse_expected_sha256
from scripts.import_binance_aggtrades_to_wal import (
    DB_PATH,
    RAW_DIR,
    create_schema,
    sha256_file,
)

BASE = "https://data.binance.vision/data/futures/um/monthly/aggTrades/BTCUSDT"
START_MONTH = (2025, 1)
MONTHS = 3
VENUE = "binance_futures_usdt_m"
SYMBOL = "BTCUSDT"


def month_id(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def month_url(year: int, month: int) -> tuple[str, str, str, Path]:
    mid = month_id(year, month)
    filename = f"BTCUSDT-aggTrades-{mid}.zip"
    url = f"{BASE}/{filename}"
    return filename, url, f"{url}.CHECKSUM", RAW_DIR / filename


def download_if_missing(url: str, dest: Path) -> None:
    if dest.exists() and dest.stat().st_size > 0:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=600) as resp:
        dest.write_bytes(resp.read())


def _ts_minute(raw: str) -> str | None:
    try:
        v = float(raw)
    except ValueError:
        return None
    sec = v / 1000.0 if v > 1e12 else v
    return datetime.fromtimestamp(sec, UTC).replace(second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _maker(value: str) -> bool | None:
    s = value.strip().lower()
    if s in {"true", "1", "yes"}:
        return True
    if s in {"false", "0", "no"}:
        return False
    return None


def aggregate_zip_stream(path: Path) -> tuple[dict[str, dict[str, float]], dict[str, object]]:
    with zipfile.ZipFile(path) as zf:
        names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
        if not names:
            raise ValueError("NO_CSV_IN_ZIP")
        with zf.open(names[0]) as raw:
            reader = csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8", errors="replace"))
            fields = {str(f).strip() for f in (reader.fieldnames or [])}
            maker_key = next((k for k in fields if k.lower() in {"is_buyer_maker", "isbuyermaker"}), None)
            qty_key = next((k for k in fields if k.lower() in {"quantity", "qty"}), None)
            ts_key = next((k for k in fields if k.lower() in {"transact_time", "timestamp", "time"}), None)
            price_key = next((k for k in fields if k.lower() in {"price", "px"}), None)
            id_key = next((k for k in fields if k.lower() in {"agg_trade_id", "aggtradeid"}), None)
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


def import_month(path: Path, db_path: Path = DB_PATH) -> dict[str, object]:
    bars, meta = aggregate_zip_stream(path)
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
    results: list[dict[str, object]] = []
    errors: list[str] = []
    year, month = START_MONTH
    for _ in range(MONTHS):
        filename, url, checksum_url, path = month_url(year, month)
        try:
            download_if_missing(url, path)
            expected = parse_expected_sha256(fetch_text(checksum_url))
            actual = sha256_file(path)
            if not expected or actual.lower() != expected.lower():
                raise ValueError(f"CHECKSUM_MISMATCH expected={expected} actual={actual}")
            results.append(import_month(path, DB_PATH))
        except Exception as exc:  # noqa: BLE001 (report per month, fail closed)
            errors.append(f"{filename}: {type(exc).__name__}: {exc}"[:300])
        month += 1
        if month == 13:
            year += 1
            month = 1
    with sqlite3.connect(DB_PATH) as conn:
        coverage = {
            "bar_count": int(conn.execute("SELECT COUNT(*) FROM binance_aggtrades_m1").fetchone()[0]),
            "min_ts": conn.execute("SELECT MIN(ts_minute_utc) FROM binance_aggtrades_m1").fetchone()[0],
            "max_ts": conn.execute("SELECT MAX(ts_minute_utc) FROM binance_aggtrades_m1").fetchone()[0],
            "manifest_count": int(conn.execute("SELECT COUNT(*) FROM ingest_manifests").fetchone()[0]),
            "row_sum": int(conn.execute("SELECT COALESCE(SUM(rows),0) FROM ingest_manifests").fetchone()[0]),
        }
    out = {"ok": len(errors) == 0, "months": MONTHS, "errors": errors, "imports": results, "coverage": coverage}
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if out["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
