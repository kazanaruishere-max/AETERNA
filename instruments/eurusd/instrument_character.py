# pyright: reportMissingTypeStubs=false
"""Instrument character profiler for EURUSD (5-digit FX, delegates to SSoT)."""

from __future__ import annotations

import pandas as pd

from engine.analysis_engine.python.character_profiler import (
    HORIZONS_MIN,
    DriftRow,
    DynamicsSummary,
    HorizonExcursionRow,
    HourlyRow,
    InstrumentCharacterProfile,
)
from engine.analysis_engine.python.character_profiler import (
    build_profile as _build_profile,
)

SESSION_MARKS_UTC = (7, 8, 13)
POINT_SIZE = 0.00001
DEFAULT_SPREAD_PTS = 8.0

__all__ = [
    "DEFAULT_SPREAD_PTS",
    "HORIZONS_MIN",
    "POINT_SIZE",
    "SESSION_MARKS_UTC",
    "DriftRow",
    "DynamicsSummary",
    "HorizonExcursionRow",
    "HourlyRow",
    "InstrumentCharacterProfile",
    "build_profile",
]


def build_profile(
    m15: pd.DataFrame, instrument_id: str = "EURUSD"
) -> InstrumentCharacterProfile:
    """Build descriptive character profile for EURUSD from M15 bars."""
    return _build_profile(
        m15,
        instrument_id=instrument_id,
        point_size=POINT_SIZE,
        default_spread_pts=DEFAULT_SPREAD_PTS,
        session_marks_utc=SESSION_MARKS_UTC,
    )
