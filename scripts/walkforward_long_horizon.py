# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportArgumentType=false
"""Long-Horizon (2016-2026) Regime-Stratified Rolling Walk-Forward & Kronos v2 Comparator.

Module: scripts.walkforward_long_horizon
Responsibility:
1. Evaluate each instrument using its tailored timeframe/cost/session character
   (XAUUSD H4 Swing The5ers $0.34; EURUSD H4 5-digit The5ers 0.5pip; NAS100 H1+M15 NY
   The5ers 0.85pt; BTCUSD H4 24/7 continuous).
2. Split Pre-2020 stress (no tuning) vs 2020-2026 Main Era vs 2024-2026 Recency Gate.
3. Break down expectancy by year, High/Low Vol, Trending/Sideways (ADX>=20), and
   Fed-ECB Rate Rising vs Flat/Cut.
4. Run sliding Rolling Walk-Forward with zero-lookahead RegimePermissionMatrix (< t -> >= t),
   parameter plateau selection, and head-to-head Kronos v2 ML vs Deterministic baseline.
5. Export calibrated (mu_bt, sigma_bt) & RegimePermissionMatrix to data/long_horizon_baselines.json
   and empirical report to docs/aeterna/LONG_HORIZON_WALKFORWARD_REPORT.md.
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
from engine.monitoring.decay_monitor import RegimePermission
from scripts.evaluate_3b_strategies import _compute_equity_stats, _rolling_ker
from scripts.falsifier_gate import evaluate_falsifier_gate

DATA_DIR = Path("data/historical")
RATES_CSV = Path("data/macro/eurusd/fed_ecb_policy_rates.csv")
BASELINES_JSON = Path("data/long_horizon_baselines.json")
REPORT_PATH = Path("docs/aeterna/LONG_HORIZON_WALKFORWARD_REPORT.md")


@dataclass(frozen=True)
class TradeSample:
    """Single chronological trade sample with causal regime tags and ML features."""

    year: int
    epoch_s: int
    vol_state: str
    trend_state: str
    rate_state: str
    net_r_1x: float
    net_r_3x: float
    features: tuple[float, ...]  # (adx_norm, ema_diff, atr_ratio, ker, hurst_proxy)


def _load_rate_regime_series() -> list[tuple[int, str]]:
    if not RATES_CSV.is_file():
        return []
    df = pd.read_csv(RATES_CSV)
    fed = df[df["central_bank"].str.upper() == "FED"].copy()
    fed["dt"] = pd.to_datetime(fed["effective_date_utc"], utc=True)
    fed["mid"] = 0.5 * (fed["lower_pct"].astype(float) + fed["upper_pct"].astype(float))
    fed = fed.sort_values("dt").reset_index(drop=True)
    out: list[tuple[int, str]] = []
    prev_mid: float | None = None
    for _, row in fed.iterrows():
        m = float(row["mid"])
        state = "RATE_RISING" if (prev_mid is not None and m > prev_mid) else "RATE_FLAT_CUT"
        out.append((int(row["dt"].timestamp()), state))
        prev_mid = m
    return out


def _rate_state_at(epoch_s: int, rate_events: list[tuple[int, str]]) -> str:
    state = "RATE_FLAT_CUT"
    for ts_s, st in rate_events:
        if ts_s <= epoch_s:
            state = st
        else:
            break
    return state


def _fit_logreg(X: np.ndarray, y: np.ndarray, l2: float = 5.0) -> tuple[np.ndarray, float]:
    """Pure-numpy L2 regularized logistic regression via Newton/GD steps."""
    if X.shape[0] < 20 or len(np.unique(y)) < 2:
        return np.zeros(X.shape[1], dtype=float), 0.0
    mu = np.mean(X, axis=0)
    sd = np.where(np.std(X, axis=0) > 1e-9, np.std(X, axis=0), 1.0)
    Xn = (X - mu) / sd
    w = np.zeros(X.shape[1], dtype=float)
    b = 0.0
    lr = 0.1
    n = float(X.shape[0])
    for _ in range(120):
        z = np.clip(Xn @ w + b, -15.0, 15.0)
        p = 1.0 / (1.0 + np.exp(-z))
        err = p - y
        gw = (Xn.T @ err) / n + (l2 / n) * w
        gb = float(np.mean(err))
        w -= lr * gw
        b -= lr * gb
    return w / sd, b - float(np.sum((w / sd) * mu))


def _generate_instrument_samples(
    instrument_id: str,
    df_raw: pd.DataFrame,
    *,
    cost_px: float,
    lookback_dc: int,
    sl_mult: float,
    rr_target: float,
    is_24_7: bool,
    rate_events: list[tuple[int, str]],
) -> list[TradeSample]:
    df = df_raw.copy()
    ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "ts"
    df["ts"] = pd.to_datetime(df[ts_col], utc=True)
    df = df.sort_values("ts").reset_index(drop=True)

    h = df["high"].astype(float)
    l = df["low"].astype(float)
    c = df["close"].astype(float)
    o = df["open"].astype(float)

    atr_s = calculate_atr(h, l, c, 14)
    atr_med_s = atr_s.rolling(200, min_periods=50).median()
    _, _, _, adx_s = calculate_adx(h, l, c, 14)
    ef_s = calculate_ema(c, 20)
    es_s = calculate_ema(c, 50)
    up_s, _, lo_s = calculate_donchian_channel(h, l, lookback_dc)

    atr_arr = atr_s.to_numpy(float)
    atr_med_arr = atr_med_s.to_numpy(float)
    adx_arr = adx_s.to_numpy(float)
    ef_arr = ef_s.to_numpy(float)
    es_arr = es_s.to_numpy(float)
    up_arr = up_s.to_numpy(float)
    lo_arr = lo_s.to_numpy(float)
    c_arr, h_arr, l_arr, o_arr = c.to_numpy(float), h.to_numpy(float), l.to_numpy(float), o.to_numpy(float)
    ker_arr = _rolling_ker(c_arr, 20)
    log_c = np.log(np.maximum(c_arr, 1e-12))
    epochs = df["ts"].dt.as_unit("s").astype("int64").to_numpy(np.int64)
    years = df["ts"].dt.year.to_numpy(int)

    samples: list[TradeSample] = []
    next_free = 0
    max_hold = 32
    start_i = max(lookback_dc, 130)

    for i in range(start_i, len(df) - max_hold - 1):
        if i < next_free:
            continue
        atr = float(atr_arr[i])
        adx = float(adx_arr[i])
        atr_m = float(atr_med_arr[i])
        if not math.isfinite(atr) or atr <= 0 or not math.isfinite(adx) or not math.isfinite(atr_m):
            continue

        sig = 0
        if np.isfinite(up_arr[i]) and c_arr[i] > up_arr[i]:
            sig = 1
        elif np.isfinite(lo_arr[i]) and c_arr[i] < lo_arr[i]:
            sig = -1
        if sig == 0:
            continue

        if is_24_7:
            hurst = _compute_hurst(np.diff(log_c[i - 128 : i + 1]))
            if hurst <= 0.52:
                continue
        else:
            hurst = 0.55

        entry = float(o_arr[i + 1])
        sl_d = sl_mult * atr
        tp_d = rr_target * sl_d
        c1 = cost_px / sl_d
        c3 = (3.0 * cost_px) / sl_d

        sl_px = entry - sig * sl_d
        tp_px = entry + sig * tp_d
        raw_r = 0.0
        exit_k = min(len(df) - 1, i + max_hold)
        hit = False
        for k in range(i + 1, min(len(df), i + 1 + max_hold)):
            if sig == 1:
                if l_arr[k] <= sl_px:
                    raw_r, exit_k, hit = -1.0, k + 1, True
                    break
                if h_arr[k] >= tp_px:
                    raw_r, exit_k, hit = rr_target, k + 1, True
                    break
            else:
                if h_arr[k] >= sl_px:
                    raw_r, exit_k, hit = -1.0, k + 1, True
                    break
                if l_arr[k] <= tp_px:
                    raw_r, exit_k, hit = rr_target, k + 1, True
                    break
        if not hit:
            raw_r = (sig * (c_arr[exit_k] - entry)) / sl_d
            exit_k = exit_k + 1

        vol_st = "HIGH_VOL" if atr >= atr_m else "LOW_VOL"
        trend_st = "TRENDING" if adx >= 20.0 else "SIDEWAYS"
        rate_st = _rate_state_at(int(epochs[i]), rate_events)
        ema_diff = sig * ((ef_arr[i] - es_arr[i]) / atr) if np.isfinite(es_arr[i]) else 0.0
        feats = (adx / 50.0, ema_diff, atr / max(atr_m, 1e-9), float(ker_arr[i]), hurst)
        samples.append(
            TradeSample(
                year=int(years[i]),
                epoch_s=int(epochs[i]),
                vol_state=vol_st,
                trend_state=trend_st,
                rate_state=rate_st,
                net_r_1x=raw_r - c1,
                net_r_3x=raw_r - c3,
                features=feats,
            )
        )
        next_free = exit_k
    return samples


def _learn_regime_matrix(train: list[TradeSample]) -> dict[str, RegimePermission]:
    buckets: dict[str, list[float]] = {}
    for s in train:
        k = f"{s.vol_state}|{s.trend_state}"
        buckets.setdefault(k, []).append(s.net_r_1x)
    out: dict[str, RegimePermission] = {}
    for k, vals in buckets.items():
        if len(vals) < 10:
            out[k] = "ALLOW_1X"
            continue
        m = float(np.mean(vals))
        if m < -0.10:
            out[k] = "BLOCK_0X"
        elif m < 0.0:
            out[k] = "HALF_SIZE_0_5X"
        else:
            out[k] = "ALLOW_1X"
    return out


def _evaluate_instrument(
    instrument_id: str,
    df: pd.DataFrame,
    *,
    cost_px: float,
    is_24_7: bool,
    rate_events: list[tuple[int, str]],
) -> dict[str, Any]:
    # Plateau grid: (lookback_dc, sl_mult, rr_target)
    grid = [(16, 2.0, 2.5), (20, 2.0, 2.5), (20, 2.5, 2.5), (24, 2.0, 2.5)]
    grid_samples: dict[tuple[int, float, float], list[TradeSample]] = {
        cfg: _generate_instrument_samples(
            instrument_id,
            df,
            cost_px=cost_px,
            lookback_dc=cfg[0],
            sl_mult=cfg[1],
            rr_target=cfg[2],
            is_24_7=is_24_7,
            rate_events=rate_events,
        )
        for cfg in grid
    }
    base_cfg = (20, 2.0, 2.5)
    base_samples = grid_samples[base_cfg]
    if not base_samples:
        return {"instrument_id": instrument_id, "n_total": 0}

    epochs_all = [s.epoch_s for s in base_samples]
    t_min, t_max = min(epochs_all), max(epochs_all)
    step_s = 180 * 86400  # 6-month sliding OOS step
    min_train_s = 365 * 86400

    det_oos_1x: list[float] = []
    det_oos_3x: list[float] = []
    det_oos_yrs: list[int] = []
    mat_oos_1x: list[float] = []
    kronos_ml_oos_1x: list[float] = []
    kronos_ml_oos_3x: list[float] = []
    latest_matrix: dict[str, RegimePermission] = {}

    cutoff = t_min + min_train_s
    while cutoff < t_max:
        next_cut = cutoff + step_s
        # Plateau selection on train < cutoff
        best_cfg = base_cfg
        best_score = -1e9
        for cfg, samps in grid_samples.items():
            tr = [s.net_r_1x for s in samps if s.epoch_s < cutoff]
            if len(tr) >= 15 and float(np.mean(tr)) > best_score:
                best_score = float(np.mean(tr))
                best_cfg = cfg

        chosen = grid_samples[best_cfg]
        train_samps = [s for s in chosen if s.epoch_s < cutoff]
        test_samps = [s for s in chosen if cutoff <= s.epoch_s < next_cut]
        if len(train_samps) >= 15 and test_samps:
            mat = _learn_regime_matrix(train_samps)
            latest_matrix = mat
            X_tr = np.asarray([s.features for s in train_samps], dtype=float)
            y_tr = np.asarray([1.0 if s.net_r_1x > 0.0 else 0.0 for s in train_samps], dtype=float)
            w_ml, b_ml = _fit_logreg(X_tr, y_tr)

            for s in test_samps:
                det_oos_1x.append(s.net_r_1x)
                det_oos_3x.append(s.net_r_3x)
                det_oos_yrs.append(s.year)
                perm = mat.get(f"{s.vol_state}|{s.trend_state}", "ALLOW_1X")
                mult = 1.0 if perm == "ALLOW_1X" else (0.5 if perm == "HALF_SIZE_0_5X" else 0.0)
                if mult > 0.0:
                    mat_oos_1x.append(s.net_r_1x * mult)
                prob = 1.0 / (1.0 + math.exp(-max(-15.0, min(15.0, float(np.dot(s.features, w_ml) + b_ml)))))
                if prob >= 0.5:
                    kronos_ml_oos_1x.append(s.net_r_1x)
                    kronos_ml_oos_3x.append(s.net_r_3x)
        cutoff = next_cut

    # Era & regime breakdowns on baseline samples
    era_stats: dict[str, dict[str, Any]] = {}
    for era_name, pred in (
        ("PRE_2020_STRESS", lambda s: s.year < 2020),
        ("MAIN_2020_2026", lambda s: s.year >= 2020),
        ("RECENCY_2024_2026", lambda s: s.year >= 2024),
    ):
        sub = [s.net_r_1x for s in base_samples if pred(s)]
        era_stats[era_name] = {
            "n": len(sub),
            "mean_r": float(np.mean(sub)) if sub else 0.0,
        }

    regime_stats: dict[str, dict[str, Any]] = {}
    for r_name, key_fn in (
        ("vol", lambda s: s.vol_state),
        ("trend", lambda s: s.trend_state),
        ("rate", lambda s: s.rate_state),
    ):
        grp: dict[str, list[float]] = {}
        for s in base_samples:
            grp.setdefault(key_fn(s), []).append(s.net_r_1x)
        regime_stats[r_name] = {
            k: {"n": len(v), "mean_r": float(np.mean(v))} for k, v in grp.items()
        }

    det_arr = np.asarray(det_oos_1x, dtype=float)
    det_3x = np.asarray(det_oos_3x, dtype=float)
    gate = evaluate_falsifier_gate(det_arr, np.asarray(det_oos_yrs, dtype=int))
    net_p, dd_p = _compute_equity_stats(det_arr)
    ml_arr = np.asarray(kronos_ml_oos_1x, dtype=float)
    mat_arr = np.asarray(mat_oos_1x, dtype=float)
    mu_bt = float(np.mean(det_arr)) if len(det_arr) else 0.0
    sd_bt = float(np.std(det_arr, ddof=1)) if len(det_arr) > 1 else 1.5

    return {
        "instrument_id": instrument_id,
        "start_year": min(years_set := sorted({s.year for s in base_samples})),
        "end_year": max(years_set),
        "n_total": len(base_samples),
        "wf_det_n": len(det_arr),
        "wf_det_1x": mu_bt,
        "wf_det_3x": float(np.mean(det_3x)) if len(det_3x) else 0.0,
        "wf_det_net_pct": net_p,
        "wf_det_dd_pct": dd_p,
        "wf_det_verdict": str(gate["verdict"]),
        "wf_matrix_n": len(mat_arr),
        "wf_matrix_1x": float(np.mean(mat_arr)) if len(mat_arr) else 0.0,
        "wf_kronos_ml_n": len(ml_arr),
        "wf_kronos_ml_1x": float(np.mean(ml_arr)) if len(ml_arr) else 0.0,
        "wf_kronos_ml_3x": float(np.mean(kronos_ml_oos_3x)) if kronos_ml_oos_3x else 0.0,
        "decay_baseline": {"mean_r": round(mu_bt, 4), "std_r": round(max(0.5, sd_bt), 4)},
        "regime_matrix": latest_matrix,
        "era_stats": era_stats,
        "regime_stats": regime_stats,
    }


def run_long_horizon_packet5() -> dict[str, Any]:
    rate_events = _load_rate_regime_series()
    xau_path = (
        DATA_DIR / "xauusdm_2015_2026_h4.parquet"
        if (DATA_DIR / "xauusdm_2015_2026_h4.parquet").exists()
        else DATA_DIR / "xauusdm_h4.parquet"
    )
    btc_path = (
        DATA_DIR / "btcusdt_binance_2017_2026_h4.parquet"
        if (DATA_DIR / "btcusdt_binance_2017_2026_h4.parquet").exists()
        else DATA_DIR / "btcusdm_h4.parquet"
    )
    specs = [
        ("XAUUSD", xau_path, 0.34, False),
        ("EURUSD", DATA_DIR / "eurusdm_h4.parquet", 0.00005, False),
        ("NAS100", DATA_DIR / "ustecm_h1.parquet", 0.85, False),
        ("BTCUSD", btc_path, 12.0, True),
    ]
    results: dict[str, Any] = {}
    for inst, path, cost_px, is_24_7 in specs:
        df = pd.read_parquet(path)
        results[inst] = _evaluate_instrument(
            inst, df, cost_px=cost_px, is_24_7=is_24_7, rate_events=rate_events
        )

    BASELINES_JSON.parent.mkdir(parents=True, exist_ok=True)
    BASELINES_JSON.write_text(
        json.dumps({"instruments": results}, indent=2), encoding="utf-8"
    )

    lines = [
        "# Long-Horizon (2016–2026) Regime-Stratified Rolling Walk-Forward & Kronos v2 Report",
        "",
        "> Auto-generated by `scripts/walkforward_long_horizon.py` (Task Packet #5). Honest data coverage: `XAUUSD` H4 `2015–2026` (MT5 `XAUUSDm`), `BTCUSD` 4h `2017–2026` (Binance `data.binance.vision` `BTCUSDT`), `EURUSD` H4 `2022–2026` (MT5 `EURUSDm`), `NAS100` H1 `2022–2026` (MT5 `USTECm`).",
        "",
        "## 1. Rolling Walk-Forward: Deterministic vs Regime Matrix vs Kronos v2 ML",
        "| Instrument | Years | WF Det `n` | Det `1x` R | Det `3x` R | Net % / DD % | Matrix `1x` R | Kronos ML `n` | Kronos ML `1x` R | Decay `(μ, σ)` |",
        "| :--- | :--- | ---: | ---: | ---: | :--- | ---: | ---: | ---: | :--- |",
    ]
    for inst, r in results.items():
        if r.get("n_total", 0) == 0:
            continue
        db = r["decay_baseline"]
        lines.append(
            f"| {inst} | {r['start_year']}–{r['end_year']} | {r['wf_det_n']} "
            f"| {r['wf_det_1x']:+.4f} | {r['wf_det_3x']:+.4f} "
            f"| {r['wf_det_net_pct']:+.2f}% / {r['wf_det_dd_pct']:.2f}% "
            f"| {r['wf_matrix_1x']:+.4f} | {r['wf_kronos_ml_n']} | {r['wf_kronos_ml_1x']:+.4f} "
            f"| `({db['mean_r']:+.3f}, {db['std_r']:.3f})` |"
        )

    lines.extend(["", "## 2. Era Split & Regime Breakdown per Instrument"])
    for inst, r in results.items():
        if r.get("n_total", 0) == 0:
            continue
        lines.append(f"### {inst}")
        eras = r["era_stats"]
        lines.append(
            f"- **Era Split**: Pre-2020 (`n={eras['PRE_2020_STRESS']['n']}`, `{eras['PRE_2020_STRESS']['mean_r']:+.4f}R`) | "
            f"Main 2020–2026 (`n={eras['MAIN_2020_2026']['n']}`, `{eras['MAIN_2020_2026']['mean_r']:+.4f}R`) | "
            f"Recency 2024–2026 (`n={eras['RECENCY_2024_2026']['n']}`, `{eras['RECENCY_2024_2026']['mean_r']:+.4f}R`)"
        )
        for dim, buckets in r["regime_stats"].items():
            b_str = ", ".join(f"`{k}`: n={v['n']} ({v['mean_r']:+.4f}R)" for k, v in buckets.items())
            lines.append(f"- **{dim.title()}**: {b_str}")
        lines.append(f"- **Latest Causal Regime Matrix**: `{r['regime_matrix']}`")
        lines.append("")

    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text("\n".join(lines), encoding="utf-8")
    return results


if __name__ == "__main__":
    out = run_long_horizon_packet5()
    for inst_id, row in out.items():
        print(
            f"{inst_id} ({row.get('start_year')}-{row.get('end_year')}): "
            f"WF_Det n={row.get('wf_det_n')} 1x={row.get('wf_det_1x', 0):+.4f} 3x={row.get('wf_det_3x', 0):+.4f} | "
            f"Matrix 1x={row.get('wf_matrix_1x', 0):+.4f} | "
            f"KronosML n={row.get('wf_kronos_ml_n')} 1x={row.get('wf_kronos_ml_1x', 0):+.4f}"
        )
