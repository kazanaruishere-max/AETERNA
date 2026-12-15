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
"""Offline tests for Binance Vision 90-day backfill helpers."""
from __future__ import annotations

import sqlite3
import zipfile
from pathlib import Path

from scripts.backfill_binance_aggtrades_90d import import_month, month_id, month_url


def test_month_helpers() -> None:
    assert month_id(2025, 1) == "2025-01"
    filename, url, checksum_url, path = month_url(2025, 1)
    assert filename == "BTCUSDT-aggTrades-2025-01.zip"
    assert url.endswith("/BTCUSDT-aggTrades-2025-01.zip")
    assert checksum_url.endswith(".CHECKSUM")
    assert path.name == filename


def _zip(path: Path) -> Path:
    csv_text = (
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        "1,60000.00,0.10,1,1,1735689600000,false\n"
        "2,60001.00,0.20,2,2,1735689601000,true\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("aggTrades.csv", csv_text)
    return path


def test_import_month_idempotent(tmp_path: Path) -> None:
    zip_path = _zip(tmp_path / "BTCUSDT-aggTrades-2025-01.zip")
    db = tmp_path / "market_data.db"
    r1 = import_month(zip_path, db)
    r2 = import_month(zip_path, db)
    assert r1["bars"] == 1
    assert r2["bars"] == 1
    with sqlite3.connect(db) as conn:
        bars = int(conn.execute("SELECT COUNT(*) FROM binance_aggtrades_m1").fetchone()[0])
        manifests = int(conn.execute("SELECT COUNT(*) FROM ingest_manifests").fetchone()[0])
    assert bars == 1
    assert manifests == 1
