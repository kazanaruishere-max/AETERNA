"""Fail-closed probability multiplier contract (pure, deterministic).

This module validates whether a lane-specific probability score is eligible to
scale risk. It does NOT calibrate scores, compute lots, read MT5, or place
orders. Calibration/evidence is supplied by callers and must already be proven.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

_ALLOWED_MULTIPLIERS = {Decimal(0), Decimal("0.25"), Decimal("0.5"), Decimal(1)}
_S1_PINNED = {"PINNED", "S1_PINNED"}
# ponytail: no bucket->multiplier mapping here; each lane spec owns it. Add a
# per-lane map when calibrated lane artifacts land, not before.


@dataclass(frozen=True)
class ProbabilityEvidence:
    """Lane calibration evidence required before any multiplier is usable."""

    instrument_id: str
    venue_symbol: str
    lane_id: str
    score_version: str
    bucket: str
    multiplier: object
    s1_status: str
    session_verified: bool
    cost_model_complete: bool
    monotonicity_pass: bool
    net_after_s1_pass: bool
    sample_n: int
    min_sample_n: int


@dataclass(frozen=True)
class ProbabilityDecision:
    """Immutable decision for audit logs/tests."""

    allowed: bool
    reason_code: str
    multiplier: Decimal = Decimal(0)


def _reject(reason: str) -> ProbabilityDecision:
    return ProbabilityDecision(allowed=False, reason_code=reason)


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _multiplier(value: object) -> Decimal | None:
    dec: Decimal | None = None
    try:
        parsed = Decimal(str(value))
        if parsed.is_finite() and parsed in _ALLOWED_MULTIPLIERS:
            dec = parsed
    except (InvalidOperation, ValueError, TypeError):
        dec = None
    return dec


def _identity_ok(ev: ProbabilityEvidence) -> bool:
    fields = (
        ev.instrument_id,
        ev.venue_symbol,
        ev.lane_id,
        ev.score_version,
        ev.bucket,
    )
    return all(_text(v) for v in fields)


def _evidence_ok(ev: ProbabilityEvidence) -> str | None:
    if type(ev.sample_n) is not int:
        return "sample_invalid"
    if type(ev.min_sample_n) is not int:
        return "sample_invalid"
    if ev.min_sample_n <= 0:
        return "sample_invalid"
    if ev.sample_n < ev.min_sample_n:
        return "sample_insufficient"
    if _text(ev.s1_status).upper() not in _S1_PINNED:
        return "s1_not_pinned"
    if ev.session_verified is not True:
        return "session_unverified"
    if ev.cost_model_complete is not True:
        return "cost_model_incomplete"
    if ev.monotonicity_pass is not True:
        return "monotonicity_not_proven"
    if ev.net_after_s1_pass is not True:
        return "net_after_s1_not_proven"
    return None


def evaluate_probability_contract(ev: ProbabilityEvidence) -> ProbabilityDecision:
    """Validate one calibrated multiplier contract; fail closed on any gap."""

    mult = _multiplier(ev.multiplier)
    if mult is None:
        return _reject("score_missing_or_invalid_multiplier")
    if not _identity_ok(ev):
        return _reject("identity_incomplete")
    reason = _evidence_ok(ev)
    if reason is not None:
        return _reject(reason)
    if mult == Decimal(0):
        return ProbabilityDecision(False, "probability_bucket_no_trade", mult)
    return ProbabilityDecision(True, "ok", mult)
