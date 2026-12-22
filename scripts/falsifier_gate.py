"""Shared Tier B falsifier statistical gate helper.

Replaces the skew-blind ``net_median_r <= 0`` gate on 2:1+ R:R payoffs with:
1. ``net_mean_r > 0.05`` (costed positive expectancy threshold),
2. Annual stability: ``>= 70%`` of full/present years positive,
3. Paired control uplift: bootstrap 95% CI lower bound of
   ``mean(treatment_net_r) - mean(control_net_r)`` strictly ``> 0.0``.
"""

from __future__ import annotations

from collections.abc import Sequence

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


def annual_positive_fraction(net_r: np.ndarray, years: Sequence[int] | np.ndarray) -> float:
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
    min_mean_r: float = 0.05,
    min_annual_pos_frac: float = 0.70,
    min_trades: int = 100,
    require_ci95_low_gt_zero: bool = True,
    n_boot: int = 1000,
    seed: int = 42,
) -> dict[str, float | str]:
    """Evaluate Tier B falsifier pass/reject without ``net_median_r <= 0`` distortion.

    When ``mode`` is supplied (``"STANDALONE_GATE"`` or ``"PORTFOLIO_SLEEVE_GATE"``),
    thresholds are loaded strictly from ``config/validation_gates.yaml``.
    """
    if mode is not None:
        from engine.shared.cost_model import load_validation_gate

        spec = load_validation_gate(mode)
        min_trades = spec.min_trades
        min_mean_r = spec.min_mean_r
        min_annual_pos_frac = spec.min_annual_pos_frac
        require_ci95_low_gt_zero = spec.require_ci95_low_gt_zero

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
    passes = mean_r > min_mean_r and ann_frac >= min_annual_pos_frac and ci_ok
    verdict = "SMOKE_PASS_PROXY_ONLY" if passes else "REJECT"
    if passes and mode == "PORTFOLIO_SLEEVE_GATE":
        verdict = "SLEEVE_CANDIDATE_PASS"
    return {
        "net_mean_r": mean_r,
        "annual_pos_frac": ann_frac,
        "uplift_ci95_low": ci_low,
        "uplift_ci95_high": ci_high,
        "verdict": verdict,
    }
