"""Guard tests for the Stage A E2E canary script (no MT5, no orders).

Module: tests.test_e2e_canary_guards
Owner: aeterna-verifier
Tier: A
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from scripts.run_e2e_canary import (
    CanaryAbort,
    assert_flat,
    assert_lot_is_minimum,
    assert_min_rr,
    build_canary_prices,
    clamp_stop_distance,
)


def test_clamp_respects_broker_stop_level() -> None:
    # distance below broker minimum must be raised
    assert clamp_stop_distance(0.5, stops_level_pts=100.0, point=0.01) == pytest.approx(1.01)
    # distance above minimum is preserved
    assert clamp_stop_distance(5.0, stops_level_pts=100.0, point=0.01) == pytest.approx(5.0)


def test_assert_flat_rejects_existing_position() -> None:
    assert_flat([])
    with pytest.raises(CanaryAbort, match="open_position_exists"):
        assert_flat([SimpleNamespace(ticket=12345)])


def test_lot_must_equal_broker_minimum() -> None:
    assert_lot_is_minimum(0.01, 0.01)
    with pytest.raises(CanaryAbort, match="lot_must_be_positive"):
        assert_lot_is_minimum(0.0, 0.01)
    with pytest.raises(CanaryAbort, match="lot_must_equal_min_lot"):
        assert_lot_is_minimum(0.05, 0.01)


def test_min_rr_guard() -> None:
    assert_min_rr(entry=100.0, sl=99.0, tp=102.0)
    with pytest.raises(CanaryAbort, match="min_rr_violated"):
        assert_min_rr(entry=100.0, sl=99.0, tp=101.5)


def test_build_canary_prices_keeps_rr_and_rounding() -> None:
    entry, sl, tp = build_canary_prices(
        ask=3651.8765,
        atr=34.0,
        digits=3,
        stops_level_pts=0.0,
        point=0.001,
    )
    assert entry == pytest.approx(3651.877)
    assert sl == pytest.approx(3651.877 - 2.25 * 34.0, abs=1e-3)
    risk = entry - sl
    assert (tp - entry) / risk == pytest.approx(3.0, abs=1e-6)
