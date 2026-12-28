"""Unit tests for scripts/audit_swap_xau_nas.py (rollover counting & swap math)."""

from __future__ import annotations

from datetime import UTC, datetime

from scripts.audit_swap_xau_nas import (
    NAS_SWAP,
    XAU_SWAP,
    block_mc_dd_50k,
    compute_swap_px,
    count_rollovers,
)


def _ep(y: int, m: int, d: int, hh: int = 12) -> int:
    return int(datetime(y, m, d, hh, 0, tzinfo=UTC).timestamp())


def test_xau_wednesday_triple_swap() -> None:
    # 2026-12-16 is Wednesday (weekday=2 -> MT5 swap_rollover3days=3)
    swap_px, nights, triples, units = compute_swap_px(_ep(2026, 12, 16), _ep(2026, 12, 18), 1, XAU_SWAP)
    assert nights == 2
    assert triples == 1
    assert units == 4  # Wed (3) + Thu (1)
    assert abs(swap_px - (-477.8 * 0.001 * 4)) < 1e-9

    short_px, _, _, _ = compute_swap_px(_ep(2026, 12, 16), _ep(2026, 12, 18), -1, XAU_SWAP)
    assert short_px == 0.0


def test_nas_friday_triple_swap_and_intraday_zero() -> None:
    # Same UTC day -> 0 nights, 0 swap
    nights, triples, units = count_rollovers(_ep(2026, 12, 18, 13), _ep(2026, 12, 18, 20), NAS_SWAP.triple_python_weekday)
    assert (nights, triples, units) == (0, 0, 0)

    # 2026-12-18 is Friday (weekday=4 -> MT5 swap_rollover3days=5)
    swap_px, nights, triples, units = compute_swap_px(_ep(2026, 12, 18, 14), _ep(2026, 12, 19, 14), 1, NAS_SWAP)
    assert (nights, triples, units) == (1, 1, 3)
    assert abs(swap_px - (-583.2 * 0.01 * 3)) < 1e-9


def test_block_mc_dd_is_deterministic() -> None:
    series = [1.5 if i % 3 == 0 else -1.0 for i in range(60)]
    a = block_mc_dd_50k(series, risk_pct=0.0025, n_paths=100, block=5, seed=7)
    b = block_mc_dd_50k(series, risk_pct=0.0025, n_paths=100, block=5, seed=7)
    assert a == b
    assert a["status"] == "OK"
    assert a["p95_max_dd_pct"] >= a["p50_max_dd_pct"]
