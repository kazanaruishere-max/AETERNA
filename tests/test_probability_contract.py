"""Golden/fail-closed tests for probability multiplier contract."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest

from engine.risk_gate.probability_contract import (
    ProbabilityEvidence,
    evaluate_probability_contract,
)


def _evidence(**overrides: object) -> ProbabilityEvidence:
    base: dict[str, Any] = {
        "instrument_id": "XAUUSD",
        "venue_symbol": "XAUUSDm",
        "lane_id": "xauusd_intraday_pullback_v0",
        "score_version": "v1_calibrated",
        "bucket": "sangat_bagus",
        "multiplier": Decimal("1.0"),
        "s1_status": "PINNED",
        "session_verified": True,
        "cost_model_complete": True,
        "monotonicity_pass": True,
        "net_after_s1_pass": True,
        "sample_n": 120,
        "min_sample_n": 100,
    }
    base.update(overrides)
    return ProbabilityEvidence(**base)  # type: ignore[arg-type]


def test_accepts_only_fully_calibrated_contract() -> None:
    res = evaluate_probability_contract(_evidence())
    assert res.allowed is True
    assert res.reason_code == "ok"
    assert res.multiplier == Decimal("1.0")


@pytest.mark.parametrize(
    ("bucket", "multiplier", "reason"),
    [
        ("sangat_buruk", Decimal(0), "probability_bucket_no_trade"),
        ("buruk", Decimal("0.25"), "ok"),
        ("bagus", Decimal("0.5"), "ok"),
        ("sangat_bagus", Decimal("1.0"), "ok"),
    ],
)
def test_allowed_bucket_multipliers(
    bucket: str, multiplier: Decimal, reason: str
) -> None:
    res = evaluate_probability_contract(_evidence(bucket=bucket, multiplier=multiplier))
    assert res.reason_code == reason
    if reason == "ok":
        assert res.allowed is True
        assert res.multiplier == multiplier
    else:
        assert res.allowed is False


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "",
        "unknown",
        Decimal("-0.25"),
        Decimal("0.75"),
        Decimal("1.25"),
        Decimal(2),
    ],
)
def test_rejects_missing_or_invalid_multiplier(bad: object) -> None:
    res = evaluate_probability_contract(_evidence(multiplier=bad))
    assert res.allowed is False
    assert res.reason_code == "score_missing_or_invalid_multiplier"


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("s1_status", "UNKNOWN", "s1_not_pinned"),
        ("s1_status", "PARTIAL", "s1_not_pinned"),
        ("session_verified", False, "session_unverified"),
        ("cost_model_complete", False, "cost_model_incomplete"),
        ("monotonicity_pass", False, "monotonicity_not_proven"),
        ("net_after_s1_pass", False, "net_after_s1_not_proven"),
        ("sample_n", 99, "sample_insufficient"),
        ("min_sample_n", 0, "sample_invalid"),
        ("sample_n", True, "sample_invalid"),
    ],
)
def test_rejects_uncalibrated_or_incomplete_evidence(
    field: str, value: object, reason: str
) -> None:
    ev = replace(_evidence(), **{field: value})
    res = evaluate_probability_contract(ev)
    assert res.allowed is False
    assert res.reason_code == reason


@pytest.mark.parametrize(
    "field",
    ["instrument_id", "venue_symbol", "lane_id", "score_version", "bucket"],
)
def test_rejects_bad_identity(field: str) -> None:
    ev = replace(_evidence(), **{field: ""})
    res = evaluate_probability_contract(ev)
    assert res.allowed is False
    assert res.reason_code == "identity_incomplete"
