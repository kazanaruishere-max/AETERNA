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
"""Offline tests for time-base probe constants/helpers (no MT5 calls)."""
from __future__ import annotations

from datetime import UTC, datetime

from scripts.probe_mt5_timebase import CANDIDATE_OFFSETS_H, SYMBOLS, _iso  # pyright: ignore[reportPrivateUsage]


def test_candidates_and_symbols() -> None:
    assert SYMBOLS == ("XAUUSDm", "BTCUSDm")
    assert set(CANDIDATE_OFFSETS_H) == {0, 2, 3, 7}


def test_epoch_to_utc_iso() -> None:
    ts = int(datetime(2026, 12, 14, 7, 0, 0, tzinfo=UTC).timestamp())
    assert _iso(ts) == "2026-12-14T07:00:00Z"
