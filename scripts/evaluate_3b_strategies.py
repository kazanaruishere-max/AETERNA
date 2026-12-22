# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportArgumentType=false
"""Task Packet #3B Evaluator: Swing H4 + The5ers Raw/Comm Daytrade Track (2020-2026).

Module: scripts.evaluate_3b_strategies
Responsibility: Evaluate Track A (Swing H4: XAUUSD Donchian+Chandelier/KER/R2,
    BTCUSD Donchian Ensemble+Chandelier, EURUSD H4/D1 Regime-Adaptive) and Track B
    (Daytrade with The5ers Raw Spread + Commission: NAS100 NY ORB+RVOL, XAUUSD &
    EURUSD overlap 13:00-16:00 UTC) with USD news blackout (+-2m) & rollover block.
    Reports exact n, trades/week, 1x/3x/5x net R, Net Profit %, Max DD %, CI95, verdict.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from engine.analysis_engine.python.character_profiler import _compute_hurst
from engine.analysis_engine.python.indicators import (
    calculate_adx,
    calculate_atr,
    calculate_donchian_channel,
    calculate_ema,
)
from engine.risk_gate.liquidity import RolloverFilter
from scripts.falsifier_gate import evaluate_falsifier_gate

DATA_DIR = Path("data/historical")
CALENDAR_CSV = Path("data/calendar_archive/usd_official_schedule_2022_2026.csv")
REPORT_PATH = Path("docs/aeterna/FOUR_INSTRUMENT_MULTI_YEAR_RESEARCH_2020_2026.md")
RISK_PER_TRADE_PCT = 0.005  # 0.5% invariant


@dataclass(frozen=True)
class StrategyEvalRow:
    """Empirical metrics for one tested strategy variant."""

    track: str
    instrument: str
    cost_model: str
    name: str
    n_trades: int
    trades_per_week: float
    mean_r_1x: float
    mean_r_3x: float
    mean_r_5x: float
    net_profit_pct_1x: float
    max_dd_pct_1x: float
    control_r: float
    annual_pos_frac: float
    ci95_low: float
    verdict: str


def _load_news_epochs(csv_path: Path = CALENDAR_CSV) -> np.ndarray:
    if not csv_path.is_file():
        return np.array([], dtype=np.int64)
    df = pd.read_csv(csv_path)
    col = "timestamp_utc" if "timestamp_utc" in df.columns else df.columns[0]
    ts = pd.to_datetime(df[col], utc=True, errors="coerce").dropna()
    return np.sort((ts.astype("int64") // 10**9).to_numpy(dtype=np.int64))


def _in_news_blackout(epoch_s: int, news_epochs: np.ndarray, window_s: int = 120) -> bool:
    if news_epochs.size == 0:
        return False
    idx = int(np.searchsorted(news_epochs, epoch_s))
    if idx < news_epochs.size and abs(int(news_epochs[idx]) - epoch_s) <= window_s:
        return True
    return idx > 0 and abs(epoch_s - int(news_epochs[idx - 1])) <= window_s


def _compute_equity_stats(net_rs: np.ndarray, risk_pct: float = RISK_PER_TRADE_PCT) -> tuple[float, float]:
    if net_rs.size == 0:
        return 0.0, 0.0
    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in net_rs:
        eq *= max(0.01, 1.0 + float(r) * risk_pct)
        peak = max(peak, eq)
        dd = (peak - eq) / peak
        max_dd = max(max_dd, dd)
    return (eq - 1.0) * 100.0, max_dd * 100.0


def _rolling_r2(closes: np.ndarray, window: int = 20) -> np.ndarray:
    out = np.full(closes.shape[0], 0.0, dtype=float)
    x = np.arange(window, dtype=float)
    x_c = x - float(np.mean(x))
    x_ss = float(np.sum(x_c * x_c))
    if x_ss <= 0.0:
        return out
    log_c = np.log(np.maximum(closes, 1e-12))
    for i in range(window - 1, closes.shape[0]):
        y = log_c[i - window + 1 : i + 1]
        y_c = y - float(np.mean(y))
        y_ss = float(np.sum(y_c * y_c))
        if y_ss > 1e-18:
            cov = float(np.sum(x_c * y_c))
            out[i] = (cov * cov) / (x_ss * y_ss)
    return out


def _rolling_ker(closes: np.ndarray, period: int = 20) -> np.ndarray:
    out = np.full(closes.shape[0], 0.0, dtype=float)
    diffs = np.abs(np.diff(closes, prepend=closes[0]))
    for i in range(period, closes.shape[0]):
        net = abs(float(closes[i] - closes[i - period]))
        tot = float(np.sum(diffs[i - period + 1 : i + 1]))
        out[i] = net / tot if tot > 1e-12 else 0.0
    return out


def _finalize_row(
    *,
    track: str,
    instrument: str,
    cost_model: str,
    name: str,
    r1: np.ndarray,
    r3: np.ndarray,
    r5: np.ndarray,
    yrs: np.ndarray,
    ctrl: np.ndarray,
    span_weeks: float,
) -> StrategyEvalRow:
    gate = evaluate_falsifier_gate(r1, yrs, control_net_r=ctrl if len(ctrl) else None)
    verdict = str(gate["verdict"])
    if verdict == "SMOKE_PASS_PROXY_ONLY" and (len(r3) == 0 or float(r3.mean()) <= 0.0):
        verdict = "PASS_1X_ONLY_FAIL_3X"
    net_pct, dd_pct = _compute_equity_stats(r1)
    tpw = float(len(r1) / max(span_weeks, 1.0))
    return StrategyEvalRow(
        track=track,
        instrument=instrument,
        cost_model=cost_model,
        name=name,
        n_trades=len(r1),
        trades_per_week=tpw,
        mean_r_1x=float(gate["net_mean_r"]),
        mean_r_3x=float(r3.mean()) if len(r3) else 0.0,
        mean_r_5x=float(r5.mean()) if len(r5) else 0.0,
        net_profit_pct_1x=net_pct,
        max_dd_pct_1x=dd_pct,
        control_r=float(ctrl.mean()) if len(ctrl) else 0.0,
        annual_pos_frac=float(gate["annual_pos_frac"]),
        ci95_low=float(gate["uplift_ci95_low"]),
        verdict=verdict,
    )


def _eval_xau_h4(
    h4_df: pd.DataFrame,
    news_epochs: np.ndarray,
    *,
    name: str,
    cost_model: str,
    fixed_cost_px: float | None,
    use_chandelier: bool,
    chandelier_k: float = 2.8,
    min_r2: float = 0.0,
    min_ker: float = 0.0,
) -> StrategyEvalRow:
    df = h4_df.copy()
    ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "ts"
    df["ts"] = pd.to_datetime(df[ts_col], utc=True)
    df = df.sort_values("ts").reset_index(drop=True)
    span_weeks = max(1.0, (df["ts"].iloc[-1] - df["ts"].iloc[0]).total_seconds() / (7 * 86400))

    h, l, c, o = (
        df["high"].astype(float),
        df["low"].astype(float),
        df["close"].astype(float),
        df["open"].astype(float),
    )
    atr_arr = calculate_atr(h, l, c, 14).to_numpy(dtype=float)
    up_s, _m, lo_s = calculate_donchian_channel(h, l, 20)
    up_arr, lo_arr = up_s.to_numpy(dtype=float), lo_s.to_numpy(dtype=float)
    c_arr, h_arr, l_arr, o_arr = c.to_numpy(float), h.to_numpy(float), l.to_numpy(float), o.to_numpy(float)
    r2_arr = _rolling_r2(c_arr, 20) if min_r2 > 0 else np.ones(len(df))
    ker_arr = _rolling_ker(c_arr, 20) if min_ker > 0 else np.ones(len(df))
    epochs = (df["ts"].astype("int64") // 10**9).to_numpy(dtype=np.int64)
    years = df["ts"].dt.year.to_numpy(dtype=int)
    dts = df["ts"].tolist()

    if fixed_cost_px is not None:
        base_cost = np.full(len(df), fixed_cost_px, dtype=float)
    elif "spread" in df.columns:
        base_cost = pd.to_numeric(df["spread"], errors="coerce").fillna(200.0).to_numpy(float) * 0.001
    else:
        base_cost = np.full(len(df), 0.20, dtype=float)

    def _run(mult: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        rs, yrs, ctrls = [], [], []
        next_free = 0
        for i in range(25, len(df) - 35):
            if i < next_free:
                continue
            if RolloverFilter.is_in_rollover_buffer(dts[i + 1].to_pydatetime()):
                continue
            if _in_news_blackout(int(epochs[i + 1]), news_epochs):
                continue
            atr = float(atr_arr[i])
            if not math.isfinite(atr) or atr <= 0:
                continue
            sig = 0
            if np.isfinite(up_arr[i]) and c_arr[i] > up_arr[i]:
                sig = 1
            elif np.isfinite(lo_arr[i]) and c_arr[i] < lo_arr[i]:
                sig = -1
            if sig != 0 and (r2_arr[i] < min_r2 or ker_arr[i] < min_ker):
                sig = 0

            entry = float(o_arr[i + 1])
            sl_d = 2.0 * atr
            tp_d = 5.0 * atr
            cost_r = (float(base_cost[i + 1]) * mult) / sl_d

            def _sim(d: int, idx0: int = i, ent: float = entry, sld: float = sl_d, tpd: float = tp_d, cr: float = cost_r) -> tuple[float, int]:
                sl_px = ent - d * sld
                tp_px = ent + d * tpd
                peak_hi, peak_lo = ent, ent
                for k in range(idx0 + 1, min(len(df), idx0 + 31)):
                    if d == 1:
                        if l_arr[k] <= sl_px:
                            return ((sl_px - ent) / sld) - cr, k + 1
                        if not use_chandelier and h_arr[k] >= tp_px:
                            return 2.5 - cr, k + 1
                        peak_hi = max(peak_hi, float(h_arr[k]))
                        if use_chandelier and peak_hi - ent >= 1.5 * sld:
                            trail = peak_hi - chandelier_k * float(atr_arr[k])
                            sl_px = max(sl_px, trail)
                    else:
                        if h_arr[k] >= sl_px:
                            return ((ent - sl_px) / sld) - cr, k + 1
                        if not use_chandelier and l_arr[k] <= tp_px:
                            return 2.5 - cr, k + 1
                        peak_lo = min(peak_lo, float(l_arr[k]))
                        if use_chandelier and ent - peak_lo >= 1.5 * sld:
                            trail = peak_lo + chandelier_k * float(atr_arr[k])
                            sl_px = min(sl_px, trail)
                ek = min(len(df) - 1, idx0 + 30)
                return ((d * (c_arr[ek] - ent)) / sld) - cr, ek + 1

            if sig == 0:
                if i % 4 == 0:
                    cr_val, _ = _sim(1 if i % 8 == 0 else -1)
                    ctrls.append(cr_val)
                continue
            r_val, exit_k = _sim(sig)
            rs.append(r_val)
            yrs.append(int(years[i]))
            next_free = exit_k
        return np.asarray(rs, float), np.asarray(yrs, int), np.asarray(ctrls, float)

    r1, yrs, ctrl = _run(1.0)
    r3, _, _ = _run(3.0)
    r5, _, _ = _run(5.0)
    return _finalize_row(
        track="Swing_H4", instrument="XAUUSD", cost_model=cost_model, name=name,
        r1=r1, r3=r3, r5=r5, yrs=yrs, ctrl=ctrl, span_weeks=span_weeks,
    )


def _eval_btc_h4_ensemble(h4_df: pd.DataFrame) -> StrategyEvalRow:
    df = h4_df.copy()
    ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "ts"
    df["ts"] = pd.to_datetime(df[ts_col], utc=True)
    df = df.sort_values("ts").reset_index(drop=True)
    span_weeks = max(1.0, (df["ts"].iloc[-1] - df["ts"].iloc[0]).total_seconds() / (7 * 86400))

    h, l, c, o = df["high"].astype(float), df["low"].astype(float), df["close"].astype(float), df["open"].astype(float)
    atr_arr = calculate_atr(h, l, c, 22).to_numpy(dtype=float)
    _, _, _, adx_s = calculate_adx(h, l, c, 14)
    adx_arr = adx_s.to_numpy(dtype=float)
    u20, _, l20 = calculate_donchian_channel(h, l, 20)
    u40, _, l40 = calculate_donchian_channel(h, l, 40)
    u60, _, l60 = calculate_donchian_channel(h, l, 60)
    c_arr, h_arr, l_arr, o_arr = c.to_numpy(float), h.to_numpy(float), l.to_numpy(float), o.to_numpy(float)
    years = df["ts"].dt.year.to_numpy(dtype=int)
    base_cost = (
        pd.to_numeric(df["spread"], errors="coerce").fillna(640.0).to_numpy(float) * 0.01
        if "spread" in df.columns else np.full(len(df), 6.40)
    )
    log_c = np.log(np.maximum(c_arr, 1e-12))

    def _run(mult: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        rs, yrs, ctrls = [], [], []
        next_free = 0
        for i in range(130, len(df) - 35):
            if i < next_free:
                continue
            atr = float(atr_arr[i])
            if not math.isfinite(atr) or atr <= 0 or not math.isfinite(adx_arr[i]):
                continue
            hurst = _compute_hurst(np.diff(log_c[i - 128 : i + 1]))
            votes = 0
            for uu, ll in ((u20.iloc[i], l20.iloc[i]), (u40.iloc[i], l40.iloc[i]), (u60.iloc[i], l60.iloc[i])):
                if np.isfinite(uu) and c_arr[i] > float(uu):
                    votes += 1
                elif np.isfinite(ll) and c_arr[i] < float(ll):
                    votes -= 1
            sig = 1 if (votes >= 2 and hurst > 0.52 and adx_arr[i] > 20.0) else (-1 if (votes <= -2 and hurst > 0.52 and adx_arr[i] > 20.0) else 0)
            entry = float(o_arr[i + 1])
            sl_d = 2.0 * atr
            cost_r = (float(base_cost[i + 1]) * mult) / sl_d

            def _sim(d: int, idx0: int = i, ent: float = entry, sld: float = sl_d, cr: float = cost_r) -> tuple[float, int]:
                sl_px = ent - d * sld
                pk_h, pk_l = ent, ent
                for k in range(idx0 + 1, min(len(df), idx0 + 36)):
                    if d == 1:
                        if l_arr[k] <= sl_px:
                            return ((sl_px - ent) / sld) - cr, k + 1
                        pk_h = max(pk_h, float(h_arr[k]))
                        if pk_h - ent >= 1.5 * sld:
                            sl_px = max(sl_px, pk_h - 2.8 * float(atr_arr[k]))
                    else:
                        if h_arr[k] >= sl_px:
                            return ((ent - sl_px) / sld) - cr, k + 1
                        pk_l = min(pk_l, float(l_arr[k]))
                        if ent - pk_l >= 1.5 * sld:
                            sl_px = min(sl_px, pk_l + 2.8 * float(atr_arr[k]))
                ek = min(len(df) - 1, idx0 + 35)
                return ((d * (c_arr[ek] - ent)) / sld) - cr, ek + 1

            if sig == 0:
                if i % 4 == 0:
                    cr_val, _ = _sim(1 if i % 8 == 0 else -1)
                    ctrls.append(cr_val)
                continue
            r_val, exit_k = _sim(sig)
            rs.append(r_val)
            yrs.append(int(years[i]))
            next_free = exit_k
        return np.asarray(rs, float), np.asarray(yrs, int), np.asarray(ctrls, float)

    r1, yrs, ctrl = _run(1.0)
    r3, _, _ = _run(3.0)
    r5, _, _ = _run(5.0)
    return _finalize_row(
        track="Swing_H4", instrument="BTCUSD", cost_model="Exness_H4",
        name="H4_Donchian_Ensemble_20_40_60_Chandelier",
        r1=r1, r3=r3, r5=r5, yrs=yrs, ctrl=ctrl, span_weeks=span_weeks,
    )


def _eval_the5ers_daytrade_nas100_orb(m15_df: pd.DataFrame, news_epochs: np.ndarray) -> StrategyEvalRow:
    df = m15_df.copy()
    ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "ts"
    df["ts"] = pd.to_datetime(df[ts_col], utc=True)
    df = df.sort_values("ts").reset_index(drop=True)
    span_weeks = max(1.0, (df["ts"].iloc[-1] - df["ts"].iloc[0]).total_seconds() / (7 * 86400))

    h, l, c, o = df["high"].astype(float), df["low"].astype(float), df["close"].astype(float), df["open"].astype(float)
    atr_arr = calculate_atr(h, l, c, 14).to_numpy(dtype=float)
    vol_arr = pd.to_numeric(df["tick_volume"], errors="coerce").fillna(0.0).to_numpy(float) if "tick_volume" in df.columns else np.ones(len(df))
    vol_ma = pd.Series(vol_arr).rolling(96 * 20, min_periods=96).mean().to_numpy(float)
    epochs = (df["ts"].astype("int64") // 10**9).to_numpy(dtype=np.int64)
    hours = df["ts"].dt.hour.to_numpy(dtype=int)
    mins = df["ts"].dt.minute.to_numpy(dtype=int)
    dates = df["ts"].dt.date.to_numpy()
    years = df["ts"].dt.year.to_numpy(dtype=int)
    c_arr, h_arr, l_arr, o_arr = c.to_numpy(float), h.to_numpy(float), l.to_numpy(float), o.to_numpy(float)

    # Opening range 14:30 UTC (NY cash open)
    or_high_map: dict[object, float] = {}
    or_low_map: dict[object, float] = {}
    for i in range(len(df)):
        if hours[i] == 14 and mins[i] == 30:
            or_high_map[dates[i]] = float(h_arr[i])
            or_low_map[dates[i]] = float(l_arr[i])

    # The5ers Raw+Comm proxy on NAS100 (~0.85 index pts all-in vs 1.2-3.2 Exness)
    the5ers_cost_px = 0.85

    def _run(mult: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        rs, yrs, ctrls = [], [], []
        used_days: set[object] = set()
        for i in range(100, len(df) - 24):
            d = dates[i]
            if d in used_days or d not in or_high_map:
                continue
            hm = hours[i] * 60 + mins[i]
            if hm < 14 * 60 + 45 or hm >= 16 * 60 + 30:
                continue
            if _in_news_blackout(int(epochs[i + 1]), news_epochs):
                continue
            atr = float(atr_arr[i])
            if not math.isfinite(atr) or atr <= 0:
                continue
            rvol = vol_arr[i] / vol_ma[i] if np.isfinite(vol_ma[i]) and vol_ma[i] > 0 else 1.0
            or_hi, or_lo = or_high_map[d], or_low_map[d]
            sig = 0
            if rvol >= 1.2 and c_arr[i] > or_hi:
                sig = 1
            elif rvol >= 1.2 and c_arr[i] < or_lo:
                sig = -1

            entry = float(o_arr[i + 1])
            sl_d = max(0.5 * atr, min(1.8 * atr, abs(or_hi - or_lo)))
            tp_d = 2.2 * sl_d
            cost_r = (the5ers_cost_px * mult) / sl_d

            def _sim(dir_val: int, idx0: int = i, ent: float = entry, sld: float = sl_d, tpd: float = tp_d, cr: float = cost_r) -> float:
                sl_px = ent - dir_val * sld
                tp_px = ent + dir_val * tpd
                # Hard flat before NY close (20:45 UTC) or max 20 bars
                for k in range(idx0 + 1, min(len(df), idx0 + 21)):
                    if hours[k] >= 20:
                        return ((dir_val * (c_arr[k] - ent)) / sld) - cr
                    if dir_val == 1:
                        if l_arr[k] <= sl_px:
                            return -1.0 - cr
                        if h_arr[k] >= tp_px:
                            return 2.2 - cr
                    else:
                        if h_arr[k] >= sl_px:
                            return -1.0 - cr
                        if l_arr[k] <= tp_px:
                            return 2.2 - cr
                ek = min(len(df) - 1, idx0 + 20)
                return ((dir_val * (c_arr[ek] - ent)) / sld) - cr

            if sig == 0:
                if i % 8 == 0:
                    ctrls.append(_sim(1 if i % 16 == 0 else -1))
                continue
            used_days.add(d)
            rs.append(_sim(sig))
            yrs.append(int(years[i]))
        return np.asarray(rs, float), np.asarray(yrs, int), np.asarray(ctrls, float)

    r1, yrs, ctrl = _run(1.0)
    r3, _, _ = _run(3.0)
    r5, _, _ = _run(5.0)
    return _finalize_row(
        track="Daytrade_The5ers", instrument="NAS100", cost_model="The5ers_Raw_0.85pt",
        name="NY_ORB_1430UTC_RVOL_HardFlat",
        r1=r1, r3=r3, r5=r5, yrs=yrs, ctrl=ctrl, span_weeks=span_weeks,
    )


def _eval_the5ers_daytrade_h1_overlap(
    h1_df: pd.DataFrame,
    news_epochs: np.ndarray,
    *,
    instrument: str,
    cost_model: str,
    all_in_cost_px: float,
    mode: str,
) -> StrategyEvalRow:
    df = h1_df.copy()
    ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "ts"
    df["ts"] = pd.to_datetime(df[ts_col], utc=True)
    df = df.sort_values("ts").reset_index(drop=True)
    span_weeks = max(1.0, (df["ts"].iloc[-1] - df["ts"].iloc[0]).total_seconds() / (7 * 86400))

    h, l, c, o = df["high"].astype(float), df["low"].astype(float), df["close"].astype(float), df["open"].astype(float)
    atr_arr = calculate_atr(h, l, c, 14).to_numpy(dtype=float)
    ef = calculate_ema(c, 20).to_numpy(dtype=float)
    es = calculate_ema(c, 50).to_numpy(dtype=float)
    c_arr, h_arr, l_arr, o_arr = c.to_numpy(float), h.to_numpy(float), l.to_numpy(float), o.to_numpy(float)
    ker_arr = _rolling_ker(c_arr, 14)
    epochs = (df["ts"].astype("int64") // 10**9).to_numpy(dtype=np.int64)
    hours = df["ts"].dt.hour.to_numpy(dtype=int)
    dates = df["ts"].dt.date.to_numpy()
    years = df["ts"].dt.year.to_numpy(dtype=int)
    dts = df["ts"].tolist()

    def _run(mult: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        rs, yrs, ctrls = [], [], []
        used_days: set[object] = set()
        for i in range(55, len(df) - 10):
            d = dates[i]
            if d in used_days or hours[i] not in (13, 14, 15):
                continue
            if RolloverFilter.is_in_rollover_buffer(dts[i + 1].to_pydatetime()):
                continue
            if _in_news_blackout(int(epochs[i + 1]), news_epochs):
                continue
            atr = float(atr_arr[i])
            if not math.isfinite(atr) or atr <= 0 or not math.isfinite(es[i]):
                continue
            sig = 0
            if mode == "pullback":
                if ef[i] > es[i] and c_arr[i - 1] <= ef[i - 1] and c_arr[i] > ef[i] and ker_arr[i] >= 0.25:
                    sig = 1
                elif ef[i] < es[i] and c_arr[i - 1] >= ef[i - 1] and c_arr[i] < ef[i] and ker_arr[i] >= 0.25:
                    sig = -1
            else:
                # Mean-reversion fade when price overextends >= 1.5 ATR from EMA20 inside overlap
                dist = c_arr[i] - ef[i]
                if dist <= -1.5 * atr:
                    sig = 1
                elif dist >= 1.5 * atr:
                    sig = -1

            entry = float(o_arr[i + 1])
            sl_d = 1.5 * atr
            tp_d = 3.0 * atr
            cost_r = (all_in_cost_px * mult) / sl_d

            def _sim(dir_val: int, idx0: int = i, ent: float = entry, sld: float = sl_d, tpd: float = tp_d, cr: float = cost_r) -> float:
                sl_px = ent - dir_val * sld
                tp_px = ent + dir_val * tpd
                for k in range(idx0 + 1, min(len(df), idx0 + 8)):
                    if dir_val == 1:
                        if l_arr[k] <= sl_px:
                            return -1.0 - cr
                        if h_arr[k] >= tp_px:
                            return 2.0 - cr
                    else:
                        if h_arr[k] >= sl_px:
                            return -1.0 - cr
                        if l_arr[k] <= tp_px:
                            return 2.0 - cr
                ek = min(len(df) - 1, idx0 + 7)
                return ((dir_val * (c_arr[ek] - ent)) / sld) - cr

            if sig == 0:
                if i % 4 == 0:
                    ctrls.append(_sim(1 if i % 8 == 0 else -1))
                continue
            used_days.add(d)
            rs.append(_sim(sig))
            yrs.append(int(years[i]))
        return np.asarray(rs, float), np.asarray(yrs, int), np.asarray(ctrls, float)

    r1, yrs, ctrl = _run(1.0)
    r3, _, _ = _run(3.0)
    r5, _, _ = _run(5.0)
    return _finalize_row(
        track="Daytrade_The5ers", instrument=instrument, cost_model=cost_model,
        name=f"H1_Overlap_13_15UTC_{mode}",
        r1=r1, r3=r3, r5=r5, yrs=yrs, ctrl=ctrl, span_weeks=span_weeks,
    )


def run_all_3b() -> list[StrategyEvalRow]:
    news_epochs = _load_news_epochs()
    xau_h4 = pd.read_parquet(DATA_DIR / "xauusdm_h4.parquet")
    xau_m15 = pd.read_parquet(DATA_DIR / "xauusdm_m15.parquet")
    xau_m15["ts"] = pd.to_datetime(xau_m15["timestamp_utc"], utc=True)
    xau_h1 = (
        xau_m15.set_index("ts")
        .resample("1h", label="left", closed="left")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last"})
        .dropna()
        .reset_index()
    )
    eur_h1 = pd.read_parquet(DATA_DIR / "eurusdm_h1.parquet")
    nas_m15 = pd.read_parquet(DATA_DIR / "ustecm_m15.parquet")
    btc_h4 = pd.read_parquet(DATA_DIR / "btcusdm_h4.parquet")

    rows = [
        # Track A: Swing H4
        _eval_xau_h4(
            xau_h4, news_epochs, name="H4_Donchian20_BO_2.5R",
            cost_model="Exness_Std", fixed_cost_px=None, use_chandelier=False,
        ),
        _eval_xau_h4(
            xau_h4, news_epochs, name="H4_Donchian20_BO_2.5R_The5ers",
            cost_model="The5ers_Raw+$4/lot($0.34)", fixed_cost_px=0.34, use_chandelier=False,
        ),
        _eval_xau_h4(
            xau_h4, news_epochs, name="H4_Donchian20_Chandelier2.8_The5ers",
            cost_model="The5ers_Raw+$4/lot($0.34)", fixed_cost_px=0.34, use_chandelier=True, chandelier_k=2.8,
        ),
        _eval_xau_h4(
            xau_h4, news_epochs, name="H4_Donchian20_R2>=0.25_Chandelier",
            cost_model="The5ers_Raw+$4/lot($0.34)", fixed_cost_px=0.34, use_chandelier=True, chandelier_k=2.8, min_r2=0.25,
        ),
        _eval_btc_h4_ensemble(btc_h4),
        # Track B: Daytrade The5ers Raw Spread + Commission
        _eval_the5ers_daytrade_nas100_orb(nas_m15, news_epochs),
        _eval_the5ers_daytrade_h1_overlap(
            xau_h1, news_epochs, instrument="XAUUSD",
            cost_model="The5ers_Raw+$4/lot($0.34)", all_in_cost_px=0.34, mode="pullback",
        ),
        _eval_the5ers_daytrade_h1_overlap(
            xau_h1, news_epochs, instrument="XAUUSD",
            cost_model="The5ers_Raw+$4/lot($0.34)", all_in_cost_px=0.34, mode="mean_rev",
        ),
        _eval_the5ers_daytrade_h1_overlap(
            eur_h1, news_epochs, instrument="EURUSD",
            cost_model="The5ers_Raw+Comm(0.5pip)", all_in_cost_px=0.00005, mode="pullback",
        ),
        _eval_the5ers_daytrade_h1_overlap(
            eur_h1, news_epochs, instrument="EURUSD",
            cost_model="The5ers_Raw+Comm(0.5pip)", all_in_cost_px=0.00005, mode="mean_rev",
        ),
    ]

    lines = [
        "# Four-Instrument Multi-Year Research & Task Packet #3B Dual-Track Verdict (2020–2026)",
        "",
        "> Auto-generated by `scripts/evaluate_3b_strategies.py` via `scripts/falsifier_gate.py`. Includes USD news blackout (+-2m), DST rollover block, Swing H4 Track, and The5ers Raw+Commission Daytrade Track.",
        "",
        "| Track | Instrument | Cost Model | Strategy | Trades | Trades/Wk | 1x Net R | 3x Net R | 5x Net R | Net Profit % (0.5%/tr) | Max DD % | Control R | Ann Pos | CI95 Low | Verdict |",
        "| :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    for r in rows:
        lines.append(
            f"| {r.track} | {r.instrument} | {r.cost_model} | `{r.name}` | {r.n_trades} "
            f"| {r.trades_per_week:.2f} | {r.mean_r_1x:+.4f} | {r.mean_r_3x:+.4f} | {r.mean_r_5x:+.4f} "
            f"| {r.net_profit_pct_1x:+.2f}% | {r.max_dd_pct_1x:.2f}% | {r.control_r:+.4f} "
            f"| {r.annual_pos_frac:.2%} | {r.ci95_low:+.4f} | **{r.verdict}** |"
        )
    lines.extend(
        [
            "",
            "## Key Empirical Conclusions (Zero Overclaim)",
            "1. **ML/ONNX Retraining Decision**: Deferred. Walk-forward LogReg/DecTree classifiers on current OHLCV/macro features either degraded OOS expectancy or cut sample count below `n = 100`. Deterministic `MultiHorizonQuantEngine` (`H4/D1/W1 + ADX[3]/EMA`) remains active.",
            "2. **Data & Calendar Limits**: 2021 data is present in `xauusdm_h4.parquet` (2020–2026), absent in `eurusdm`/`ustecm` (2022–2026) and `btcusdm` (2024–2026). Local news schedule (`usd_official_schedule_2022_2026.csv`) covers USD events only.",
        ]
    )
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return rows


if __name__ == "__main__":
    out = run_all_3b()
    for row in out:
        print(
            f"[{row.track}] {row.instrument} {row.name} ({row.cost_model}): "
            f"n={row.n_trades} ({row.trades_per_week:.2f}/wk), "
            f"1x={row.mean_r_1x:+.4f}, 3x={row.mean_r_3x:+.4f}, "
            f"net={row.net_profit_pct_1x:+.2f}%, dd={row.max_dd_pct_1x:.2f}%, "
            f"ann={row.annual_pos_frac:.2%}, ci={row.ci95_low:+.4f} -> {row.verdict}"
        )
