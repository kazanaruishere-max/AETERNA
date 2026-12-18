# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportAttributeAccessIssue=false
# pyright: reportArgumentType=false
# pyright: reportGeneralTypeIssues=false
"""Shared multi-asset quantitative character profiler (descriptive, research-only).

Module: engine.analysis_engine.python.character_profiler
Responsibility: Measure per-instrument market character from OHLCV bars using SSoT
    Wilder ATR (`indicators.calculate_atr`): hourly range/spread/Cost-to-ATR,
    session-mark drift, Hurst exponent, Variance Ratio, Ornstein-Uhlenbeck half-life,
    and 1h..12h MFE/MAE distributions. Zero signals, zero order execution.
Owner: aeterna-research
Tier: B
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

from engine.analysis_engine.python.indicators import calculate_atr

HORIZONS_MIN = (30, 60, 120)
EXCURSION_HORIZONS_BARS = (4, 8, 16, 32, 48)  # 1h, 2h, 4h, 8h, 12h on M15
DEFAULT_SESSION_MARKS_UTC = (7, 13)


@dataclass(frozen=True)
class HourlyRow:
    """Hourly liquidity, range, spread, and Cost-to-ATR summary."""

    hour_utc: int
    n_bars: int
    median_range: float
    median_spread_pts: float
    p90_spread_pts: float
    spread_fallback: bool
    cost_to_atr_pct: float = 0.0


@dataclass(frozen=True)
class DriftRow:
    """Post-session-mark drift in Wilder ATR14 units."""

    mark_hour_utc: int
    horizon_min: int
    n_events: int
    median_drift_atr: float
    mean_drift_atr: float
    frac_positive: float
    years_present: int
    years_same_sign: int


@dataclass(frozen=True)
class HorizonExcursionRow:
    """Empirical MFE/MAE distribution in Wilder ATR14 units for a forward horizon."""

    horizon_bars: int
    horizon_hours: float
    n_samples: int
    median_mfe_atr: float
    p75_mfe_atr: float
    median_mae_atr: float
    p75_mae_atr: float
    mfe_to_mae_ratio: float


@dataclass(frozen=True)
class DynamicsSummary:
    """Scale-free time-series dynamics and transaction cost feasibility."""

    hurst_exponent: float
    variance_ratio_q4: float
    ou_half_life_bars: float
    median_atr14: float
    median_spread_price: float
    cost_to_atr_pct: float


@dataclass(frozen=True)
class InstrumentCharacterProfile:
    """Complete descriptive character profile for one instrument."""

    instrument_id: str
    n_bars: int
    start_utc: str
    end_utc: str
    hourly: tuple[HourlyRow, ...]
    drifts: tuple[DriftRow, ...]
    years: tuple[int, ...]
    excursions: tuple[HorizonExcursionRow, ...] = ()
    dynamics: DynamicsSummary | None = None


def _prepare(
    m15: pd.DataFrame,
    *,
    default_spread_pts: float,
) -> pd.DataFrame:
    df = m15.copy()
    df["ts"] = pd.to_datetime(df["timestamp_utc"], utc=True)
    df = df.sort_values("ts").reset_index(drop=True)
    if "spread" not in df.columns:
        df["spread"] = float(default_spread_pts)
        df["_spread_fallback"] = True
    else:
        df["spread"] = pd.to_numeric(df["spread"], errors="coerce").fillna(
            float(default_spread_pts)
        )
        df["_spread_fallback"] = False

    atr_series = calculate_atr(
        df["high"].astype(float),
        df["low"].astype(float),
        df["close"].astype(float),
        period=14,
    )
    df["atr14"] = atr_series
    df["hour"] = df["ts"].dt.hour
    df["year"] = df["ts"].dt.year
    df["range"] = df["high"].astype(float) - df["low"].astype(float)
    return df


def _compute_hurst(log_returns: np.ndarray) -> float:
    """Estimate R/S Hurst exponent over dyadic sub-windows (returns 0.5 on insufficient data)."""
    n = int(log_returns.shape[0])
    if n < 64:
        return 0.5
    lags = [k for k in (16, 32, 64, 128, 256, 512) if k <= n // 2]
    if len(lags) < 2:
        return 0.5
    rs_means: list[float] = []
    valid_lags: list[int] = []
    for k in lags:
        blocks = n // k
        rs_vals: list[float] = []
        for b in range(blocks):
            seg = log_returns[b * k : (b + 1) * k]
            centered = seg - float(np.mean(seg))
            cum = np.cumsum(centered)
            r = float(np.max(cum) - np.min(cum))
            s = float(np.std(seg, ddof=1))
            if s > 1e-12 and r > 0.0:
                rs_vals.append(r / s)
        if rs_vals:
            valid_lags.append(k)
            rs_means.append(float(np.mean(rs_vals)))
    if len(valid_lags) < 2:
        return 0.5
    slope = float(
        np.polyfit(np.log(np.asarray(valid_lags)), np.log(np.asarray(rs_means)), 1)[0]
    )
    if not math.isfinite(slope):
        return 0.5
    return float(max(0.0, min(1.0, slope)))


def _compute_variance_ratio(log_returns: np.ndarray, q: int = 4) -> float:
    """Lo-MacKinlay variance ratio VR(q) = Var(q-bar return) / (q * Var(1-bar return))."""
    n = int(log_returns.shape[0])
    if n < q * 8:
        return 1.0
    var_1 = float(np.var(log_returns, ddof=1))
    if var_1 <= 1e-18:
        return 1.0
    q_ret = pd.Series(log_returns).rolling(q).sum().dropna().to_numpy(dtype=float)
    if q_ret.shape[0] < 8:
        return 1.0
    var_q = float(np.var(q_ret, ddof=1))
    vr = var_q / (float(q) * var_1)
    return float(vr) if math.isfinite(vr) else 1.0


def _compute_ou_half_life(closes: np.ndarray) -> float:
    """Estimate Ornstein-Uhlenbeck half-life in bars on log-price AR(1) deviations."""
    if closes.shape[0] < 64:
        return float("inf")
    log_p = np.log(np.maximum(closes, 1e-12))
    # Detrend slowly with 96-bar rolling mean (~1 day M15) to measure intraday mean reversion
    mean_96 = pd.Series(log_p).rolling(96, min_periods=32).mean().to_numpy(dtype=float)
    valid = np.isfinite(mean_96)
    if int(np.sum(valid)) < 32:
        return float("inf")
    spread = log_p[valid] - mean_96[valid]
    lag = spread[:-1]
    diff = np.diff(spread)
    var_lag = float(np.var(lag))
    if var_lag <= 1e-18:
        return float("inf")
    beta = float(np.cov(lag, diff, ddof=0)[0, 1]) / var_lag
    if not math.isfinite(beta) or beta >= -1e-6:
        return float("inf")
    hl = -math.log(2.0) / beta
    return float(hl) if math.isfinite(hl) and hl > 0.0 else float("inf")


def _compute_excursions(
    df: pd.DataFrame,
    horizons_bars: tuple[int, ...] = EXCURSION_HORIZONS_BARS,
) -> tuple[HorizonExcursionRow, ...]:
    """Compute forward unsigned MFE/MAE (max favourable vs adverse excursion from close) in ATR14."""
    n = len(df)
    closes = df["close"].to_numpy(dtype=float)
    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)
    atrs = df["atr14"].to_numpy(dtype=float)

    rows: list[HorizonExcursionRow] = []
    for h in horizons_bars:
        if n <= h + 15:
            rows.append(
                HorizonExcursionRow(h, round(h * 0.25, 2), 0, 0.0, 0.0, 0.0, 0.0, 0.0)
            )
            continue
        valid_mask = np.isfinite(atrs[: n - h]) & (atrs[: n - h] > 0.0)
        idx = np.where(valid_mask)[0]
        if idx.size == 0:
            rows.append(
                HorizonExcursionRow(h, round(h * 0.25, 2), 0, 0.0, 0.0, 0.0, 0.0, 0.0)
            )
            continue
        # Subsample every 4 bars (1h) to keep overlapping correlation bounded & fast
        idx = idx[::4]
        up_exc = np.empty(idx.size, dtype=float)
        dn_exc = np.empty(idx.size, dtype=float)
        for pos, i in enumerate(idx):
            c0 = closes[i]
            a0 = atrs[i]
            hi = float(np.max(highs[i + 1 : i + 1 + h]))
            lo = float(np.min(lows[i + 1 : i + 1 + h]))
            up_exc[pos] = max(0.0, hi - c0) / a0
            dn_exc[pos] = max(0.0, c0 - lo) / a0
        mfe = np.maximum(up_exc, dn_exc)
        mae = np.minimum(up_exc, dn_exc)
        med_mfe = float(np.median(mfe))
        med_mae = float(np.median(mae))
        ratio = med_mfe / med_mae if med_mae > 1e-9 else 0.0
        rows.append(
            HorizonExcursionRow(
                horizon_bars=h,
                horizon_hours=round(h * 0.25, 2),
                n_samples=int(idx.size),
                median_mfe_atr=med_mfe,
                p75_mfe_atr=float(np.percentile(mfe, 75)),
                median_mae_atr=med_mae,
                p75_mae_atr=float(np.percentile(mae, 75)),
                mfe_to_mae_ratio=ratio,
            )
        )
    return tuple(rows)


def build_profile(
    m15: pd.DataFrame,
    instrument_id: str,
    *,
    point_size: float = 0.01,
    default_spread_pts: float = 200.0,
    session_marks_utc: tuple[int, ...] = DEFAULT_SESSION_MARKS_UTC,
    horizons_min: tuple[int, ...] = HORIZONS_MIN,
) -> InstrumentCharacterProfile:
    """Build descriptive character profile from M15 bars (strict anti-lookahead)."""
    df = _prepare(m15, default_spread_pts=default_spread_pts)
    hourly: list[HourlyRow] = []
    for h in range(24):
        sub = df[df["hour"] == h]
        if sub.empty:
            fb = bool(df["_spread_fallback"].iloc[0]) if len(df) else True
            hourly.append(HourlyRow(h, 0, 0.0, 0.0, 0.0, fb, 0.0))
            continue
        med_spread = float(sub["spread"].median())
        med_atr = float(sub["atr14"].dropna().median()) if sub["atr14"].notna().any() else 0.0
        spread_px = med_spread * float(point_size)
        cost_atr_pct = (spread_px / med_atr) * 100.0 if med_atr > 0.0 else 0.0
        hourly.append(
            HourlyRow(
                hour_utc=h,
                n_bars=len(sub),
                median_range=float(sub["range"].median()),
                median_spread_pts=med_spread,
                p90_spread_pts=float(np.percentile(sub["spread"].to_numpy(dtype=float), 90)),
                spread_fallback=bool(sub["_spread_fallback"].iloc[0]),
                cost_to_atr_pct=cost_atr_pct,
            )
        )

    minute_col = df["ts"].dt.minute
    atr_arr = df["atr14"].to_numpy(dtype=float)
    close_arr = df["close"].to_numpy(dtype=float)
    year_arr = df["year"].to_numpy(dtype=int)

    drifts: list[DriftRow] = []
    for mark_h in session_marks_utc:
        mark_idx = df.index[(df["hour"] == mark_h) & (minute_col == 0)].to_numpy()
        for h_min in horizons_min:
            step = h_min // 15
            vals: list[float] = []
            by_year: dict[int, list[float]] = {}
            for idx in mark_idx:
                j = int(idx) + step
                if j >= len(df):
                    continue
                atr0 = float(atr_arr[idx])
                if not np.isfinite(atr0) or atr0 <= 0.0:
                    continue
                ret_atr = (float(close_arr[j]) - float(close_arr[idx])) / atr0
                vals.append(ret_atr)
                by_year.setdefault(int(year_arr[idx]), []).append(ret_atr)
            if not vals:
                drifts.append(DriftRow(mark_h, h_min, 0, 0.0, 0.0, 0.0, 0, 0))
                continue
            arr = np.asarray(vals, dtype=float)
            med = float(np.median(arr))
            sgn = 1 if med > 0.0 else (-1 if med < 0.0 else 0)
            same = sum(
                1
                for ys in by_year.values()
                if sgn != 0 and ((1 if float(np.median(ys)) > 0.0 else -1) == sgn)
            )
            drifts.append(
                DriftRow(
                    mark_hour_utc=mark_h,
                    horizon_min=h_min,
                    n_events=len(arr),
                    median_drift_atr=med,
                    mean_drift_atr=float(np.mean(arr)),
                    frac_positive=float(np.mean(arr > 0.0)),
                    years_present=len(by_year),
                    years_same_sign=same,
                )
            )

    log_ret = np.diff(np.log(np.maximum(close_arr, 1e-12)))
    med_atr14 = float(df["atr14"].dropna().median()) if df["atr14"].notna().any() else 0.0
    med_spread_px = float(df["spread"].median()) * float(point_size) if len(df) else 0.0
    overall_cost_atr_pct = (med_spread_px / med_atr14) * 100.0 if med_atr14 > 0.0 else 0.0
    dynamics = DynamicsSummary(
        hurst_exponent=_compute_hurst(log_ret),
        variance_ratio_q4=_compute_variance_ratio(log_ret, q=4),
        ou_half_life_bars=_compute_ou_half_life(close_arr),
        median_atr14=med_atr14,
        median_spread_price=med_spread_px,
        cost_to_atr_pct=overall_cost_atr_pct,
    )
    excursions = _compute_excursions(df)

    years = tuple(sorted({int(y) for y in df["year"].unique()}))
    start_utc = str(df["ts"].iloc[0].isoformat()) if len(df) else ""
    end_utc = str(df["ts"].iloc[-1].isoformat()) if len(df) else ""
    return InstrumentCharacterProfile(
        instrument_id=instrument_id,
        n_bars=len(df),
        start_utc=start_utc,
        end_utc=end_utc,
        hourly=tuple(hourly),
        drifts=tuple(drifts),
        years=years,
        excursions=excursions,
        dynamics=dynamics,
    )
