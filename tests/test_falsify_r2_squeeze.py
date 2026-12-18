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
"""Tests for R2 squeeze falsifier (deterministic, offline)."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from scripts.falsify_r2_squeeze_xauusd import (
    LOOKBACK,
    MIN_RR,
    SQUEEZE_RATIO,
    generate_candidates,
    load_arrays,
    run_r2,
)


@pytest.fixture(scope="module")
def arr() -> dict[str, object]:
    if not Path("data/historical/xauusdm_m15.parquet").exists():
        pytest.skip("local historical parquet not present")
    a = load_arrays()
    if int(a["n"]) < 1000:  # type: ignore[arg-type]
        pytest.skip("parquet too small")
    return a


def test_frozen_constants() -> None:
    assert LOOKBACK == 12
    assert SQUEEZE_RATIO == 2.0
    assert MIN_RR == 2.0


def test_r2_determinism(arr: dict[str, object]) -> None:
    a = run_r2(arr)
    b = run_r2(arr)
    for k in ("generated", "opened", "net_mean_r", "net_median_r", "cost_r_median", "verdict"):
        assert a[k] == b[k]


def test_r2_reported_honestly(arr: dict[str, object]) -> None:
    r2 = run_r2(arr)
    assert int(r2["generated"]) >= int(r2["opened"]) >= 0  # type: ignore[arg-type]
    assert int(r2["overlap_skipped"]) >= 0  # type: ignore[arg-type]
    if int(r2["n_opened"]) > 0:  # type: ignore[arg-type]
        assert float(r2["cost_r_median"]) >= 0.0  # type: ignore[arg-type]
        assert float(r2["cost_r_p90"]) >= float(r2["cost_r_median"])  # type: ignore[arg-type]


def test_candidates_exist(arr: dict[str, object]) -> None:
    assert len(generate_candidates(arr)) > 0


def test_atr_finite_after_warmup(arr: dict[str, object]) -> None:
    atr = arr["atr"]
    assert np.isfinite(atr[200:]).all()  # type: ignore[index]
