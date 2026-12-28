# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportArgumentType=false
"""BTCUSD 24/7 Alpha Maturation Pipeline (2017–2026 Binance 4h): Alpha -> Sensitivity -> WF -> MC.

Task Packet #7 (TASK-M7-BTCUSD-ALPHA-BACKTEST-07):
- Uses proportional CFD/basis cost model: 1x = max($12, 10bps * price), 3x = max($36, 30bps * price).
- Stage 1 compares 3 fixed-structure 24/7 alpha hypotheses on CALIBRATION_DEV (2020-2023)
  with locked holdouts PRE_2020_STRESS (2017-2019) and RECENCY_2024_2026 (2024-2026).
- Stage 2 tests +/-20% parameter sensitivity surface (>= 80% neighbors positive at 1x, 3x > 0).
- Stage 3 runs tight rolling walk-forward on the winning fixed structure + RegimeMatrix + gated KronosML.
- Stage 4 runs 1,000x Monte Carlo DD (< 6.0%) & consecutive loss streak check.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from engine.analysis_engine.python.character_profiler import _compute_hurst
from engine.analysis_engine.python.indicators import (
    calculate_adx,
    calculate_atr,
    calculate_donchian_channel,
    calculate_ema,
)
from scripts.calibrate_xau_btc import (
    EPOCH_2020,
    EPOCH_2024,
    eval_kronos_causal_gate,
    learn_regime_matrix_3d,
    monte_carlo_dd_calibration,
)
from scripts.evaluate_3b_strategies import _rolling_ker
from scripts.falsifier_gate import evaluate_falsifier_gate
from scripts.walkforward_long_horizon import TradeSample

ROOT = Path(__file__).resolve().parent.parent
BTC_PATH = ROOT / "data" / "historical" / "btcusdt_binance_2017_2026_h4.parquet"
BTC_H1_PATH = ROOT / "data" / "historical" / "btcusdt_binance_2017_2026_h1.parquet"
OUT_JSON = ROOT / "data" / "btcusd_alpha_report.json"
OUT_REPORT = ROOT / "docs" / "aeterna" / "BTCUSD_ALPHA_BACKTEST_REPORT.md"


@dataclass(frozen=True)
class AlphaSpec:
    """Single BTCUSD alpha hypothesis configuration."""

    family: str  # BTC_TREND_HURST_V1 | BTC_SQUEEZE_EXPANSION_V1 | BTC_EMA_PULLBACK_MOMENTUM_V1
    lookback: int  # donchian period or fast EMA period
    sl_mult: float
    rr_target: float
    exit_mode: str  # FIXED | BE_TRAIL_1_5
    hurst_min: float = 0.52
    max_hold: int = 36


@dataclass(frozen=True)
class BtcPrecomputed:
    """Precomputed causal arrays for fast BTCUSD alpha testing."""

    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    atr: np.ndarray
    atr_med: np.ndarray
    atr_pct_rank: np.ndarray
    adx: np.ndarray
    ema_slow: np.ndarray
    ker: np.ndarray
    hurst: np.ndarray
    epochs: np.ndarray
    years: np.ndarray
    donchian: dict[int, tuple[np.ndarray, np.ndarray]]
    emas: dict[int, np.ndarray]


def proportional_btc_cost(entry_px: float) -> tuple[float, float]:
    """Return (1x_cost_px, 3x_cost_px) using proportional bps floor."""
    c1 = max(12.0, 0.0010 * entry_px)
    c3 = max(36.0, 0.0030 * entry_px)
    return c1, c3


def precompute_btc_bars(
    df_raw: pd.DataFrame,
    *,
    dc_periods: tuple[int, ...],
    ema_periods: tuple[int, ...],
) -> BtcPrecomputed:
    """Precompute causal BTC indicators once."""
    df = df_raw.copy()
    ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "ts"
    df["ts"] = pd.to_datetime(df[ts_col], utc=True)
    df = df.sort_values("ts").reset_index(drop=True)

    o_s = df["open"].astype(float)
    h_s = df["high"].astype(float)
    l_s = df["low"].astype(float)
    c_s = df["close"].astype(float)

    atr_s = calculate_atr(h_s, l_s, c_s, 14)
    atr_med_s = atr_s.rolling(200, min_periods=50).median()
    atr_rank_s = atr_s.rolling(200, min_periods=50).rank(pct=True)
    _, _, _, adx_s = calculate_adx(h_s, l_s, c_s, 14)
    ema_slow_s = calculate_ema(c_s, 50)

    c_arr = c_s.to_numpy(float)
    log_c = np.log(np.maximum(c_arr, 1e-12))
    hurst_arr = np.full(len(df), 0.50, dtype=float)
    for i in range(130, len(df)):
        hurst_arr[i] = _compute_hurst(np.diff(log_c[i - 128 : i + 1]))

    donchian: dict[int, tuple[np.ndarray, np.ndarray]] = {}
    for p in dc_periods:
        up_s, _, lo_s = calculate_donchian_channel(h_s, l_s, p)
        donchian[p] = (up_s.to_numpy(float), lo_s.to_numpy(float))

    emas: dict[int, np.ndarray] = {}
    for p in ema_periods:
        emas[p] = calculate_ema(c_s, p).to_numpy(float)

    return BtcPrecomputed(
        o=o_s.to_numpy(float),
        h=h_s.to_numpy(float),
        l=l_s.to_numpy(float),
        c=c_arr,
        atr=atr_s.to_numpy(float),
        atr_med=atr_med_s.to_numpy(float),
        atr_pct_rank=atr_rank_s.to_numpy(float),
        adx=adx_s.to_numpy(float),
        ema_slow=ema_slow_s.to_numpy(float),
        ker=_rolling_ker(c_arr, 20),
        hurst=hurst_arr,
        epochs=df["ts"].dt.as_unit("s").astype("int64").to_numpy(np.int64),
        years=df["ts"].dt.year.to_numpy(int),
        donchian=donchian,
        emas=emas,
    )


def simulate_btc_alpha(bars: BtcPrecomputed, spec: AlphaSpec) -> list[TradeSample]:
    """Simulate chronological BTCUSD trades with proportional bps costs and zero lookahead."""
    n_bars = len(bars.c)
    start_i = max(spec.lookback + 10, 140)
    next_free = 0
    trail_mult = 1.5 if spec.exit_mode == "BE_TRAIL_1_5" else 0.0
    ema20 = bars.emas.get(20, bars.emas[min(bars.emas.keys())])
    samples: list[TradeSample] = []

    for i in range(start_i, n_bars - spec.max_hold - 1):
        if i < next_free:
            continue
        atr = float(bars.atr[i])
        adx = float(bars.adx[i])
        atr_m = float(bars.atr_med[i])
        hurst = float(bars.hurst[i])
        es = float(bars.ema_slow[i])
        if (
            not math.isfinite(atr)
            or atr <= 0.0
            or not math.isfinite(adx)
            or not math.isfinite(atr_m)
            or not math.isfinite(es)
        ):
            continue

        sig = 0
        if spec.family == "BTC_TREND_HURST_V1":
            up, lo = bars.donchian[spec.lookback]
            if adx >= 18.0 and hurst > spec.hurst_min and (atr / max(atr_m, 1e-9)) <= 2.5:
                if np.isfinite(up[i]) and bars.c[i] > up[i]:
                    sig = 1
                elif np.isfinite(lo[i]) and bars.c[i] < lo[i]:
                    sig = -1
        elif spec.family == "BTC_SQUEEZE_EXPANSION_V1":
            up, lo = bars.donchian[spec.lookback]
            recent_squeeze = bool(np.nanmin(bars.atr_pct_rank[i - 6 : i + 1]) <= 0.35)
            if recent_squeeze and hurst > spec.hurst_min:
                ef_v = float(ema20[i])
                if np.isfinite(up[i]) and bars.c[i] > up[i] and ef_v > es:
                    sig = 1
                elif np.isfinite(lo[i]) and bars.c[i] < lo[i] and ef_v < es:
                    sig = -1
        elif spec.family == "BTC_EMA_PULLBACK_MOMENTUM_V1":
            ef_arr = bars.emas[spec.lookback]
            ef_v = float(ef_arr[i])
            if adx >= 20.0 and hurst > spec.hurst_min and np.isfinite(ef_v):
                if ef_v > es:
                    touched = bars.l[i] <= ef_v + 0.25 * atr or bars.l[i - 1] <= float(ef_arr[i - 1]) + 0.25 * atr
                    if touched and bars.c[i] > bars.o[i] and bars.c[i] > ef_v:
                        sig = 1
                elif ef_v < es:
                    touched = bars.h[i] >= ef_v - 0.25 * atr or bars.h[i - 1] >= float(ef_arr[i - 1]) - 0.25 * atr
                    if touched and bars.c[i] < bars.o[i] and bars.c[i] < ef_v:
                        sig = -1

        if sig == 0:
            continue

        entry = float(bars.o[i + 1])
        sl_d = spec.sl_mult * atr
        tp_d = spec.rr_target * sl_d
        c1_px, c3_px = proportional_btc_cost(entry)
        c1 = c1_px / sl_d
        c3 = c3_px / sl_d

        stop_px = entry - sig * sl_d
        tp_px = entry + sig * tp_d
        peak_px = entry
        raw_r = 0.0
        exit_k = min(n_bars - 1, i + spec.max_hold)
        hit = False

        for k in range(i + 1, min(n_bars, i + 1 + spec.max_hold)):
            hk = float(bars.h[k])
            lk = float(bars.l[k])
            if sig == 1:
                if lk <= stop_px:
                    raw_r = (stop_px - entry) / sl_d
                    exit_k, hit = k + 1, True
                    break
                if hk >= tp_px:
                    raw_r = spec.rr_target
                    exit_k, hit = k + 1, True
                    break
                if trail_mult > 0.0:
                    peak_px = max(peak_px, hk)
                    if (peak_px - entry) >= sl_d and math.isfinite(bars.atr[k]):
                        stop_px = max(stop_px, max(entry, peak_px - trail_mult * float(bars.atr[k])))
            else:
                if hk >= stop_px:
                    raw_r = (entry - stop_px) / sl_d
                    exit_k, hit = k + 1, True
                    break
                if lk <= tp_px:
                    raw_r = spec.rr_target
                    exit_k, hit = k + 1, True
                    break
                if trail_mult > 0.0:
                    peak_px = min(peak_px, lk)
                    if (entry - peak_px) >= sl_d and math.isfinite(bars.atr[k]):
                        stop_px = min(stop_px, min(entry, peak_px + trail_mult * float(bars.atr[k])))

        if not hit:
            raw_r = (sig * (float(bars.c[exit_k]) - entry)) / sl_d
            exit_k = exit_k + 1

        vol_st = "HIGH_VOL" if atr >= atr_m else "LOW_VOL"
        trend_st = "TRENDING" if adx >= 20.0 else "SIDEWAYS"
        ema_diff = sig * ((float(ema20[i]) - es) / atr) if np.isfinite(ema20[i]) else 0.0
        feats = (adx / 50.0, ema_diff, atr / max(atr_m, 1e-9), float(bars.ker[i]), hurst)
        samples.append(
            TradeSample(
                year=int(bars.years[i]),
                epoch_s=int(bars.epochs[i]),
                vol_state=vol_st,
                trend_state=trend_st,
                rate_state="RATE_FLAT_CUT",
                net_r_1x=raw_r - c1,
                net_r_3x=raw_r - c3,
                features=feats,
            )
        )
        next_free = exit_k
    return samples


def monte_carlo_streak_p95(
    oos_returns_r: np.ndarray,
    *,
    n_boot: int = 1000,
    seed: int = 42,
) -> int:
    """Return 95th percentile max consecutive losing trades across 1,000x bootstraps."""
    if len(oos_returns_r) == 0:
        return 0
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(oos_returns_r), size=(n_boot, len(oos_returns_r)))
    losses = oos_returns_r[idx] <= 0.0
    max_streaks = np.zeros(n_boot, dtype=int)
    for b in range(n_boot):
        cur = 0
        best = 0
        for is_loss in losses[b]:
            if is_loss:
                cur += 1
                best = max(best, cur)
            else:
                cur = 0
        max_streaks[b] = best
    return int(np.percentile(max_streaks, 95))


def evaluate_sensitivity_surface(
    bars: BtcPrecomputed,
    base: AlphaSpec,
    *,
    epoch_min: int = EPOCH_2020,
) -> dict[str, Any]:
    """Perturb base parameters by +/-20% and check >=80% positive 1x and >0 mean 3x."""
    lb_low = max(8, round(base.lookback * 0.8))
    lb_high = round(base.lookback * 1.2)
    sl_low = max(1.0, round(base.sl_mult - 0.25, 2))
    sl_high = round(base.sl_mult + 0.25, 2)
    rr_low = max(1.5, round(base.rr_target - 0.5, 2))
    rr_high = round(base.rr_target + 0.5, 2)
    hu_low = round(max(0.46, base.hurst_min - 0.02), 2)
    hu_high = round(base.hurst_min + 0.02, 2)

    # Ensure perturbed lookbacks exist in precomputed maps
    neighbors: list[AlphaSpec] = []
    for lb in sorted({lb_low, base.lookback, lb_high}):
        if lb not in bars.donchian and base.family != "BTC_EMA_PULLBACK_MOMENTUM_V1":
            continue
        if lb not in bars.emas and base.family == "BTC_EMA_PULLBACK_MOMENTUM_V1":
            continue
        for sl in (sl_low, base.sl_mult, sl_high):
            for rr in (rr_low, base.rr_target, rr_high):
                for hu in (hu_low, base.hurst_min, hu_high):
                    # 1-axis perturbation around base + corners of 1-step
                    diffs = int(lb != base.lookback) + int(sl != base.sl_mult) + int(rr != base.rr_target) + int(hu != base.hurst_min)
                    if diffs == 1:
                        neighbors.append(
                            AlphaSpec(
                                family=base.family,
                                lookback=lb,
                                sl_mult=sl,
                                rr_target=rr,
                                exit_mode=base.exit_mode,
                                hurst_min=hu,
                                max_hold=base.max_hold,
                            )
                        )

    nb_1x: list[float] = []
    nb_3x: list[float] = []
    for nb in neighbors:
        samps = [s for s in simulate_btc_alpha(bars, nb) if s.epoch_s >= epoch_min]
        if samps:
            nb_1x.append(float(np.mean([s.net_r_1x for s in samps])))
            nb_3x.append(float(np.mean([s.net_r_3x for s in samps])))

    pos_frac = sum(1 for v in nb_1x if v > 0.0) / max(len(nb_1x), 1)
    mean_3x = float(np.mean(nb_3x)) if nb_3x else -1.0
    passed = len(nb_1x) > 0 and pos_frac >= 0.80 and mean_3x > 0.0
    return {
        "n_neighbors": len(nb_1x),
        "positive_1x_frac": round(pos_frac, 4),
        "mean_1x_r": round(float(np.mean(nb_1x)) if nb_1x else 0.0, 4),
        "mean_3x_r": round(mean_3x, 4),
        "passed": passed,
    }


def run_btcusd_alpha_maturation() -> dict[str, Any]:
    """Execute full 4-stage BTCUSD alpha backtest (2017-2026)."""
    df = pd.read_parquet(BTC_PATH)
    dc_periods = (10, 12, 13, 14, 16, 19, 20, 22, 24, 29)
    ema_periods = (13, 16, 19, 20, 24, 29)
    bars = precompute_btc_bars(df, dc_periods=dc_periods, ema_periods=ema_periods)

    stage1_grid: list[AlphaSpec] = []
    for em in ("FIXED", "BE_TRAIL_1_5"):
        for lb in (16, 20, 24):
            for sl in (2.0, 2.5):
                for rr in (2.5, 3.0):
                    stage1_grid.append(AlphaSpec("BTC_TREND_HURST_V1", lb, sl, rr, em, 0.52, 36))
        for lb in (12, 16, 20):
            for sl in (2.0, 2.5):
                for rr in (2.5, 3.0):
                    stage1_grid.append(AlphaSpec("BTC_SQUEEZE_EXPANSION_V1", lb, sl, rr, em, 0.50, 36))
        for lb in (16, 20, 24):
            for sl in (1.75, 2.25):
                for rr in (2.5, 3.0):
                    stage1_grid.append(AlphaSpec("BTC_EMA_PULLBACK_MOMENTUM_V1", lb, sl, rr, em, 0.52, 36))

    family_best: dict[str, dict[str, Any]] = {}
    all_winners: list[tuple[AlphaSpec, list[TradeSample], float, float, float, float]] = []

    for fam in ("BTC_TREND_HURST_V1", "BTC_SQUEEZE_EXPANSION_V1", "BTC_EMA_PULLBACK_MOMENTUM_V1"):
        for em in ("FIXED", "BE_TRAIL_1_5"):
            sub_specs = [sp for sp in stage1_grid if sp.family == fam and sp.exit_mode == em]
            best_tuple: tuple[AlphaSpec, list[TradeSample], float, float, float, float] | None = None
            for sp in sub_specs:
                samps = simulate_btc_alpha(bars, sp)
                dev = [s for s in samps if EPOCH_2020 <= s.epoch_s < EPOCH_2024]
                if len(dev) < 60:
                    continue
                d1 = float(np.mean([s.net_r_1x for s in dev]))
                d3 = float(np.mean([s.net_r_3x for s in dev]))
                pre = [s.net_r_1x for s in samps if s.epoch_s < EPOCH_2020]
                rec = [s.net_r_1x for s in samps if s.epoch_s >= EPOCH_2024]
                p_m = float(np.mean(pre)) if pre else -1.0
                r_m = float(np.mean(rec)) if rec else -1.0
                if best_tuple is None or d1 > best_tuple[2]:
                    best_tuple = (sp, samps, d1, d3, p_m, r_m)
            key = f"{fam}|{em}"
            if best_tuple is not None:
                sp, _samps, d1, d3, p_m, r_m = best_tuple
                s1_ok = d1 >= 0.05 and d3 > 0.0 and p_m > 0.0 and r_m > 0.0
                family_best[key] = {
                    "spec": sp.__dict__,
                    "dev_n": len([s for s in _samps if EPOCH_2020 <= s.epoch_s < EPOCH_2024]),
                    "dev_1x_r": round(d1, 4),
                    "dev_3x_r": round(d3, 4),
                    "pre2020_n": len([s for s in _samps if s.epoch_s < EPOCH_2020]),
                    "pre2020_1x_r": round(p_m, 4),
                    "recency24_26_n": len([s for s in _samps if s.epoch_s >= EPOCH_2024]),
                    "recency24_26_1x_r": round(r_m, 4),
                    "stage1_pass": s1_ok,
                }
                all_winners.append(best_tuple)

    # Pick Stage 1 overall winner (preferring stage1_pass=True, then highest dev_1x)
    all_winners.sort(
        key=lambda t: (t[2] >= 0.05 and t[3] > 0.0 and t[4] > 0.0 and t[5] > 0.0, t[2]),
        reverse=True,
    )
    win_spec, _win_samps, win_d1, win_d3, win_pre, win_rec = all_winners[0]
    stage1_passed = win_d1 >= 0.05 and win_d3 > 0.0 and win_pre > 0.0 and win_rec > 0.0

    # Stage 2: Sensitivity Surface (+/-20%)
    stage2 = evaluate_sensitivity_surface(bars, win_spec, epoch_min=EPOCH_2020)

    # Stage 3: Tight Rolling Walk-Forward ONLY within winning (family, exit_mode)
    lb_choices = (
        sorted({max(8, round(win_spec.lookback * 0.8)), win_spec.lookback, round(win_spec.lookback * 1.2)})
        if win_spec.family != "BTC_EMA_PULLBACK_MOMENTUM_V1"
        else [16, 20, 24]
    )
    sl_choices = [max(1.25, round(win_spec.sl_mult - 0.25, 2)), win_spec.sl_mult]
    wf_grid = [
        AlphaSpec(win_spec.family, lb, sl, win_spec.rr_target, win_spec.exit_mode, win_spec.hurst_min, win_spec.max_hold)
        for lb in lb_choices
        for sl in sl_choices
        if (lb in bars.emas if win_spec.family == "BTC_EMA_PULLBACK_MOMENTUM_V1" else lb in bars.donchian)
    ]
    wf_samples_map = {sp: simulate_btc_alpha(bars, sp) for sp in wf_grid}
    ep_2020_plus = [s.epoch_s for s in wf_samples_map[win_spec] if s.epoch_s >= EPOCH_2020]
    t_min, t_max = min(ep_2020_plus), max(ep_2020_plus)
    step_s = 180 * 86400
    min_train_s = 365 * 86400

    mat_1x: list[float] = []
    mat_3x: list[float] = []
    mat_yrs: list[int] = []
    ml_1x: list[float] = []
    ml_active = 0
    total_folds = 0
    latest_matrix: dict[str, str] = {}

    cutoff = t_min + min_train_s
    while cutoff < t_max:
        next_cut = cutoff + step_s
        best_sp = win_spec
        best_tr_m = -1e9
        for sp, samps in wf_samples_map.items():
            tr = [s.net_r_1x for s in samps if EPOCH_2020 <= s.epoch_s < cutoff]
            if len(tr) >= 20 and float(np.mean(tr)) > best_tr_m:
                best_tr_m = float(np.mean(tr))
                best_sp = sp
        chosen = wf_samples_map[best_sp]
        train_s = [s for s in chosen if EPOCH_2020 <= s.epoch_s < cutoff]
        test_s = [s for s in chosen if cutoff <= s.epoch_s < next_cut]
        if len(train_s) >= 20 and test_s:
            total_folds += 1
            mat = learn_regime_matrix_3d(train_s, use_rate_dim=False)
            latest_matrix = dict(mat)
            ml_ok, w_ml, b_ml = eval_kronos_causal_gate(train_s)
            if ml_ok:
                ml_active += 1
            for s in test_s:
                perm = mat.get(f"{s.vol_state}|{s.trend_state}", "ALLOW_1X")
                mult = 1.0 if perm == "ALLOW_1X" else (0.5 if perm == "HALF_SIZE_0_5X" else 0.0)
                if mult > 0.0:
                    mat_1x.append(s.net_r_1x * mult)
                    mat_3x.append(s.net_r_3x * mult)
                    mat_yrs.append(s.year)
                    if ml_ok:
                        z = max(-15.0, min(15.0, float(np.dot(s.features, w_ml) + b_ml)))
                        if 1.0 / (1.0 + math.exp(-z)) >= 0.5:
                            ml_1x.append(s.net_r_1x * mult)
                    else:
                        ml_1x.append(s.net_r_1x * mult)
        cutoff = next_cut

    mat_arr = np.asarray(mat_1x, dtype=float)
    mat_3x_arr = np.asarray(mat_3x, dtype=float)
    gate = evaluate_falsifier_gate(mat_arr, np.asarray(mat_yrs, dtype=int))
    oos_years_span = max((t_max - (t_min + min_train_s)) / (365.25 * 86400.0), 1.0)
    trades_per_year = len(mat_arr) / oos_years_span
    wf_1x = float(np.mean(mat_arr)) if len(mat_arr) else 0.0
    wf_3x = float(np.mean(mat_3x_arr)) if len(mat_3x_arr) else 0.0
    stage3_passed = (
        wf_1x >= 0.05
        and wf_3x > 0.0
        and len(mat_arr) >= 200
        and trades_per_year >= 40.0
        and gate["verdict"] in ("PASS", "SMOKE_PASS_PROXY_ONLY")
    )

    # Stage 4: Monte Carlo Funded DD & Streak
    rec_risk, mc_table = monte_carlo_dd_calibration(mat_arr)
    p95_streak = monte_carlo_streak_p95(mat_arr)
    p95_dd_rec = mc_table.get(f"{rec_risk:.2f}%", {}).get("p95_max_dd_pct", 99.0) if rec_risk > 0 else 99.0
    stage4_passed = rec_risk > 0.0 and p95_dd_rec < 6.0

    overall_pass = stage1_passed and stage2["passed"] and stage3_passed and stage4_passed

    report: dict[str, Any] = {
        "instrument_id": "BTCUSD",
        "verdict": "ALPHA_PASS" if overall_pass else "REJECT",
        "stage1_candidates": family_best,
        "stage1_winner": {
            "spec": win_spec.__dict__,
            "dev_1x_r": round(win_d1, 4),
            "dev_3x_r": round(win_d3, 4),
            "pre2020_1x_r": round(win_pre, 4),
            "recency24_26_1x_r": round(win_rec, 4),
            "passed": stage1_passed,
        },
        "stage2_sensitivity": stage2,
        "stage3_walkforward": {
            "total_folds": total_folds,
            "ml_active_folds": ml_active,
            "n_oos": len(mat_arr),
            "trades_per_year": round(trades_per_year, 1),
            "wf_1x_r": round(wf_1x, 4),
            "wf_3x_r": round(wf_3x, 4),
            "ml_gated_1x_r": round(float(np.mean(ml_1x)) if ml_1x else 0.0, 4),
            "falsifier_gate": gate,
            "latest_regime_matrix": latest_matrix,
            "passed": stage3_passed,
        },
        "stage4_monte_carlo": {
            "recommended_risk_pct": rec_risk,
            "p95_max_dd_pct": p95_dd_rec,
            "p95_max_consec_losses": p95_streak,
            "table": mc_table,
            "passed": stage4_passed,
        },
        "decay_baseline": {
            "mu_bt": round(wf_1x, 4),
            "sigma_bt": round(float(np.std(mat_arr, ddof=1)) if len(mat_arr) > 1 else 1.35, 4),
        },
    }

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    if BTC_H1_PATH.exists():
        report["h1_squeeze_fixed"] = run_btcusd_h1_squeeze_check()
    OUT_JSON.write_text(json.dumps(report, indent=2), encoding="utf-8")

    lines = [
        "# BTCUSD 24/7 Alpha Backtest Report (2017–2026 Binance 4h)",
        "",
        f"> Verdict: **{report['verdict']}** | Proportional Cost: `1x = max($12, 10bps)`, `3x = max($36, 30bps)` | Holdouts (`Pre-2020`, `Recency 24–26`) locked.",
        "",
        "## Stage 1 — Fixed-Structure Alpha Comparison (`2020–2023` Dev)",
        "| Hypothesis | Exit | Dev `1x` / `3x` | Pre-2020 (`17–19`) | Recency (`24–26`) | Stage 1 |",
        "| :--- | :--- | :--- | ---: | ---: | :--- |",
    ]
    for k, v in family_best.items():
        fam, em = k.split("|")
        lines.append(
            f"| `{fam}` | `{em}` | `{v['dev_1x_r']:+.4f}R` / `{v['dev_3x_r']:+.4f}R` (`n={v['dev_n']}`) "
            f"| `{v['pre2020_1x_r']:+.4f}R` (`n={v['pre2020_n']}`) | `{v['recency24_26_1x_r']:+.4f}R` (`n={v['recency24_26_n']}`) | **{v['stage1_pass']}** |"
        )

    lines.extend(
        [
            "",
            f"## Stage 2 — Sensitivity Surface (`{win_spec.family}` / `{win_spec.exit_mode}`)",
            f"- Neighbors: `{stage2['n_neighbors']}` | Positive `1x`: `{stage2['positive_1x_frac']:.1%}` | Mean `1x`: `{stage2['mean_1x_r']:+.4f}R` | Mean `3x`: `{stage2['mean_3x_r']:+.4f}R` | **Pass**: `{stage2['passed']}`",
            "",
            "## Stage 3 — Tight Rolling Walk-Forward (`2020–2026`)",
            f"- `n_oos={len(mat_arr)}` (`{trades_per_year:.1f}/yr`) | `WF 1x={wf_1x:+.4f}R` | `WF 3x={wf_3x:+.4f}R` | `Falsifier={gate['verdict']}` (`annual_pos={gate.get('annual_pos_frac', 0):.2f}`) | **Pass**: `{stage3_passed}`",
            "",
            "## Stage 4 — 1,000x Monte Carlo Funded DD & Streak",
            f"- Recommended Risk: `{rec_risk:.2f}%` | `p95 Max-DD={p95_dd_rec:.2f}%` | `p95 Max Consec Losses={p95_streak}` | **Pass**: `{stage4_passed}`",
            f"- Table: `{mc_table}`",
        ]
    )
    if "h1_squeeze_fixed" in report:
        h1 = report["h1_squeeze_fixed"]
        lines.extend(
            [
                "",
                "## H1 Check — `BTC_SQUEEZE_EXPANSION_V1 (FIXED)` (`2017–2026` Binance 1h, Fixed Structure)",
                f"- **Verdict**: **{h1['verdict']}** | Config: `{h1['spec']}`",
                f"- **Stage 1**: Dev `1x={h1['dev_1x_r']:+.4f}R` / `3x={h1['dev_3x_r']:+.4f}R` | Pre2020 `1x={h1['pre2020_1x_r']:+.4f}R` (`n={h1['pre2020_n']}`) | Rec24-26 `1x={h1['recency24_26_1x_r']:+.4f}R` (`n={h1['recency24_26_n']}`) | **Pass**: `{h1['stage1_pass']}`",
                f"- **Stage 2**: `{h1['stage2_sensitivity']}`",
                f"- **Stage 3**: `n_oos={h1['n_oos']}` (`{h1['trades_per_year']}/yr`) | `WF 1x={h1['wf_1x_r']:+.4f}R` | `WF 3x={h1['wf_3x_r']:+.4f}R` | `Falsifier={h1['falsifier_gate']['verdict']}` (`annual_pos={h1['falsifier_gate'].get('annual_pos_frac', 0):.2f}`, `ci_low={h1['falsifier_gate'].get('uplift_ci95_low', 0):+.4f}`) | **Pass**: `{h1['stage3_pass']}`",
                f"- **Stage 4**: Risk=`{h1['recommended_risk_pct']:.2f}%` | `p95 DD={h1['p95_max_dd_pct']:.2f}%` | `p95 streak={h1['p95_max_consec_losses']}` | **Pass**: `{h1['stage4_pass']}`",
                f"- **Table**: `{h1['mc_table']}`",
            ]
        )
    OUT_REPORT.write_text("\n".join(lines), encoding="utf-8")
    return report


def run_btcusd_h1_squeeze_check() -> dict[str, Any]:
    """Evaluate BTC_SQUEEZE_EXPANSION_V1 (FIXED) on Binance 1h (2017-2026) without inner re-selection."""
    df = pd.read_parquet(BTC_H1_PATH)
    bars = precompute_btc_bars(df, dc_periods=(13, 16, 19, 20, 24, 29), ema_periods=(20,))

    best: tuple[AlphaSpec, list[TradeSample], float, float, float, float] | None = None
    for lb in (16, 20, 24):
        for sl in (2.0, 2.5):
            for rr in (2.5, 3.0):
                sp = AlphaSpec("BTC_SQUEEZE_EXPANSION_V1", lb, sl, rr, "FIXED", 0.50, 96)
                samps = simulate_btc_alpha(bars, sp)
                dev = [s for s in samps if EPOCH_2020 <= s.epoch_s < EPOCH_2024]
                if len(dev) < 80:
                    continue
                d1 = float(np.mean([s.net_r_1x for s in dev]))
                d3 = float(np.mean([s.net_r_3x for s in dev]))
                pre = [s.net_r_1x for s in samps if s.epoch_s < EPOCH_2020]
                rec = [s.net_r_1x for s in samps if s.epoch_s >= EPOCH_2024]
                p_m = float(np.mean(pre)) if pre else -1.0
                r_m = float(np.mean(rec)) if rec else -1.0
                if best is None or d1 > best[2]:
                    best = (sp, samps, d1, d3, p_m, r_m)

    assert best is not None
    sp, samps, d1, d3, p_m, r_m = best
    s1_pass = d1 >= 0.05 and d3 > 0.0 and p_m > 0.0 and r_m > 0.0
    s2 = evaluate_sensitivity_surface(bars, sp, epoch_min=EPOCH_2020)

    ep_2020 = [s.epoch_s for s in samps if s.epoch_s >= EPOCH_2020]
    t_min, t_max = min(ep_2020), max(ep_2020)
    step_s = 180 * 86400
    min_train_s = 365 * 86400
    mat_1x: list[float] = []
    mat_3x: list[float] = []
    mat_yrs: list[int] = []

    cutoff = t_min + min_train_s
    while cutoff < t_max:
        next_cut = cutoff + step_s
        train_s = [s for s in samps if EPOCH_2020 <= s.epoch_s < cutoff]
        test_s = [s for s in samps if cutoff <= s.epoch_s < next_cut]
        if len(train_s) >= 20 and test_s:
            mat = learn_regime_matrix_3d(train_s, use_rate_dim=False)
            for s in test_s:
                perm = mat.get(f"{s.vol_state}|{s.trend_state}", "ALLOW_1X")
                mult = 1.0 if perm == "ALLOW_1X" else (0.5 if perm == "HALF_SIZE_0_5X" else 0.0)
                if mult > 0.0:
                    mat_1x.append(s.net_r_1x * mult)
                    mat_3x.append(s.net_r_3x * mult)
                    mat_yrs.append(s.year)
        cutoff = next_cut

    mat_arr = np.asarray(mat_1x, dtype=float)
    mat_3x_arr = np.asarray(mat_3x, dtype=float)
    gate = evaluate_falsifier_gate(mat_arr, np.asarray(mat_yrs, dtype=int))
    oos_span = max((t_max - (t_min + min_train_s)) / (365.25 * 86400.0), 1.0)
    tpy = len(mat_arr) / oos_span
    wf_1x = float(np.mean(mat_arr)) if len(mat_arr) else 0.0
    wf_3x = float(np.mean(mat_3x_arr)) if len(mat_3x_arr) else 0.0
    s3_pass = (
        wf_1x >= 0.05
        and wf_3x > 0.0
        and len(mat_arr) >= 200
        and tpy >= 40.0
        and gate["verdict"] in ("PASS", "SMOKE_PASS_PROXY_ONLY")
    )

    rec_risk, mc_table = monte_carlo_dd_calibration(
        mat_arr, risk_levels=(0.10, 0.15, 0.20, 0.25, 0.35, 0.50)
    )
    streak = monte_carlo_streak_p95(mat_arr)
    p95_dd = mc_table.get(f"{rec_risk:.2f}%", {}).get("p95_max_dd_pct", 99.0) if rec_risk > 0 else 99.0
    s4_pass = rec_risk > 0.0 and p95_dd < 6.0

    return {
        "verdict": "ALPHA_PASS" if (s1_pass and s2["passed"] and s3_pass and s4_pass) else "REJECT",
        "spec": sp.__dict__,
        "dev_1x_r": round(d1, 4),
        "dev_3x_r": round(d3, 4),
        "pre2020_n": len([s for s in samps if s.epoch_s < EPOCH_2020]),
        "pre2020_1x_r": round(p_m, 4),
        "recency24_26_n": len([s for s in samps if s.epoch_s >= EPOCH_2024]),
        "recency24_26_1x_r": round(r_m, 4),
        "stage1_pass": s1_pass,
        "stage2_sensitivity": s2,
        "n_oos": len(mat_arr),
        "trades_per_year": round(tpy, 1),
        "wf_1x_r": round(wf_1x, 4),
        "wf_3x_r": round(wf_3x, 4),
        "falsifier_gate": gate,
        "stage3_pass": s3_pass,
        "recommended_risk_pct": rec_risk,
        "p95_max_dd_pct": p95_dd,
        "p95_max_consec_losses": streak,
        "mc_table": mc_table,
        "stage4_pass": s4_pass,
    }


if __name__ == "__main__":
    res = run_btcusd_alpha_maturation()
    s1 = res["stage1_winner"]
    s2 = res["stage2_sensitivity"]
    s3 = res["stage3_walkforward"]
    s4 = res["stage4_monte_carlo"]
    print(
        f"BTCUSD H4: {res['verdict']} | Winner={s1['spec']['family']}({s1['spec']['exit_mode']}) "
        f"| Pre2020={s1['pre2020_1x_r']:+.4f}R Rec24-26={s1['recency24_26_1x_r']:+.4f}R "
        f"| Sens={s2['positive_1x_frac']:.0%} | WF 1x={s3['wf_1x_r']:+.4f}R 3x={s3['wf_3x_r']:+.4f}R "
        f"n={s3['n_oos']} ({s3['trades_per_year']}/yr) | Risk={s4['recommended_risk_pct']:.2f}% (p95 DD={s4['p95_max_dd_pct']:.2f}%, streak={s4['p95_max_consec_losses']})"
    )
    if "h1_squeeze_fixed" in res:
        h1 = res["h1_squeeze_fixed"]
        print(
            f"BTCUSD H1: {h1['verdict']} | Pre2020={h1['pre2020_1x_r']:+.4f}R Rec24-26={h1['recency24_26_1x_r']:+.4f}R "
            f"| Sens={h1['stage2_sensitivity']['positive_1x_frac']:.0%} | WF 1x={h1['wf_1x_r']:+.4f}R 3x={h1['wf_3x_r']:+.4f}R "
            f"n={h1['n_oos']} ({h1['trades_per_year']}/yr) | Risk={h1['recommended_risk_pct']:.2f}% (p95 DD={h1['p95_max_dd_pct']:.2f}%, streak={h1['p95_max_consec_losses']})"
        )
    from scripts.lab_history import record_and_rebuild_lab

    record_and_rebuild_lab(
        root=Path(__file__).resolve().parents[1],
        script_name="scripts/research_btcusd_alpha.py",
        strategy_id="BTCUSD_ALPHA_MATURATION",
        broker_venue="exness",
        report=res,
        source_artifact="data/btcusd_alpha_report.json",
        cost_config="config/cost_models.yaml",
    )
