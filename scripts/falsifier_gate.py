"""Shared Tier B falsifier statistical gate helper.

Replaces the skew-blind ``net_median_r <= 0`` gate on 2:1+ R:R payoffs with:
1. ``net_mean_r > 0.05`` (costed positive expectancy threshold),
2. Annual stability: ``>= 70%`` of full/present years positive,
3. Paired control uplift: bootstrap 95% CI lower bound of
   ``mean(treatment_net_r) - mean(control_net_r)`` strictly ``> 0.0``.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import numpy as np


def bootstrap_uplift_ci95(
    treatment: np.ndarray,
    control: np.ndarray,
    *,
    n_boot: int = 1000,
    seed: int = 42,
) -> tuple[float, float]:
    """Return 95% bootstrap CI ``(low, high)`` for ``mean(treatment) - mean(control)``."""
    if len(treatment) == 0 or len(control) == 0:
        return (0.0, 0.0)
    rng = np.random.default_rng(seed)
    t_idx = rng.integers(0, len(treatment), size=(n_boot, len(treatment)))
    c_idx = rng.integers(0, len(control), size=(n_boot, len(control)))
    diffs = treatment[t_idx].mean(axis=1) - control[c_idx].mean(axis=1)
    return (float(np.percentile(diffs, 2.5)), float(np.percentile(diffs, 97.5)))


def annual_positive_fraction(
    net_r: np.ndarray, years: Sequence[int] | np.ndarray
) -> float:
    """Fraction of distinct years with strictly positive mean net R."""
    if len(net_r) == 0:
        return 0.0
    yr_arr = np.asarray(years, dtype=int)
    uniq = np.unique(yr_arr)
    if len(uniq) == 0:
        return 0.0
    pos = sum(1 for y in uniq if float(net_r[yr_arr == y].mean()) > 0.0)
    return float(pos / len(uniq))


def evaluate_falsifier_gate(
    net_r: np.ndarray,
    years: Sequence[int] | np.ndarray,
    control_net_r: np.ndarray | None = None,
    *,
    mode: str | None = None,
    config_path: Path | None = None,
    net_3x_r: np.ndarray | None = None,
    span_years: float | None = None,
    min_mean_r: float = 0.05,
    min_annual_pos_frac: float = 0.70,
    min_trades: int = 100,
    min_trades_per_year: float | None = None,
    require_ci95_low_gt_zero: bool = True,
    require_3x_positive: bool = False,
    n_boot: int = 1000,
    seed: int = 42,
) -> dict[str, float | str]:
    """Evaluate Tier B falsifier pass/reject without ``net_median_r <= 0`` distortion.

    When ``mode`` is supplied (``"STANDALONE_GATE"`` or ``"PORTFOLIO_SLEEVE_GATE"``),
    thresholds are loaded strictly from ``config/validation_gates.yaml`` (or ``config_path``).
    Enforces ``require_3x_positive`` when ``net_3x_r`` is supplied and
    ``min_trades_per_year`` when ``span_years`` is supplied.
    """
    if mode is not None:
        from engine.shared.cost_model import load_validation_gate

        spec = load_validation_gate(mode, config_path=config_path)
        min_trades = spec.min_trades
        min_trades_per_year = spec.min_trades_per_year
        min_mean_r = spec.min_mean_r
        min_annual_pos_frac = spec.min_annual_pos_frac
        require_ci95_low_gt_zero = spec.require_ci95_low_gt_zero
        require_3x_positive = spec.require_3x_positive

    if len(net_r) < min_trades:
        return {
            "net_mean_r": float(net_r.mean()) if len(net_r) else 0.0,
            "annual_pos_frac": 0.0,
            "uplift_ci95_low": 0.0,
            "uplift_ci95_high": 0.0,
            "verdict": f"RUN_EVIDENCE_REJECT_n_lt_{min_trades}",
        }
    mean_r = float(net_r.mean())
    ann_frac = annual_positive_fraction(net_r, years)
    if control_net_r is not None and len(control_net_r) > 0:
        ci_low, ci_high = bootstrap_uplift_ci95(
            net_r, control_net_r, n_boot=n_boot, seed=seed
        )
    else:
        rng = np.random.default_rng(seed)
        idx = rng.integers(0, len(net_r), size=(n_boot, len(net_r)))
        means = net_r[idx].mean(axis=1)
        ci_low = float(np.percentile(means, 2.5))
        ci_high = float(np.percentile(means, 97.5))

    ci_ok = (ci_low > 0.0) if require_ci95_low_gt_zero else True
    freq_ok = (
        True
        if (min_trades_per_year is None or span_years is None or span_years <= 0.0)
        else (len(net_r) / span_years) >= min_trades_per_year
    )
    mean_3x = (
        float(net_3x_r.mean()) if (net_3x_r is not None and len(net_3x_r) > 0) else None
    )
    three_x_ok = (
        True if (not require_3x_positive or mean_3x is None) else (mean_3x > 0.0)
    )
    passes = (
        mean_r > min_mean_r
        and ann_frac >= min_annual_pos_frac
        and ci_ok
        and freq_ok
        and three_x_ok
    )
    if passes:
        verdict = (
            "SLEEVE_CANDIDATE_PASS"
            if mode == "PORTFOLIO_SLEEVE_GATE"
            else "SMOKE_PASS_PROXY_ONLY"
        )
    elif not three_x_ok:
        verdict = "REJECT_3X_NON_POSITIVE"
    elif not freq_ok:
        verdict = "REJECT_LOW_FREQ"
    else:
        verdict = "REJECT"
    out: dict[str, float | str] = {
        "net_mean_r": mean_r,
        "annual_pos_frac": ann_frac,
        "uplift_ci95_low": ci_low,
        "uplift_ci95_high": ci_high,
        "verdict": verdict,
    }
    if mean_3x is not None:
        out["net_3x_mean_r"] = mean_3x
    if span_years is not None and span_years > 0.0:
        out["trades_per_year"] = round(len(net_r) / span_years, 2)
    return out
