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
"""Binance Vision BTCUSDT aggTrades audit (download + SHA256 + parse smoke).

Scope: P0 data audit only. No orders, no WS, no PnL, no strategy.
Raw ZIP disimpan lokal gitignored di data/raw/.
"""
# ponytail: audit satu file harian; generalisasi downloader hanya setelah lolos checksum+parse

from __future__ import annotations

import csv
import hashlib
import io
import json
import urllib.request
import zipfile
from datetime import UTC, datetime
from pathlib import Path

BASE = "https://data.binance.vision/data/futures/um/daily/aggTrades/BTCUSDT"
FILENAME = "BTCUSDT-aggTrades-2025-01-01.zip"
ZIP_URL = f"{BASE}/{FILENAME}"
CHECKSUM_URL = f"{ZIP_URL}.CHECKSUM"
RAW_PATH = Path("data/raw/binance_um/BTCUSDT") / FILENAME


def sha256_bytes(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_text(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read().decode("utf-8", errors="replace")


def download_if_missing(url: str, dest: Path) -> None:
    if dest.exists() and dest.stat().st_size > 0:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=300) as resp:
        dest.write_bytes(resp.read())


def parse_expected_sha256(text: str) -> str:
    parts = text.strip().split()
    return parts[0].lower() if parts else ""


def _get(row: dict[str, str], candidates: tuple[str, ...]) -> str:
    low = {k.strip().lower(): v for k, v in row.items()}
    for c in candidates:
        if c in low:
            return str(low[c])
    for key, val in low.items():
        if any(c in key for c in candidates):
            return str(val)
    return ""


def _ts_iso(raw: str) -> str | None:
    try:
        v = float(raw)
    except ValueError:
        return None
    sec = v / 1000.0 if v > 1e12 else v
    return datetime.fromtimestamp(sec, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def audit_zip(path: Path) -> dict[str, object]:
    with zipfile.ZipFile(path) as zf:
        names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
        if not names:
            return {"ok": False, "error": "NO_CSV_IN_ZIP", "names": zf.namelist()}
        text = zf.read(names[0]).decode("utf-8", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    fields = [f.strip() for f in (reader.fieldnames or [])]
    rows = 0
    maker_true = 0
    maker_false = 0
    taker_buy_qty = 0.0
    taker_sell_qty = 0.0
    prev_agg: int | None = None
    monotonic = True
    first_ts: str | None = None
    last_ts: str | None = None
    for row in reader:
        rows += 1
        maker = _get(row, ("isbuyermaker", "is_buyer_maker", "buyer_maker")).strip().lower()
        qty_raw = _get(row, ("quantity", "qty", "amount"))
        try:
            qty = float(qty_raw) if qty_raw else 0.0
        except ValueError:
            qty = 0.0
        if maker in {"true", "1", "yes"}:
            maker_true += 1
            taker_sell_qty += qty
        elif maker in {"false", "0", "no"}:
            maker_false += 1
            taker_buy_qty += qty
        ts_raw = _get(row, ("timestamp", "time", "trade_time"))
        ts_iso = _ts_iso(ts_raw)
        if rows == 1:
            first_ts = ts_iso
        last_ts = ts_iso
        agg_raw = _get(row, ("agg_trade_id", "aggtradeid", "agg_id"))
        try:
            agg = int(float(agg_raw)) if agg_raw else None
        except ValueError:
            agg = None
        if agg is not None:
            if prev_agg is not None and agg < prev_agg:
                monotonic = False
            prev_agg = agg
    return {
        "ok": rows > 0 and maker_true + maker_false == rows,
        "csv_member": names[0],
        "fieldnames": fields,
        "rows": rows,
        "maker_true": maker_true,
        "maker_false": maker_false,
        "taker_buy_qty": taker_buy_qty,
        "taker_sell_qty": taker_sell_qty,
        "cvd_qty": taker_buy_qty - taker_sell_qty,
        "agg_id_monotonic": monotonic,
        "first_ts_utc": first_ts,
        "last_ts_utc": last_ts,
    }


def main() -> int:
    download_if_missing(ZIP_URL, RAW_PATH)
    expected = parse_expected_sha256(fetch_text(CHECKSUM_URL))
    actual = sha256_bytes(RAW_PATH)
    checksum_ok = bool(expected) and actual.lower() == expected.lower()
    parsed = audit_zip(RAW_PATH) if checksum_ok else {"ok": False, "error": "CHECKSUM_MISMATCH"}
    out = {
        "ok": bool(checksum_ok and parsed.get("ok") is True),
        "zip_url": ZIP_URL,
        "checksum_url": CHECKSUM_URL,
        "expected_sha256": expected,
        "actual_sha256": actual,
        "checksum_ok": checksum_ok,
        "raw_path": str(RAW_PATH),
        "raw_bytes": RAW_PATH.stat().st_size if RAW_PATH.exists() else 0,
        "parsed": parsed,
    }
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if out["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
