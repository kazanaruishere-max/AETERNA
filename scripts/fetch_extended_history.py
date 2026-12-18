"""Fetch extended historical H4 bars: XAUUSDm (2015+) via MT5 and BTCUSDT (2017+) via data.binance.vision."""

from __future__ import annotations

import argparse
import csv
import io
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
HIST_DIR = ROOT / "data" / "historical"

BINANCE_MONTHLY_URL = (
    "https://data.binance.vision/data/spot/monthly/klines/BTCUSDT/{interval}/BTCUSDT-{interval}-{ym}.zip"
)
BINANCE_DAILY_URL = (
    "https://data.binance.vision/data/spot/daily/klines/BTCUSDT/{interval}/BTCUSDT-{interval}-{ymd}.zip"
)


def _epoch_to_utc_s(raw_ts: int) -> int:
    """Convert Binance epoch (ms or us since 2025) to integer UTC seconds."""
    if raw_ts >= 10**14:
        return raw_ts // 1_000_000
    if raw_ts >= 10**11:
        return raw_ts // 1_000
    return raw_ts


def _download_binance_zip(url: str) -> list[tuple[int, float, float, float, float, float, int]]:
    """Download and parse a single Binance kline zip; returns empty list on HTTP 404."""
    req = urllib.request.Request(url, headers={"User-Agent": "AeternaQuant/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return []
        raise

    rows: list[tuple[int, float, float, float, float, float, int]] = []
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        for name in zf.namelist():
            if not name.endswith(".csv"):
                continue
            with zf.open(name) as f:
                reader = csv.reader(io.TextIOWrapper(f, encoding="utf-8"))
                for rec in reader:
                    if not rec or not rec[0].isdigit():
                        continue
                    ts_s = _epoch_to_utc_s(int(rec[0]))
                    o, h, l, c = float(rec[1]), float(rec[2]), float(rec[3]), float(rec[4])
                    vol = float(rec[5])
                    trades = int(float(rec[8])) if len(rec) > 8 else 0
                    rows.append((ts_s, o, h, l, c, vol, trades))
    return rows


def fetch_xauusd_mt5(out_path: Path) -> None:
    """Export XAUUSDm H4 from 2015-01-01 UTC via local MT5 terminal and verify overlap."""
    import MetaTrader5 as mt5

    if not mt5.initialize():
        raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")

    try:
        start = datetime(2015, 1, 1, tzinfo=UTC)
        end = datetime.now(UTC)
        rates = mt5.copy_rates_range("XAUUSDm", mt5.TIMEFRAME_H4, start, end)
        if rates is None or len(rates) == 0:
            raise RuntimeError(f"MT5 copy_rates_range returned empty: {mt5.last_error()}")

        df = pd.DataFrame(rates)
        df["timestamp_utc"] = pd.to_datetime(df["time"], unit="s", utc=True)
        df = (
            df[
                [
                    "timestamp_utc",
                    "open",
                    "high",
                    "low",
                    "close",
                    "tick_volume",
                    "spread",
                    "real_volume",
                ]
            ]
            .drop_duplicates(subset=["timestamp_utc"])
            .sort_values("timestamp_utc")
            .reset_index(drop=True)
        )
    finally:
        mt5.shutdown()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(out_path, index=False)
    print(
        f"[MT5 XAUUSDm H4] rows={len(df)} range={df['timestamp_utc'].min()} .. {df['timestamp_utc'].max()} -> {out_path}"
    )

    ref_path = HIST_DIR / "xauusdm_h4.parquet"
    if ref_path.exists():
        ref = pd.read_parquet(ref_path)
        ref["timestamp_utc"] = pd.to_datetime(ref["timestamp_utc"], utc=True)
        merged = df.merge(ref, on="timestamp_utc", suffixes=("_new", "_ref"))
        max_diff = float((merged["close_new"] - merged["close_ref"]).abs().max()) if len(merged) else float("nan")
        print(f"  [Parity vs {ref_path.name}] overlap_bars={len(merged)} max_abs_close_diff={max_diff:.6f}")


def fetch_btc_binance(out_path: Path, *, interval: str = "4h") -> None:
    """Download BTCUSDT klines (2017-08 .. 2026-12) from data.binance.vision."""
    now_utc = datetime.now(UTC)
    urls: list[str] = []

    y, m = 2017, 8
    while (y, m) < (now_utc.year, now_utc.month):
        urls.append(BINANCE_MONTHLY_URL.format(interval=interval, ym=f"{y:04d}-{m:02d}"))
        m += 1
        if m > 12:
            m = 1
            y += 1

    day = datetime(now_utc.year, now_utc.month, 1, tzinfo=UTC)
    while day.date() < now_utc.date():
        urls.append(BINANCE_DAILY_URL.format(interval=interval, ymd=day.strftime("%Y-%m-%d")))
        day += timedelta(days=1)

    all_rows: list[tuple[int, float, float, float, float, float, int]] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = {pool.submit(_download_binance_zip, u): u for u in urls}
        for fut in as_completed(futs):
            all_rows.extend(fut.result())

    if not all_rows:
        raise RuntimeError("No Binance BTCUSDT rows downloaded")

    df = pd.DataFrame(
        all_rows,
        columns=["ts_s", "open", "high", "low", "close", "real_volume", "tick_volume"],
    )
    df["timestamp_utc"] = pd.to_datetime(df["ts_s"], unit="s", utc=True)
    df["spread"] = np.float64(0.0)
    df = (
        df[
            [
                "timestamp_utc",
                "open",
                "high",
                "low",
                "close",
                "tick_volume",
                "spread",
                "real_volume",
            ]
        ]
        .drop_duplicates(subset=["timestamp_utc"])
        .sort_values("timestamp_utc")
        .reset_index(drop=True)
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(out_path, index=False)
    print(
        f"[Binance BTCUSDT {interval}] rows={len(df)} range={df['timestamp_utc'].min()} .. {df['timestamp_utc'].max()} -> {out_path}"
    )

    ref_name = "btcusdm_h1.parquet" if interval == "1h" else "btcusdm_h4.parquet"
    ref_path = HIST_DIR / ref_name
    if ref_path.exists():
        ref = pd.read_parquet(ref_path)
        ref["timestamp_utc"] = pd.to_datetime(ref["timestamp_utc"], utc=True)
        merged = df.merge(ref, on="timestamp_utc", suffixes=("_bin", "_exn"))
        if len(merged):
            diff_bps = ((merged["close_bin"] - merged["close_exn"]).abs() / merged["close_exn"]) * 10_000.0
            print(
                f"  [Parity vs {ref_path.name}] overlap_bars={len(merged)} "
                f"median_diff_bps={float(diff_bps.median()):.2f} p95_diff_bps={float(diff_bps.quantile(0.95)):.2f}"
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch extended historical data")
    parser.add_argument("--xauusd-mt5", action="store_true")
    parser.add_argument("--btc-binance", action="store_true")
    parser.add_argument("--btc-binance-1h", action="store_true")
    args = parser.parse_args()

    if not args.xauusd_mt5 and not args.btc_binance and not args.btc_binance_1h:
        args.xauusd_mt5 = True
        args.btc_binance = True

    if args.xauusd_mt5:
        fetch_xauusd_mt5(HIST_DIR / "xauusdm_2015_2026_h4.parquet")
    if args.btc_binance:
        fetch_btc_binance(HIST_DIR / "btcusdt_binance_2017_2026_h4.parquet", interval="4h")
    if args.btc_binance_1h:
        fetch_btc_binance(HIST_DIR / "btcusdt_binance_2017_2026_h1.parquet", interval="1h")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
