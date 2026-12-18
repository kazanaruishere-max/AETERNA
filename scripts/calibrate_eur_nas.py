# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportArgumentType=false
"""EURUSD & NAS100 2016-2026 Calibration: Alpha -> Sensitivity -> Walk-Forward -> Monte Carlo.

Task Packet #8 (TASK-M7-HISTDATA-EUR-NAS-08):
- Stage 0 parity must be verified in data/histdata_parity_report.json.
- Stage 1 evaluates 3 instrument-tailored fixed-structure hypotheses per asset on 2020-2023 Dev
  with locked PRE_2020_STRESS (2016-2019) and RECENCY_2024_2026 (2024-2026) holdouts.
- Stage 2 checks +/-20% parameter sensitivity surface (>= 80% positive 1x, > 0 mean 3x).
- Stage 3 runs rolling walk-forward on the winning fixed structure + RegimeMatrix + gated KronosML.
- Stage 4 runs 1,000x Monte Carlo DD (< 6.0%) & consecutive loss streak calibration.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from engine.analysis_engine.python.indicators import (
    calculate_adx,
    calculate_atr,
    calculate_donchian_channel,
    calculate_ema,
)
from scripts.calibrate_xau_btc import (
    EPOCH_2020,
    EPOCH_2024,
    _lookup_permission,
    eval_kronos_causal_gate,
    learn_regime_matrix_3d,
    monte_carlo_dd_calibration,
)
from scripts.evaluate_3b_strategies import _rolling_ker
from scripts.falsifier_gate import evaluate_falsifier_gate
from scripts.research_btcusd_alpha import monte_carlo_streak_p95
from scripts.walkforward_long_horizon import (
    RATES_CSV,
    TradeSample,
    _load_rate_regime_series,
    _rate_state_at,
)

ROOT = Path(__file__).resolve().parent.parent
HIST_DIR = ROOT / "data" / "historical"
PARITY_JSON = ROOT / "data" / "histdata_parity_report.json"
OUT_JSON = ROOT / "data" / "eur_nas_calibration_report.json"
OUT_REPORT = ROOT / "docs" / "aeterna" / "EURUSD_NAS100_ALPHA_REPORT.md"


@dataclass(frozen=True)
class EurNasSpec:
    """Single fixed-structure strategy spec for EURUSD or NAS100."""

    instrument_id: str
    family: str
    lookback: int
    sl_mult: float
    rr_target: float
    exit_mode: str  # FIXED | BE_TRAIL_1_5
    max_hold: int = 36


@dataclass(frozen=True)
class AssetBars:
    """Precomputed causal indicator arrays for fast zero-lookahead simulation."""

    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    atr: np.ndarray
    atr_med: np.ndarray
    adx: np.ndarray
    ema_slow: np.ndarray
    ker: np.ndarray
    epochs: np.ndarray
    years: np.ndarray
    hours: np.ndarray
    rate_states: list[str]
    donchian: dict[int, tuple[np.ndarray, np.ndarray]]
    emas: dict[int, np.ndarray]


def asset_trade_cost(instrument_id: str, entry_px: float) -> tuple[float, float]:
    """Return (cost_1x_px, cost_3x_px) with proportional floor for NAS100."""
    if instrument_id == "EURUSD":
        return 0.00005, 0.00015
    c1 = max(0.85, 0.00006 * entry_px)
    return c1, 3.0 * c1


def precompute_asset_bars(
    df_raw: pd.DataFrame,
    *,
    dc_periods: tuple[int, ...],
    ema_periods: tuple[int, ...],
    rate_events: list[tuple[int, str]],
) -> AssetBars:
    """Compute causal indicators once across all candidate parameterizations."""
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
    ema_slow_s = calculate_ema(c_s, 50)

    c_arr = c_s.to_numpy(float)
    epochs = df["ts"].dt.as_unit("s").astype("int64").to_numpy(np.int64)
    years = df["ts"].dt.year.to_numpy(int)
    hours = df["ts"].dt.hour.to_numpy(int)
    rate_states = [_rate_state_at(int(ep), rate_events) for ep in epochs]

    donchian: dict[int, tuple[np.ndarray, np.ndarray]] = {}
    for p in dc_periods:
        up_s, _, lo_s = calculate_donchian_channel(h_s, l_s, p)
        donchian[p] = (up_s.to_numpy(float), lo_s.to_numpy(float))

    emas: dict[int, np.ndarray] = {}
    for p in ema_periods:
        emas[p] = calculate_ema(c_s, p).to_numpy(float)

    return AssetBars(
        o=o_s.to_numpy(float),
        h=h_s.to_numpy(float),
        l=l_s.to_numpy(float),
        c=c_arr,
        atr=atr_s.to_numpy(float),
        atr_med=atr_med_s.to_numpy(float),
        adx=adx_s.to_numpy(float),
        ema_slow=ema_slow_s.to_numpy(float),
        ker=_rolling_ker(c_arr, 20),
        epochs=epochs,
        years=years,
        hours=hours,
        rate_states=rate_states,
        donchian=donchian,
        emas=emas,
    )


def simulate_asset_spec(bars: AssetBars, spec: EurNasSpec) -> list[TradeSample]:
    """Simulate chronological trades with zero-lookahead entry/exit and causal costs."""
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
        hr = int(bars.hours[i])
        fam = spec.family
        if fam == "EUR_DONCHIAN_TREND_V1":
            up, lo = bars.donchian[spec.lookback]
            if adx >= 20.0:
                if np.isfinite(up[i]) and bars.c[i] > up[i]:
                    sig = 1
                elif np.isfinite(lo[i]) and bars.c[i] < lo[i]:
                    sig = -1
        elif fam in ("EUR_EMA_PULLBACK_V1", "EUR_RATE_PULLBACK_V1"):
            if fam == "EUR_RATE_PULLBACK_V1" and bars.rate_states[i] == "RATE_RISING":
                continue
            ef_arr = bars.emas[spec.lookback]
            ef_v = float(ef_arr[i])
            if adx >= 18.0 and np.isfinite(ef_v):
                if ef_v > es:
                    touched = bars.l[i] <= ef_v + 0.25 * atr or bars.l[i - 1] <= float(ef_arr[i - 1]) + 0.25 * atr
                    if touched and bars.c[i] > bars.o[i] and bars.c[i] > ef_v:
                        sig = 1
                elif ef_v < es:
                    touched = bars.h[i] >= ef_v - 0.25 * atr or bars.h[i - 1] >= float(ef_arr[i - 1]) - 0.25 * atr
                    if touched and bars.c[i] < bars.o[i] and bars.c[i] < ef_v:
                        sig = -1
        elif fam == "NAS_H1_DONCHIAN_NY_V1":
            up, lo = bars.donchian[spec.lookback]
            if 13 <= hr <= 20 and adx >= 18.0:
                if np.isfinite(up[i]) and bars.c[i] > up[i]:
                    sig = 1
                elif np.isfinite(lo[i]) and bars.c[i] < lo[i]:
                    sig = -1
        elif fam == "NAS_H1_EMA_PULLBACK_NY_V1":
            ef_arr = bars.emas[spec.lookback]
            ef_v = float(ef_arr[i])
            if 8 <= hr <= 20 and adx >= 20.0 and np.isfinite(ef_v):
                if ef_v > es:
                    touched = bars.l[i] <= ef_v + 0.25 * atr or bars.l[i - 1] <= float(ef_arr[i - 1]) + 0.25 * atr
                    if touched and bars.c[i] > bars.o[i] and bars.c[i] > ef_v:
                        sig = 1
                elif ef_v < es:
                    touched = bars.h[i] >= ef_v - 0.25 * atr or bars.h[i - 1] >= float(ef_arr[i - 1]) - 0.25 * atr
                    if touched and bars.c[i] < bars.o[i] and bars.c[i] < ef_v:
                        sig = -1
        elif fam == "NAS_H1_NY_OPEN_EXPANSION_V1":
            up, lo = bars.donchian[spec.lookback]
            if 13 <= hr <= 16 and atr >= atr_m:
                if np.isfinite(up[i]) and bars.c[i] > up[i] and float(ema20[i]) > es:
                    sig = 1
                elif np.isfinite(lo[i]) and bars.c[i] < lo[i] and float(ema20[i]) < es:
                    sig = -1

        if sig == 0:
            continue

        entry = float(bars.o[i + 1])
        sl_d = spec.sl_mult * atr
        tp_d = spec.rr_target * sl_d
        c1_px, c3_px = asset_trade_cost(spec.instrument_id, entry)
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
        feats = (adx / 50.0, ema_diff, atr / max(atr_m, 1e-9), float(bars.ker[i]), 0.55)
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


def evaluate_asset_sensitivity(
    bars: AssetBars,
    base: EurNasSpec,
    *,
    epoch_min: int = EPOCH_2020,
) -> dict[str, Any]:
    """Perturb base lookback (+/-20%), sl (+/-0.25), rr (+/-0.5) and check >=80% positive 1x."""
    is_ema = "PULLBACK" in base.family
    lb_low = max(8, round(base.lookback * 0.8))
    lb_high = round(base.lookback * 1.2)
    sl_low = max(1.0, round(base.sl_mult - 0.25, 2))
    sl_high = round(base.sl_mult + 0.25, 2)
    rr_low = max(1.5, round(base.rr_target - 0.5, 2))
    rr_high = round(base.rr_target + 0.5, 2)

    neighbors: list[EurNasSpec] = []
    for lb in sorted({lb_low, base.lookback, lb_high}):
        if is_ema and lb not in bars.emas:
            continue
        if not is_ema and lb not in bars.donchian:
            continue
        for sl in (sl_low, base.sl_mult, sl_high):
            for rr in (rr_low, base.rr_target, rr_high):
                diffs = int(lb != base.lookback) + int(sl != base.sl_mult) + int(rr != base.rr_target)
                if diffs == 1:
                    neighbors.append(
                        EurNasSpec(
                            instrument_id=base.instrument_id,
                            family=base.family,
                            lookback=lb,
                            sl_mult=sl,
                            rr_target=rr,
                            exit_mode=base.exit_mode,
                            max_hold=base.max_hold,
                        )
                    )

    nb_1x: list[float] = []
    nb_3x: list[float] = []
    for nb in neighbors:
        samps = [s for s in simulate_asset_spec(bars, nb) if s.epoch_s >= epoch_min]
        if samps:
            nb_1x.append(float(np.mean([s.net_r_1x for s in samps])))
            nb_3x.append(float(np.mean([s.net_r_3x for s in samps])))

    pos_frac = sum(1 for v in nb_1x if v > 0.0) / max(len(nb_1x), 1)
    mean_3x = float(np.mean(nb_3x)) if nb_3x else -1.0
    return {
        "n_neighbors": len(nb_1x),
        "positive_1x_frac": round(pos_frac, 4),
        "mean_1x_r": round(float(np.mean(nb_1x)) if nb_1x else 0.0, 4),
        "mean_3x_r": round(mean_3x, 4),
        "passed": len(nb_1x) > 0 and pos_frac >= 0.80 and mean_3x > 0.0,
    }


def calibrate_single_asset(
    instrument_id: str,
    df: pd.DataFrame,
    families: tuple[str, ...],
    *,
    use_rate_dim: bool,
    rate_events: list[tuple[int, str]],
) -> dict[str, Any]:
    """Execute Stage 1-4 calibration for EURUSD or NAS100."""
    dc_periods = (13, 16, 19, 20, 24, 29)
    ema_periods = (13, 16, 19, 20, 24, 29)
    bars = precompute_asset_bars(df, dc_periods=dc_periods, ema_periods=ema_periods, rate_events=rate_events)

    stage1_table: dict[str, dict[str, Any]] = {}
    winners: list[tuple[EurNasSpec, list[TradeSample], float, float, float, float]] = []

    for fam in families:
        for em in ("FIXED", "BE_TRAIL_1_5"):
            best: tuple[EurNasSpec, list[TradeSample], float, float, float, float] | None = None
            for lb in (16, 20, 24):
                for sl in (1.75, 2.25):
                    for rr in (2.0, 2.5):
                        sp = EurNasSpec(instrument_id, fam, lb, sl, rr, em, 36)
                        samps = simulate_asset_spec(bars, sp)
                        dev = [s for s in samps if EPOCH_2020 <= s.epoch_s < EPOCH_2024]
                        if len(dev) < 40:
                            continue
                        d1 = float(np.mean([s.net_r_1x for s in dev]))
                        d3 = float(np.mean([s.net_r_3x for s in dev]))
                        pre = [s.net_r_1x for s in samps if s.epoch_s < EPOCH_2020]
                        rec = [s.net_r_1x for s in samps if s.epoch_s >= EPOCH_2024]
                        p_m = float(np.mean(pre)) if pre else -1.0
                        r_m = float(np.mean(rec)) if rec else -1.0
                        if best is None or d1 > best[2]:
                            best = (sp, samps, d1, d3, p_m, r_m)
            key = f"{fam}|{em}"
            if best is not None:
                sp, samps, d1, d3, p_m, r_m = best
                s1_ok = d1 >= 0.05 and d3 > 0.0 and p_m > 0.0 and r_m > 0.0
                stage1_table[key] = {
                    "spec": sp.__dict__,
                    "dev_n": len([s for s in samps if EPOCH_2020 <= s.epoch_s < EPOCH_2024]),
                    "dev_1x_r": round(d1, 4),
                    "dev_3x_r": round(d3, 4),
                    "pre2020_n": len([s for s in samps if s.epoch_s < EPOCH_2020]),
                    "pre2020_1x_r": round(p_m, 4),
                    "recency24_26_n": len([s for s in samps if s.epoch_s >= EPOCH_2024]),
                    "recency24_26_1x_r": round(r_m, 4),
                    "stage1_pass": s1_ok,
                }
                winners.append(best)

    winners.sort(
        key=lambda t: (t[2] >= 0.05 and t[3] > 0.0 and t[4] > 0.0 and t[5] > 0.0, t[2]),
        reverse=True,
    )
    win_spec, _win_samps, win_d1, win_d3, win_pre, win_rec = winners[0]
    stage1_passed = win_d1 >= 0.05 and win_d3 > 0.0 and win_pre > 0.0 and win_rec > 0.0

    # Stage 2: Sensitivity Surface (+/-20%)
    stage2 = evaluate_asset_sensitivity(bars, win_spec, epoch_min=EPOCH_2020)

    # Stage 3: Tight Rolling Walk-Forward (fixed family & exit, narrow 3x2 neighborhood)
    lb_choices = [16, 20, 24]
    sl_choices = [max(1.25, round(win_spec.sl_mult - 0.25, 2)), win_spec.sl_mult]
    wf_grid = [
        EurNasSpec(instrument_id, win_spec.family, lb, sl, win_spec.rr_target, win_spec.exit_mode, win_spec.max_hold)
        for lb in lb_choices
        for sl in sl_choices
    ]
    wf_map = {sp: simulate_asset_spec(bars, sp) for sp in wf_grid}
    ep_2020 = [s.epoch_s for s in wf_map[win_spec] if s.epoch_s >= EPOCH_2020]
    t_min, t_max = min(ep_2020), max(ep_2020)
    step_s = 180 * 86400
    min_train_s = 365 * 86400

    mat_1x: list[float] = []
    mat_3x: list[float] = []
    mat_yrs: list[int] = []
    ml_active = 0
    total_folds = 0
    latest_matrix: dict[str, str] = {}

    cutoff = t_min + min_train_s
    while cutoff < t_max:
        next_cut = cutoff + step_s
        best_sp = win_spec
        best_m = -1e9
        for sp, samps in wf_map.items():
            tr = [s.net_r_1x for s in samps if EPOCH_2020 <= s.epoch_s < cutoff]
            if len(tr) >= 15 and float(np.mean(tr)) > best_m:
                best_m = float(np.mean(tr))
                best_sp = sp
        chosen = wf_map[best_sp]
        train_s = [s for s in chosen if EPOCH_2020 <= s.epoch_s < cutoff]
        test_s = [s for s in chosen if cutoff <= s.epoch_s < next_cut]
        if len(train_s) >= 15 and test_s:
            total_folds += 1
            mat = learn_regime_matrix_3d(train_s, use_rate_dim=use_rate_dim)
            latest_matrix = dict(mat)
            ml_ok, _w_ml, _b_ml = eval_kronos_causal_gate(train_s)
            if ml_ok:
                ml_active += 1
            for s in test_s:
                perm = _lookup_permission(mat, s, use_rate_dim=use_rate_dim)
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
    stage3_passed = (
        wf_1x >= 0.05
        and wf_3x > 0.0
        and len(mat_arr) >= 200
        and tpy >= 40.0
        and gate["verdict"] in ("PASS", "SMOKE_PASS_PROXY_ONLY")
    )

    rec_risk, mc_table = monte_carlo_dd_calibration(
        mat_arr, risk_levels=(0.15, 0.25, 0.35, 0.50, 1.00)
    )
    streak = monte_carlo_streak_p95(mat_arr)
    p95_dd = mc_table.get(f"{rec_risk:.2f}%", {}).get("p95_max_dd_pct", 99.0) if rec_risk > 0 else 99.0
    stage4_passed = rec_risk > 0.0 and p95_dd < 6.0

    overall_pass = stage1_passed and stage2["passed"] and stage3_passed and stage4_passed

    return {
        "instrument_id": instrument_id,
        "verdict": "CALIBRATED_PASS" if overall_pass else "REJECT",
        "stage1_candidates": stage1_table,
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
            "trades_per_year": round(tpy, 1),
            "wf_1x_r": round(wf_1x, 4),
            "wf_3x_r": round(wf_3x, 4),
            "falsifier_gate": gate,
            "latest_regime_matrix": latest_matrix,
            "passed": stage3_passed,
        },
        "stage4_monte_carlo": {
            "recommended_risk_pct": rec_risk,
            "p95_max_dd_pct": p95_dd,
            "p95_max_consec_losses": streak,
            "table": mc_table,
            "passed": stage4_passed,
        },
        "decay_baseline": {
            "mu_bt": round(wf_1x, 4),
            "sigma_bt": round(float(np.std(mat_arr, ddof=1)) if len(mat_arr) > 1 else 1.35, 4),
        },
    }


def run_eur_nas_calibration() -> dict[str, Any]:
    """Run Task Packet #8 calibration for EURUSD and NAS100."""
    if not PARITY_JSON.is_file():
        raise RuntimeError("Missing data/histdata_parity_report.json — run fetch_histdata_eur_nas.py first")
    parity = json.loads(PARITY_JSON.read_text(encoding="utf-8"))
    for inst in ("EURUSD", "NAS100"):
        if not parity.get(inst, {}).get("parity_2023", {}).get("passed", False):
            raise RuntimeError(f"Stage 0 parity gate not passed for {inst}")

    rate_events = _load_rate_regime_series() if RATES_CSV.is_file() else []

    eur_df = pd.read_parquet(HIST_DIR / "eurusdm_2016_2026_h4.parquet")
    nas_df = pd.read_parquet(HIST_DIR / "ustecm_2016_2026_h1.parquet")

    results: dict[str, Any] = {
        "EURUSD": calibrate_single_asset(
            "EURUSD",
            eur_df,
            ("EUR_DONCHIAN_TREND_V1", "EUR_EMA_PULLBACK_V1", "EUR_RATE_PULLBACK_V1"),
            use_rate_dim=True,
            rate_events=rate_events,
        ),
        "NAS100": calibrate_single_asset(
            "NAS100",
            nas_df,
            ("NAS_H1_DONCHIAN_NY_V1", "NAS_H1_EMA_PULLBACK_NY_V1", "NAS_H1_NY_OPEN_EXPANSION_V1"),
            use_rate_dim=False,
            rate_events=rate_events,
        ),
    }

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(results, indent=2), encoding="utf-8")

    lines = [
        "# EURUSD & NAS100 Alpha Calibration Report (2016–2026 HistData + MT5)",
        "",
        "> Auto-generated by `scripts/calibrate_eur_nas.py` (Task Packet #8). Holdouts `Pre-2020` (`2016–2019`) & `Recency` (`2024–2026`) locked.",
        "",
        "## Stage 0 — 2023 MT5 Timezone & Price Parity",
        f"- **EURUSD**: `{parity['EURUSD']['parity_2023']}` (`{parity['EURUSD']['rows']}` H4 bars)",
        f"- **NAS100**: `{parity['NAS100']['parity_2023']}` (`{parity['NAS100']['rows']}` H1 bars)",
        "",
        "## Summary Verdict (Stage 1 → Stage 4)",
        "| Instrument | Verdict | Winner (`family, exit, lb, sl, rr`) | Pre-2020 | Recency 24–26 | Sens `1x` | WF `1x` / `3x` (`tpy`) | Funded Risk / p95 DD (Streak) |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | :--- | :--- |",
    ]
    for inst, r in results.items():
        s1 = r["stage1_winner"]
        sp = s1["spec"]
        s2 = r["stage2_sensitivity"]
        s3 = r["stage3_walkforward"]
        s4 = r["stage4_monte_carlo"]
        lines.append(
            f"| {inst} | **{r['verdict']}** | `{sp['family']}({sp['exit_mode']}) {sp['lookback']},{sp['sl_mult']},{sp['rr_target']}` "
            f"| `{s1['pre2020_1x_r']:+.4f}R` | `{s1['recency24_26_1x_r']:+.4f}R` | `{s2['positive_1x_frac']:.0%}` "
            f"| `{s3['wf_1x_r']:+.4f}R` / `{s3['wf_3x_r']:+.4f}R` (`{s3['trades_per_year']}/yr`, `n={s3['n_oos']}`) "
            f"| `{s4['recommended_risk_pct']:.2f}%` / `{s4['p95_max_dd_pct']:.2f}%` (`{s4['p95_max_consec_losses']}`) |"
        )

    for inst, r in results.items():
        lines.extend(["", f"## {inst} Stage 1 Candidates (`2020–2023` Dev)"])
        lines.append("| Hypothesis | Exit | Dev `1x` / `3x` | Pre-2020 | Recency 24–26 | Pass |")
        lines.append("| :--- | :--- | :--- | ---: | ---: | :--- |")
        for k, v in r["stage1_candidates"].items():
            fam, em = k.split("|")
            lines.append(
                f"| `{fam}` | `{em}` | `{v['dev_1x_r']:+.4f}R` / `{v['dev_3x_r']:+.4f}R` (`n={v['dev_n']}`) "
                f"| `{v['pre2020_1x_r']:+.4f}R` | `{v['recency24_26_1x_r']:+.4f}R` | **{v['stage1_pass']}** |"
            )

    OUT_REPORT.write_text("\n".join(lines), encoding="utf-8")
    return results


if __name__ == "__main__":
    out = run_eur_nas_calibration()
    for inst, r in out.items():
        s1 = r["stage1_winner"]
        s2 = r["stage2_sensitivity"]
        s3 = r["stage3_walkforward"]
        s4 = r["stage4_monte_carlo"]
        print(
            f"{inst}: {r['verdict']} | Winner={s1['spec']['family']}({s1['spec']['exit_mode']}) "
            f"| Pre2020={s1['pre2020_1x_r']:+.4f}R Rec24-26={s1['recency24_26_1x_r']:+.4f}R "
            f"| Sens={s2['positive_1x_frac']:.0%} | WF 1x={s3['wf_1x_r']:+.4f}R 3x={s3['wf_3x_r']:+.4f}R "
            f"n={s3['n_oos']} ({s3['trades_per_year']}/yr) | Risk={s4['recommended_risk_pct']:.2f}% (p95 DD={s4['p95_max_dd_pct']:.2f}%, streak={s4['p95_max_consec_losses']})"
        )
