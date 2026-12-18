# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
"""Stage 0: Fetch HistData 2016-2023 M1, verify 2023 MT5 parity, & merge 2016-2026 parquets."""

from __future__ import annotations

import http.cookiejar
import io
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
HIST_DIR = ROOT / "data" / "historical"
PARITY_JSON = ROOT / "data" / "histdata_parity_report.json"
CACHE_DIR = Path(os.environ.get("LOCALAPPDATA", str(ROOT))) / "Temp" / "aeterna_histdata_cache"


def _download_histdata_year(fxpair: str, year: int, retries: int = 3) -> pd.DataFrame:
    """Download/cache one year of HistData M1 ASCII ZIP and convert America/New_York to UTC."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    zp = CACHE_DIR / f"{fxpair.upper()}_{year}.zip"

    if not zp.exists() or zp.stat().st_size < 1000:
        slug = fxpair.lower()
        page_url = f"https://www.histdata.com/download-free-forex-historical-data/?/ascii/1-minute-bar-quotes/{slug}/{year}"
        last_err: Exception | None = None
        for attempt in range(retries):
            try:
                cj = http.cookiejar.CookieJar()
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
                opener.addheaders = [("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64)")]
                html = opener.open(page_url, timeout=30).read().decode("utf-8", "ignore")
                m = re.search(r'name="tk"[^>]*value="([^"]+)"', html)
                if not m:
                    raise RuntimeError(f"Could not find tk token on {page_url}")
                payload = urllib.parse.urlencode(
                    {
                        "tk": m.group(1),
                        "date": str(year),
                        "datemonth": str(year),
                        "platform": "ASCII",
                        "timeframe": "M1",
                        "fxpair": fxpair.upper(),
                    }
                ).encode()
                req = urllib.request.Request(
                    "https://www.histdata.com/get.php",
                    data=payload,
                    headers={"Referer": page_url},
                )
                raw = opener.open(req, timeout=120).read()
                with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                    if not zf.namelist():
                        raise RuntimeError(f"Empty ZIP for {fxpair} {year}")
                zp.write_bytes(raw)
                break
            except (OSError, urllib.error.URLError, zipfile.BadZipFile, RuntimeError) as exc:
                last_err = exc
                time.sleep(2.0 * (attempt + 1))
        else:
            raise RuntimeError(f"Failed downloading {fxpair} {year}: {last_err}")

    with zipfile.ZipFile(zp) as zf:
        csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
        if not csv_names:
            raise RuntimeError(f"No CSV inside ZIP for {fxpair} {year}")
        with zf.open(csv_names[0]) as f:
            df = pd.read_csv(
                f,
                sep=";",
                header=None,
                names=["dt_str", "open", "high", "low", "close", "tick_volume"],
                dtype={
                    "dt_str": str,
                    "open": float,
                    "high": float,
                    "low": float,
                    "close": float,
                    "tick_volume": float,
                },
            )

    # HistData ASCII timestamps follow America/New_York (EST/EDT with US DST).
    naive = pd.to_datetime(df["dt_str"], format="%Y%m%d %H%M%S")
    df["timestamp_utc"] = (
        naive.dt.tz_localize("America/New_York", ambiguous="NaT", nonexistent="NaT").dt.tz_convert("UTC")
    )
    df = df.dropna(subset=["timestamp_utc"])
    return df[["timestamp_utc", "open", "high", "low", "close", "tick_volume"]]


def resample_ohlcv(df_m1: pd.DataFrame, rule: str) -> pd.DataFrame:
    """Resample UTC M1 bars into H1 or H4 bars cleanly."""
    df = df_m1.sort_values("timestamp_utc").drop_duplicates("timestamp_utc").set_index("timestamp_utc")
    agg = df.resample(rule, label="left", closed="left").agg(
        {
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "tick_volume": "sum",
        }
    )
    agg = agg.dropna(subset=["open", "close"]).reset_index()
    agg["spread"] = np.float64(0.0)
    agg["real_volume"] = np.uint64(0)
    agg["tick_volume"] = agg["tick_volume"].fillna(0).astype(np.uint64)
    return agg[
        ["timestamp_utc", "open", "high", "low", "close", "tick_volume", "spread", "real_volume"]
    ]


def verify_parity_2023(
    df_hist: pd.DataFrame,
    df_mt5: pd.DataFrame,
    *,
    is_fx: bool,
) -> dict[str, Any]:
    """Verify 2023 return correlation and median price parity against MT5."""
    h = df_hist.copy()
    m = df_mt5.copy()
    h["timestamp_utc"] = pd.to_datetime(h["timestamp_utc"], utc=True)
    m["timestamp_utc"] = pd.to_datetime(m["timestamp_utc"], utc=True)

    h23 = h[h["timestamp_utc"].dt.year == 2023]
    m23 = m[m["timestamp_utc"].dt.year == 2023]
    merged = h23.merge(m23, on="timestamp_utc", suffixes=("_hist", "_mt5")).sort_values("timestamp_utc")
    if len(merged) < 200:
        raise RuntimeError(f"Insufficient 2023 overlap bars for parity check: {len(merged)}")

    r_hist = merged["close_hist"].pct_change().dropna()
    r_mt5 = merged["close_mt5"].pct_change().dropna()
    corr = float(r_hist.corr(r_mt5))
    abs_diff = (merged["close_hist"] - merged["close_mt5"]).abs()
    med_abs = float(abs_diff.median())
    med_bps = float(((abs_diff / merged["close_mt5"]) * 10_000.0).median())

    passed = (corr >= 0.92 and med_abs <= 0.0001) if is_fx else (corr >= 0.92 and med_bps <= 15.0)

    return {
        "overlap_bars": len(merged),
        "return_corr": round(corr, 6),
        "median_abs_diff": round(med_abs, 6),
        "median_diff_bps": round(med_bps, 2),
        "passed": passed,
    }


def fetch_and_merge_pair(
    *,
    hist_pair: str,
    mt5_path: Path,
    out_path: Path,
    rule: str,
    is_fx: bool,
    years: range = range(2016, 2024),
) -> dict[str, Any]:
    """Fetch HistData 2016-2023, verify 2023 MT5 parity, and merge into 2016-2026 parquet."""
    print(f"Downloading/loading {hist_pair} {years.start}-{years.stop - 1} M1...")
    with ThreadPoolExecutor(max_workers=2) as pool:
        parts = list(pool.map(lambda yr: _download_histdata_year(hist_pair, yr), years))

    df_m1 = pd.concat(parts, ignore_index=True)
    df_hist = resample_ohlcv(df_m1, rule)

    df_mt5 = pd.read_parquet(mt5_path)
    df_mt5["timestamp_utc"] = pd.to_datetime(df_mt5["timestamp_utc"], utc=True)
    parity = verify_parity_2023(df_hist, df_mt5, is_fx=is_fx)
    print(f"[Parity {hist_pair} vs {mt5_path.name} (2023)] {parity}")
    if not parity["passed"]:
        raise RuntimeError(f"Parity gate FAILED for {hist_pair}: {parity}")

    mt5_start = df_mt5["timestamp_utc"].min()
    pre_mt5 = df_hist[df_hist["timestamp_utc"] < mt5_start]
    cols = ["timestamp_utc", "open", "high", "low", "close", "tick_volume", "spread", "real_volume"]
    for c in ("tick_volume", "spread", "real_volume"):
        if c not in df_mt5.columns:
            df_mt5[c] = 0
    merged = (
        pd.concat([pre_mt5[cols], df_mt5[cols]], ignore_index=True)
        .drop_duplicates(subset=["timestamp_utc"])
        .sort_values("timestamp_utc")
        .reset_index(drop=True)
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    merged.to_parquet(out_path, index=False)
    print(
        f"[Merged {hist_pair} {rule}] rows={len(merged)} range={merged['timestamp_utc'].min()} .. {merged['timestamp_utc'].max()} -> {out_path}"
    )
    return {
        "hist_pair": hist_pair,
        "rule": rule,
        "rows": len(merged),
        "min_utc": str(merged["timestamp_utc"].min()),
        "max_utc": str(merged["timestamp_utc"].max()),
        "parity_2023": parity,
    }


def main() -> int:
    report: dict[str, Any] = {}
    report["EURUSD"] = fetch_and_merge_pair(
        hist_pair="EURUSD",
        mt5_path=HIST_DIR / "eurusdm_h4.parquet",
        out_path=HIST_DIR / "eurusdm_2016_2026_h4.parquet",
        rule="4h",
        is_fx=True,
    )
    report["NAS100"] = fetch_and_merge_pair(
        hist_pair="NSXUSD",
        mt5_path=HIST_DIR / "ustecm_h1.parquet",
        out_path=HIST_DIR / "ustecm_2016_2026_h1.parquet",
        rule="1h",
        is_fx=False,
    )
    PARITY_JSON.parent.mkdir(parents=True, exist_ok=True)
    PARITY_JSON.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
