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
"""Multi-day Binance Vision aggTrades checksum + parse audit."""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import cast

from scripts.audit_binance_vision_aggtrades import (
    audit_zip,
    download_if_missing,
    fetch_text,
    parse_expected_sha256,
    sha256_bytes,
)

BASE = "https://data.binance.vision/data/futures/um/daily/aggTrades/BTCUSDT"
RAW_ROOT = Path("data/raw/binance_um/BTCUSDT")
START = date(2025, 1, 1)
DAYS = 7


def audit_day(day: date) -> dict[str, object]:
    filename = f"BTCUSDT-aggTrades-{day.isoformat()}.zip"
    url = f"{BASE}/{filename}"
    checksum_url = f"{url}.CHECKSUM"
    path = RAW_ROOT / filename
    try:
        download_if_missing(url, path)
        expected = parse_expected_sha256(fetch_text(checksum_url))
        actual = sha256_bytes(path)
        ok = bool(expected) and actual.lower() == expected.lower()
        if not ok:
            return {"date": day.isoformat(), "ok": False, "error": "CHECKSUM_MISMATCH", "expected": expected, "actual": actual}
        parsed = audit_zip(path)
        return {"date": day.isoformat(), "ok": bool(parsed.get("ok")), "expected_sha256": expected, "actual_sha256": actual, "parsed": parsed}
    except Exception as exc:  # noqa: BLE001 (audit must report failure by day)
        return {"date": day.isoformat(), "ok": False, "error": f"{type(exc).__name__}: {exc}"[:240]}


def main() -> int:
    days = [START + timedelta(days=i) for i in range(DAYS)]
    rows = [audit_day(d) for d in days]
    ok_days = sum(1 for r in rows if bool(r["ok"]) is True)
    totals = {
        "rows": 0,
        "maker_true": 0,
        "maker_false": 0,
        "taker_buy_qty": 0.0,
        "taker_sell_qty": 0.0,
        "cvd_qty": 0.0,
    }
    for r in rows:
        if not bool(r["ok"]):
            continue
        p = cast(dict[str, object], r["parsed"])
        totals["rows"] = int(totals["rows"]) + int(p.get("rows", 0))  # type: ignore[arg-type]
        totals["maker_true"] = int(totals["maker_true"]) + int(p.get("maker_true", 0))  # type: ignore[arg-type]
        totals["maker_false"] = int(totals["maker_false"]) + int(p.get("maker_false", 0))  # type: ignore[arg-type]
        totals["taker_buy_qty"] = float(totals["taker_buy_qty"]) + float(p.get("taker_buy_qty", 0.0))  # type: ignore[arg-type]
        totals["taker_sell_qty"] = float(totals["taker_sell_qty"]) + float(p.get("taker_sell_qty", 0.0))  # type: ignore[arg-type]
    totals["cvd_qty"] = float(totals["taker_buy_qty"]) - float(totals["taker_sell_qty"])
    out = {
        "ok": ok_days == DAYS,
        "days": DAYS,
        "ok_days": ok_days,
        "failed_days": DAYS - ok_days,
        "totals": totals,
        "daily": rows,
    }
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if out["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
