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
"""Offline tests for M1 depth probe time helpers."""
from __future__ import annotations

from datetime import UTC, datetime

from scripts.probe_xauusd_m1_depth import month_windows, to_server_naive


def test_server_offset_is_plus_seven() -> None:
    t = datetime(2026, 12, 14, 2, 0, tzinfo=UTC)
    assert to_server_naive(t) == datetime(2026, 12, 14, 9, 0)


def test_month_windows_chunked() -> None:
    now = datetime(2026, 3, 15, tzinfo=UTC)
    wins = month_windows(now)
    assert wins[0][0].year == 2022
    assert wins[-1][0].strftime("%Y-%m") == "2026-03"
    assert len(wins) == (2026 - 2022) * 12 + 3
