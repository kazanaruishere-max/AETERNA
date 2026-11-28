"""Unit tests for deterministic multi-instrument DecisionRouter (TASK-ASSET-04).

Module: tests.runtime.test_decision_router
Responsibility: Verify ADR-027 deterministic arbitration ranking, input-order invariance,
                max_concurrent_positions enforcement, and arbitration_lost schema/model support.
Owner: aeterna-verifier
Tier: Tier A
"""

from __future__ import annotations

import sqlite3
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any, get_args

import pytest

from engine.models import BlockedReason
from engine.runtime.runtime_service import (
    RouterBlocked,
    RouterCandidate,
    RouterDecision,
    route_candidates,
)

_SCHEMA_PATH = Path(__file__).resolve().parents[2] / "db" / "schema.sql"


def _make_candidate(
    instrument_id: str = "EURUSD",
    venue_symbol: str = "EURUSDm",
    projected_margin_utilization: float = 0.10,
    spread_cost_to_atr: float = 0.08,
    h4_regime_confidence: float = 0.75,
    strategy_id: str = "volatility_breakout_v1",
) -> RouterCandidate:
    """Construct a valid immutable RouterCandidate for offline arbitration tests."""
    return RouterCandidate(
        instrument_id=instrument_id,
        venue_symbol=venue_symbol,
        projected_margin_utilization=projected_margin_utilization,
        spread_cost_to_atr=spread_cost_to_atr,
        h4_regime_confidence=h4_regime_confidence,
        strategy_id=strategy_id,
    )


def test_input_order_invariance_eurusd_vs_nas100() -> None:
    """Candidate lists [EURUSD, NAS100] and [NAS100, EURUSD] produce identical winner and blocked."""
    eurusd = _make_candidate(
        instrument_id="EURUSD",
        venue_symbol="EURUSDm",
        projected_margin_utilization=0.12,
        spread_cost_to_atr=0.09,
        h4_regime_confidence=0.80,
    )
    nas100 = _make_candidate(
        instrument_id="NAS100",
        venue_symbol="USTECm",
        projected_margin_utilization=0.18,
        spread_cost_to_atr=0.05,
        h4_regime_confidence=0.90,
    )

    decision_ab = route_candidates([eurusd, nas100], active_positions=0)
    decision_ba = route_candidates([nas100, eurusd], active_positions=0)

    assert decision_ab == decision_ba
    assert decision_ab.winner == eurusd
    assert decision_ab.blocked == (
        RouterBlocked(candidate=nas100, reason="arbitration_lost"),
    )


@pytest.mark.parametrize("active_positions", [1, 2])
def test_active_positions_blocks_all_with_max_concurrent_exceeded(
    active_positions: int,
) -> None:
    """When active_positions >= 1, all candidates are blocked with max_concurrent_exceeded."""
    eurusd = _make_candidate(instrument_id="EURUSD", venue_symbol="EURUSDm")
    nas100 = _make_candidate(instrument_id="NAS100", venue_symbol="USTECm")

    decision_ab = route_candidates([eurusd, nas100], active_positions=active_positions)
    decision_ba = route_candidates([nas100, eurusd], active_positions=active_positions)

    assert decision_ab.winner is None
    assert decision_ab == decision_ba
    assert len(decision_ab.blocked) == 2
    assert all(item.reason == "max_concurrent_exceeded" for item in decision_ab.blocked)
    assert {item.candidate for item in decision_ab.blocked} == {eurusd, nas100}


@pytest.mark.parametrize("active_positions", [0, 1])
def test_empty_candidates_returns_no_winner_and_empty_blocked(
    active_positions: int,
) -> None:
    """Empty candidate sequence returns winner=None and blocked=()."""
    decision = route_candidates([], active_positions=active_positions)

    assert decision == RouterDecision(winner=None, blocked=())
    assert decision.winner is None
    assert decision.blocked == ()


def test_lower_projected_margin_utilization_wins() -> None:
    """Lowest projected_margin_utilization wins even if other metrics are worse."""
    safer = _make_candidate(
        instrument_id="XAUUSD",
        venue_symbol="XAUUSDm",
        projected_margin_utilization=0.05,
        spread_cost_to_atr=0.25,
        h4_regime_confidence=0.55,
    )
    higher_margin = _make_candidate(
        instrument_id="EURUSD",
        venue_symbol="EURUSDm",
        projected_margin_utilization=0.15,
        spread_cost_to_atr=0.02,
        h4_regime_confidence=0.95,
    )

    decision = route_candidates([higher_margin, safer], active_positions=0)

    assert decision.winner == safer
    assert decision.blocked == (
        RouterBlocked(candidate=higher_margin, reason="arbitration_lost"),
    )


def test_spread_cost_to_atr_breaks_margin_tie() -> None:
    """Lowest spread_cost_to_atr breaks tie on projected_margin_utilization."""
    cheaper_spread = _make_candidate(
        instrument_id="NAS100",
        venue_symbol="USTECm",
        projected_margin_utilization=0.10,
        spread_cost_to_atr=0.04,
        h4_regime_confidence=0.60,
    )
    wider_spread = _make_candidate(
        instrument_id="EURUSD",
        venue_symbol="EURUSDm",
        projected_margin_utilization=0.10,
        spread_cost_to_atr=0.12,
        h4_regime_confidence=0.95,
    )

    decision = route_candidates([wider_spread, cheaper_spread], active_positions=0)

    assert decision.winner == cheaper_spread
    assert decision.blocked == (
        RouterBlocked(candidate=wider_spread, reason="arbitration_lost"),
    )


def test_h4_regime_confidence_breaks_margin_and_spread_tie() -> None:
    """Highest h4_regime_confidence breaks tie when margin and spread_cost_to_atr match."""
    higher_conf = _make_candidate(
        instrument_id="XAUUSD",
        venue_symbol="XAUUSDm",
        projected_margin_utilization=0.10,
        spread_cost_to_atr=0.08,
        h4_regime_confidence=0.88,
    )
    lower_conf = _make_candidate(
        instrument_id="EURUSD",
        venue_symbol="EURUSDm",
        projected_margin_utilization=0.10,
        spread_cost_to_atr=0.08,
        h4_regime_confidence=0.72,
    )

    decision = route_candidates([lower_conf, higher_conf], active_positions=0)

    assert decision.winner == higher_conf
    assert decision.blocked == (
        RouterBlocked(candidate=lower_conf, reason="arbitration_lost"),
    )


def test_lexicographic_instrument_id_breaks_tie() -> None:
    """Lexicographic instrument_id breaks tie when margin, spread, and confidence match."""
    eurusd = _make_candidate(
        instrument_id="EURUSD",
        venue_symbol="EURUSDm",
        strategy_id="strat_z",
    )
    nas100 = _make_candidate(
        instrument_id="NAS100",
        venue_symbol="USTECm",
        strategy_id="strat_a",
    )

    decision_ab = route_candidates([eurusd, nas100], active_positions=0)
    decision_ba = route_candidates([nas100, eurusd], active_positions=0)

    assert decision_ab == decision_ba
    assert decision_ab.winner == eurusd
    assert decision_ab.blocked == (
        RouterBlocked(candidate=nas100, reason="arbitration_lost"),
    )


def test_lexicographic_strategy_id_breaks_final_tie() -> None:
    """Lexicographic strategy_id breaks tie when all preceding criteria and instrument_id match."""
    strat_a = _make_candidate(
        instrument_id="EURUSD",
        venue_symbol="EURUSDm",
        strategy_id="alpha_breakout_v1",
    )
    strat_b = _make_candidate(
        instrument_id="EURUSD",
        venue_symbol="EURUSDm",
        strategy_id="beta_reversion_v1",
    )

    decision_ab = route_candidates([strat_a, strat_b], active_positions=0)
    decision_ba = route_candidates([strat_b, strat_a], active_positions=0)

    assert decision_ab == decision_ba
    assert decision_ab.winner == strat_a
    assert decision_ab.blocked == (
        RouterBlocked(candidate=strat_b, reason="arbitration_lost"),
    )


def test_all_multiple_losers_receive_arbitration_lost() -> None:
    """With multiple candidates and no active positions, every non-winner gets arbitration_lost."""
    c1 = _make_candidate(
        instrument_id="XAUUSD",
        venue_symbol="XAUUSDm",
        projected_margin_utilization=0.05,
    )
    c2 = _make_candidate(
        instrument_id="EURUSD",
        venue_symbol="EURUSDm",
        projected_margin_utilization=0.10,
    )
    c3 = _make_candidate(
        instrument_id="NAS100",
        venue_symbol="USTECm",
        projected_margin_utilization=0.15,
    )
    original_input = [c3, c1, c2]
    snapshot = list(original_input)

    decision = route_candidates(original_input, active_positions=0)

    assert original_input == snapshot
    assert decision.winner == c1
    assert decision.blocked == (
        RouterBlocked(candidate=c2, reason="arbitration_lost"),
        RouterBlocked(candidate=c3, reason="arbitration_lost"),
    )
    assert all(item.reason == "arbitration_lost" for item in decision.blocked)


def test_blocked_reason_and_schema_check_accept_arbitration_lost() -> None:
    """BlockedReason Literal and db/schema.sql CHECK constraint both accept arbitration_lost."""
    assert "arbitration_lost" in get_args(BlockedReason)

    schema_sql = _SCHEMA_PATH.read_text(encoding="utf-8")
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(schema_sql)
        conn.execute(
            """
            INSERT INTO blocked_signals (
                timestamp_utc, pair, direction, strategy_selected,
                reason_blocked, confidence_at_time, would_be_entry_price, current_spread
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                "2026-11-28T00:00:00Z",
                "USTECm",
                "LONG",
                "volatility_breakout_v1",
                "arbitration_lost",
                0.80,
                21000.0,
                1.5,
            ),
        )
        row = conn.execute(
            "SELECT reason_blocked FROM blocked_signals WHERE pair = 'USTECm';"
        ).fetchone()
        assert row == ("arbitration_lost",)

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO blocked_signals (
                    timestamp_utc, pair, direction, strategy_selected,
                    reason_blocked, confidence_at_time, would_be_entry_price, current_spread
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    "2026-11-28T00:15:00Z",
                    "EURUSDm",
                    "SHORT",
                    "volatility_breakout_v1",
                    "invalid_reason_not_in_check",
                    0.50,
                    1.05,
                    0.2,
                ),
            )
    finally:
        conn.close()


def test_router_types_are_immutable_and_validate_boundaries() -> None:
    """Router types are frozen and reject invalid boundary values."""
    cand = _make_candidate()
    decision = route_candidates([cand], active_positions=0)
    mutable_cand: Any = cand
    mutable_decision: Any = decision

    with pytest.raises(FrozenInstanceError):
        mutable_cand.instrument_id = "XAUUSD"
    with pytest.raises(FrozenInstanceError):
        mutable_decision.winner = None

    with pytest.raises(ValueError, match="active_positions"):
        route_candidates([cand], active_positions=-1)
    with pytest.raises(ValueError, match="active_positions"):
        route_candidates([cand], active_positions=True)
    with pytest.raises(ValueError, match="projected_margin_utilization"):
        _make_candidate(projected_margin_utilization=float("nan"))
    with pytest.raises(ValueError, match="instrument_id"):
        _make_candidate(instrument_id="   ")
