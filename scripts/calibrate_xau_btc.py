# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportArgumentType=false
"""Instrument-tailored plateau, exit, RegimeMatrix, & funded DD calibration (XAUUSD & BTCUSD).

Task Packet #6 (TASK-M7-CALIBRATION-XAU-BTC-06):
- Strictly locked holdouts: PRE_2020_STRESS (< 2020) and RECENCY_2024_2026 (>= 2024) are never
  used for parameter selection.
- Neighborhood plateau scoring: disqualifies isolated peaks whose 1-step neighbors are negative
  or whose 3x stress expectancy <= 0.
- Evaluates Fixed SL/TP vs Breakeven+ATR Trailing exits and 3D/2D causal RegimePermissionMatrix.
- Gates KronosML causally (< cutoff internal validation n_pass >= 30 and > deterministic).
- Runs 1,000x Monte Carlo bootstrap to pick the highest funded risk_pct keeping p95 Max-DD < 6.0%.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime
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
from engine.monitoring.decay_monitor import RegimePermission
from scripts.evaluate_3b_strategies import _compute_equity_stats, _rolling_ker
from scripts.falsifier_gate import evaluate_falsifier_gate
from scripts.walkforward_long_horizon import (
    RATES_CSV,
    TradeSample,
    _fit_logreg,
    _load_rate_regime_series,
    _rate_state_at,
)

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data" / "historical"
OUT_JSON = ROOT / "data" / "calibrated_profiles_xau_btc.json"
OUT_REPORT = ROOT / "docs" / "aeterna" / "CALIBRATION_XAU_BTC_REPORT.md"

EPOCH_2020 = int(datetime(2020, 1, 1, tzinfo=UTC).timestamp())
EPOCH_2024 = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp())


@dataclass(frozen=True)
class CalibConfig:
    """Single calibration candidate configuration."""

    lookback_dc: int
    sl_mult: float
    rr_target: float
    exit_mode: str  # "FIXED" | "BE_TRAIL_1_5" | "BE_TRAIL_2_0"
    max_hold: int
    hurst_min: float = 0.0


@dataclass(frozen=True)
class PrecomputedBars:
    """Precomputed arrays for fast zero-lookahead simulation across configs."""

    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    atr: np.ndarray
    atr_med: np.ndarray
    adx: np.ndarray
    ef: np.ndarray
    es: np.ndarray
    ker: np.ndarray
    hurst: np.ndarray
    epochs: np.ndarray
    years: np.ndarray
    rate_states: list[str]
    donchian: dict[int, tuple[np.ndarray, np.ndarray]]


def precompute_bars(
    df_raw: pd.DataFrame,
    *,
    lookbacks: tuple[int, ...],
    is_24_7: bool,
    rate_events: list[tuple[int, str]],
) -> PrecomputedBars:
    """Compute indicators once so all grid configs share identical causal features."""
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
    _, _, _, adx_s = calculate_adx(h_s, l_s, c_s, 14)
    ef_s = calculate_ema(c_s, 20)
    es_s = calculate_ema(c_s, 50)

    c_arr = c_s.to_numpy(float)
    log_c = np.log(np.maximum(c_arr, 1e-12))
    hurst_arr = np.full(len(df), 0.55, dtype=float)
    if is_24_7:
        for i in range(130, len(df)):
            hurst_arr[i] = _compute_hurst(np.diff(log_c[i - 128 : i + 1]))

    epochs = df["ts"].dt.as_unit("s").astype("int64").to_numpy(np.int64)
    years = df["ts"].dt.year.to_numpy(int)
    rate_states = [_rate_state_at(int(ep), rate_events) for ep in epochs]

    donchian: dict[int, tuple[np.ndarray, np.ndarray]] = {}
    for lb in lookbacks:
        up_s, _, lo_s = calculate_donchian_channel(h_s, l_s, lb)
        donchian[lb] = (up_s.to_numpy(float), lo_s.to_numpy(float))

    return PrecomputedBars(
        o=o_s.to_numpy(float),
        h=h_s.to_numpy(float),
        l=l_s.to_numpy(float),
        c=c_arr,
        atr=atr_s.to_numpy(float),
        atr_med=atr_med_s.to_numpy(float),
        adx=adx_s.to_numpy(float),
        ef=ef_s.to_numpy(float),
        es=es_s.to_numpy(float),
        ker=_rolling_ker(c_arr, 20),
        hurst=hurst_arr,
        epochs=epochs,
        years=years,
        rate_states=rate_states,
        donchian=donchian,
    )


def simulate_config(
    bars: PrecomputedBars,
    cfg: CalibConfig,
    *,
    cost_px: float,
) -> list[TradeSample]:
    """Simulate chronological trades with zero-lookahead Fixed or BE+ATR Trailing exits."""
    up_arr, lo_arr = bars.donchian[cfg.lookback_dc]
    n_bars = len(bars.c)
    start_i = max(cfg.lookback_dc, 130)
    next_free = 0
    trail_mult = (
        1.5 if cfg.exit_mode == "BE_TRAIL_1_5" else (2.0 if cfg.exit_mode == "BE_TRAIL_2_0" else 0.0)
    )
    samples: list[TradeSample] = []

    for i in range(start_i, n_bars - cfg.max_hold - 1):
        if i < next_free:
            continue
        atr = float(bars.atr[i])
        adx = float(bars.adx[i])
        atr_m = float(bars.atr_med[i])
        if not math.isfinite(atr) or atr <= 0 or not math.isfinite(adx) or not math.isfinite(atr_m):
            continue

        sig = 0
        if np.isfinite(up_arr[i]) and bars.c[i] > up_arr[i]:
            sig = 1
        elif np.isfinite(lo_arr[i]) and bars.c[i] < lo_arr[i]:
            sig = -1
        if sig == 0:
            continue

        hurst = float(bars.hurst[i])
        if cfg.hurst_min > 0.0 and hurst <= cfg.hurst_min:
            continue

        entry = float(bars.o[i + 1])
        sl_d = cfg.sl_mult * atr
        tp_d = cfg.rr_target * sl_d
        c1 = cost_px / sl_d
        c3 = (3.0 * cost_px) / sl_d

        stop_px = entry - sig * sl_d
        tp_px = entry + sig * tp_d
        peak_px = entry
        raw_r = 0.0
        exit_k = min(n_bars - 1, i + cfg.max_hold)
        hit = False

        for k in range(i + 1, min(n_bars, i + 1 + cfg.max_hold)):
            hk = float(bars.h[k])
            lk = float(bars.l[k])
            # Conservative intra-bar order: check stop before target.
            if sig == 1:
                if lk <= stop_px:
                    raw_r = (stop_px - entry) / sl_d
                    exit_k, hit = k + 1, True
                    break
                if hk >= tp_px:
                    raw_r = cfg.rr_target
                    exit_k, hit = k + 1, True
                    break
                if trail_mult > 0.0:
                    peak_px = max(peak_px, hk)
                    if (peak_px - entry) >= sl_d and math.isfinite(bars.atr[k]):
                        cand_stop = max(entry, peak_px - trail_mult * float(bars.atr[k]))
                        stop_px = max(stop_px, cand_stop)
            else:
                if hk >= stop_px:
                    raw_r = (entry - stop_px) / sl_d
                    exit_k, hit = k + 1, True
                    break
                if lk <= tp_px:
                    raw_r = cfg.rr_target
                    exit_k, hit = k + 1, True
                    break
                if trail_mult > 0.0:
                    peak_px = min(peak_px, lk)
                    if (entry - peak_px) >= sl_d and math.isfinite(bars.atr[k]):
                        cand_stop = min(entry, peak_px + trail_mult * float(bars.atr[k]))
                        stop_px = min(stop_px, cand_stop)

        if not hit:
            raw_r = (sig * (float(bars.c[exit_k]) - entry)) / sl_d
            exit_k = exit_k + 1

        vol_st = "HIGH_VOL" if atr >= atr_m else "LOW_VOL"
        trend_st = "TRENDING" if adx >= 20.0 else "SIDEWAYS"
        ema_diff = sig * ((float(bars.ef[i]) - float(bars.es[i])) / atr) if np.isfinite(bars.es[i]) else 0.0
        feats = (adx / 50.0, ema_diff, atr / max(atr_m, 1e-9), float(bars.ker[i]), hurst)
        samples.append(
            TradeSample(
                year=int(bars.years[i]),
                epoch_s=int(bars.epochs[i]),
                vol_state=vol_st,
                trend_state=trend_st,
                rate_state=bars.rate_states[i],
                net_r_1x=raw_r - c1,
                net_r_3x=raw_r - c3,
                features=feats,
            )
        )
        next_free = exit_k
    return samples


def _one_step_neighbors(
    cfg: CalibConfig,
    axes: dict[str, tuple[Any, ...]],
) -> list[CalibConfig]:
    """Return all grid configs at Manhattan index distance == 1 on numeric plateau axes."""
    lb_ax = axes["lookback_dc"]
    sl_ax = axes["sl_mult"]
    rr_ax = axes["rr_target"]
    hu_ax = axes["hurst_min"]

    i_lb = lb_ax.index(cfg.lookback_dc)
    i_sl = sl_ax.index(cfg.sl_mult)
    i_rr = rr_ax.index(cfg.rr_target)
    i_hu = hu_ax.index(cfg.hurst_min)

    out: list[CalibConfig] = []
    for dl in (-1, 0, 1):
        for ds in (-1, 0, 1):
            for dr in (-1, 0, 1):
                for dh in (-1, 0, 1):
                    if abs(dl) + abs(ds) + abs(dr) + abs(dh) != 1:
                        continue
                    nl, ns, nr, nh = i_lb + dl, i_sl + ds, i_rr + dr, i_hu + dh
                    if 0 <= nl < len(lb_ax) and 0 <= ns < len(sl_ax) and 0 <= nr < len(rr_ax) and 0 <= nh < len(hu_ax):
                        out.append(
                            CalibConfig(
                                lookback_dc=lb_ax[nl],
                                sl_mult=sl_ax[ns],
                                rr_target=rr_ax[nr],
                                exit_mode=cfg.exit_mode,
                                max_hold=cfg.max_hold,
                                hurst_min=hu_ax[nh],
                            )
                        )
    return out


def select_plateau_config(
    candidates: dict[CalibConfig, list[TradeSample]],
    axes: dict[str, tuple[Any, ...]],
    *,
    epoch_start: int,
    epoch_end: int,
    min_samples: int = 20,
) -> tuple[CalibConfig, float, bool]:
    """Select best plateau config strictly within [epoch_start, epoch_end).

    Returns (chosen_cfg, plateau_score, strict_plateau_passed).
    """
    stats: dict[CalibConfig, tuple[int, float, float]] = {}
    for cfg, samps in candidates.items():
        sub = [s for s in samps if epoch_start <= s.epoch_s < epoch_end]
        if len(sub) >= min_samples:
            m1 = float(np.mean([s.net_r_1x for s in sub]))
            m3 = float(np.mean([s.net_r_3x for s in sub]))
            stats[cfg] = (len(sub), m1, m3)

    best_strict: tuple[CalibConfig, float] | None = None
    best_fallback: tuple[CalibConfig, float] | None = None

    for cfg, (_n, m1, m3) in stats.items():
        nbs = _one_step_neighbors(cfg, axes)
        nb_m1 = [stats[nb][1] for nb in nbs if nb in stats]
        if not nb_m1:
            continue
        p_score = 0.5 * m1 + 0.5 * float(np.mean(nb_m1))

        if m3 > 0.0 and m1 > 0.0 and all(v >= 0.0 for v in nb_m1) and (best_strict is None or p_score > best_strict[1]):
            best_strict = (cfg, p_score)
        if m3 > 0.0 and (best_fallback is None or p_score > best_fallback[1]):
            best_fallback = (cfg, p_score)

    if best_strict is not None:
        return best_strict[0], best_strict[1], True
    if best_fallback is not None:
        return best_fallback[0], best_fallback[1], False
    first_cfg = next(iter(candidates.keys()))
    return first_cfg, -1.0, False


def learn_regime_matrix_3d(
    train: list[TradeSample],
    *,
    use_rate_dim: bool,
    min_bucket: int = 15,
) -> dict[str, RegimePermission]:
    """Learn causal regime permissions (< cutoff) with 3D->2D fallback."""
    buckets_2d: dict[str, list[float]] = {}
    buckets_3d: dict[str, list[float]] = {}
    for s in train:
        k2 = f"{s.vol_state}|{s.trend_state}"
        buckets_2d.setdefault(k2, []).append(s.net_r_1x)
        if use_rate_dim:
            k3 = f"{k2}|{s.rate_state}"
            buckets_3d.setdefault(k3, []).append(s.net_r_1x)

    def _perm(vals: list[float]) -> RegimePermission:
        if len(vals) < min_bucket:
            return "ALLOW_1X"
        m = float(np.mean(vals))
        if m < -0.10:
            return "BLOCK_0X"
        if m < 0.0:
            return "HALF_SIZE_0_5X"
        return "ALLOW_1X"

    out: dict[str, RegimePermission] = {k: _perm(v) for k, v in buckets_2d.items()}
    if use_rate_dim:
        for k3, v3 in buckets_3d.items():
            if len(v3) >= min_bucket:
                out[k3] = _perm(v3)
            else:
                k2 = "|".join(k3.split("|")[:2])
                out[k3] = out.get(k2, "ALLOW_1X")
    return out


def _lookup_permission(
    matrix: dict[str, RegimePermission],
    sample: TradeSample,
    *,
    use_rate_dim: bool,
) -> RegimePermission:
    k2 = f"{sample.vol_state}|{sample.trend_state}"
    if use_rate_dim:
        k3 = f"{k2}|{sample.rate_state}"
        if k3 in matrix:
            return matrix[k3]
    return matrix.get(k2, "ALLOW_1X")


def eval_kronos_causal_gate(
    train_samps: list[TradeSample],
    *,
    min_pass: int = 30,
) -> tuple[bool, np.ndarray, float]:
    """Enable KronosML only if causal internal split (< cutoff) beats deterministic."""
    if len(train_samps) < 60:
        return False, np.zeros(5, dtype=float), 0.0
    split_idx = int(len(train_samps) * 0.6)
    fit_samps = train_samps[:split_idx]
    val_samps = train_samps[split_idx:]

    X_fit = np.asarray([s.features for s in fit_samps], dtype=float)
    y_fit = np.asarray([1.0 if s.net_r_1x > 0.0 else 0.0 for s in fit_samps], dtype=float)
    w_val, b_val = _fit_logreg(X_fit, y_fit)

    ml_val_r: list[float] = []
    for s in val_samps:
        z = max(-15.0, min(15.0, float(np.dot(s.features, w_val) + b_val)))
        prob = 1.0 / (1.0 + math.exp(-z))
        if prob >= 0.5:
            ml_val_r.append(s.net_r_1x)

    det_val_mean = float(np.mean([s.net_r_1x for s in val_samps]))
    ml_val_mean = float(np.mean(ml_val_r)) if ml_val_r else -1e9
    enabled = len(ml_val_r) >= min_pass and ml_val_mean > det_val_mean

    X_full = np.asarray([s.features for s in train_samps], dtype=float)
    y_full = np.asarray([1.0 if s.net_r_1x > 0.0 else 0.0 for s in train_samps], dtype=float)
    w_full, b_full = _fit_logreg(X_full, y_full)
    return enabled, w_full, b_full


def monte_carlo_dd_calibration(
    oos_returns_r: np.ndarray,
    *,
    risk_levels: tuple[float, ...] = (0.25, 0.35, 0.50, 1.00),
    n_boot: int = 1000,
    seed: int = 42,
    dd_limit_pct: float = 6.0,
) -> tuple[float, dict[str, dict[str, float]]]:
    """Bootstrap OOS returns 1,000x to find max risk_pct with p95 Max-DD < 6.0%."""
    if len(oos_returns_r) == 0:
        return 0.0, {}
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(oos_returns_r), size=(n_boot, len(oos_returns_r)))
    sampled = oos_returns_r[idx]  # (n_boot, n_trades)

    table: dict[str, dict[str, float]] = {}
    recommended = 0.0
    for r_pct in risk_levels:
        step_ret = sampled * (r_pct / 100.0)
        eq = np.cumprod(np.maximum(1.0 + step_ret, 1e-6), axis=1)
        eq = np.concatenate([np.ones((n_boot, 1)), eq], axis=1)
        peaks = np.maximum.accumulate(eq, axis=1)
        dd_pct = ((peaks - eq) / np.maximum(peaks, 1e-9)) * 100.0
        max_dds = np.max(dd_pct, axis=1)
        p95_dd = float(np.percentile(max_dds, 95))
        med_net = float((np.median(eq[:, -1]) - 1.0) * 100.0)
        table[f"{r_pct:.2f}%"] = {
            "p95_max_dd_pct": round(p95_dd, 2),
            "median_net_pct": round(med_net, 2),
        }
        if p95_dd < dd_limit_pct:
            recommended = r_pct
    return recommended, table


def calibrate_instrument(
    instrument_id: str,
    df: pd.DataFrame,
    *,
    cost_px: float,
    is_24_7: bool,
    axes: dict[str, tuple[Any, ...]],
    use_rate_dim: bool,
    rate_events: list[tuple[int, str]],
) -> dict[str, Any]:
    """Run full anti-overfitting calibration & holdout verification for one instrument."""
    bars = precompute_bars(
        df,
        lookbacks=axes["lookback_dc"],
        is_24_7=is_24_7,
        rate_events=rate_events,
    )

    all_cfgs: list[CalibConfig] = []
    for em in axes["exit_mode"]:
        for mh in axes["max_hold"]:
            for lb in axes["lookback_dc"]:
                for sl in axes["sl_mult"]:
                    for rr in axes["rr_target"]:
                        for hu in axes["hurst_min"]:
                            all_cfgs.append(
                                CalibConfig(
                                    lookback_dc=lb,
                                    sl_mult=sl,
                                    rr_target=rr,
                                    exit_mode=em,
                                    max_hold=mh,
                                    hurst_min=hu,
                                )
                            )

    candidates: dict[CalibConfig, list[TradeSample]] = {
        cfg: simulate_config(bars, cfg, cost_px=cost_px) for cfg in all_cfgs
    }

    # 1. Frozen Canonical Config selected ONLY from 2020-01-01 .. 2023-12-31
    frozen_cfg, frozen_plateau_score, frozen_strict = select_plateau_config(
        candidates,
        axes,
        epoch_start=EPOCH_2020,
        epoch_end=EPOCH_2024,
        min_samples=20,
    )
    frozen_samples = candidates[frozen_cfg]
    pre2020_r = [s.net_r_1x for s in frozen_samples if s.epoch_s < EPOCH_2020]
    recency_r = [s.net_r_1x for s in frozen_samples if s.epoch_s >= EPOCH_2024]

    # 2. Rolling Walk-Forward strictly on 2020..2026 (< cutoff -> [cutoff, next_cut))
    ep_2020_plus = [s.epoch_s for s in frozen_samples if s.epoch_s >= EPOCH_2020]
    t_min, t_max = min(ep_2020_plus), max(ep_2020_plus)
    step_s = 180 * 86400
    min_train_s = 365 * 86400

    det_1x: list[float] = []
    det_3x: list[float] = []
    det_yrs: list[int] = []
    mat_1x: list[float] = []
    mat_3x: list[float] = []
    mat_yrs: list[int] = []
    ml_gated_1x: list[float] = []
    strict_hits = 0
    total_folds = 0
    ml_active_folds = 0
    latest_matrix: dict[str, RegimePermission] = {}

    cutoff = t_min + min_train_s
    while cutoff < t_max:
        next_cut = cutoff + step_s
        fold_cfg, _sc, is_strict = select_plateau_config(
            candidates,
            axes,
            epoch_start=EPOCH_2020,
            epoch_end=cutoff,
            min_samples=15,
        )
        chosen = candidates[fold_cfg]
        train_samps = [s for s in chosen if EPOCH_2020 <= s.epoch_s < cutoff]
        test_samps = [s for s in chosen if cutoff <= s.epoch_s < next_cut]
        if len(train_samps) >= 15 and test_samps:
            total_folds += 1
            if is_strict:
                strict_hits += 1
            mat = learn_regime_matrix_3d(train_samps, use_rate_dim=use_rate_dim)
            latest_matrix = mat
            ml_ok, w_ml, b_ml = eval_kronos_causal_gate(train_samps)
            if ml_ok:
                ml_active_folds += 1

            for s in test_samps:
                det_1x.append(s.net_r_1x)
                det_3x.append(s.net_r_3x)
                det_yrs.append(s.year)
                perm = _lookup_permission(mat, s, use_rate_dim=use_rate_dim)
                mult = 1.0 if perm == "ALLOW_1X" else (0.5 if perm == "HALF_SIZE_0_5X" else 0.0)
                if mult > 0.0:
                    mat_1x.append(s.net_r_1x * mult)
                    mat_3x.append(s.net_r_3x * mult)
                    mat_yrs.append(s.year)
                if ml_ok:
                    z = max(-15.0, min(15.0, float(np.dot(s.features, w_ml) + b_ml)))
                    prob = 1.0 / (1.0 + math.exp(-z))
                    if prob >= 0.5 and mult > 0.0:
                        ml_gated_1x.append(s.net_r_1x * mult)
                elif mult > 0.0:
                    ml_gated_1x.append(s.net_r_1x * mult)
        cutoff = next_cut

    det_arr = np.asarray(det_1x, dtype=float)
    det_3x_arr = np.asarray(det_3x, dtype=float)
    mat_arr = np.asarray(mat_1x, dtype=float)
    mat_3x_arr = np.asarray(mat_3x, dtype=float)
    gate = evaluate_falsifier_gate(mat_arr, np.asarray(mat_yrs, dtype=int))
    net_p, dd_p = _compute_equity_stats(mat_arr, risk_pct=0.01)

    rec_risk, mc_table = monte_carlo_dd_calibration(mat_arr)

    wf_1x = float(np.mean(mat_arr)) if len(mat_arr) else 0.0
    wf_3x = float(np.mean(mat_3x_arr)) if len(mat_3x_arr) else 0.0
    pre_mean = float(np.mean(pre2020_r)) if pre2020_r else 0.0
    rec_mean = float(np.mean(recency_r)) if recency_r else 0.0
    p95_dd_rec = mc_table.get(f"{rec_risk:.2f}%", {}).get("p95_max_dd_pct", 99.0) if rec_risk > 0 else 99.0

    passed = (
        wf_1x >= 0.05
        and wf_3x > 0.0
        and pre_mean > 0.0
        and rec_mean > 0.0
        and len(mat_arr) >= 200
        and gate["verdict"] in ("PASS", "SMOKE_PASS_PROXY_ONLY")
        and rec_risk > 0.0
        and p95_dd_rec < 6.0
    )

    return {
        "instrument_id": instrument_id,
        "verdict": "CALIBRATED_PASS" if passed else "REJECT",
        "frozen_canonical_config": {
            "lookback_dc": frozen_cfg.lookback_dc,
            "sl_mult": frozen_cfg.sl_mult,
            "rr_target": frozen_cfg.rr_target,
            "exit_mode": frozen_cfg.exit_mode,
            "max_hold": frozen_cfg.max_hold,
            "hurst_min": frozen_cfg.hurst_min,
            "plateau_score_2020_2023": round(frozen_plateau_score, 4),
            "strict_plateau_passed": frozen_strict,
        },
        "holdouts": {
            "PRE_2020_STRESS": {"n": len(pre2020_r), "mean_r": round(pre_mean, 4)},
            "RECENCY_2024_2026": {"n": len(recency_r), "mean_r": round(rec_mean, 4)},
        },
        "walkforward_oos": {
            "total_folds": total_folds,
            "strict_plateau_folds": strict_hits,
            "ml_active_folds": ml_active_folds,
            "det_n": len(det_arr),
            "det_mean_1x": round(float(np.mean(det_arr)) if len(det_arr) else 0.0, 4),
            "det_mean_3x": round(float(np.mean(det_3x_arr)) if len(det_3x_arr) else 0.0, 4),
            "matrix_n": len(mat_arr),
            "matrix_mean_1x": round(wf_1x, 4),
            "matrix_mean_3x": round(wf_3x, 4),
            "ml_gated_n": len(ml_gated_1x),
            "ml_gated_1x": round(float(np.mean(ml_gated_1x)) if ml_gated_1x else 0.0, 4),
            "net_pct_1pct_risk": round(net_p, 2),
            "max_dd_1pct_risk": round(dd_p, 2),
            "falsifier_gate": gate,
        },
        "funded_risk_calibration": {
            "recommended_risk_pct": rec_risk,
            "p95_max_dd_at_recommended": p95_dd_rec,
            "monte_carlo_table": mc_table,
        },
        "decay_baseline": {
            "mu_bt": round(wf_1x, 4),
            "sigma_bt": round(float(np.std(mat_arr, ddof=1)) if len(mat_arr) > 1 else 1.35, 4),
        },
        "latest_regime_matrix": latest_matrix,
    }


def run_calibration() -> dict[str, Any]:
    """Execute Task Packet #6 calibration for XAUUSD and BTCUSD using SSOT cost models."""
    from engine.shared.cost_model import load_cost_model

    rate_events = _load_rate_regime_series() if RATES_CSV.is_file() else []
    specs = [
        {
            "instrument_id": "XAUUSD",
            "venue_symbol": "XAUUSDm",
            "path": DATA_DIR / "xauusdm_2015_2026_h4.parquet",
            "use_rate_dim": True,
            "axes": {
                "lookback_dc": (16, 20, 24),
                "sl_mult": (1.75, 2.0, 2.25),
                "rr_target": (2.0, 2.5, 3.0),
                "exit_mode": ("FIXED", "BE_TRAIL_1_5", "BE_TRAIL_2_0"),
                "max_hold": (24, 32, 48),
                "hurst_min": (0.0,),
            },
        },
        {
            "instrument_id": "BTCUSD",
            "venue_symbol": "BTCUSDm",
            "path": DATA_DIR / "btcusdt_binance_2017_2026_h4.parquet",
            "use_rate_dim": False,
            "axes": {
                "lookback_dc": (16, 20, 24, 28),
                "sl_mult": (2.0, 2.5, 3.0),
                "rr_target": (2.5, 3.0, 3.5),
                "exit_mode": ("FIXED", "BE_TRAIL_1_5", "BE_TRAIL_2_0"),
                "max_hold": (32, 48),
                "hurst_min": (0.50, 0.52, 0.54),
            },
        },
    ]

    results: dict[str, Any] = {}
    for sp in specs:
        model = load_cost_model(str(sp["venue_symbol"]))
        df = pd.read_parquet(sp["path"])
        med_px = float(pd.Series(pd.to_numeric(df["close"], errors="coerce")).median())
        derived_cost_px = med_px * (model.total_roundtrip_bps / 10_000.0)
        results[sp["instrument_id"]] = calibrate_instrument(
            sp["instrument_id"],
            df,
            cost_px=derived_cost_px,
            is_24_7=model.is_24_7,
            axes=sp["axes"],
            use_rate_dim=sp["use_rate_dim"],
            rate_events=rate_events,
        )

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(results, indent=2), encoding="utf-8")

    lines = [
        "# Calibration & Anti-Overfitting Report: XAUUSD (2015–2026) & BTCUSD (2017–2026)",
        "",
        "> Auto-generated by `scripts/calibrate_xau_btc.py` (Task Packet #6). `PRE_2020_STRESS` (`< 2020`) and `RECENCY_2024_2026` (`>= 2024`) are locked holdouts.",
        "",
        "## 1. Summary Verdict & Canonical Plateau Config",
        "| Instrument | Verdict | Canonical Config (`dc, sl, rr, exit, hold, hurst`) | Strict Plateau | Pre-2020 | Recency 24–26 | WF Matrix `1x` / `3x` | Funded Risk / p95 DD |",
        "| :--- | :--- | :--- | :--- | ---: | ---: | :--- | :--- |",
    ]
    for inst, r in results.items():
        c = r["frozen_canonical_config"]
        cfg_str = f"`{c['lookback_dc']}, {c['sl_mult']}, {c['rr_target']}, {c['exit_mode']}, {c['max_hold']}, {c['hurst_min']}`"
        pre = r["holdouts"]["PRE_2020_STRESS"]
        rec = r["holdouts"]["RECENCY_2024_2026"]
        wf = r["walkforward_oos"]
        fr = r["funded_risk_calibration"]
        lines.append(
            f"| {inst} | **{r['verdict']}** | {cfg_str} | {c['strict_plateau_passed']} "
            f"| `n={pre['n']}` `{pre['mean_r']:+.4f}R` | `n={rec['n']}` `{rec['mean_r']:+.4f}R` "
            f"| `{wf['matrix_mean_1x']:+.4f}R` / `{wf['matrix_mean_3x']:+.4f}R` (`n={wf['matrix_n']}`) "
            f"| `{fr['recommended_risk_pct']:.2f}%` / `{fr['p95_max_dd_at_recommended']:.2f}%` |"
        )

    lines.extend(["", "## 2. Monte Carlo 1,000x Funded DD Table & Causal Matrix"])
    for inst, r in results.items():
        wf = r["walkforward_oos"]
        fr = r["funded_risk_calibration"]
        lines.extend(
            [
                f"### {inst}",
                f"- **Folds**: `{wf['strict_plateau_folds']}/{wf['total_folds']}` strict plateau, KronosML active `{wf['ml_active_folds']}/{wf['total_folds']}` folds (`ml_gated_1x={wf['ml_gated_1x']:+.4f}R`, `n={wf['ml_gated_n']}`)",
                f"- **Falsifier Gate**: `{wf['falsifier_gate']['verdict']}` (annual_pos=`{wf['falsifier_gate'].get('annual_pos_frac', 0):.2f}`)",
                f"- **Decay Baseline**: `mu_bt={r['decay_baseline']['mu_bt']:+.4f}`, `sigma_bt={r['decay_baseline']['sigma_bt']:.4f}`",
                f"- **Monte Carlo DD**: `{fr['monte_carlo_table']}`",
                f"- **Latest Regime Matrix**: `{r['latest_regime_matrix']}`",
                "",
            ]
        )

    OUT_REPORT.write_text("\n".join(lines), encoding="utf-8")
    return results


if __name__ == "__main__":
    out = run_calibration()
    for inst, r in out.items():
        wf = r["walkforward_oos"]
        fr = r["funded_risk_calibration"]
        print(
            f"{inst}: {r['verdict']} | Matrix 1x={wf['matrix_mean_1x']:+.4f}R 3x={wf['matrix_mean_3x']:+.4f}R "
            f"n={wf['matrix_n']} | Pre2020={r['holdouts']['PRE_2020_STRESS']['mean_r']:+.4f}R "
            f"| Rec24-26={r['holdouts']['RECENCY_2024_2026']['mean_r']:+.4f}R "
            f"| Risk={fr['recommended_risk_pct']:.2f}% (p95 DD={fr['p95_max_dd_at_recommended']:.2f}%)"
        )
