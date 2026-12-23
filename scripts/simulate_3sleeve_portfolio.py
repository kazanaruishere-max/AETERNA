# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false
"""3-Sleeve Portfolio Simulation: XAUUSDm H4 + USTECm H1 (Intraday Flat) + BTCUSDm H4 (Squeeze Fixed).

Reads ALL broker cost, proportional swap, triple-swap day, execution ceilings, and
correlation gate thresholds from ``config/cost_models.yaml`` and
``config/validation_gates.yaml`` via ``engine.shared.cost_model`` (ZERO-HARDCODE, nol dummy data).

Shared OOS era: ``2020-01-01`` through ``min(end_date)`` across the 3 parquet series,
with per-year breakdown ``2020..2026`` and explicit ``2025-2026`` green-month tracking.
Writes ``data/portfolio_3sleeve_report.json``.
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd
import yaml

from engine.shared.cost_model import (
    ConfigurationError,
    InstrumentCostModel,
    compute_symmetrical_cost_r,
    count_business_rollovers,
    is_at_or_after_intraday_flat_open,
    is_intraday_flat_bar_close,
    load_cost_model,
    load_validation_gate,
    timeframe_seconds,
)
from scripts.calibrate_eur_nas import precompute_asset_bars
from scripts.calibrate_xau_btc import EPOCH_2020, precompute_bars
from scripts.research_btcusd_alpha import precompute_btc_bars
from scripts.walkforward_long_horizon import RATES_CSV, _load_rate_regime_series

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "data" / "portfolio_3sleeve_report.json"
DEFAULT_COST_YAML = ROOT / "config" / "cost_models.yaml"
DEFAULT_GATES_YAML = ROOT / "config" / "validation_gates.yaml"

INITIAL_EQUITY_USD = 50_000.0
MC_PATHS = 1000
MC_BLOCK_DAYS = 5
MC_SEED = 42
TARGET_MAX_SAFE_P95_DD_PCT = 5.5

PROFILES: dict[str, tuple[float, float, float]] = {
    "conservative": (0.0018, 0.0015, 0.0015),
    "balanced": (0.0022, 0.0018, 0.0020),
}


@dataclass(frozen=True)
class TradeRecord:
    """Single realized trade emitted by deterministic bar-by-bar simulator."""

    sleeve: str
    entry_epoch: int
    exit_epoch: int
    exit_date: date
    year: int
    month: str
    side: str
    exit_reason: str
    swap_units: int
    raw_r: float
    spread_slip_1x_r: float
    swap_r: float
    net_1x_swap_r: float
    net_3x_swap_r: float


def _load_global_ceilings(cost_yaml: Path) -> dict[str, float]:
    raw: Any = yaml.safe_load(cost_yaml.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError(f"Invalid SSOT YAML: {cost_yaml}")
    ceilings_raw: Any = raw.get("global_safety_ceilings")
    if not isinstance(ceilings_raw, dict):
        raise TypeError(f"Missing global_safety_ceilings in {cost_yaml}")
    ceilings = cast(dict[str, Any], ceilings_raw)
    return {
        "risk_per_trade_pct_max": float(ceilings["risk_per_trade_pct_max"]),
        "max_daily_loss_pct_max": float(ceilings["max_daily_loss_pct_max"]),
        "max_drawdown_pct_max": float(ceilings["max_drawdown_pct_max"]),
        "p95_max_dd_pct_target": float(ceilings["p95_max_dd_pct_target"]),
    }


def _simulate_sleeve(
    *,
    sleeve_name: str,
    o: np.ndarray,
    h: np.ndarray,
    l: np.ndarray,
    c: np.ndarray,
    atr: np.ndarray,
    epochs: np.ndarray,
    signals: np.ndarray,
    sl_mult: float,
    rr_target: float,
    exit_mode: str,
    max_hold: int,
    model: InstrumentCostModel,
    hard_intraday_flat: bool = False,
    bar_seconds: int = 3600,
    min_entry_epoch: int = EPOCH_2020,
    max_epoch: int | None = None,
) -> list[TradeRecord]:
    n_bars = len(c)
    next_free = 0
    trail_mult = (
        1.5
        if exit_mode == "BE_TRAIL_1_5"
        else (2.0 if exit_mode == "BE_TRAIL_2_0" else 0.0)
    )
    flat_sched = model.execution_profile.intraday_flat
    if hard_intraday_flat and flat_sched is None:
        raise ConfigurationError(
            f"hard_intraday_flat=True requires execution_profile.intraday_flat in SSOT config for {model.symbol}"
        )
    trades: list[TradeRecord] = []
    for i in range(n_bars - 2):
        if i < next_free:
            continue
        sig = int(signals[i])
        if sig == 0:
            continue
        entry_ep = int(epochs[i + 1])
        if entry_ep < min_entry_epoch:
            continue
        if max_epoch is not None and entry_ep > max_epoch:
            break
        if (
            hard_intraday_flat
            and flat_sched is not None
            and (
                is_at_or_after_intraday_flat_open(entry_ep, flat_sched)
                or is_intraday_flat_bar_close(entry_ep, bar_seconds, flat_sched)
            )
        ):
            continue
        atr_v = float(atr[i])
        if not math.isfinite(atr_v) or atr_v <= 0.0:
            continue

        entry = float(o[i + 1])
        sl_d = sl_mult * atr_v
        tp_d = rr_target * sl_d
        stop_px = entry - sig * sl_d
        tp_px = entry + sig * tp_d
        peak_px = entry
        raw_r = 0.0
        end_k = min(n_bars - 1, i + max_hold)
        exit_k = end_k
        exit_reason = "MAX_HOLD"
        entry_date = datetime.fromtimestamp(entry_ep, tz=UTC).date()

        for k in range(i + 1, end_k + 1):
            hk, lk = float(h[k]), float(l[k])
            ep_k = int(epochs[k])
            dt_k = datetime.fromtimestamp(ep_k, tz=UTC)
            # If bar already jumped to next UTC date (market gap), exit at open
            if hard_intraday_flat and dt_k.date() > entry_date:
                raw_r = (sig * (float(o[k]) - entry)) / sl_d
                exit_k, exit_reason = k, "INTRADAY_FLAT_GAP"
                break
            # Conservative intrabar stop-before-target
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
                    if (peak_px - entry) >= sl_d and math.isfinite(atr[k]):
                        stop_px = max(
                            stop_px, max(entry, peak_px - trail_mult * float(atr[k]))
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
                    if (entry - peak_px) >= sl_d and math.isfinite(atr[k]):
                        stop_px = min(
                            stop_px, min(entry, peak_px + trail_mult * float(atr[k]))
                        )
            if (
                hard_intraday_flat
                and flat_sched is not None
                and is_intraday_flat_bar_close(ep_k, bar_seconds, flat_sched)
            ):
                raw_r = (sig * (float(c[k]) - entry)) / sl_d
                exit_k, exit_reason = k, "INTRADAY_FLAT"
                break
        if exit_reason == "MAX_HOLD":
            raw_r = (sig * (float(c[exit_k]) - entry)) / sl_d

        exit_ep = int(epochs[exit_k])
        # For bar-close exits (INTRADAY_FLAT / MAX_HOLD), timestamp reflects close inside the day
        exit_dt = datetime.fromtimestamp(exit_ep, tz=UTC)
        c1_r, swap_r, tot1_r = compute_symmetrical_cost_r(
            entry_px=entry,
            sl_dist=sl_d,
            entry_epoch=entry_ep,
            exit_epoch=exit_ep,
            direction=sig,
            model=model,
            cost_mult=1.0,
        )
        _, _, tot3_r = compute_symmetrical_cost_r(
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
        trades.append(
            TradeRecord(
                sleeve=sleeve_name,
                entry_epoch=entry_ep,
                exit_epoch=exit_ep,
                exit_date=exit_dt.date(),
                year=exit_dt.year,
                month=exit_dt.strftime("%Y-%m"),
                side="LONG" if sig == 1 else "SHORT",
                exit_reason=exit_reason,
                swap_units=units,
                raw_r=float(raw_r),
                spread_slip_1x_r=float(c1_r),
                swap_r=float(swap_r),
                net_1x_swap_r=float(raw_r - tot1_r),
                net_3x_swap_r=float(raw_r - tot3_r),
            )
        )
        next_free = exit_k + 1
    return trades


def _sleeve_summary(trades: list[TradeRecord], span_years: float) -> dict[str, Any]:
    if not trades:
        return {"n_trades": 0}
    net1 = [t.net_1x_swap_r for t in trades]
    net3 = [t.net_3x_swap_r for t in trades]
    swaps = [t.swap_r for t in trades]
    wins = sum(x for x in net1 if x > 0)
    losses = abs(sum(x for x in net1 if x < 0))
    return {
        "n_trades": len(trades),
        "trades_per_year": round(len(trades) / max(span_years, 0.1), 1),
        "trades_per_week": round(len(trades) / max(span_years * 52.0, 1.0), 2),
        "total_swap_units": int(sum(t.swap_units for t in trades)),
        "nonzero_swap_trades": int(sum(1 for t in trades if t.swap_units > 0)),
        "mean_swap_r": round(float(np.mean(swaps)), 4),
        "mean_net_1x_r": round(float(np.mean(net1)), 4),
        "sum_net_1x_r": round(float(sum(net1)), 3),
        "mean_net_3x_r": round(float(np.mean(net3)), 4),
        "pf_1x": round(wins / losses, 3) if losses > 0 else None,
        "win_rate_pct": round(sum(1 for x in net1 if x > 0) / len(net1) * 100.0, 2),
    }


def _corr_matrix(cols: list[str], mat: np.ndarray) -> dict[str, Any]:
    if mat.shape[0] < 3:
        return {"labels": cols, "n_obs": int(mat.shape[0]), "values": []}
    stds = np.std(mat, axis=0)
    if np.any(stds <= 1e-12):
        return {"labels": cols, "n_obs": int(mat.shape[0]), "values": []}
    cc = np.corrcoef(mat, rowvar=False)
    vals = [
        [round(float(cc[i, j]), 4) for j in range(len(cols))] for i in range(len(cols))
    ]
    return {"labels": cols, "n_obs": int(mat.shape[0]), "values": vals}


def _block_bootstrap_mc(
    daily_returns_frac: np.ndarray,
    *,
    n_paths: int = MC_PATHS,
    block: int = MC_BLOCK_DAYS,
    seed: int = MC_SEED,
    compounding: bool = True,
) -> dict[str, float]:
    n = int(daily_returns_frac.shape[0])
    if n == 0:
        return {
            "p50_max_dd_pct": 0.0,
            "p95_max_dd_pct": 0.0,
            "p99_daily_loss_pct": 0.0,
            "worst_day_loss_pct": 0.0,
            "median_net_pct": 0.0,
        }
    rng = np.random.default_rng(seed)
    n_blocks = math.ceil(n / block)
    max_start = max(1, n - block + 1)
    offsets = np.arange(block)[None, None, :]
    starts = rng.integers(0, max_start, size=(n_paths, n_blocks, 1))
    idx = (starts + offsets).reshape(n_paths, -1)[:, :n]
    sampled = daily_returns_frac[idx]  # (n_paths, n)

    if compounding:
        eq = np.cumprod(np.maximum(1.0 + sampled, 1e-6), axis=1)
        eq = np.concatenate([np.ones((n_paths, 1)), eq], axis=1)
    else:
        eq = 1.0 + np.cumsum(sampled, axis=1)
        eq = np.concatenate([np.ones((n_paths, 1)), eq], axis=1)
    peaks = np.maximum.accumulate(eq, axis=1)
    dd_pct = ((peaks - eq) / np.maximum(peaks, 1e-9)) * 100.0
    max_dds = np.max(dd_pct, axis=1)
    neg_daily_pct = np.maximum(-daily_returns_frac * 100.0, 0.0)
    return {
        "p50_max_dd_pct": round(float(np.percentile(max_dds, 50)), 2),
        "p95_max_dd_pct": round(float(np.percentile(max_dds, 95)), 2),
        "p99_daily_loss_pct": round(float(np.percentile(neg_daily_pct, 99)), 2),
        "worst_day_loss_pct": round(float(np.max(neg_daily_pct)), 2),
        "median_net_pct": round(float((np.median(eq[:, -1]) - 1.0) * 100.0), 2),
    }


def _evaluate_equity_curve(
    *,
    dates: list[date],
    daily_xau: np.ndarray,
    daily_nas: np.ndarray,
    daily_btc: np.ndarray,
    trades_by_sleeve: dict[str, list[TradeRecord]],
    risk_xau: float,
    risk_nas: float,
    risk_btc: float,
    span_years: float,
    compounding: bool,
) -> dict[str, Any]:
    daily_frac = daily_xau * risk_xau + daily_nas * risk_nas + daily_btc * risk_btc
    eq = INITIAL_EQUITY_USD
    peak = INITIAL_EQUITY_USD
    max_dd_usd = 0.0
    max_dd_pct = 0.0

    monthly_pnl: dict[str, float] = {}
    yearly_pnl: dict[int, list[float]] = {}
    yearly_eq_start: dict[int, float] = {}
    yearly_eq_end: dict[int, float] = {}
    yearly_dd_pct: dict[int, float] = {}
    yearly_peak: dict[int, float] = {}

    gross_win_usd = 0.0
    gross_loss_usd = 0.0

    for d, rf in zip(dates, daily_frac, strict=True):
        yr = d.year
        mo = d.strftime("%Y-%m")
        if yr not in yearly_eq_start:
            yearly_eq_start[yr] = eq
            yearly_peak[yr] = eq
            yearly_dd_pct[yr] = 0.0
        base = eq if compounding else INITIAL_EQUITY_USD
        pnl = base * float(rf)
        eq = max(eq + pnl, 1.0)
        if pnl > 0:
            gross_win_usd += pnl
        elif pnl < 0:
            gross_loss_usd += abs(pnl)
        peak = max(peak, eq)
        dd_usd = peak - eq
        dd_pct = (dd_usd / peak) * 100.0 if peak > 0 else 0.0
        max_dd_usd = max(max_dd_usd, dd_usd)
        max_dd_pct = max(max_dd_pct, dd_pct)

        monthly_pnl[mo] = monthly_pnl.get(mo, 0.0) + pnl
        yearly_pnl.setdefault(yr, []).append(pnl)
        yearly_peak[yr] = max(yearly_peak[yr], eq)
        if yearly_peak[yr] > 0:
            yearly_dd_pct[yr] = max(
                yearly_dd_pct[yr], ((yearly_peak[yr] - eq) / yearly_peak[yr]) * 100.0
            )
        yearly_eq_end[yr] = eq

    # Trade-level weighted R PF
    risk_map = {"XAUUSDm": risk_xau, "USTECm": risk_nas, "BTCUSDm": risk_btc}
    tr_wins = 0.0
    tr_losses = 0.0
    total_trades = 0
    for sl_name, tr_list in trades_by_sleeve.items():
        rw = risk_map[sl_name]
        for t in tr_list:
            total_trades += 1
            wr = t.net_1x_swap_r * rw
            if wr > 0:
                tr_wins += wr
            elif wr < 0:
                tr_losses += abs(wr)

    net_usd = eq - INITIAL_EQUITY_USD
    net_pct = (net_usd / INITIAL_EQUITY_USD) * 100.0
    cagr_pct = ((eq / INITIAL_EQUITY_USD) ** (1.0 / max(span_years, 0.1)) - 1.0) * 100.0
    recovery_factor = net_usd / max_dd_usd if max_dd_usd > 1e-6 else None
    pf_trade = tr_wins / tr_losses if tr_losses > 1e-9 else None
    pf_daily = gross_win_usd / gross_loss_usd if gross_loss_usd > 1e-9 else None

    all_months = sorted(monthly_pnl.keys())
    green_all = sum(1 for m in all_months if monthly_pnl[m] > 0.0)

    def _green_window(m_list: list[str]) -> dict[str, Any]:
        g = sum(1 for m in m_list if monthly_pnl.get(m, 0.0) > 0.0)
        tot = len(m_list)
        return {
            "green_months": g,
            "total_months": tot,
            "pct_green": round(g / tot * 100.0, 2) if tot > 0 else 0.0,
        }

    m_2025_2026_all = [m for m in all_months if m >= "2025-01"]
    m_2025_2026_22 = [m for m in m_2025_2026_all if m <= "2026-10"]
    m_2025_2026_23 = [m for m in m_2025_2026_all if m <= "2026-11"]

    yearly_rows: dict[str, dict[str, Any]] = {}
    for yr in sorted(yearly_pnl.keys()):
        yr_months = [m for m in all_months if m.startswith(f"{yr}-")]
        yr_green = sum(1 for m in yr_months if monthly_pnl[m] > 0.0)
        y_net_usd = yearly_eq_end[yr] - yearly_eq_start[yr]
        y_base = yearly_eq_start[yr] if compounding else INITIAL_EQUITY_USD
        y_tr_wins = 0.0
        y_tr_losses = 0.0
        yr_counts: dict[str, int] = {}
        for sl_name, tr_list in trades_by_sleeve.items():
            rw = risk_map[sl_name]
            cnt = 0
            for t in tr_list:
                if t.year == yr:
                    cnt += 1
                    wr = t.net_1x_swap_r * rw
                    if wr > 0:
                        y_tr_wins += wr
                    elif wr < 0:
                        y_tr_losses += abs(wr)
            yr_counts[sl_name] = cnt
        yearly_rows[str(yr)] = {
            "trades": sum(yr_counts.values()),
            "trades_by_sleeve": yr_counts,
            "net_usd": round(y_net_usd, 2),
            "net_pct": round((y_net_usd / max(y_base, 1.0)) * 100.0, 2),
            "pf_trade": round(y_tr_wins / y_tr_losses, 3)
            if y_tr_losses > 1e-9
            else None,
            "max_dd_pct": round(yearly_dd_pct[yr], 2),
            "green_months": yr_green,
            "total_months": len(yr_months),
            "pct_green": round(yr_green / len(yr_months) * 100.0, 2)
            if yr_months
            else 0.0,
        }

    mc = _block_bootstrap_mc(daily_frac, compounding=compounding)
    return {
        "mode": "COMPOUNDING" if compounding else "FLAT",
        "risk_pct": {
            "XAUUSDm": round(risk_xau * 100.0, 3),
            "USTECm": round(risk_nas * 100.0, 3),
            "BTCUSDm": round(risk_btc * 100.0, 3),
            "sum": round((risk_xau + risk_nas + risk_btc) * 100.0, 3),
        },
        "total_trades": total_trades,
        "trades_per_week": round(total_trades / max(span_years * 52.0, 1.0), 2),
        "initial_equity_usd": INITIAL_EQUITY_USD,
        "final_equity_usd": round(eq, 2),
        "net_profit_usd": round(net_usd, 2),
        "net_profit_pct": round(net_pct, 2),
        "cagr_pct": round(cagr_pct, 2),
        "profit_factor_trade": round(pf_trade, 3) if pf_trade is not None else None,
        "profit_factor_daily": round(pf_daily, 3) if pf_daily is not None else None,
        "max_empirical_dd_usd": round(max_dd_usd, 2),
        "max_empirical_dd_pct": round(max_dd_pct, 2),
        "recovery_factor": round(recovery_factor, 2)
        if recovery_factor is not None
        else None,
        "mc_block_bootstrap": mc,
        "green_months_all": {
            "green_months": green_all,
            "total_months": len(all_months),
            "pct_green": round(green_all / len(all_months) * 100.0, 2)
            if all_months
            else 0.0,
        },
        "green_months_2025_2026_22m_complete": _green_window(m_2025_2026_22),
        "green_months_2025_2026_23m_full_to_nov": _green_window(m_2025_2026_23),
        "green_months_2025_2026_all_24m": _green_window(m_2025_2026_all),
        "yearly": yearly_rows,
    }


def _search_target_max_safe(
    *,
    dates: list[date],
    daily_xau: np.ndarray,
    daily_nas: np.ndarray,
    daily_btc: np.ndarray,
    trades_by_sleeve: dict[str, list[TradeRecord]],
    span_years: float,
    max_risk_per_trade: float,
    max_daily_loss_pct: float,
) -> tuple[float, float, float]:
    """Deterministically pick allocation maximizing CAGR with MC p95 DD < 5.5%.

    Uses 2-stage coarse-to-fine grid search (0.04% -> 0.02% step) evaluated with
    exact 1,000-path block bootstrap (block=5, seed=42) to stay fast & exact.
    """
    del dates, trades_by_sleeve
    hi = min(0.0040, max_risk_per_trade)
    coarse_vals = [round(v, 4) for v in np.arange(0.0014, hi + 1e-9, 0.0004)]

    def _eval_candidate(rx: float, rn: float, rb: float) -> float | None:
        if not (
            0.0012 <= rx <= max_risk_per_trade
            and 0.0012 <= rn <= max_risk_per_trade
            and 0.0012 <= rb <= max_risk_per_trade
        ):
            return None
        daily_frac = daily_xau * rx + daily_nas * rn + daily_btc * rb
        mc_c = _block_bootstrap_mc(daily_frac, compounding=True)
        if mc_c["p95_max_dd_pct"] >= TARGET_MAX_SAFE_P95_DD_PCT:
            return None
        if mc_c["p99_daily_loss_pct"] >= max_daily_loss_pct:
            return None
        eq = float(np.prod(np.maximum(1.0 + daily_frac, 1e-6)))
        return (eq ** (1.0 / max(span_years, 0.1)) - 1.0) * 100.0

    top_coarse: list[tuple[float, tuple[float, float, float]]] = []
    for rx in coarse_vals:
        for rn in coarse_vals:
            for rb in coarse_vals:
                cagr = _eval_candidate(rx, rn, rb)
                if cagr is not None:
                    top_coarse.append((cagr, (rx, rn, rb)))
    if not top_coarse:
        return PROFILES["conservative"]

    top_coarse.sort(key=lambda item: item[0], reverse=True)
    best_cagr, best = top_coarse[0]
    seen: set[tuple[float, float, float]] = {t[1] for t in top_coarse}
    for _cagr0, (cx, cn, cb) in top_coarse[:8]:
        for dx in (-0.0002, 0.0, 0.0002):
            for dn in (-0.0002, 0.0, 0.0002):
                for db in (-0.0002, 0.0, 0.0002):
                    cand = (round(cx + dx, 4), round(cn + dn, 4), round(cb + db, 4))
                    if cand in seen:
                        continue
                    seen.add(cand)
                    cagr = _eval_candidate(*cand)
                    if cagr is not None and cagr > best_cagr:
                        best_cagr = cagr
                        best = cand
    return best


def run_simulation(root: Path) -> dict[str, Any]:
    cost_yaml = root / DEFAULT_COST_YAML
    gates_yaml = root / DEFAULT_GATES_YAML
    ceilings = _load_global_ceilings(cost_yaml)
    gate_spec = load_validation_gate("PORTFOLIO_SLEEVE_GATE", config_path=gates_yaml)

    xau_model = load_cost_model("XAUUSDm", config_path=cost_yaml)
    nas_model = load_cost_model("USTECm", config_path=cost_yaml)
    btc_model = load_cost_model("BTCUSDm", config_path=cost_yaml)

    rate_events = (
        _load_rate_regime_series()
        if (root / RATES_CSV).exists() or RATES_CSV.exists()
        else []
    )

    df_xau = pd.read_parquet(root / "data/historical/xauusdm_2015_2026_h4.parquet")
    df_nas = pd.read_parquet(root / "data/historical/ustecm_2016_2026_h1.parquet")
    df_btc = pd.read_parquet(
        root / "data/historical/btcusdt_binance_2017_2026_h4.parquet"
    )

    xbars = precompute_bars(
        df_xau, lookbacks=(16,), is_24_7=xau_model.is_24_7, rate_events=rate_events
    )
    nbars = precompute_asset_bars(
        df_nas, dc_periods=(20,), ema_periods=(20,), rate_events=rate_events
    )
    bbars = precompute_btc_bars(df_btc, dc_periods=(16,), ema_periods=(20,))

    shared_end_epoch = min(
        int(xbars.epochs[-1]), int(nbars.epochs[-1]), int(bbars.epochs[-1])
    )
    shared_start_date = datetime.fromtimestamp(EPOCH_2020, tz=UTC).date()
    shared_end_date = datetime.fromtimestamp(shared_end_epoch, tz=UTC).date()
    span_years = (shared_end_epoch - EPOCH_2020) / (365.25 * 86400.0)

    # Sleeve 1: XAUUSDm H4 (DC16, SL2.25, RR3.0, BE_TRAIL_1_5, MH48)
    x_up, x_lo = xbars.donchian[16]
    x_sig = np.zeros(len(xbars.c), dtype=int)
    for i in range(140, len(xbars.c)):
        if np.isfinite(x_up[i]) and xbars.c[i] > x_up[i]:
            x_sig[i] = 1
        elif np.isfinite(x_lo[i]) and xbars.c[i] < x_lo[i]:
            x_sig[i] = -1
    xau_trades = _simulate_sleeve(
        sleeve_name="XAUUSDm",
        o=xbars.o,
        h=xbars.h,
        l=xbars.l,
        c=xbars.c,
        atr=xbars.atr,
        epochs=xbars.epochs,
        signals=x_sig,
        sl_mult=2.25,
        rr_target=3.0,
        exit_mode="BE_TRAIL_1_5",
        max_hold=48,
        model=xau_model,
        hard_intraday_flat=False,
        bar_seconds=timeframe_seconds(
            xau_model.execution_profile.atr_trailing_timeframe
        ),
        min_entry_epoch=EPOCH_2020,
        max_epoch=shared_end_epoch,
    )

    # Sleeve 2: USTECm H1 (NAS_H1_DONCHIAN_NY_V1, HARD INTRADAY FLAT with pre-rollover bar-close check)
    n_up, n_lo = nbars.donchian[20]
    n_sig = np.zeros(len(nbars.c), dtype=int)
    for i in range(140, len(nbars.c)):
        if (
            13 <= int(nbars.hours[i]) <= 20
            and math.isfinite(nbars.adx[i])
            and float(nbars.adx[i]) >= 18.0
        ):
            if np.isfinite(n_up[i]) and nbars.c[i] > n_up[i]:
                n_sig[i] = 1
            elif np.isfinite(n_lo[i]) and nbars.c[i] < n_lo[i]:
                n_sig[i] = -1
    nas_trades = _simulate_sleeve(
        sleeve_name="USTECm",
        o=nbars.o,
        h=nbars.h,
        l=nbars.l,
        c=nbars.c,
        atr=nbars.atr,
        epochs=nbars.epochs,
        signals=n_sig,
        sl_mult=2.25,
        rr_target=2.5,
        exit_mode="BE_TRAIL_1_5",
        max_hold=36,
        model=nas_model,
        hard_intraday_flat=True,
        bar_seconds=timeframe_seconds(
            nas_model.execution_profile.atr_trailing_timeframe
        ),
        min_entry_epoch=EPOCH_2020,
        max_epoch=shared_end_epoch,
    )

    # Sleeve 3: BTCUSDm H4 (BTC_SQUEEZE_EXPANSION_V1, FIXED)
    b_up, b_lo = bbars.donchian[16]
    b_ema20 = bbars.emas[20]
    b_sig = np.zeros(len(bbars.c), dtype=int)
    for i in range(140, len(bbars.c)):
        if float(bbars.hurst[i]) > 0.50 and bool(
            np.nanmin(bbars.atr_pct_rank[i - 6 : i + 1]) <= 0.35
        ):
            if (
                np.isfinite(b_up[i])
                and bbars.c[i] > b_up[i]
                and float(b_ema20[i]) > float(bbars.ema_slow[i])
            ):
                b_sig[i] = 1
            elif (
                np.isfinite(b_lo[i])
                and bbars.c[i] < b_lo[i]
                and float(b_ema20[i]) < float(bbars.ema_slow[i])
            ):
                b_sig[i] = -1
    btc_trades = _simulate_sleeve(
        sleeve_name="BTCUSDm",
        o=bbars.o,
        h=bbars.h,
        l=bbars.l,
        c=bbars.c,
        atr=bbars.atr,
        epochs=bbars.epochs,
        signals=b_sig,
        sl_mult=2.0,
        rr_target=3.0,
        exit_mode="FIXED",
        max_hold=36,
        model=btc_model,
        hard_intraday_flat=False,
        bar_seconds=timeframe_seconds(
            btc_model.execution_profile.atr_trailing_timeframe
        ),
        min_entry_epoch=EPOCH_2020,
        max_epoch=shared_end_epoch,
    )

    trades_by_sleeve = {
        "XAUUSDm": xau_trades,
        "USTECm": nas_trades,
        "BTCUSDm": btc_trades,
    }

    # Align realized daily strategy R across every calendar day in shared era
    n_days = (shared_end_date - shared_start_date).days + 1
    dates = [shared_start_date + timedelta(days=k) for k in range(n_days)]
    day_idx = {d: i for i, d in enumerate(dates)}

    daily_xau = np.zeros(n_days, dtype=float)
    daily_nas = np.zeros(n_days, dtype=float)
    daily_btc = np.zeros(n_days, dtype=float)
    for t in xau_trades:
        if t.exit_date in day_idx:
            daily_xau[day_idx[t.exit_date]] += t.net_1x_swap_r
    for t in nas_trades:
        if t.exit_date in day_idx:
            daily_nas[day_idx[t.exit_date]] += t.net_1x_swap_r
    for t in btc_trades:
        if t.exit_date in day_idx:
            daily_btc[day_idx[t.exit_date]] += t.net_1x_swap_r

    labels = ["XAUUSDm", "USTECm", "BTCUSDm"]
    full_mat = np.column_stack([daily_xau, daily_nas, daily_btc])
    active_mask = np.any(full_mat != 0.0, axis=1)
    active_mat = full_mat[active_mask]

    # Monthly return correlation matrix (sanity diagnostic)
    m_keys = sorted({d.strftime("%Y-%m") for d in dates})
    m_idx = {m: i for i, m in enumerate(m_keys)}
    m_mat = np.zeros((len(m_keys), 3), dtype=float)
    for d, row in zip(dates, full_mat, strict=True):
        m_mat[m_idx[d.strftime("%Y-%m")]] += row

    corr_full = _corr_matrix(labels, full_mat)
    corr_active = _corr_matrix(labels, active_mat)
    corr_monthly = _corr_matrix(labels, m_mat)
    nas_btc_corr = float(corr_full["values"][1][2]) if corr_full["values"] else 0.0

    # Profiles (conservative, balanced, target_max_safe)
    max_safe = _search_target_max_safe(
        dates=dates,
        daily_xau=daily_xau,
        daily_nas=daily_nas,
        daily_btc=daily_btc,
        trades_by_sleeve=trades_by_sleeve,
        span_years=span_years,
        max_risk_per_trade=ceilings["risk_per_trade_pct_max"],
        max_daily_loss_pct=ceilings["max_daily_loss_pct_max"] * 100.0,
    )
    all_profiles: dict[str, tuple[float, float, float]] = {
        **PROFILES,
        "target_max_safe": max_safe,
    }

    profile_results: dict[str, Any] = {}
    for pname, (rx, rn, rb) in all_profiles.items():
        comp = _evaluate_equity_curve(
            dates=dates,
            daily_xau=daily_xau,
            daily_nas=daily_nas,
            daily_btc=daily_btc,
            trades_by_sleeve=trades_by_sleeve,
            risk_xau=rx,
            risk_nas=rn,
            risk_btc=rb,
            span_years=span_years,
            compounding=True,
        )
        flat = _evaluate_equity_curve(
            dates=dates,
            daily_xau=daily_xau,
            daily_nas=daily_nas,
            daily_btc=daily_btc,
            trades_by_sleeve=trades_by_sleeve,
            risk_xau=rx,
            risk_nas=rn,
            risk_btc=rb,
            span_years=span_years,
            compounding=False,
        )
        profile_results[pname] = {"compounding": comp, "flat": flat}

    return {
        "meta": {
            "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generator": "scripts/simulate_3sleeve_portfolio.py",
            "cost_ssot": "config/cost_models.yaml",
            "gates_ssot": "config/validation_gates.yaml",
            "era_start_utc": shared_start_date.isoformat(),
            "era_end_utc": shared_end_date.isoformat(),
            "span_years": round(span_years, 3),
            "calendar_days": n_days,
            "active_trade_days": int(np.sum(active_mask)),
            "mc_params": {
                "paths": MC_PATHS,
                "block_days": MC_BLOCK_DAYS,
                "seed": MC_SEED,
                "target_max_safe_p95_dd_pct": TARGET_MAX_SAFE_P95_DD_PCT,
                "ssot_p95_dd_ceiling_pct": ceilings["p95_max_dd_pct_target"],
                "max_daily_corr_gate": gate_spec.max_daily_corr,
            },
        },
        "sleeves": {
            "XAUUSDm": {
                "spec": "DC16, SL2.25, RR3.0, BE_TRAIL_1_5, MH48",
                "cost_model": {
                    "rt_bps": round(xau_model.total_roundtrip_bps, 4),
                    "swap_long_bps_per_night": xau_model.swap_long_bps_per_night,
                    "swap_short_bps_per_night": xau_model.swap_short_bps_per_night,
                    "swap_triple_day": xau_model.swap_triple_day,
                },
                "oos_summary": _sleeve_summary(xau_trades, span_years),
            },
            "USTECm": {
                "spec": "NAS_H1_DONCHIAN_NY_V1, LB20, SL2.25, RR2.5, BE_TRAIL_1_5, MH36, HARD_INTRADAY_FLAT_BAR_CLOSE",
                "cost_model": {
                    "rt_bps": round(nas_model.total_roundtrip_bps, 4),
                    "swap_long_bps_per_night": nas_model.swap_long_bps_per_night,
                    "swap_short_bps_per_night": nas_model.swap_short_bps_per_night,
                    "swap_triple_day": nas_model.swap_triple_day,
                },
                "oos_summary": _sleeve_summary(nas_trades, span_years),
            },
            "BTCUSDm": {
                "spec": "BTC_SQUEEZE_EXPANSION_V1, LB16, SL2.0, RR3.0, FIXED, HURST>0.50, MH36",
                "cost_model": {
                    "rt_bps": round(btc_model.total_roundtrip_bps, 4),
                    "swap_long_bps_per_night": btc_model.swap_long_bps_per_night,
                    "swap_short_bps_per_night": btc_model.swap_short_bps_per_night,
                    "swap_triple_day": btc_model.swap_triple_day,
                },
                "oos_summary": _sleeve_summary(btc_trades, span_years),
            },
        },
        "strategy_return_correlation": {
            "daily_all_calendar_days": corr_full,
            "daily_active_trade_days_only": corr_active,
            "monthly": corr_monthly,
            "ustec_x_btc_daily_corr": round(nas_btc_corr, 4),
            "ustec_x_btc_below_threshold": abs(nas_btc_corr) < gate_spec.max_daily_corr,
        },
        "profiles": profile_results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="3-sleeve portfolio simulation.")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)

    report = run_simulation(args.root.resolve())
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    from scripts.lab_history import record_and_rebuild_lab

    record_and_rebuild_lab(
        root=args.root.resolve(),
        script_name="scripts/simulate_3sleeve_portfolio.py",
        strategy_id="PORTFOLIO_3SLEEVE_BASE",
        broker_venue="exness",
        report=report,
        source_artifact=str(args.out),
        cost_config="config/cost_models.yaml",
    )

    print(
        f"ERA: {report['meta']['era_start_utc']} .. {report['meta']['era_end_utc']} ({report['meta']['span_years']} yr)"
    )
    for sname, sdata in report["sleeves"].items():
        os = sdata["oos_summary"]
        print(
            f"  SLEEVE {sname:8s}: n={os['n_trades']:4d} ({os['trades_per_week']}/wk) | "
            f"mean1x={os['mean_net_1x_r']}R | PF={os['pf_1x']} | "
            f"swap_units={os['total_swap_units']} (nonzero={os['nonzero_swap_trades']}, mean_swap={os['mean_swap_r']}R)"
        )
    cr = report["strategy_return_correlation"]
    print(f"  CORR (daily all)   : {cr['daily_all_calendar_days']['values']}")
    print(f"  CORR (daily active): {cr['daily_active_trade_days_only']['values']}")
    print(
        f"  USTEC x BTC corr   : {cr['ustec_x_btc_daily_corr']} (< 0.35: {cr['ustec_x_btc_below_threshold']})"
    )
    for pname, pdata in report["profiles"].items():
        for mode in ("compounding", "flat"):
            m = pdata[mode]
            mc = m["mc_block_bootstrap"]
            gm = m["green_months_all"]
            g22 = m["green_months_2025_2026_22m_complete"]
            g24 = m["green_months_2025_2026_all_24m"]
            rk = m["risk_pct"]
            print(
                f"  PROFILE {pname:16s} [{mode:11s}] ({rk['XAUUSDm']}/{rk['USTECm']}/{rk['BTCUSDm']}%): "
                f"tr/wk={m['trades_per_week']} | CAGR={m['cagr_pct']}% | Net={m['net_profit_pct']}% | "
                f"PF={m['profit_factor_trade']} | Rec={m['recovery_factor']} | EmpDD={m['max_empirical_dd_pct']}% | "
                f"MC_p95={mc['p95_max_dd_pct']}% | GreenAll={gm['pct_green']}% ({gm['green_months']}/{gm['total_months']}) | "
                f"G22={g22['pct_green']}% ({g22['green_months']}/{g22['total_months']}) | G24={g24['pct_green']}% ({g24['green_months']}/{g24['total_months']})"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
