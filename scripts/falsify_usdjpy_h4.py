# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false, reportAttributeAccessIssue=false, reportCallIssue=false, reportOperatorIssue=false
"""Pre-registered Falsification for USDJPYm H4 (max 2 archetypes, zero OOS sweep).

Candidates (from docs/aeterna/FX_STRATEGY_SHORTLIST.md):
  - Candidate A (ARCH-10): Causal-Smoothed MA Trend H4 (DEMA fast vs EMA slow, NO HP filter)
  - Candidate B (ARCH-06): Volatility-Scaled TSMOM H4/D1 Swap-Aware

Each candidate evaluates a fixed 2x2 matrix (no grid optimization on OOS):
  - Exit: FIXED vs BE_TRAIL_1_5
  - Direction: LONG_SHORT vs LONG_ONLY (reflecting Exness swap_long=0.0 vs swap_short=-0.8846 bps)

Reads ALL costs, swap rates, triple-swap day, and gate thresholds strictly from
``config/cost_models.yaml`` and ``config/validation_gates.yaml`` via ``engine.shared.cost_model``.
Writes ``data/usdjpy_h4_falsification.json``.
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from engine.analysis_engine.python.indicators import calculate_atr
from engine.shared.cost_model import (
    InstrumentCostModel,
    compute_symmetrical_cost_r,
    count_business_rollovers,
    load_cost_model,
    load_validation_gate,
)
from scripts.calibrate_xau_btc import EPOCH_2020, EPOCH_2024
from scripts.falsifier_gate import (
    annual_positive_fraction,
    bootstrap_uplift_ci95,
    evaluate_falsifier_gate,
)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "data" / "usdjpy_h4_falsification.json"
DEFAULT_COST_YAML = ROOT / "config" / "cost_models.yaml"
DEFAULT_GATES_YAML = ROOT / "config" / "validation_gates.yaml"
DEFAULT_PARQUET = ROOT / "data" / "historical" / "usdjpym_2016_2026_h4.parquet"


@dataclass(frozen=True)
class BarData:
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    atr: np.ndarray
    epochs: np.ndarray


def _r4(val: float | None) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return round(float(val), 4)


def _era(epoch_s: int) -> str:
    if epoch_s < EPOCH_2020:
        return "PRE_2020"
    if epoch_s < EPOCH_2024:
        return "DEV_2020_2023"
    return "RECENCY_2024_2026"


def _ema(arr: np.ndarray, span: int) -> np.ndarray:
    return pd.Series(arr).ewm(span=span, adjust=False).mean().to_numpy(dtype=float)


def _dema(arr: np.ndarray, span: int) -> np.ndarray:
    e1 = _ema(arr, span)
    e2 = _ema(e1, span)
    return 2.0 * e1 - e2


def _load_bars(path: Path) -> BarData:
    df = pd.read_parquet(path)
    ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "ts"
    ts = pd.to_datetime(df[ts_col], utc=True)
    df = (
        df.assign(_ts=ts)
        .sort_values("_ts")
        .drop_duplicates(subset=["_ts"])
        .reset_index(drop=True)
    )
    o = pd.to_numeric(df["open"], errors="coerce").to_numpy(dtype=float)
    h = pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype=float)
    l = pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype=float)
    c = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
    atr = calculate_atr(pd.Series(h), pd.Series(l), pd.Series(c), period=14).to_numpy(
        dtype=float
    )
    epochs = (
        (df["_ts"] - pd.Timestamp("1970-01-01", tz="UTC"))
        .dt.total_seconds()
        .to_numpy(dtype=np.int64)
    )
    return BarData(o=o, h=h, l=l, c=c, atr=atr, epochs=epochs)


def _build_arch10_signals(
    bars: BarData,
    *,
    fast: int = 20,
    slow: int = 60,
    long_only: bool = False,
) -> np.ndarray:
    """Candidate A (ARCH-10): Strictly causal DEMA(fast) x EMA(slow) crossover (NO HP filter)."""
    dema_f = _dema(bars.c, fast)
    ema_s = _ema(bars.c, slow)
    sig = np.zeros(len(bars.c), dtype=int)
    start = max(slow + 20, 140)
    for i in range(start, len(bars.c)):
        if dema_f[i] > ema_s[i] and dema_f[i - 1] <= ema_s[i - 1]:
            sig[i] = 1
        elif not long_only and dema_f[i] < ema_s[i] and dema_f[i - 1] >= ema_s[i - 1]:
            sig[i] = -1
    return sig


def _build_arch06_signals(
    bars: BarData,
    *,
    mom_lb: int = 120,
    z_thresh: float = 0.5,
    vol_pct_floor: float = 0.25,
    long_only: bool = False,
) -> np.ndarray:
    """Candidate B (ARCH-06): Causal volatility-scaled TSMOM (Kakushadze & Serur Sec. 10.4)."""
    log_c = np.log(np.maximum(bars.c, 1e-12))
    ret1 = np.diff(log_c, prepend=log_c[0])
    vol = (
        pd.Series(ret1)
        .rolling(mom_lb, min_periods=max(20, mom_lb // 2))
        .std()
        .to_numpy(dtype=float)
    )
    mom = np.full(len(bars.c), np.nan, dtype=float)
    mom[mom_lb:] = log_c[mom_lb:] - log_c[:-mom_lb]
    denom = vol * math.sqrt(float(mom_lb))
    z_mom = np.where(denom > 1e-12, mom / denom, np.nan)

    atr_pct = (
        pd.Series(bars.atr)
        .rolling(240, min_periods=60)
        .rank(pct=True)
        .to_numpy(dtype=float)
    )
    sig = np.zeros(len(bars.c), dtype=int)
    start = max(mom_lb + 20, 250)
    for i in range(start, len(bars.c)):
        if not (
            math.isfinite(z_mom[i])
            and math.isfinite(z_mom[i - 1])
            and math.isfinite(atr_pct[i])
        ):
            continue
        if atr_pct[i] < vol_pct_floor:
            continue
        if z_mom[i] > z_thresh and z_mom[i - 1] <= z_thresh:
            sig[i] = 1
        elif not long_only and z_mom[i] < -z_thresh and z_mom[i - 1] >= -z_thresh:
            sig[i] = -1
    return sig


def _simulate_signals(
    bars: BarData,
    signals: np.ndarray,
    *,
    sl_mult: float,
    rr_target: float,
    exit_mode: str,
    max_hold: int,
    model: InstrumentCostModel,
    min_epoch: int | None = None,
    max_epoch: int | None = None,
    random_sign_seed: int | None = None,
) -> list[dict[str, Any]]:
    n_bars = len(bars.c)
    next_free = 0
    trail_mult = 1.5 if exit_mode == "BE_TRAIL_1_5" else 0.0
    rng = (
        np.random.default_rng(random_sign_seed)
        if random_sign_seed is not None
        else None
    )
    trades: list[dict[str, Any]] = []
    for i in range(n_bars - max_hold - 1):
        if i < next_free:
            continue
        orig_sig = int(signals[i])
        if orig_sig == 0:
            continue
        entry_ep = int(bars.epochs[i + 1])
        if min_epoch is not None and entry_ep < min_epoch:
            continue
        if max_epoch is not None and entry_ep >= max_epoch:
            break
        atr_v = float(bars.atr[i])
        if not math.isfinite(atr_v) or atr_v <= 0.0:
            continue
        sig = int(rng.choice([-1, 1])) if rng is not None else orig_sig
        entry = float(bars.o[i + 1])
        sl_d = sl_mult * atr_v
        tp_d = rr_target * sl_d
        stop_px = entry - sig * sl_d
        tp_px = entry + sig * tp_d
        peak_px = entry
        raw_r = 0.0
        exit_k = min(n_bars - 1, i + max_hold)
        exit_reason = "MAX_HOLD"
        for k in range(i + 1, min(n_bars, i + 1 + max_hold)):
            hk, lk = float(bars.h[k]), float(bars.l[k])
            if sig == 1:
                if lk <= stop_px:
                    raw_r = (stop_px - entry) / sl_d
                    exit_k, exit_reason = k, "SL_OR_TRAIL"
                    break
                if hk >= tp_px:
                    raw_r = rr_target
                    exit_k, exit_reason = k, "TP"
                    break
                if trail_mult > 0.0:
                    peak_px = max(peak_px, hk)
                    if (peak_px - entry) >= sl_d and math.isfinite(bars.atr[k]):
                        stop_px = max(
                            stop_px,
                            max(entry, peak_px - trail_mult * float(bars.atr[k])),
                        )
            else:
                if hk >= stop_px:
                    raw_r = (entry - stop_px) / sl_d
                    exit_k, exit_reason = k, "SL_OR_TRAIL"
                    break
                if lk <= tp_px:
                    raw_r = rr_target
                    exit_k, exit_reason = k, "TP"
                    break
                if trail_mult > 0.0:
                    peak_px = min(peak_px, lk)
                    if (entry - peak_px) >= sl_d and math.isfinite(bars.atr[k]):
                        stop_px = min(
                            stop_px,
                            min(entry, peak_px + trail_mult * float(bars.atr[k])),
                        )
        if exit_reason == "MAX_HOLD":
            raw_r = (sig * (float(bars.c[exit_k]) - entry)) / sl_d

        exit_ep = int(bars.epochs[exit_k])
        c1_r, swap_r, tot1_r = compute_symmetrical_cost_r(
            entry_px=entry,
            sl_dist=sl_d,
            entry_epoch=entry_ep,
            exit_epoch=exit_ep,
            direction=sig,
            model=model,
            cost_mult=1.0,
        )
        c3_r, _, tot3_r = compute_symmetrical_cost_r(
            entry_px=entry,
            sl_dist=sl_d,
            entry_epoch=entry_ep,
            exit_epoch=exit_ep,
            direction=sig,
            model=model,
            cost_mult=3.0,
        )
        units = count_business_rollovers(
            entry_ep, exit_ep, model.triple_python_weekday, is_24_7=model.is_24_7
        )
        exit_dt = datetime.fromtimestamp(exit_ep, tz=UTC)
        trades.append(
            {
                "entry_epoch": entry_ep,
                "exit_epoch": exit_ep,
                "exit_date": exit_dt.date().isoformat(),
                "year": exit_dt.year,
                "era": _era(entry_ep),
                "side": "LONG" if sig == 1 else "SHORT",
                "exit_reason": exit_reason,
                "swap_units": units,
                "raw_r": float(raw_r),
                "spread_slip_1x_r": float(c1_r),
                "spread_slip_3x_r": float(c3_r),
                "swap_r": float(swap_r),
                "net_1x_noswap_r": float(raw_r - c1_r),
                "net_1x_swap_r": float(raw_r - tot1_r),
                "net_3x_swap_r": float(raw_r - tot3_r),
            }
        )
        next_free = exit_k + 1
    return trades


def _stats(vals: list[float]) -> dict[str, Any]:
    if not vals:
        return {"n": 0, "mean_r": None, "sum_r": 0.0, "pf": None, "win_rate_pct": None}
    wins = sum(v for v in vals if v > 0)
    losses = abs(sum(v for v in vals if v < 0))
    return {
        "n": len(vals),
        "mean_r": _r4(float(np.mean(vals))),
        "sum_r": round(float(sum(vals)), 3),
        "pf": round(wins / losses, 3) if losses > 0 else None,
        "win_rate_pct": round(sum(1 for v in vals if v > 0) / len(vals) * 100.0, 2),
    }


def _evaluate_variant(
    *,
    variant_id: str,
    candidate: str,
    exit_mode: str,
    direction_mode: str,
    trades: list[dict[str, Any]],
    control_trades: list[dict[str, Any]],
    span_years: float,
    oos_span_years: float,
    sleeve_gate: Any,
    anchor_daily: dict[str, np.ndarray],
    anchor_dates: list[date],
    dev_plateau_frac: float | None = None,
) -> dict[str, Any]:
    full_1x = np.asarray([t["net_1x_swap_r"] for t in trades], dtype=float)
    full_yrs = np.asarray([t["year"] for t in trades], dtype=int)
    oos_tr = [t for t in trades if t["era"] != "PRE_2020"]
    oos_1x = np.asarray([t["net_1x_swap_r"] for t in oos_tr], dtype=float)
    oos_3x = np.asarray([t["net_3x_swap_r"] for t in oos_tr], dtype=float)
    oos_yrs = np.asarray([t["year"] for t in oos_tr], dtype=int)
    ctrl_oos_1x = np.asarray(
        [t["net_1x_swap_r"] for t in control_trades if t["era"] != "PRE_2020"],
        dtype=float,
    )

    ci_lo, ci_hi = bootstrap_uplift_ci95(oos_1x, ctrl_oos_1x, n_boot=1000, seed=42)
    ann_oos = annual_positive_fraction(oos_1x, oos_yrs)
    oos_span = (
        max(0.1, (anchor_dates[-1] - anchor_dates[0]).days / 365.25)
        if anchor_dates
        else 0.1
    )
    sleeve_eval = evaluate_falsifier_gate(
        oos_1x,
        oos_yrs,
        ctrl_oos_1x,
        mode="PORTFOLIO_SLEEVE_GATE",
        net_3x_r=oos_3x,
        span_years=oos_span,
    )
    standalone_eval = evaluate_falsifier_gate(
        oos_1x,
        oos_yrs,
        ctrl_oos_1x,
        mode="STANDALONE_GATE",
        net_3x_r=oos_3x,
        span_years=oos_span,
    )

    by_era: dict[str, Any] = {}
    for era_name in ("PRE_2020", "DEV_2020_2023", "RECENCY_2024_2026"):
        sub = [t for t in trades if t["era"] == era_name]
        by_era[era_name] = {
            "noswap_1x": _stats([t["net_1x_noswap_r"] for t in sub]),
            "swap_1x": _stats([t["net_1x_swap_r"] for t in sub]),
            "swap_3x": _stats([t["net_3x_swap_r"] for t in sub]),
            "mean_swap_r": _r4(float(np.mean([t["swap_r"] for t in sub])))
            if sub
            else None,
        }

    # Realized daily strategy return correlation vs 3-sleeve anchors (OOS 2020-2026)
    day_idx = {d.isoformat(): i for i, d in enumerate(anchor_dates)}
    jpy_daily = np.zeros(len(anchor_dates), dtype=float)
    for t in oos_tr:
        idx = day_idx.get(t["exit_date"])
        if idx is not None:
            jpy_daily[idx] += t["net_1x_swap_r"]
    corrs: dict[str, float] = {}
    for aname, arr in anchor_daily.items():
        if np.std(jpy_daily) > 1e-12 and np.std(arr) > 1e-12:
            corrs[aname] = round(float(np.corrcoef(jpy_daily, arr)[0, 1]), 4)
        else:
            corrs[aname] = 0.0
    max_abs_corr = max((abs(v) for v in corrs.values()), default=0.0)

    # Full composite sleeve verdict (gate + 3x positive + trades/yr + corr < 0.35)
    oos_tpy = len(oos_tr) / max(oos_span_years, 0.1)
    oos_mean_1x = float(np.mean(oos_1x)) if len(oos_1x) else 0.0
    oos_mean_3x = float(np.mean(oos_3x)) if len(oos_3x) else 0.0
    reasons: list[str] = []
    if len(oos_tr) < sleeve_gate.min_trades:
        reasons.append(f"LOW_TRADES(n_oos={len(oos_tr)}<{sleeve_gate.min_trades})")
    if oos_tpy < sleeve_gate.min_trades_per_year:
        reasons.append(
            f"LOW_FREQUENCY({oos_tpy:.1f}/yr<{sleeve_gate.min_trades_per_year})"
        )
    if oos_mean_1x <= sleeve_gate.min_mean_r:
        noswap_m = (
            float(np.mean([t["net_1x_noswap_r"] for t in oos_tr])) if oos_tr else 0.0
        )
        if noswap_m > sleeve_gate.min_mean_r:
            reasons.append(
                f"SWAP_DRAG(noswap={noswap_m:.4f}R->swap={oos_mean_1x:.4f}R)"
            )
        else:
            reasons.append(
                f"ENTRY_NO_EDGE(mean_1x={oos_mean_1x:.4f}R<={sleeve_gate.min_mean_r})"
            )
    if sleeve_gate.require_3x_positive and oos_mean_3x <= 0.0:
        reasons.append(f"COST_3X_NON_POSITIVE({oos_mean_3x:.4f}R)")
    if ann_oos < sleeve_gate.min_annual_pos_frac:
        reasons.append(
            f"LOW_ANN_STABILITY({ann_oos:.2f}<{sleeve_gate.min_annual_pos_frac})"
        )
    if max_abs_corr >= sleeve_gate.max_daily_corr:
        reasons.append(
            f"CORR_BREACH(max_abs_corr={max_abs_corr:.4f}>={sleeve_gate.max_daily_corr})"
        )
    rec_mean = by_era["RECENCY_2024_2026"]["swap_1x"]["mean_r"]
    dev_mean = by_era["DEV_2020_2023"]["swap_1x"]["mean_r"]
    era_note = "OK"
    if dev_mean is not None and rec_mean is not None and dev_mean > 0 and rec_mean <= 0:
        era_note = f"RECENCY_NEGATIVE(DEV={dev_mean:.4f}R,REC={rec_mean:.4f}R)"

    passed_sleeve = len(reasons) == 0
    return {
        "variant_id": variant_id,
        "candidate": candidate,
        "exit_mode": exit_mode,
        "direction_mode": direction_mode,
        "full_2016_2026": {
            "n_trades": len(trades),
            "trades_per_week": round(len(trades) / max(span_years * 52.0, 1.0), 2),
            "before_swap_1x": _stats([t["net_1x_noswap_r"] for t in trades]),
            "after_swap_1x": _stats([t["net_1x_swap_r"] for t in trades]),
            "after_swap_3x": _stats([t["net_3x_swap_r"] for t in trades]),
            "mean_swap_r": _r4(float(np.mean([t["swap_r"] for t in trades])))
            if trades
            else None,
            "total_swap_units": int(sum(t["swap_units"] for t in trades)),
            "ann_pos_frac": round(annual_positive_fraction(full_1x, full_yrs), 3),
        },
        "oos_2020_2026": {
            "n_trades": len(oos_tr),
            "trades_per_year": round(oos_tpy, 1),
            "trades_per_week": round(len(oos_tr) / max(oos_span_years * 52.0, 1.0), 2),
            "before_swap_1x": _stats([t["net_1x_noswap_r"] for t in oos_tr]),
            "after_swap_1x": _stats([t["net_1x_swap_r"] for t in oos_tr]),
            "after_swap_3x": _stats([t["net_3x_swap_r"] for t in oos_tr]),
            "mean_swap_r": _r4(float(np.mean([t["swap_r"] for t in oos_tr])))
            if oos_tr
            else None,
            "ann_pos_frac": round(ann_oos, 3),
            "uplift_vs_random_sign_ci95_low": _r4(ci_lo),
            "uplift_vs_random_sign_ci95_high": _r4(ci_hi),
            "random_sign_ctrl_mean_1x_r": _r4(float(np.mean(ctrl_oos_1x)))
            if len(ctrl_oos_1x)
            else None,
            "sleeve_gate_verdict": sleeve_eval["verdict"],
            "standalone_gate_verdict": standalone_eval["verdict"],
        },
        "by_era": by_era,
        "era_note": era_note,
        "dev_plateau_positive_frac": dev_plateau_frac,
        "strategy_corr_vs_3sleeve": corrs,
        "max_abs_corr_vs_3sleeve": round(max_abs_corr, 4),
        "composite_sleeve_pass": passed_sleeve,
        "failure_reasons": reasons,
    }


def _load_3sleeve_anchor_daily(root: Path) -> tuple[list[date], dict[str, np.ndarray]]:
    """Load exact daily strategy R series for XAU/NAS/BTC from shared simulator."""
    from scripts.calibrate_eur_nas import precompute_asset_bars
    from scripts.calibrate_xau_btc import precompute_bars
    from scripts.research_btcusd_alpha import precompute_btc_bars
    from scripts.simulate_3sleeve_portfolio import _simulate_sleeve
    from scripts.walkforward_long_horizon import RATES_CSV, _load_rate_regime_series

    cost_yaml = root / DEFAULT_COST_YAML
    rate_events = (
        _load_rate_regime_series()
        if (root / RATES_CSV).exists() or RATES_CSV.exists()
        else []
    )
    xau_m = load_cost_model("XAUUSDm", config_path=cost_yaml)
    nas_m = load_cost_model("USTECm", config_path=cost_yaml)
    btc_m = load_cost_model("BTCUSDm", config_path=cost_yaml)

    xb = precompute_bars(
        pd.read_parquet(root / "data/historical/xauusdm_2015_2026_h4.parquet"),
        lookbacks=(16,),
        is_24_7=xau_m.is_24_7,
        rate_events=rate_events,
    )
    nb = precompute_asset_bars(
        pd.read_parquet(root / "data/historical/ustecm_2016_2026_h1.parquet"),
        dc_periods=(20,),
        ema_periods=(20,),
        rate_events=rate_events,
    )
    bb = precompute_btc_bars(
        pd.read_parquet(root / "data/historical/btcusdt_binance_2017_2026_h4.parquet"),
        dc_periods=(16,),
        ema_periods=(20,),
    )

    shared_end = min(int(xb.epochs[-1]), int(nb.epochs[-1]), int(bb.epochs[-1]))
    d0 = datetime.fromtimestamp(EPOCH_2020, tz=UTC).date()
    d1 = datetime.fromtimestamp(shared_end, tz=UTC).date()
    dates = [d0 + timedelta(days=k) for k in range((d1 - d0).days + 1)]
    didx = {d: i for i, d in enumerate(dates)}

    x_up, x_lo = xb.donchian[16]
    xs = np.zeros(len(xb.c), dtype=int)
    for i in range(140, len(xb.c)):
        if np.isfinite(x_up[i]) and xb.c[i] > x_up[i]:
            xs[i] = 1
        elif np.isfinite(x_lo[i]) and xb.c[i] < x_lo[i]:
            xs[i] = -1
    xt = _simulate_sleeve(
        sleeve_name="XAUUSDm",
        o=xb.o,
        h=xb.h,
        l=xb.l,
        c=xb.c,
        atr=xb.atr,
        epochs=xb.epochs,
        signals=xs,
        sl_mult=2.25,
        rr_target=3.0,
        exit_mode="BE_TRAIL_1_5",
        max_hold=48,
        model=xau_m,
        bar_seconds=14400,
        min_entry_epoch=EPOCH_2020,
        max_epoch=shared_end,
    )

    n_up, n_lo = nb.donchian[20]
    ns = np.zeros(len(nb.c), dtype=int)
    for i in range(140, len(nb.c)):
        if (
            13 <= int(nb.hours[i]) <= 20
            and math.isfinite(nb.adx[i])
            and float(nb.adx[i]) >= 18.0
        ):
            if np.isfinite(n_up[i]) and nb.c[i] > n_up[i]:
                ns[i] = 1
            elif np.isfinite(n_lo[i]) and nb.c[i] < n_lo[i]:
                ns[i] = -1
    nt = _simulate_sleeve(
        sleeve_name="USTECm",
        o=nb.o,
        h=nb.h,
        l=nb.l,
        c=nb.c,
        atr=nb.atr,
        epochs=nb.epochs,
        signals=ns,
        sl_mult=2.25,
        rr_target=2.5,
        exit_mode="BE_TRAIL_1_5",
        max_hold=36,
        model=nas_m,
        hard_intraday_flat=True,
        bar_seconds=3600,
        min_entry_epoch=EPOCH_2020,
        max_epoch=shared_end,
    )

    b_up, b_lo = bb.donchian[16]
    b_e20 = bb.emas[20]
    bs = np.zeros(len(bb.c), dtype=int)
    for i in range(140, len(bb.c)):
        if float(bb.hurst[i]) > 0.50 and bool(
            np.nanmin(bb.atr_pct_rank[i - 6 : i + 1]) <= 0.35
        ):
            if (
                np.isfinite(b_up[i])
                and bb.c[i] > b_up[i]
                and float(b_e20[i]) > float(bb.ema_slow[i])
            ):
                bs[i] = 1
            elif (
                np.isfinite(b_lo[i])
                and bb.c[i] < b_lo[i]
                and float(b_e20[i]) < float(bb.ema_slow[i])
            ):
                bs[i] = -1
    bt = _simulate_sleeve(
        sleeve_name="BTCUSDm",
        o=bb.o,
        h=bb.h,
        l=bb.l,
        c=bb.c,
        atr=bb.atr,
        epochs=bb.epochs,
        signals=bs,
        sl_mult=2.0,
        rr_target=3.0,
        exit_mode="FIXED",
        max_hold=36,
        model=btc_m,
        bar_seconds=14400,
        min_entry_epoch=EPOCH_2020,
        max_epoch=shared_end,
    )

    out: dict[str, np.ndarray] = {}
    for name, trs in (("XAUUSDm", xt), ("USTECm", nt), ("BTCUSDm", bt)):
        arr = np.zeros(len(dates), dtype=float)
        for t in trs:
            idx = didx.get(t.exit_date)
            if idx is not None:
                arr[idx] += t.net_1x_swap_r
        out[name] = arr
    return dates, out


def _dev_plateau_arch10(
    bars: BarData, model: InstrumentCostModel, exit_mode: str, long_only: bool
) -> float:
    pos = 0
    total = 0
    for fast in (12, 16, 20, 24, 28):
        for slow in (40, 50, 60, 75, 90):
            sig = _build_arch10_signals(bars, fast=fast, slow=slow, long_only=long_only)
            trs = _simulate_signals(
                bars,
                sig,
                sl_mult=2.0,
                rr_target=2.5,
                exit_mode=exit_mode,
                max_hold=42,
                model=model,
                min_epoch=EPOCH_2020,
                max_epoch=EPOCH_2024,
            )
            total += 1
            if trs and float(np.mean([t["net_1x_swap_r"] for t in trs])) > 0.0:
                pos += 1
    return round(pos / max(total, 1), 3)


def _dev_plateau_arch06(
    bars: BarData, model: InstrumentCostModel, exit_mode: str, long_only: bool
) -> float:
    pos = 0
    total = 0
    for mom_lb in (60, 90, 120, 150, 180):
        sig = _build_arch06_signals(
            bars, mom_lb=mom_lb, z_thresh=0.5, vol_pct_floor=0.25, long_only=long_only
        )
        for sl_m in (1.75, 2.0, 2.5, 3.0, 3.5):
            trs = _simulate_signals(
                bars,
                sig,
                sl_mult=sl_m,
                rr_target=3.0,
                exit_mode=exit_mode,
                max_hold=48,
                model=model,
                min_epoch=EPOCH_2020,
                max_epoch=EPOCH_2024,
            )
            total += 1
            if trs and float(np.mean([t["net_1x_swap_r"] for t in trs])) > 0.0:
                pos += 1
    return round(pos / max(total, 1), 3)


def run_falsification(root: Path = ROOT) -> dict[str, Any]:
    cost_yaml = root / DEFAULT_COST_YAML
    gates_yaml = root / DEFAULT_GATES_YAML
    model = load_cost_model("USDJPYm", config_path=cost_yaml)
    sleeve_gate = load_validation_gate("PORTFOLIO_SLEEVE_GATE", config_path=gates_yaml)
    bars = _load_bars(root / "data/historical/usdjpym_2016_2026_h4.parquet")

    span_years = max(
        0.1, (int(bars.epochs[-1]) - int(bars.epochs[0])) / (365.25 * 86400.0)
    )
    oos_span_years = max(0.1, (int(bars.epochs[-1]) - EPOCH_2020) / (365.25 * 86400.0))
    anchor_dates, anchor_daily = _load_3sleeve_anchor_daily(root)

    variants: list[dict[str, Any]] = []
    # Candidate A: ARCH-10 (Causal DEMA20 x EMA60, SL=2.0, RR=2.5, MH=42)
    for dir_mode, lo in (("LONG_SHORT", False), ("LONG_ONLY", True)):
        sig = _build_arch10_signals(bars, fast=20, slow=60, long_only=lo)
        for ex in ("FIXED", "BE_TRAIL_1_5"):
            tr = _simulate_signals(
                bars,
                sig,
                sl_mult=2.0,
                rr_target=2.5,
                exit_mode=ex,
                max_hold=42,
                model=model,
            )
            ctrl = _simulate_signals(
                bars,
                sig,
                sl_mult=2.0,
                rr_target=2.5,
                exit_mode=ex,
                max_hold=42,
                model=model,
                random_sign_seed=42,
            )
            plat = _dev_plateau_arch10(bars, model, ex, lo)
            variants.append(
                _evaluate_variant(
                    variant_id=f"ARCH10_{dir_mode}_{ex}",
                    candidate="ARCH-10_CAUSAL_MA_TREND",
                    exit_mode=ex,
                    direction_mode=dir_mode,
                    trades=tr,
                    control_trades=ctrl,
                    span_years=span_years,
                    oos_span_years=oos_span_years,
                    sleeve_gate=sleeve_gate,
                    anchor_daily=anchor_daily,
                    anchor_dates=anchor_dates,
                    dev_plateau_frac=plat,
                )
            )

    # Candidate B: ARCH-06 (Volatility-Scaled TSMOM 120b, z=0.5, SL=2.5, RR=3.0, MH=48)
    for dir_mode, lo in (("LONG_SHORT", False), ("LONG_ONLY", True)):
        sig = _build_arch06_signals(
            bars, mom_lb=120, z_thresh=0.5, vol_pct_floor=0.25, long_only=lo
        )
        for ex in ("FIXED", "BE_TRAIL_1_5"):
            tr = _simulate_signals(
                bars,
                sig,
                sl_mult=2.5,
                rr_target=3.0,
                exit_mode=ex,
                max_hold=48,
                model=model,
            )
            ctrl = _simulate_signals(
                bars,
                sig,
                sl_mult=2.5,
                rr_target=3.0,
                exit_mode=ex,
                max_hold=48,
                model=model,
                random_sign_seed=42,
            )
            plat = _dev_plateau_arch06(bars, model, ex, lo)
            variants.append(
                _evaluate_variant(
                    variant_id=f"ARCH06_{dir_mode}_{ex}",
                    candidate="ARCH-06_TSMOM_VOL_SCALED",
                    exit_mode=ex,
                    direction_mode=dir_mode,
                    trades=tr,
                    control_trades=ctrl,
                    span_years=span_years,
                    oos_span_years=oos_span_years,
                    sleeve_gate=sleeve_gate,
                    anchor_daily=anchor_daily,
                    anchor_dates=anchor_dates,
                    dev_plateau_frac=plat,
                )
            )

    winners = [v for v in variants if v["composite_sleeve_pass"]]
    winners.sort(
        key=lambda v: float(v["oos_2020_2026"]["after_swap_1x"]["mean_r"] or -99.0),
        reverse=True,
    )
    return {
        "meta": {
            "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generator": "scripts/falsify_usdjpy_h4.py",
            "symbol": "USDJPYm",
            "timeframe": "H4",
            "cost_ssot": "config/cost_models.yaml",
            "gates_ssot": "config/validation_gates.yaml",
            "no_oos_tuning": True,
            "cost_model": {
                "spread_bps": model.spread_bps,
                "slippage_bps": model.slippage_bps,
                "total_rt_bps": round(model.total_roundtrip_bps, 4),
                "swap_long_bps_per_night": model.swap_long_bps_per_night,
                "swap_short_bps_per_night": model.swap_short_bps_per_night,
                "swap_triple_day": model.swap_triple_day,
            },
            "span_years_full": round(span_years, 3),
            "span_years_oos": round(oos_span_years, 3),
        },
        "overall_verdict": "PASS_AT_LEAST_ONE_SLEEVE"
        if winners
        else "REJECT_ALL_CANDIDATES",
        "best_winner_id": winners[0]["variant_id"] if winners else None,
        "winners_count": len(winners),
        "variants": variants,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pre-registered USDJPYm H4 falsification."
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)

    report = run_falsification(args.root.resolve())
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    from scripts.lab_history import record_and_rebuild_lab

    record_and_rebuild_lab(
        root=args.root.resolve(),
        script_name="scripts/falsify_usdjpy_h4.py",
        strategy_id=str(report.get("best_winner_id") or "USDJPY_H4_FALSIFICATION"),
        broker_venue="exness",
        report=report,
        source_artifact=str(args.out),
        cost_config="config/cost_models.yaml",
    )

    print(
        f"OVERALL={report['overall_verdict']} | BEST={report['best_winner_id']} | WINNERS={report['winners_count']}"
    )
    for v in report["variants"]:
        oos = v["oos_2020_2026"]
        print(
            f"  {v['variant_id']:26s} | pass={v['composite_sleeve_pass']!s:5s} | "
            f"OOS n={oos['n_trades']:3d} ({oos['trades_per_week']}/wk) | "
            f"1x={oos['after_swap_1x']['mean_r']}R 3x={oos['after_swap_3x']['mean_r']}R swap={oos['mean_swap_r']}R | "
            f"ann={oos['ann_pos_frac']} ci95=[{oos['uplift_vs_random_sign_ci95_low']},{oos['uplift_vs_random_sign_ci95_high']}] | "
            f"plat={v['dev_plateau_positive_frac']} max_corr={v['max_abs_corr_vs_3sleeve']} | "
            f"reasons={v['failure_reasons']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
