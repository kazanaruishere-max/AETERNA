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
"""Tests for R0 smoke + R1 falsifier (deterministic, offline)."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from scripts.falsify_r0_r1_xauusd import (
    MIN_RR,
    generate,
    load_arrays,
    run_r0_smoke,
    run_r1,
)


@pytest.fixture(scope="module")
def arr():
    if not Path("data/historical/xauusdm_m15.parquet").exists():
        pytest.skip("local historical parquet not present")
    a = load_arrays()
    if a["n"] < 1000:
        pytest.skip("parquet too small")
    return a


def test_r0_smoke(arr: dict[str, object]) -> None:
    r0 = run_r0_smoke(arr)
    assert r0["deterministic"] is True
    assert r0["no_overnight"] is True
    assert r0["rr_ok"] is True
    assert r0["day"] is not None


def test_r1_determinism(arr: dict[str, object]) -> None:
    a = run_r1(arr)
    b = run_r1(arr)
    for k in ("generated", "opened", "net_mean_r", "net_median_r", "cost_r_median", "verdict"):
        assert a[k] == b[k]


def test_r1_invariants_reported_honestly(arr: dict[str, object]) -> None:
    r1 = run_r1(arr)
    assert r1["generated"] >= r1["opened"] >= 0
    assert r1["overlap_skipped"] >= 0
    assert r1["infeasible_ratio"] >= 0.0
    if r1["n_opened"] > 0:
        assert r1["cost_r_median"] >= 0.0
        assert r1["cost_r_p90"] >= r1["cost_r_median"]


def test_min_rr_constant() -> None:
    assert MIN_RR == 2.0


def test_candidates_nonempty(arr: dict[str, object]) -> None:
    assert len(generate(arr)) > 0


def test_atr_finite_after_warmup(arr: dict[str, object]) -> None:
    assert np.isfinite(arr["atr"][200:]).all()
