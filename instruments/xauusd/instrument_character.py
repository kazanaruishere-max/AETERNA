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
"""Instrument character profiler for XAUUSD (descriptive, research-only).

Mengukur karakter venue dari bar M15 yang sudah ada: atlas per jam UTC,
drift sesudah mốc sesi, dan persistensi antar-tahun. BUKAN strategi,
tidak ada sinyal, tidak ada klaim performa, tidak ada wiring runtime.

Sumber data: parquet M15 lokal (timestamp_utc, open/high/low/close, spread
opsional). Fungsi murni atas DataFrame; tanpa I/O MT5.
"""
# ponytail: profiler deskriptif satu-instrumen; generalisasi ke NAS100/EURUSD setelah datanya dipin

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

HORIZONS_MIN = (30, 60, 120)
SESSION_MARKS_UTC = (7, 13)  # 07:00 window beku; 13:00 kandidat overlap adapter (label hipotesis)


@dataclass(frozen=True)
class HourlyRow:
    hour_utc: int
    n_bars: int
    median_range: float
    median_spread_pts: float
    p90_spread_pts: float
    spread_fallback: bool


@dataclass(frozen=True)
class DriftRow:
    mark_hour_utc: int
    horizon_min: int
    n_events: int
    median_drift_atr: float
    mean_drift_atr: float
    frac_positive: float
    years_present: int
    years_same_sign: int


@dataclass(frozen=True)
class InstrumentCharacterProfile:
    instrument_id: str
    n_bars: int
    start_utc: str
    end_utc: str
    hourly: tuple[HourlyRow, ...]
    drifts: tuple[DriftRow, ...]
    years: tuple[int, ...]


def _prepare(m15: pd.DataFrame) -> pd.DataFrame:
    df = m15.copy()
    df["ts"] = pd.to_datetime(df["timestamp_utc"], utc=True)
    df = df.sort_values("ts").reset_index(drop=True)
    if "spread" not in df.columns:
        df["spread"] = 200.0
        df["_spread_fallback"] = True
    else:
        df["spread"] = pd.to_numeric(df["spread"], errors="coerce").fillna(200.0)
        df["_spread_fallback"] = False
    prev_close = df["close"].shift(1)
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    df["atr14"] = tr.rolling(14).mean()
    df["hour"] = df["ts"].dt.hour
    df["year"] = df["ts"].dt.year
    df["range"] = df["high"] - df["low"]
    return df


def build_profile(m15: pd.DataFrame, instrument_id: str = "XAUUSD") -> InstrumentCharacterProfile:
    """Bangun profil karakter deskriptif dari bar M15 (anti look-ahead per mốc)."""
    df = _prepare(m15)
    hourly: list[HourlyRow] = []
    for h in range(24):
        sub = df[df["hour"] == h]
        if sub.empty:
            hourly.append(HourlyRow(h, 0, 0.0, 0.0, 0.0, bool(df["_spread_fallback"].iloc[0]) if len(df) else True))
            continue
        hourly.append(
            HourlyRow(
                hour_utc=h,
                n_bars=len(sub),
                median_range=float(sub["range"].median()),
                median_spread_pts=float(sub["spread"].median()),
                p90_spread_pts=float(sub["spread"].quantile(0.90)),
                spread_fallback=bool(sub["_spread_fallback"].iloc[0]),
            )
        )
    drifts: list[DriftRow] = []
    close_arr = df["close"].to_numpy(dtype=float)
    atr_arr = df["atr14"].to_numpy(dtype=float)
    years_arr = df["year"].to_numpy(dtype=int)
    # indeks mốc per (tanggal, jam): bar pertama menit==0 pada jam mốc
    ts_norm = df["ts"].dt.floor("min")
    key_to_idx: dict[tuple[str, int], int] = {}
    for i, (tsv, hh) in enumerate(zip(ts_norm.astype(str), df["hour"].to_numpy(dtype=int))):
        key_to_idx.setdefault((str(tsv)[:10], int(hh)), i)
    years = sorted(int(y) for y in df["year"].unique())
    for mark_h in SESSION_MARKS_UTC:
        for horizon in HORIZONS_MIN:
            steps = horizon // 15
            vals: list[float] = []
            by_year: dict[int, list[float]] = {}
            for (_day_str, hh), base_i in key_to_idx.items():
                if hh != mark_h:
                    continue
                fut_i = base_i + steps
                if fut_i >= len(df):
                    continue
                atr0 = float(atr_arr[base_i])
                if not np.isfinite(atr0) or atr0 <= 0:
                    continue
                drift_atr = float(close_arr[fut_i] - close_arr[base_i]) / atr0
                vals.append(drift_atr)
                by_year.setdefault(int(years_arr[base_i]), []).append(drift_atr)
            if not vals:
                drifts.append(DriftRow(mark_h, horizon, 0, 0.0, 0.0, 0.0, 0, 0))
                continue
            arr = np.array(vals, dtype=float)
            overall_sign = 1.0 if float(np.median(arr)) >= 0 else -1.0
            same = 0
            present = 0
            for vv in by_year.values():
                if len(vv) < 5:
                    continue
                present += 1
                if (float(np.median(vv)) >= 0) == (overall_sign >= 0):
                    same += 1
            drifts.append(
                DriftRow(
                    mark_hour_utc=mark_h,
                    horizon_min=int(horizon),
                    n_events=len(vals),
                    median_drift_atr=float(np.median(arr)),
                    mean_drift_atr=float(arr.mean()),
                    frac_positive=float((arr > 0).mean()),
                    years_present=int(present),
                    years_same_sign=int(same),
                )
            )
    return InstrumentCharacterProfile(
        instrument_id=instrument_id,
        n_bars=len(df),
        start_utc=str(df["ts"].min()) if len(df) else "",
        end_utc=str(df["ts"].max()) if len(df) else "",
        hourly=tuple(hourly),
        drifts=tuple(drifts),
        years=tuple(int(y) for y in years),
    )
