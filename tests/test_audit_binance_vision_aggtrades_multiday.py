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
"""Offline tests for multiday aggregator constants (no network)."""
from __future__ import annotations

from datetime import date

from scripts.audit_binance_vision_aggtrades_multiday import BASE, DAYS, START


def test_frozen_window_and_base() -> None:
    assert START == date(2025, 1, 1)
    assert DAYS == 7
    assert BASE.endswith("/data/futures/um/daily/aggTrades/BTCUSDT")
