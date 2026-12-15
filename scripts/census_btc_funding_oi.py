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
"""Tier B conditional census: extreme funding (+ OI surge) -> tail/MFE/MAE.

Downloads Binance Vision fundingRate monthly ZIPs + metrics daily ZIPs
(public, no auth; research-only CC BY-NC-SA), verifies SHA256 against the
companion .CHECKSUM files, adapts to whatever CSV columns the archives
actually contain (column names are NOT assumed), then measures conditional
tail probabilities and MFE/MAE on the existing 2025-Q1 BTCUSDT M1 bars in
data/market_data.db at horizons T+2h / T+4h / T+8h vs a non-extreme funding
control. No entries, no PnL trade simulation, no strategy module.

See .handoff/tasks/TASK-CRYPTO-FUNDING-CENSUS-01.md.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import sqlite3
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

VISION = "https://data.binance.vision/data/futures/um"
SYMBOL = "BTCUSDT"
RAW_DIR = Path("data/btc_vision")
MARKET_DB = "data/market_data.db"
Q1_START, Q1_END = date(2025, 1, 1), date(2025, 3, 31)
ATR_PERIOD, TAIL_MULT = 14, 3.0
HORIZONS = (2, 4, 8)  # hours after settlement
PRE_BARS = 8  # 2h of M15 pre-drift
GATE_N, COST_FLOOR, TAIL_THRESHOLD = 100, 0.20, 0.364
FEE_RT_BPS = 10.0  # taker fee-only roundtrip lower bound


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def download_verified(url: str, dest: Path) -> bytes:
    """Fetch url; verify sha256 against url+'.CHECKSUM'; fail closed on mismatch."""
    checksum_url = url + ".CHECKSUM"
    with urllib.request.urlopen(checksum_url, timeout=60) as fh:
        expected = fh.read().decode().split()[0].strip().lower()
    if dest.exists() and sha256_bytes(dest.read_bytes()) == expected:
        return dest.read_bytes()
    with urllib.request.urlopen(url, timeout=120) as fh:
        data = fh.read()
    if sha256_bytes(data) != expected:
        raise RuntimeError(f"SHA256 MISMATCH {url}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return data


def zip_csv_frames(data: bytes) -> list[pd.DataFrame]:
    frames: list[pd.DataFrame] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for name in zf.namelist():
            if name.lower().endswith(".csv"):
                frames.append(pd.read_csv(io.BytesIO(zf.read(name)), low_memory=False))
    return frames


def pick_column(df: pd.DataFrame, needles: tuple[str, ...]) -> str | None:
    lowered = {c.lower(): c for c in df.columns}
    for needle in needles:
        for low, orig in lowered.items():
            if needle in low:
                return orig
    return None


EPOCH = pd.Timestamp("1970-01-01T00:00:00Z")


def to_ts_ms(series: pd.Series) -> pd.Series:
    values = pd.to_numeric(series, errors="coerce")
    if values.notna().mean() < 0.9:
        parsed = pd.to_datetime(series, utc=True, errors="coerce")
        secs = (parsed - EPOCH).dt.total_seconds()
        return pd.Series(secs.to_numpy(dtype="float64") * 1000.0, index=series.index)
    med = float(values.dropna().median())
    if med > 1e14:
        scale = 0.001  # microseconds
    elif med > 1e11:
        scale = 1.0  # already ms
    elif med > 1e8:
        scale = 1_000.0  # seconds
    else:
        scale = 1_000_000.0
    return pd.Series(values.to_numpy(dtype="float64") * scale, index=values.index)


def load_funding() -> pd.DataFrame:
    frames: list[pd.DataFrame] = []
    for month in (1, 2, 3):
        url = f"{VISION}/monthly/fundingRate/{SYMBOL}/{SYMBOL}-fundingRate-2025-{month:02d}.zip"
        dest = RAW_DIR / url.split("/um/", 1)[1]
        frames.extend(zip_csv_frames(download_verified(url, dest)))
    if not frames:
        raise RuntimeError("no fundingRate CSV found in archives")
    df = pd.concat(frames, ignore_index=True)
    ts_col = pick_column(df, ("funding_time", "calc_time", "timestamp", "time"))
    rate_col = pick_column(df, ("funding_rate", "last_funding_rate", "fundingrate"))
    if ts_col is None or rate_col is None:
        raise RuntimeError(f"fundingRate columns unrecognized: {list(df.columns)}")
    out = pd.DataFrame(
        {"ts_ms": to_ts_ms(df[ts_col]), "funding": pd.to_numeric(df[rate_col], errors="coerce")}
    )
    out = out.dropna().sort_values("ts_ms").reset_index(drop=True)
    out["ts"] = pd.to_datetime(out["ts_ms"], unit="ms", utc=True)
    mask = out["ts"].dt.date.between(Q1_START, Q1_END)
    result = out.loc[mask].copy()
    return result


def load_oi() -> pd.DataFrame | None:
    """Probe one metrics ZIP first; return None (OI unavailable) if no OI column."""
    probe_url = f"{VISION}/daily/metrics/{SYMBOL}/{SYMBOL}-metrics-2025-01-01.zip"
    probe_dest = RAW_DIR / probe_url.split("/um/", 1)[1]
    probe_frames = zip_csv_frames(download_verified(probe_url, probe_dest))
    if not probe_frames:
        return None
    probe = probe_frames[0]
    oi_col = pick_column(probe, ("sum_open_interest", "open_interest", "openinterest"))
    ts_col = pick_column(probe, ("create_time", "timestamp", "time"))
    if oi_col is None or ts_col is None:
        print(f"OI UNAVAILABLE: metrics probe columns={list(probe.columns)}")
        return None
    frames = [probe]
    day = Q1_START + timedelta(days=1)
    while day <= Q1_END:
        url = f"{VISION}/daily/metrics/{SYMBOL}/{SYMBOL}-metrics-{day.isoformat()}.zip"
        day_frames = zip_csv_frames(download_verified(url, RAW_DIR / url.split("/um/", 1)[1]))
        if day_frames:
            frames.append(day_frames[0])
        day += timedelta(days=1)
    df = pd.concat(frames, ignore_index=True)
    oi_col = pick_column(df, ("sum_open_interest", "open_interest", "openinterest")) or oi_col
    ts_col = pick_column(df, ("create_time", "timestamp", "time")) or ts_col
    out = pd.DataFrame(
        {"ts_ms": to_ts_ms(df[ts_col]), "oi": pd.to_numeric(df[oi_col], errors="coerce")}
    )
    out = out.dropna().sort_values("ts_ms").reset_index(drop=True)
    out["ts"] = pd.to_datetime(out["ts_ms"], unit="ms", utc=True)
    return out


def add_atr(df: pd.DataFrame) -> pd.DataFrame:
    prev_close = df["close"].shift(1)
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    out = df.copy()
    out["atr"] = tr.ewm(alpha=1.0 / ATR_PERIOD, adjust=False, min_periods=ATR_PERIOD).mean()
    return out


def load_bars_m15() -> pd.DataFrame:
    con = sqlite3.connect(MARKET_DB)
    df = pd.read_sql_query(
        "SELECT ts_minute_utc AS ts, open, high, low, close FROM binance_aggtrades_m1 "
        "ORDER BY ts_minute_utc",
        con,
    )
    con.close()
    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    bucket = df["ts"].dt.floor("15min")
    m15 = (
        df.assign(bucket=bucket)
        .groupby("bucket", sort=True)
        .agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"))
        .reset_index()
        .rename(columns={"bucket": "ts"})
    )
    return add_atr(m15)


@dataclass
class EventStats:
    n: int = 0
    unsigned: int = 0
    directional: int = 0
    plain: int = 0
    dir_base: int = 0
    costs: list[float] = field(default_factory=list)
    mfe: list[float] = field(default_factory=list)
    mae: list[float] = field(default_factory=list)


def measure(
    bars: pd.DataFrame, event_times: pd.DatetimeIndex, horizon_h: int
) -> tuple[EventStats, int]:
    """Tail + MFE/MAE (in R, drift-signed) for events at horizon_h hours."""
    pos = {ts: i for i, ts in enumerate(bars["ts"])}
    steps = horizon_h * 4  # M15 bars
    st = EventStats()
    skipped = 0
    for t in event_times:
        i = pos.get(t)
        if i is None or i - PRE_BARS < 0 or i + steps >= len(bars):
            skipped += 1
            continue
        if bars["ts"].iloc[i - PRE_BARS] != t - pd.Timedelta(hours=2):
            skipped += 1
            continue
        if bars["ts"].iloc[i + steps] != t + pd.Timedelta(hours=horizon_h):
            skipped += 1
            continue
        atr = float(bars["atr"].iloc[i])
        if not np.isfinite(atr) or atr <= 0:
            skipped += 1
            continue
        drift = float(bars["close"].iloc[i] - bars["close"].iloc[i - PRE_BARS])
        move = float(bars["close"].iloc[i + steps] - bars["close"].iloc[i])
        window = bars["close"].iloc[i : i + steps + 1]
        r_unit = 1.5 * atr
        tail = abs(move) >= TAIL_MULT * atr
        has_drift = drift != 0
        plain = has_drift and move != 0 and (move > 0) == (drift > 0)
        st.n += 1
        st.unsigned += bool(tail)
        st.directional += bool(tail and plain)
        st.plain += bool(plain)
        st.dir_base += bool(has_drift)
        st.costs.append(FEE_RT_BPS / 10_000.0 * float(bars["close"].iloc[i]) / r_unit)
        if has_drift:
            sign = 1.0 if drift > 0 else -1.0
            signed = (window - float(bars["close"].iloc[i])) * sign / r_unit
            st.mfe.append(float(signed.max()))
            st.mae.append(float(signed.min()))
    return st, skipped


def median_or0(values: list[float] | None) -> float:
    return float(np.median(values)) if values else 0.0


def fmt(name: str, horizon_h: int, st: EventStats, skipped: int, ctrl: EventStats) -> str:
    pre_ok = st.n >= GATE_N and median_or0(st.costs) <= COST_FLOOR
    dir_tail = st.directional / st.dir_base if st.dir_base else 0.0
    ctrl_dir = ctrl.directional / ctrl.dir_base if ctrl.dir_base else 0.0
    verdict = (
        "CANDIDATE_PASSES_TAIL_TEST"
        if pre_ok and dir_tail >= TAIL_THRESHOLD and dir_tail > ctrl_dir
        else ("REJECT_DESIGN_PREFLIGHT" if not pre_ok else "NO_CANDIDATE_PASSES")
    )
    return (
        f"{name:<30} T+{horizon_h}h n={st.n:>4} skip={skipped:>3} "
        f"costR={median_or0(st.costs):.3f} | unsigned={st.unsigned / st.n if st.n else 0:.3f} "
        f"dirTail={dir_tail:.3f} ctrl={ctrl_dir:.3f} | plainCont={st.plain / st.dir_base if st.dir_base else 0:.3f} "
        f"| medMFE_R={median_or0(st.mfe):.2f} medMAE_R={median_or0(st.mae):.2f} | {verdict}"
    )


def self_check() -> None:
    idx = pd.date_range("2025-01-01", periods=400, freq="15min", tz="UTC")
    close = 100.0 + np.arange(400) * 0.1
    close[100 + 8] += 5.0  # T+2h tail jump at idx 100
    bars = pd.DataFrame(
        {"ts": idx, "open": close, "high": close + 0.5, "low": close - 0.5, "close": close}
    )
    bars = add_atr(bars)
    st, skipped = measure(bars, pd.DatetimeIndex([idx[100]]), 2)
    assert skipped == 0 and st.n == 1 and st.unsigned == 1, (st, skipped)
    assert st.directional == 1 and st.dir_base == 1, st
    assert median_or0(st.mfe) > 3.0 and median_or0(st.mae) < 0.5, st
    print("self-check PASS")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-check", action="store_true")
    args = parser.parse_args()
    if args.self_check:
        self_check()
        return

    bars = load_bars_m15()
    funding = load_funding()
    oi = load_oi()
    print(f"bars M15={len(bars)} span={bars['ts'].min()}..{bars['ts'].max()}")
    print(f"funding rows={len(funding)} span={funding['ts'].min()}..{funding['ts'].max()}")
    print(f"oi rows={0 if oi is None else len(oi)} thresholds: GATE_N={GATE_N} "
          f"cost<={COST_FLOOR} dirTail>={TAIL_THRESHOLD}\n")

    abs_f = funding["funding"].abs()
    p75, p90, p95 = (float(abs_f.quantile(q)) for q in (0.75, 0.90, 0.95))
    print(f"|funding| p75={p75:.6f} p90={p90:.6f} p95={p95:.6f}\n")

    rise_q90 = np.inf
    oi_ts_ms = np.array([], dtype="int64")
    oi_vals = np.array([], dtype="float64")
    if oi is not None:
        oi_ts_ms = oi["ts_ms"].to_numpy(dtype="int64")
        oi_vals = oi["oi"].to_numpy(dtype="float64")
        hour_ms = 3_600_000
        idx_now = np.searchsorted(oi_ts_ms, oi_ts_ms, side="right") - 1
        idx_prev = np.searchsorted(oi_ts_ms, oi_ts_ms - hour_ms, side="right") - 1
        valid = (idx_now >= 0) & (idx_prev >= 0)
        jumps = (oi_vals[idx_now[valid]] - oi_vals[idx_prev[valid]])
        rise_q90 = float(np.quantile(jumps, 0.90)) if len(jumps) else np.inf

    def oi_jump_at(t: pd.Timestamp) -> float:
        t_ms = int((t - EPOCH).total_seconds() * 1000)
        i_now = int(np.searchsorted(oi_ts_ms, t_ms, side="right")) - 1
        i_prev = int(np.searchsorted(oi_ts_ms, t_ms - 3_600_000, side="right")) - 1
        if i_now < 0 or i_prev < 0:
            return -np.inf
        return float(oi_vals[i_now] - oi_vals[i_prev])

    def bucket_events(mask: pd.Series) -> pd.DatetimeIndex:
        aligned = funding.loc[mask, "ts"].dt.floor("15min")
        return pd.DatetimeIndex(aligned)

    control_times = bucket_events(abs_f <= float(abs_f.median()))
    groups: list[tuple[str, pd.DatetimeIndex]] = [
        ("ALL_FUNDING", pd.DatetimeIndex(funding["ts"].dt.floor("15min"))),
        ("EXTREME_P75", bucket_events(abs_f >= p75)),
        ("EXTREME_P90", bucket_events(abs_f >= p90)),
        ("EXTREME_P95", bucket_events(abs_f >= p95)),
    ]
    if oi is not None:
        both = funding[abs_f >= p90]
        both_times = pd.DatetimeIndex(
            [t.floor("15min") for t in both["ts"] if oi_jump_at(t) >= rise_q90]
        )
        groups.append(("EXTREME_P90_AND_OI_RISE", both_times))
    else:
        print("EXTREME_P90_AND_OI_RISE: UNAVAILABLE (no OI column in metrics probe)\n")

    for name, times in groups:
        for horizon_h in HORIZONS:
            st, skipped = measure(bars, times, horizon_h)
            ctrl, _ = measure(bars, control_times, horizon_h)
            print(fmt(name, horizon_h, st, skipped, ctrl))


if __name__ == "__main__":
    main()
