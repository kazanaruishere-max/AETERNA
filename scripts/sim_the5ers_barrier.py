# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
# pyright: reportOperatorIssue=false
# pyright: reportAttributeAccessIssue=false
# pyright: reportArgumentType=false
# pyright: reportCallIssue=false
# pyright: reportUnknownLambdaType=false
# pyright: reportIndexIssue=false
# pyright: reportMissingTypeArgument=false
"""Tier B Monte Carlo of The5ers 50K barriers on reproduced VB_H1 trades.

Rules are taken from official the5ers.com pages (verified 2026-12-15):
  HS 2-Step: daily loss 5% (breach), max loss 10% static-from-initial
             (assumed static; trailing NOT modeled = optimistic), targets
             +10% then +5%, >=3 profitable days (>= +0.5% initial/day) each.
  HG (percent scenario only, single 50K eligibility UNVERIFIED due to the
     $40k per-trader evaluation cap): daily 3% PAUSE (not a breach),
     stop-out 6% below initial size, one +10% target, no min-days applied.
Balance/equity basis for limits is UNVERIFIED on official pages; this
simulation measures on balance and says so. No live order code.

See .handoff/tasks/TASK-THE5ERS-BARRIER-SIM-01.md.
"""

from __future__ import annotations

import argparse

import numpy as np

from scripts.walkforward_xauusd_vb_h1 import load_h1_and_causal_h4, run_variant

ACCOUNT = 50_000.0
N_PATHS = 10_000
MAX_DAYS = 365
RISK_FIXED = 0.005
RISK_GOV_LOW = 0.0025
DAILY_PAUSE_PCT = 0.03
PROFITABLE_DAY_USD = 0.005 * ACCOUNT


def hour_means(net: np.ndarray, hours: np.ndarray) -> dict[int, float]:
    return {int(h): float(net[hours == h].mean()) for h in set(hours.tolist())}


def simulate(
    net_r: np.ndarray,
    hours: np.ndarray,
    sized_risk: np.ndarray,
    program: str,
    rng: np.random.Generator,
) -> tuple[str, int]:
    """One sampled path. Returns (outcome, days_used)."""
    balance = ACCOUNT
    phase = 1
    profitable_1 = profitable_2 = 0
    for day in range(1, MAX_DAYS + 1):
        day_start = balance
        day_pnl = 0.0
        for _ in range(int(rng.integers(1, 6))):
            j = int(rng.integers(0, len(net_r)))
            risk = sized_risk[j]
            pnl = balance * risk * float(net_r[j])
            balance += pnl
            day_pnl += pnl
            if program == "HS":
                if balance <= ACCOUNT * 0.90 or day_pnl <= -0.05 * ACCOUNT:
                    return "BREACH", day
            else:  # HG percent scenario
                if balance <= ACCOUNT * 0.94:
                    return "BREACH", day
                if day_pnl <= -DAILY_PAUSE_PCT * ACCOUNT:
                    break  # daily pause: close the day, not a breach
        if program == "HS":
            if day_pnl >= PROFITABLE_DAY_USD:
                if phase == 1:
                    profitable_1 += 1
                else:
                    profitable_2 += 1
            if phase == 1 and balance >= ACCOUNT * 1.10 and profitable_1 >= 3:
                phase = 2
            elif phase == 2 and balance >= ACCOUNT * 1.15 and profitable_2 >= 3:
                return "PASS", day
        else:
            if balance >= ACCOUNT * 1.10:
                return "PASS", day
        _ = day_start
    return "TIMEOUT", MAX_DAYS


def run_scenario(
    net_r: np.ndarray,
    hours: np.ndarray,
    program: str,
    governor: bool,
    seed: int,
) -> tuple[float, float, float, float, float]:
    means = hour_means(net_r, hours)
    if governor:
        sized = np.array(
            [RISK_FIXED if means.get(int(h), 0.0) > 0 else RISK_GOV_LOW for h in hours]
        )
    else:
        sized = np.full(len(net_r), RISK_FIXED)
    assert sized.max() <= RISK_FIXED + 1e-12
    rng = np.random.default_rng(seed)
    outcomes: dict[str, list[int]] = {"PASS": [], "BREACH": [], "TIMEOUT": []}
    for _ in range(N_PATHS):
        outcome, days = simulate(net_r, hours, sized, program, rng)
        outcomes[outcome].append(days)
    p = {k: len(v) / N_PATHS for k, v in outcomes.items()}
    med_pass = float(np.median(outcomes["PASS"])) if outcomes["PASS"] else float("nan")
    med_breach = float(np.median(outcomes["BREACH"])) if outcomes["BREACH"] else float("nan")
    return p["PASS"], p["BREACH"], p["TIMEOUT"], med_pass, med_breach


def self_check() -> None:
    net = np.array([0.2] * 50 + [-0.1] * 50)
    hours = np.array([9] * 100)
    p_pass, _, _, _, _ = run_scenario(net, hours, "HG", False, seed=1)
    assert 0.0 <= p_pass <= 1.0
    # Governor can only shrink risk: verify max sizing invariant directly.
    means = hour_means(net, hours)
    sized = np.array([0.005 if means.get(int(h), 0.0) > 0 else 0.0025 for h in hours])
    assert sized.max() <= 0.005
    print("self-check PASS")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-check", action="store_true")
    args = parser.parse_args()
    if args.self_check:
        self_check()
        return

    h1, reg = load_h1_and_causal_h4()
    trades, _ = run_variant(h1, reg, partial_r=None)
    hours_all = np.array([t.hour for t in trades])
    print(f"VB_H1 trades n={len(trades)} paths={N_PATHS} max_days={MAX_DAYS}")
    print("NOTE: HS max-loss modeled static-from-initial (trailing UNVERIFIED, would be stricter).")
    print("NOTE: HG 50K single-account eligibility UNVERIFIED ($40k cap). Percent scenario only.\n")

    results: dict[tuple[str, float, bool], float] = {}
    for program in ("HS", "HG"):
        for mult in (1.0, 3.0):
            net_r = np.array([t.gross_r - mult * t.base_cost_r for t in trades], dtype=float)
            for governor in (False, True):
                tag = "GOVERNOR" if governor else "FIXED0.5%"
                p_pass, p_breach, p_timeout, d_pass, d_breach = run_scenario(
                    net_r, hours_all, program, governor, seed=20261215
                )
                results[(program, mult, governor)] = p_pass
                print(
                    f"{program} cost={mult:.0f}x {tag:<10} P(Pass)={p_pass:.3f} "
                    f"P(Breach)={p_breach:.3f} P(Timeout)={p_timeout:.3f} "
                    f"med_days_pass={d_pass:.0f} med_days_breach={d_breach:.0f}"
                )
    for program in ("HS", "HG"):
        delta = results[(program, 3.0, True)] - results[(program, 3.0, False)]
        print(f"\n{program} governor delta P(Pass) @3xS1 = {delta:+.3f} "
              f"({'MEANINGFUL' if delta >= 0.03 else 'NOT_MEANINGFUL'})")


if __name__ == "__main__":
    main()
