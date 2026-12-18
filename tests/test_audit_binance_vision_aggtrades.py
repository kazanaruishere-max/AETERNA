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
"""Offline tests for Binance aggTrades parser helper (no network)."""
from __future__ import annotations

import zipfile
from pathlib import Path

from scripts.audit_binance_vision_aggtrades import _get, _ts_iso, audit_zip  # pyright: ignore[reportPrivateUsage]


def _zip(path: Path) -> None:
    csv_text = (
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,timestamp,is_buyer_maker\n"
        "1,60000.00,0.10,1,1,1735689600000,false\n"
        "2,60001.00,0.20,2,2,1735689601000,true\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("aggTrades.csv", csv_text)


def test_helper_get_and_ts() -> None:
    row = {"is_buyer_maker": "false", "timestamp": "1735689600000"}
    assert _get(row, ("isbuyermaker", "is_buyer_maker")) == "false"
    assert _ts_iso("1735689600000") == "2025-01-01T00:00:00Z"


def test_audit_zip_cvd_sign(tmp_path: Path) -> None:
    p = tmp_path / "sample.zip"
    _zip(p)
    out = audit_zip(p)
    assert out["ok"] is True
    assert out["rows"] == 2
    assert out["maker_true"] == 1
    assert out["maker_false"] == 1
    assert out["taker_buy_qty"] == 0.1
    assert out["taker_sell_qty"] == 0.2
    assert abs(float(out["cvd_qty"]) - (-0.1)) < 1e-9  # type: ignore[arg-type]
    assert out["agg_id_monotonic"] is True
