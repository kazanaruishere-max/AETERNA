# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false, reportAttributeAccessIssue=false, reportCallIssue=false, reportReturnType=false
"""Vectorized Instrument Profiler & Raw Forward-Return EDA Sweep (H1/H4).

Covers NDX100, EURUSD, USDJPY (plus XAUUSD H4 benchmark).
100% offline, zero-dummy, causal entry at open[t+1], exit at close[t+1+H].
No trailing stop, no BE, no Optuna, no grid search.

Outputs JSON + text summary to `data/research_eda_h1_h4/`.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yaml

from engine.analysis_engine.python.indicators import (
    calculate_adx,
    calculate_atr,
    calculate_donchian_channel,
    calculate_ema,
)


def calculate_rsi(close: pd.Series, period: int = 3) -> pd.Series:
    """Causal Wilder RSI."""
    delta = close.astype(float).diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi.where(avg_loss > 0.0, 100.0).where(avg_gain + avg_loss > 0.0, 50.0)


from engine.shared.cost_model import (
    InstrumentCostModel,
    IntradayFlatSchedule,
    count_business_rollovers,
    load_cost_model,
)
from instruments.usdjpy.strategies.tsmom_h4 import compute_arch06_signals
from scripts.calibrate_xau_btc import EPOCH_2020
from scripts.research_audit_xauusd_h4 import (
    _stats_block,
    simulate_xauusd_h4_detailed,
)

ROOT = Path(__file__).resolve().parents[1]
NY_TZ = ZoneInfo("America/New_York")
LDN_TZ = ZoneInfo("Europe/London")
DEFAULT_FP_YAML = ROOT / "config" / "cost_models_fundingpips_50k.yaml"
DEFAULT_EXNESS_YAML = ROOT / "config" / "cost_models.yaml"
DEFAULT_OUT_DIR = ROOT / "data" / "research_eda_h1_h4"

EPOCH_2024 = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp())
HORIZONS: tuple[int, ...] = (4, 8, 16, 24)


@dataclass(frozen=True)
class FpCostSpec:
    """FundingPips Standard non-Swing round-trip cost spec in bps."""

    symbol: str
    spread_bps: float
    comm_std_bps_rt: float
    comm_swing_bps_rt: float
    slippage_bps: float
    swap_long_bps: float
    swap_short_bps: float
    swap_triple_day: int
    is_24_7: bool = False

    @property
    def rt_cost_std_bps(self) -> float:
        return self.spread_bps + self.comm_std_bps_rt + self.slippage_bps

    @property
    def rt_cost_swing_bps(self) -> float:
        return self.spread_bps + self.comm_swing_bps_rt + self.slippage_bps

    @property
    def triple_python_weekday(self) -> int:
        # MT5: 1=Mon..3=Wed..5=Fri -> Python: 0=Mon..2=Wed..4=Fri
        return (self.swap_triple_day - 1) % 7


def load_fp_cost_specs(yaml_path: Path = DEFAULT_FP_YAML) -> dict[str, FpCostSpec]:
    """Load FundingPips 50K cost specs from SSOT YAML."""
    raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    inst = raw["instruments"]
    cand = raw.get("candidate_research_instruments", {})

    def _from_prod(sym: str) -> FpCostSpec:
        b = inst[sym]
        comm_sw = float(b["commission_bps_rt"])
        usd_sw = float(b.get("commission_usd_per_lot_rt_master_swing", 0.0))
        usd_std = float(b.get("commission_usd_per_lot_rt_eval", 0.0))
        comm_std = comm_sw * (usd_std / usd_sw) if usd_sw > 0.0 else 0.0
        return FpCostSpec(
            symbol=sym,
            spread_bps=float(b["spread_bps"]),
            comm_std_bps_rt=comm_std,
            comm_swing_bps_rt=comm_sw,
            slippage_bps=float(b["slippage_bps"]),
            swap_long_bps=float(b["swap_long_bps_per_night"]),
            swap_short_bps=float(b["swap_short_bps_per_night"]),
            swap_triple_day=int(b["swap_triple_day"]),
            is_24_7=bool(b["is_24_7"]),
        )

    def _from_cand(sym: str) -> FpCostSpec:
        b = cand[sym]
        # Fallback to ASSUMPTION_EXNESS_BASELINE 0.2 bps for FX majors if sentinel
        slip_raw = b.get("slippage_bps")
        slip = 0.2 if isinstance(slip_raw, str) else float(slip_raw)
        return FpCostSpec(
            symbol=sym,
            spread_bps=float(b["spread_bps"]),
            comm_std_bps_rt=float(b["commission_bps_rt_standard"]),
            comm_swing_bps_rt=float(b["commission_bps_rt_master_swing"]),
            slippage_bps=slip,
            swap_long_bps=float(b["swap_long_bps_per_night"]),
            swap_short_bps=float(b["swap_short_bps_per_night"]),
            swap_triple_day=int(b["swap_triple_day"]),
            is_24_7=False,
        )

    return {
        "XAUUSD": _from_prod("XAUUSD"),
        "NDX100": _from_prod("NAS100"),
        "USDJPY": _from_prod("USDJPY"),
        "EURUSD": _from_cand("EURUSD"),
    }


def load_ohlc_df(
    path: Path,
    *,
    min_epoch: int = EPOCH_2020,
    resample_rule: str | None = None,
) -> pd.DataFrame:
    """Load parquet into clean sorted UTC OHLC DataFrame filtered to >= min_epoch."""
    df = pd.read_parquet(path)
    ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "time"
    ts = df[ts_col]
    if pd.api.types.is_numeric_dtype(ts):
        dt = pd.to_datetime(ts, unit="s", utc=True)
    else:
        dt = pd.to_datetime(ts, utc=True)
    out = pd.DataFrame(
        {
            "open": df["open"].astype(float).to_numpy(),
            "high": df["high"].astype(float).to_numpy(),
            "low": df["low"].astype(float).to_numpy(),
            "close": df["close"].astype(float).to_numpy(),
        },
        index=dt,
    )
    out = out[~out.index.duplicated(keep="last")].sort_index()
    if resample_rule is not None:
        out = (
            out.resample(resample_rule, label="left", closed="left")
            .agg({"open": "first", "high": "max", "low": "min", "close": "last"})
            .dropna()
        )
    # Use int64 epoch seconds safely across pandas datetime resolutions
    epochs = (out.index.astype("datetime64[s, UTC]").asi8).astype(np.int64)
    out["epoch"] = epochs
    out.index.name = "ts_utc"
    out = out[out["epoch"] >= min_epoch].reset_index()
    return out


def compute_autocorr(
    returns: np.ndarray, lags: tuple[int, ...] = (1, 2, 4, 8)
) -> dict[str, float]:
    """Compute lag autocorrelation of 1-bar log returns."""
    r = returns[np.isfinite(returns)]
    if len(r) < 30:
        return {str(k): 0.0 for k in lags}
    out: dict[str, float] = {}
    for k in lags:
        if len(r) <= k + 5:
            out[str(k)] = 0.0
            continue
        c = float(np.corrcoef(r[:-k], r[k:])[0, 1])
        out[str(k)] = round(c if math.isfinite(c) else 0.0, 4)
    return out


def compute_variance_ratio(
    log_prices: np.ndarray,
    ks: tuple[int, ...] = (2, 4, 8),
) -> dict[str, float]:
    """Compute Lo-MacKinlay Variance Ratio VR(k) = Var(r_k) / (k * Var(r_1))."""
    lp = log_prices[np.isfinite(log_prices)]
    if len(lp) < 50:
        return {str(k): 1.0 for k in ks}
    r1 = np.diff(lp)
    var1 = float(np.var(r1, ddof=1))
    if var1 <= 1e-18:
        return {str(k): 1.0 for k in ks}
    out: dict[str, float] = {}
    for k in ks:
        rk = lp[k:] - lp[:-k]
        vark = float(np.var(rk, ddof=1))
        vr = vark / (float(k) * var1)
        out[str(k)] = round(vr if math.isfinite(vr) else 1.0, 4)
    return out


def compute_cost_to_atr(
    *,
    close: np.ndarray,
    atr: np.ndarray,
    cost_spec: FpCostSpec,
) -> dict[str, float]:
    """Compute FundingPips Standard RT cost as % of 1.0x, 1.5x, 2.0x median ATR_14."""
    mask = np.isfinite(atr) & np.isfinite(close) & (close > 0.0) & (atr > 0.0)
    if not np.any(mask):
        return {}
    atr_bps_med = float(np.median((atr[mask] / close[mask]) * 10_000.0))
    rt_bps = cost_spec.rt_cost_std_bps
    return {
        "rt_cost_std_bps": round(rt_bps, 4),
        "spread_bps": round(cost_spec.spread_bps, 4),
        "comm_std_bps_rt": round(cost_spec.comm_std_bps_rt, 4),
        "slippage_bps": round(cost_spec.slippage_bps, 4),
        "median_atr_bps": round(atr_bps_med, 3),
        "cost_to_1_0_atr_pct": round(rt_bps / atr_bps_med * 100.0, 2),
        "cost_to_1_5_atr_pct": round(rt_bps / (1.5 * atr_bps_med) * 100.0, 2),
        "cost_to_2_0_atr_pct": round(rt_bps / (2.0 * atr_bps_med) * 100.0, 2),
    }


def _session_buckets_vectorized(ts_utc: pd.Series) -> np.ndarray:
    """Classify UTC timestamps into mutually exclusive session buckets (IANA DST-safe)."""
    ldn_hr = ts_utc.dt.tz_convert(LDN_TZ).dt.hour.to_numpy(dtype=np.int32)
    ny = ts_utc.dt.tz_convert(NY_TZ)
    ny_min = (ny.dt.hour * 60 + ny.dt.minute).to_numpy(dtype=np.int32)
    out = np.full(len(ts_utc), "ASIA", dtype=object)
    out[(ldn_hr >= 12) & (ldn_hr < 17)] = "LDN_NY_OVERLAP"
    out[(ldn_hr >= 8) & (ldn_hr < 12)] = "LONDON_OPEN"
    out[(ny_min >= 12 * 60) & (ny_min < 16 * 60)] = "NY_PM"
    out[(ny_min >= 9 * 60 + 30) & (ny_min < 12 * 60)] = "NY_OPEN_OVERLAP"
    return out


def profile_instrument(
    df: pd.DataFrame,
    symbol: str,
    tf: str,
    cost_spec: FpCostSpec,
) -> dict[str, Any]:
    """Compute structural profile (AC, VR, session vol/drift, Cost-to-ATR)."""
    h = df["high"]
    l = df["low"]
    c = df["close"]
    atr = calculate_atr(h, l, c, 14).to_numpy(dtype=float)
    c_arr = c.to_numpy(dtype=float)
    lp = np.log(np.maximum(c_arr, 1e-12))
    r1 = np.diff(lp, prepend=lp[0])
    r1[0] = np.nan

    pip_mult = (
        100.0 if symbol == "USDJPY" else (10_000.0 if symbol == "EURUSD" else 1.0)
    )
    sessions = _session_buckets_vectorized(df["ts_utc"])
    sess_df = pd.DataFrame(
        {
            "session": sessions,
            "atr_unit": atr * pip_mult,
            "atr_bps": (atr / np.maximum(c_arr, 1e-12)) * 10_000.0,
            "ret_bps": r1 * 10_000.0,
        }
    ).dropna()

    session_profile: dict[str, Any] = {}
    for s_name in ("ASIA", "LONDON_OPEN", "NY_OPEN_OVERLAP", "LDN_NY_OVERLAP", "NY_PM"):
        sub = sess_df[sess_df["session"] == s_name]
        if len(sub) < 10:
            continue
        session_profile[s_name] = {
            "n_bars": len(sub),
            "median_atr_unit": round(float(sub["atr_unit"].median()), 3),
            "median_atr_bps": round(float(sub["atr_bps"].median()), 3),
            "mean_ret_bps": round(float(sub["ret_bps"].mean()), 4),
        }

    return {
        "symbol": symbol,
        "timeframe": tf,
        "n_bars": len(df),
        "start_utc": str(df["ts_utc"].iloc[0])[:16],
        "end_utc": str(df["ts_utc"].iloc[-1])[:16],
        "autocorr": compute_autocorr(r1),
        "variance_ratio": compute_variance_ratio(lp),
        "cost_to_atr_standard": compute_cost_to_atr(
            close=c_arr, atr=atr, cost_spec=cost_spec
        ),
        "session_profile": session_profile,
    }


def _causal_vol_comp_exp_signals(
    h: np.ndarray,
    l: np.ndarray,
    c: np.ndarray,
    atr: np.ndarray,
    *,
    med_win: int = 100,
    pct_win: int = 252,
    breakout_lb: int = 10,
) -> np.ndarray:
    """Signal 1: VOL_COMP_EXP — causal ATR ratio < rolling p25, then 10-bar Donchian break."""
    n = len(c)
    atr_s = pd.Series(atr)
    atr_med = atr_s.rolling(med_win, min_periods=max(20, med_win // 2)).median()
    ratio = atr_s / atr_med.replace(0.0, np.nan)
    # Strictly causal: compare bar t ratio against rolling p25 of bars [t-pct_win .. t-1]
    p25 = (
        ratio.shift(1)
        .rolling(pct_win, min_periods=max(60, pct_win // 2))
        .quantile(0.25)
    )
    compressed = (ratio < p25).to_numpy(dtype=bool)

    high_lb = pd.Series(h).shift(1).rolling(breakout_lb).max().to_numpy(dtype=float)
    low_lb = pd.Series(l).shift(1).rolling(breakout_lb).min().to_numpy(dtype=float)

    sig = np.zeros(n, dtype=int)
    for i in range(max(med_win, pct_win, breakout_lb) + 2, n):
        if not compressed[i]:
            continue
        if math.isfinite(high_lb[i]) and c[i] > high_lb[i]:
            sig[i] = 1
        elif math.isfinite(low_lb[i]) and c[i] < low_lb[i]:
            sig[i] = -1
    return sig


def _causal_trend_pullback_signals(
    c: np.ndarray,
    ema100: np.ndarray,
    rsi3: np.ndarray,
) -> np.ndarray:
    """Signal 2: TREND_PULLBACK — Close vs EMA_100 + RSI_3 pullback (<20 / >80)."""
    sig = np.zeros(len(c), dtype=int)
    for i in range(120, len(c)):
        if not (math.isfinite(ema100[i]) and math.isfinite(rsi3[i])):
            continue
        if c[i] > ema100[i] and rsi3[i] < 20.0:
            sig[i] = 1
        elif c[i] < ema100[i] and rsi3[i] > 80.0:
            sig[i] = -1
    return sig


def _causal_struct_mean_rev_signals(
    c: np.ndarray,
    ema20: np.ndarray,
    atr: np.ndarray,
    adx14: np.ndarray,
) -> np.ndarray:
    """Signal 4: STRUCT_MEAN_REV (H4) — ADX_14 < 20 and |Close - EMA_20| / ATR_14 > 2.0."""
    sig = np.zeros(len(c), dtype=int)
    for i in range(60, len(c)):
        if not (
            math.isfinite(ema20[i])
            and math.isfinite(atr[i])
            and atr[i] > 0.0
            and math.isfinite(adx14[i])
        ):
            continue
        if adx14[i] >= 20.0:
            continue
        z = (c[i] - ema20[i]) / atr[i]
        if z > 2.0:
            sig[i] = -1
        elif z < -2.0:
            sig[i] = 1
    return sig


def _evaluate_forward_trades(
    *,
    o: np.ndarray,
    c: np.ndarray,
    atr: np.ndarray,
    epochs: np.ndarray,
    signals: np.ndarray,
    horizon: int,
    cost_spec: FpCostSpec,
    xau_daily: dict[str, float],
    fixed_exit_idx: np.ndarray | None = None,
    force_zero_swap: bool = False,
) -> dict[str, Any]:
    """Evaluate causal trades: enter open[t+1], exit close[exit_idx]. Non-overlapping."""
    n = len(c)
    next_free = 0
    trades: list[tuple[int, int, int, float, float]] = []
    # Tuple: (entry_ep, exit_ep, side, net_atr_1x, net_atr_1_5x)

    daily_ret: dict[str, float] = {}
    for i in range(n - 2):
        if i < next_free:
            continue
        sig = int(signals[i])
        if sig == 0:
            continue
        entry_idx = i + 1
        if fixed_exit_idx is not None:
            exit_idx = int(fixed_exit_idx[i])
            if exit_idx <= entry_idx or exit_idx >= n:
                continue
        else:
            exit_idx = entry_idx + horizon
            if exit_idx >= n:
                break

        atr_v = float(atr[i])
        entry_px = float(o[entry_idx])
        exit_px = float(c[exit_idx])
        if not (math.isfinite(atr_v) and atr_v > 0.0 and entry_px > 0.0):
            continue

        raw_atr = (sig * (exit_px - entry_px)) / atr_v
        entry_ep = int(epochs[entry_idx])
        exit_ep = int(epochs[exit_idx])

        rt_cost_px = entry_px * (cost_spec.rt_cost_std_bps / 10_000.0)
        cost_1x_atr = rt_cost_px / atr_v
        cost_1_5x_atr = 1.5 * cost_1x_atr

        swap_atr = 0.0
        if not force_zero_swap:
            units = count_business_rollovers(
                entry_ep,
                exit_ep,
                cost_spec.triple_python_weekday,
                is_24_7=cost_spec.is_24_7,
            )
            if units > 0:
                rate_bps = (
                    cost_spec.swap_long_bps if sig == 1 else cost_spec.swap_short_bps
                )
                # Negative rate_bps = cost paid, positive = carry earned
                swap_pnl_px = entry_px * (rate_bps / 10_000.0) * float(units)
                swap_atr = -swap_pnl_px / atr_v  # positive = drag

        net_1x = raw_atr - cost_1x_atr - swap_atr
        net_1_5x = raw_atr - cost_1_5x_atr - swap_atr
        trades.append((entry_ep, exit_ep, sig, float(net_1x), float(net_1_5x)))

        dk = datetime.fromtimestamp(exit_ep, tz=UTC).date().isoformat()
        daily_ret[dk] = daily_ret.get(dk, 0.0) + float(net_1x)
        next_free = exit_idx + 1

    is_tr = [t for t in trades if t[0] < EPOCH_2024]
    oos_tr = [t for t in trades if t[0] >= EPOCH_2024]
    oos_long = [t for t in oos_tr if t[2] == 1]
    oos_short = [t for t in oos_tr if t[2] == -1]

    span_weeks = max((int(epochs[-1]) - int(epochs[0])) / (7.0 * 86400.0), 1.0)

    # Correlation against XAUUSD H4 daily returns over shared dates
    corr_xau = 0.0
    if xau_daily and len(daily_ret) >= 5:
        xs_list: list[float] = []
        ys_list: list[float] = []
        for dk, x_val in xau_daily.items():
            xs_list.append(float(x_val))
            ys_list.append(float(daily_ret.get(dk, 0.0)))
        if np.std(xs_list) > 1e-12 and np.std(ys_list) > 1e-12:
            c_val = float(np.corrcoef(xs_list, ys_list)[0, 1])
            corr_xau = round(c_val if math.isfinite(c_val) else 0.0, 4)

    def _mean(seq: list[tuple[int, int, int, float, float]], idx: int) -> float:
        return round(float(np.mean([x[idx] for x in seq])), 4) if seq else 0.0

    def _hr(seq: list[tuple[int, int, int, float, float]]) -> float:
        return (
            round(sum(1 for x in seq if x[3] > 0.0) / len(seq) * 100.0, 2)
            if seq
            else 0.0
        )

    mean_is = _mean(is_tr, 3)
    mean_oos = _mean(oos_tr, 3)
    mean_15_is = _mean(is_tr, 4)
    mean_15_oos = _mean(oos_tr, 4)
    long_oos = _mean(oos_long, 3)
    short_oos = _mean(oos_short, 3)

    is_candidate = (
        len(oos_tr) >= 50
        and mean_is > 0.0
        and mean_oos > 0.0
        and mean_15_is > 0.0
        and mean_15_oos > 0.0
        and abs(corr_xau) < 0.30
    )
    asymmetry_note = ""
    if is_candidate:
        if long_oos > 0.0 and short_oos <= 0.0:
            asymmetry_note = "LONG_DRIVEN"
        elif short_oos > 0.0 and long_oos <= 0.0:
            asymmetry_note = "SHORT_DRIVEN"
        else:
            asymmetry_note = "TWO_SIDED"

    return {
        "n_is": len(is_tr),
        "n_oos": len(oos_tr),
        "trades_per_week": round(len(trades) / span_weeks, 2),
        "hit_rate_is_pct": _hr(is_tr),
        "hit_rate_oos_pct": _hr(oos_tr),
        "mean_net_atr_is": mean_is,
        "mean_net_atr_oos": mean_oos,
        "mean_net_atr_1_5x_is": mean_15_is,
        "mean_net_atr_1_5x_oos": mean_15_oos,
        "long_n_oos": len(oos_long),
        "long_mean_net_atr_oos": long_oos,
        "short_n_oos": len(oos_short),
        "short_mean_net_atr_oos": short_oos,
        "corr_xauusd_h4": corr_xau,
        "status": "EDA_CANDIDATE" if is_candidate else "REJECT",
        "asymmetry_note": asymmetry_note,
    }


def _build_session_momentum_signals(
    df: pd.DataFrame,
    symbol: str,
    atr: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Signal 3: SESSION_MOMENTUM (H1 only, intraday-flat, 0 swap).

    First 2 hours of London (EURUSD/USDJPY) or NY Cash (NDX100):
    if |close[bar2] - open[bar1]| > 0.75 * ATR_14[bar2], enter open[bar2+1]
    and exit at close of the same session.
    """
    n = len(df)
    sig = np.zeros(n, dtype=int)
    exit_idx = np.full(n, -1, dtype=int)
    o = df["open"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)

    if symbol == "NDX100":
        tz = NY_TZ
        entry_hours = (9, 10)  # 9:00 & 10:00 ET bars (~first 2h around cash open)
        exit_hour = 15
    else:
        tz = LDN_TZ
        entry_hours = (7, 8)  # 07:00 & 08:00 London
        exit_hour = 15

    local_ts = df["ts_utc"].dt.tz_convert(tz)
    local_dates = local_ts.dt.date.to_numpy()
    local_hours = local_ts.dt.hour.to_numpy(dtype=np.int32)

    # Group indices by local date
    day_bars: dict[Any, list[int]] = {}
    for idx_i, d in enumerate(local_dates):
        day_bars.setdefault(d, []).append(idx_i)

    for idxs in day_bars.values():
        b_start = [k for k in idxs if local_hours[k] in entry_hours]
        b_end = [k for k in idxs if local_hours[k] == exit_hour]
        if len(b_start) < 2 or not b_end:
            continue
        i0, i1 = b_start[0], b_start[1]
        ex = b_end[-1]
        if ex <= i1 + 1:
            continue
        atr_v = float(atr[i1])
        if not math.isfinite(atr_v) or atr_v <= 0.0:
            continue
        move = float(c[i1] - o[i0])
        if abs(move) > 0.75 * atr_v:
            sig[i1] = 1 if move > 0.0 else -1
            exit_idx[i1] = ex

    return sig, exit_idx


def _build_fp_model(
    sym_key: str, exness_sym: str, *, comm_usd_rt: float
) -> InstrumentCostModel:
    raw = yaml.safe_load(DEFAULT_FP_YAML.read_text(encoding="utf-8"))
    blk = raw["instruments"][sym_key]
    ex_m = load_cost_model(exness_sym, config_path=DEFAULT_EXNESS_YAML)
    base_comm_bps = float(blk["commission_bps_rt"])
    base_usd = float(blk.get("commission_usd_per_lot_rt_master_swing", 0.0))
    eff_comm_bps = base_comm_bps * (comm_usd_rt / base_usd) if base_usd > 0.0 else 0.0
    from dataclasses import replace

    flat_sched = (
        IntradayFlatSchedule(
            timezone="America/New_York",
            weekday_cutoff_edt_hour=20,
            weekday_cutoff_edt_minute=30,
            weekday_cutoff_est_hour=21,
            weekday_cutoff_est_minute=30,
            friday_early_close_minutes=60,
        )
        if sym_key == "NAS100"
        else None
    )
    prof = replace(ex_m.execution_profile, intraday_flat=flat_sched)
    return InstrumentCostModel(
        symbol=sym_key,
        instrument_id=ex_m.instrument_id,
        asset_class=str(blk["asset_class"]),
        tick_size=float(blk["tick_size"]),
        contract_size=float(blk["contract_size"]),
        is_24_7=bool(blk["is_24_7"]),
        spread_bps=float(blk["spread_bps"]),
        slippage_bps=float(blk["slippage_bps"]) + eff_comm_bps,
        swap_long_bps_per_night=float(blk["swap_long_bps_per_night"]),
        swap_short_bps_per_night=float(blk["swap_short_bps_per_night"]),
        swap_triple_day=int(blk["swap_triple_day"]),
        execution_profile=prof,
    )


def _autopsy_legacy_sleeves() -> dict[str, Any]:
    """Brief autopsy of NDX100 H1 Donchian & USDJPY H4 TSMOM under FundingPips costs."""
    # 1. NDX100 H1 Donchian-20 (intraday flat, $0 comm) — fast direct calc (>=2020)
    ndf = load_ohlc_df(
        ROOT / "data/historical/ustecm_2016_2026_h1.parquet", min_epoch=EPOCH_2020
    )
    n_atr = calculate_atr(ndf["high"], ndf["low"], ndf["close"], 14).to_numpy(
        dtype=float
    )
    _, _, _, n_adx_s = calculate_adx(ndf["high"], ndf["low"], ndf["close"], 14)
    n_adx = n_adx_s.to_numpy(dtype=float)
    n_up_s, _, n_lo_s = calculate_donchian_channel(ndf["high"], ndf["low"], 20)
    n_up = n_up_s.to_numpy(dtype=float)
    n_lo = n_lo_s.to_numpy(dtype=float)
    n_c = ndf["close"].to_numpy(dtype=float)
    n_hours = ndf["ts_utc"].dt.hour.to_numpy(dtype=np.int32)
    ns = np.zeros(len(n_c), dtype=int)
    for i in range(140, len(n_c)):
        if 13 <= int(n_hours[i]) <= 20 and math.isfinite(n_adx[i]) and n_adx[i] >= 18.0:
            if math.isfinite(n_up[i]) and n_c[i] > n_up[i]:
                ns[i] = 1
            elif math.isfinite(n_lo[i]) and n_c[i] < n_lo[i]:
                ns[i] = -1
    ndx_model = _build_fp_model("NAS100", "USTECm", comm_usd_rt=0.0)
    ndx_tr = simulate_xauusd_h4_detailed(
        o=ndf["open"].to_numpy(dtype=float),
        h=ndf["high"].to_numpy(dtype=float),
        l=ndf["low"].to_numpy(dtype=float),
        c=n_c,
        atr=n_atr,
        epochs=ndf["epoch"].to_numpy(dtype=np.int64),
        signals=ns,
        model=ndx_model,
        sl_mult=2.25,
        rr_target=2.5,
        trail_mult=1.5,
        max_hold=36,
        hard_intraday_flat=True,
    )

    # 2. USDJPY H4 TSMOM (Swing $10/lot + swap)
    jdf = load_ohlc_df(
        ROOT / "data/historical/usdjpym_2016_2026_h4.parquet", min_epoch=0
    )
    j_atr = calculate_atr(jdf["high"], jdf["low"], jdf["close"], 14).to_numpy(
        dtype=float
    )
    j_sig = compute_arch06_signals(jdf["close"].to_numpy(dtype=float), j_atr)
    jpy_model = _build_fp_model("USDJPY", "USDJPYm", comm_usd_rt=10.0)
    jpy_tr = simulate_xauusd_h4_detailed(
        o=jdf["open"].to_numpy(dtype=float),
        h=jdf["high"].to_numpy(dtype=float),
        l=jdf["low"].to_numpy(dtype=float),
        c=jdf["close"].to_numpy(dtype=float),
        atr=j_atr,
        epochs=jdf["epoch"].to_numpy(dtype=np.int64),
        signals=j_sig,
        model=jpy_model,
        sl_mult=2.5,
        rr_target=3.0,
        trail_mult=1.5,
        max_hold=48,
        hard_intraday_flat=False,
    )

    return {
        "ndx100_h1_donchian20": {
            "overall": _stats_block(ndx_tr),
            "by_year": {
                str(yr): _stats_block([t for t in ndx_tr if t.year == yr])
                for yr in sorted({t.year for t in ndx_tr})
            },
            "by_side": {
                "LONG": _stats_block([t for t in ndx_tr if t.side == "LONG"]),
                "SHORT": _stats_block([t for t in ndx_tr if t.side == "SHORT"]),
            },
        },
        "usdjpy_h4_tsmom": {
            "overall": _stats_block(jpy_tr),
            "by_year": {
                str(yr): _stats_block([t for t in jpy_tr if t.year == yr])
                for yr in sorted({t.year for t in jpy_tr})
            },
            "by_side": {
                "LONG": _stats_block([t for t in jpy_tr if t.side == "LONG"]),
                "SHORT": _stats_block([t for t in jpy_tr if t.side == "SHORT"]),
            },
        },
    }


def run_eda_sweep(out_dir: Path = DEFAULT_OUT_DIR) -> dict[str, Any]:
    """Run full Tahap 2 profiler, legacy autopsy, and raw forward-return sweep."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cost_specs = load_fp_cost_specs()

    xau_daily_path = out_dir / "xauusd_h4_daily_returns.json"
    xau_daily: dict[str, float] = (
        json.loads(xau_daily_path.read_text(encoding="utf-8"))
        if xau_daily_path.exists()
        else {}
    )

    datasets: list[tuple[str, str, Path, str | None]] = [
        ("XAUUSD", "H4", ROOT / "data/historical/xauusdm_2015_2026_h4.parquet", None),
        ("NDX100", "H1", ROOT / "data/historical/ustecm_2016_2026_h1.parquet", None),
        ("NDX100", "H4", ROOT / "data/historical/ustecm_2016_2026_h1.parquet", "4h"),
        ("EURUSD", "H1", ROOT / "data/historical/eurusdm_h1.parquet", None),
        ("EURUSD", "H4", ROOT / "data/historical/eurusdm_2016_2026_h4.parquet", None),
        ("USDJPY", "H1", ROOT / "data/historical/usdjpym_2016_2026_h1.parquet", None),
        ("USDJPY", "H4", ROOT / "data/historical/usdjpym_2016_2026_h4.parquet", None),
    ]

    profiles: list[dict[str, Any]] = []
    sweep_results: list[dict[str, Any]] = []

    for sym, tf, path, rule in datasets:
        df = load_ohlc_df(path, min_epoch=EPOCH_2020, resample_rule=rule)
        cs = cost_specs[sym]
        prof = profile_instrument(df, sym, tf, cs)
        if rule is not None:
            prof["source_note"] = f"resampled {rule} UTC from {path.name}"
        elif sym == "EURUSD" and tf == "H1":
            prof["source_note"] = (
                "shorter local history (2022-08..2026-12); IS is 2022-08..2023-12"
            )
        profiles.append(prof)

        if sym == "XAUUSD":
            continue

        o = df["open"].to_numpy(dtype=float)
        h = df["high"].to_numpy(dtype=float)
        l = df["low"].to_numpy(dtype=float)
        c = df["close"].to_numpy(dtype=float)
        epochs = df["epoch"].to_numpy(dtype=np.int64)
        atr = calculate_atr(df["high"], df["low"], df["close"], 14).to_numpy(
            dtype=float
        )
        ema20 = calculate_ema(df["close"], 20).to_numpy(dtype=float)
        ema100 = calculate_ema(df["close"], 100).to_numpy(dtype=float)
        rsi3 = calculate_rsi(df["close"], 3).to_numpy(dtype=float)
        _, _, _, adx14_s = calculate_adx(df["high"], df["low"], df["close"], 14)
        adx14 = adx14_s.to_numpy(dtype=float)

        # 1. VOL_COMP_EXP
        sig_vc = _causal_vol_comp_exp_signals(h, l, c, atr)
        for hz in HORIZONS:
            res = _evaluate_forward_trades(
                o=o,
                c=c,
                atr=atr,
                epochs=epochs,
                signals=sig_vc,
                horizon=hz,
                cost_spec=cs,
                xau_daily=xau_daily,
            )
            sweep_results.append(
                {
                    "symbol": sym,
                    "tf": tf,
                    "signal": "VOL_COMP_EXP",
                    "horizon": f"{hz}b",
                    **res,
                }
            )

        # 2. TREND_PULLBACK
        sig_tp = _causal_trend_pullback_signals(c, ema100, rsi3)
        for hz in HORIZONS:
            res = _evaluate_forward_trades(
                o=o,
                c=c,
                atr=atr,
                epochs=epochs,
                signals=sig_tp,
                horizon=hz,
                cost_spec=cs,
                xau_daily=xau_daily,
            )
            sweep_results.append(
                {
                    "symbol": sym,
                    "tf": tf,
                    "signal": "TREND_PULLBACK",
                    "horizon": f"{hz}b",
                    **res,
                }
            )

        # 3. SESSION_MOMENTUM (H1 only, intraday-flat, 0 swap)
        if tf == "H1":
            sig_sm, ex_sm = _build_session_momentum_signals(df, sym, atr)
            res = _evaluate_forward_trades(
                o=o,
                c=c,
                atr=atr,
                epochs=epochs,
                signals=sig_sm,
                horizon=0,
                cost_spec=cs,
                xau_daily=xau_daily,
                fixed_exit_idx=ex_sm,
                force_zero_swap=True,
            )
            sweep_results.append(
                {
                    "symbol": sym,
                    "tf": tf,
                    "signal": "SESSION_MOMENTUM",
                    "horizon": "EOD",
                    **res,
                }
            )

        # 4. STRUCT_MEAN_REV (H4 only)
        if tf == "H4":
            sig_mr = _causal_struct_mean_rev_signals(c, ema20, atr, adx14)
            for hz in HORIZONS:
                res = _evaluate_forward_trades(
                    o=o,
                    c=c,
                    atr=atr,
                    epochs=epochs,
                    signals=sig_mr,
                    horizon=hz,
                    cost_spec=cs,
                    xau_daily=xau_daily,
                )
                sweep_results.append(
                    {
                        "symbol": sym,
                        "tf": tf,
                        "signal": "STRUCT_MEAN_REV",
                        "horizon": f"{hz}b",
                        **res,
                    }
                )

    autopsy = _autopsy_legacy_sleeves()
    candidates = [r for r in sweep_results if r["status"] == "EDA_CANDIDATE"]
    candidates.sort(key=lambda r: r["mean_net_atr_oos"], reverse=True)

    report = {
        "meta": {
            "is_split": "2020-01-01..2023-12-31 (EURUSD H1: 2022-08-01..2023-12-31)",
            "oos_split": "2024-01-01..end",
            "cost_basis": "FundingPips Standard non-Swing ($5/lot FX, $0 NDX100, probe spread + ASSUMPTION_EXNESS_BASELINE slippage)",
        },
        "profiles": profiles,
        "legacy_autopsy": autopsy,
        "eda_candidates": candidates,
        "sweep_all": sweep_results,
    }
    (out_dir / "eda_h1_h4_report.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )

    # Human-readable summary
    lines = ["=== TAHAP 2A: STRUCTURAL PROFILER & COST-TO-ATR ==="]
    for p in profiles:
        ac = p["autocorr"]
        vr = p["variance_ratio"]
        ca = p["cost_to_atr_standard"]
        lines.append(
            f"{p['symbol']:6s} {p['timeframe']} | n={p['n_bars']:5d} | "
            f"{p['start_utc'][:10]}..{p['end_utc'][:10]} | "
            f"AC1={ac['1']:+.3f} AC4={ac['4']:+.3f} | "
            f"VR2={vr['2']:.3f} VR4={vr['4']:.3f} VR8={vr['8']:.3f} | "
            f"ATR={ca['median_atr_bps']:.1f}bps | costRT={ca['rt_cost_std_bps']:.2f}bps | "
            f"Cost/1ATR={ca['cost_to_1_0_atr_pct']:.2f}% /1.5ATR={ca['cost_to_1_5_atr_pct']:.2f}%"
        )

    lines.append("\n=== TAHAP 2A: LEGACY SLEEVE AUTOPSY ===")
    for name, blk in autopsy.items():
        ov = blk["overall"]
        lines.append(
            f"{name} | n={ov['n']} | WR={ov['win_rate_pct']}% | "
            f"meanR={ov['mean_net_r']:+.4f} | PF={ov['pf']} | swapR={ov['total_swap_r']:+.3f}"
        )
        for s_k, s_v in blk["by_side"].items():
            lines.append(
                f"  {s_k:5s} | n={s_v['n']:3d} | WR={s_v['win_rate_pct']:5.2f}% | "
                f"meanR={s_v['mean_net_r']:+.4f} | PF={s_v['pf']} | swapR={s_v['total_swap_r']:+.3f}"
            )
        for yr, yv in blk["by_year"].items():
            mark = " <-- 2025" if yr == "2025" else ""
            lines.append(
                f"  {yr}  | n={yv['n']:3d} | WR={yv['win_rate_pct']:5.2f}% | "
                f"meanR={yv['mean_net_r']:+.4f} | sumR={yv['sum_net_r']:+6.3f} | PF={yv['pf']}{mark}"
            )

    lines.append(
        f"\n=== TAHAP 2B: EDA_CANDIDATE ({len(candidates)} / {len(sweep_results)}) ==="
    )
    for r in candidates:
        lines.append(
            f"{r['symbol']:6s} {r['tf']} {r['signal']:16s} {r['horizon']:3s} | "
            f"nIS={r['n_is']:3d} nOOS={r['n_oos']:3d} ({r['trades_per_week']:.2f}/w) | "
            f"IS={r['mean_net_atr_is']:+.4f} OOS={r['mean_net_atr_oos']:+.4f} | "
            f"1.5xOOS={r['mean_net_atr_1_5x_oos']:+.4f} | "
            f"L={r['long_mean_net_atr_oos']:+.3f} S={r['short_mean_net_atr_oos']:+.3f} | "
            f"corrXAU={r['corr_xauusd_h4']:+.3f} | {r['asymmetry_note']}"
        )

    summary_text = "\n".join(lines) + "\n"
    (out_dir / "eda_h1_h4_summary.txt").write_text(summary_text, encoding="utf-8")
    print(summary_text)
    return report


if __name__ == "__main__":
    run_eda_sweep()
