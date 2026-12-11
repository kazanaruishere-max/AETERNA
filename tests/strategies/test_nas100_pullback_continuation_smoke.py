# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownParameterType=false
"""Smoke test: deterministic NAS100 pullback-continuation on one VERIFIED_SESSION day.

No walk-forward, no S1 cost claim, no runtime wiring.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from instruments.nas100.strategies.pullback_continuation import evaluate_day

CAL_PATH = Path(
    "data/calendar_archive/ustecm_empirical_session_calendar_2022_2026.json"
)
M15_PATH = Path("data/historical/ustecm_m15.parquet")
H4_PATH = Path("data/historical/ustecm_h4.parquet")


@pytest.mark.skipif(
    not (CAL_PATH.exists() and M15_PATH.exists() and H4_PATH.exists()),
    reason="local NAS100 data not present",
)
def test_verified_day_2026_11_17_is_deterministic() -> None:
    with open(CAL_PATH, encoding="utf-8") as f:
        cal = json.load(f)
    row = next(r for r in cal["rows"] if r["date"] == "2026-11-17")
    assert row["classification"] == "VERIFIED_SESSION"
    m15 = pd.read_parquet(M15_PATH)
    h4 = pd.read_parquet(H4_PATH)
    a = evaluate_day(m15, h4, "2026-11-17")
    b = evaluate_day(m15, h4, "2026-11-17")
    assert a == b
    assert len(a) == 8
    for s in a:
        assert s.signal_type.value == "SELL"
        assert s.stop_loss > s.entry_price
        rr = (s.entry_price - s.take_profit) / (s.stop_loss - s.entry_price)
        assert abs(rr - 2.0) < 1e-3
        assert s.invalidation_level < s.stop_loss
        assert s.trigger_time_utc >= "2026-11-17 00:30:00+00:00"
        assert s.trigger_time_utc <= "2026-11-17 21:15:00+00:00"
