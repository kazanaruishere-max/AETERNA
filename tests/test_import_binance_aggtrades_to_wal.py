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
"""Offline tests for Binance aggTrades -> WAL importer."""
from __future__ import annotations

import sqlite3
import zipfile
from pathlib import Path

from scripts.import_binance_aggtrades_to_wal import import_file


def _sample_zip(path: Path) -> Path:
    csv_text = (
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        "1,60000.00,0.10,1,1,1735689600000,false\n"
        "2,60001.00,0.20,2,2,1735689601000,true\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("aggTrades.csv", csv_text)
    return path


def test_import_and_idempotency(tmp_path: Path) -> None:
    zip_path = _sample_zip(tmp_path / "BTCUSDT-aggTrades-2025-01-01.zip")
    db_path = tmp_path / "market_data.db"
    first = import_file(zip_path, db_path)
    second = import_file(zip_path, db_path)
    assert first["bars"] == 1
    assert second["bars"] == 1
    with sqlite3.connect(db_path) as conn:
        bars = conn.execute("SELECT COUNT(*) FROM binance_aggtrades_m1").fetchone()[0]
        manifests = conn.execute("SELECT COUNT(*) FROM ingest_manifests").fetchone()[0]
        cvd = conn.execute("SELECT cvd_qty FROM binance_aggtrades_m1").fetchone()[0]
    assert bars == 1
    assert manifests == 1
    assert abs(float(cvd) - (-0.1)) < 1e-9
