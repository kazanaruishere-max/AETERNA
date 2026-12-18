# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
"""Unit tests for Task Packet #2: 4-instrument SSoT profiler, (date, hour) dedupe, EURUSD macro CSV, and BTC H1/H4 resampling."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from engine.analysis_engine.python.character_profiler import InstrumentCharacterProfile
from instruments.btcusd.instrument_character import build_profile as profile_btcusd
from instruments.btcusd.strategies.post_open_failed_continuation_v1 import (
    generate_candidates as btc_generate_candidates,
)
from instruments.btcusd.strategies.post_open_failed_continuation_v1 import (
    prepare_m15 as btc_prepare_m15,
)
from instruments.eurusd.instrument_character import build_profile as profile_eurusd
from instruments.eurusd.macro_features.provider import CsvBackedEurusdMacroProvider
from instruments.nas100.instrument_character import build_profile as profile_nas100
from instruments.xauusd.instrument_character import build_profile as profile_xauusd
from instruments.xauusd.strategies.overlap_expansion_fade_v1 import (
    generate_overlap_candidates,
)
from instruments.xauusd.strategies.overlap_expansion_fade_v1 import (
    prepare_m15 as xau_prepare_m15,
)
from scripts.profile_four_instruments import resample_ohlcv_utc


def _synthetic_m15(days: int = 3, base_price: float = 100.0) -> pd.DataFrame:
    start = datetime(2025, 1, 6, 0, 0, tzinfo=UTC)
    rows: list[dict[str, object]] = []
    price = base_price
    for i in range(days * 96):
        ts = start + timedelta(minutes=15 * i)
        delta = 0.5 if i % 2 == 0 else -0.35
        open_px = price
        close_px = price + delta
        rows.append(
            {
                "timestamp_utc": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "open": open_px,
                "high": max(open_px, close_px) + 0.4,
                "low": min(open_px, close_px) - 0.4,
                "close": close_px,
                "tick_volume": 100,
                "spread": 10.0,
            }
        )
        price = close_px
    return pd.DataFrame(rows)


@pytest.mark.parametrize(
    ("fn", "expected_id"),
    [
        (profile_xauusd, "XAUUSD"),
        (profile_eurusd, "EURUSD"),
        (profile_nas100, "NAS100"),
        (profile_btcusd, "BTCUSD"),
    ],
)
def test_four_instrument_profilers_emit_dynamics_and_excursions(
    fn: Callable[[pd.DataFrame], InstrumentCharacterProfile], expected_id: str
) -> None:
    df = _synthetic_m15(days=4, base_price=2000.0 if expected_id != "EURUSD" else 1.1)
    prof = fn(df)
    assert prof.instrument_id == expected_id
    assert prof.n_bars == 4 * 96
    assert prof.dynamics is not None
    assert prof.dynamics.median_atr14 > 0.0
    assert prof.dynamics.cost_to_atr_pct >= 0.0
    assert len(prof.excursions) == 5


def test_resample_ohlcv_utc_h1_and_h4() -> None:
    df = _synthetic_m15(days=2)
    h1 = resample_ohlcv_utc(df, "1h")
    h4 = resample_ohlcv_utc(df, "4h")
    assert len(h1) == 48
    assert len(h4) == 12
    assert list(h1.columns) == ["timestamp_utc", "open", "high", "low", "close", "tick_volume", "spread"]


def test_used_hours_keyed_by_date_and_hour_across_multiple_days() -> None:
    # Build 2 consecutive days with identical climax bars at 13:00 UTC (XAU) and 14:00 UTC (BTC)
    start = datetime(2025, 1, 6, 0, 0, tzinfo=UTC)
    rows: list[dict[str, object]] = []
    for day in range(2):
        for bar in range(96):
            ts = start + timedelta(days=day, minutes=15 * bar)
            h, m = ts.hour, ts.minute
            if h in (13, 14) and m == 0:
                # Big bullish climax candle (close near high, huge range)
                o, hi, lo, c = 100.0, 110.0, 100.0, 109.5
            elif h == 14 and m in (15, 30, 45):
                # Failed continuation for BTC SHORT thesis (all closes <= 109.5)
                o, hi, lo, c = 109.0, 109.2, 108.5, 108.8
            elif h == 15 and m == 0:
                o, hi, lo, c = 108.9, 109.1, 108.4, 108.6
            else:
                o, hi, lo, c = 100.0, 100.5, 99.5, 100.1
            rows.append(
                {
                    "timestamp_utc": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "open": o,
                    "high": hi,
                    "low": lo,
                    "close": c,
                }
            )
    df = pd.DataFrame(rows)
    xau_cands = generate_overlap_candidates(xau_prepare_m15(df))
    btc_cands = btc_generate_candidates(btc_prepare_m15(df))
    assert len(xau_cands) == 2, f"Expected 1 candidate per day (2 total), got {len(xau_cands)}"
    assert len(btc_cands) == 2, f"Expected 1 candidate per day (2 total), got {len(btc_cands)}"


def test_csv_backed_eurusd_macro_provider_zero_lookahead() -> None:
    csv_path = Path("data/macro/eurusd/fed_ecb_policy_rates.csv")
    if not csv_path.is_file():
        pytest.skip("EURUSD macro CSV absent")
    provider = CsvBackedEurusdMacroProvider(csv_path)
    snap_2022 = provider.get_rate_differential("2022-08-01T00:00:00Z")
    assert snap_2022.ecb_deposit_pct == pytest.approx(0.0)
    assert snap_2022.fed_midpoint_pct == pytest.approx(2.375)
    assert snap_2022.fed_ecb_spread_pct == pytest.approx(2.375)
    hist = provider.get_historical_macro_features("2022-01-01", "2022-12-31")
    assert len(hist) > 0
