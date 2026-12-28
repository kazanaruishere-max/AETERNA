# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportArgumentType=false
"""USDJPY H1 London Session Momentum NO_TP EOD-Flat Strategy (BASELINE_4).

Exact 1:1 parity with `scripts/research_falsify_eda_top3.py` (`aeafd4b`):
  - Wilder ATR(14) via `engine.analysis_engine.python.indicators.calculate_atr`
  - IANA DST-safe `Europe/London` 07:00 & 08:00 local-time bars
  - `move = close[08:00] - open[07:00]`, trigger iff `abs(move) > 0.75 * ATR_14[08:00]`
  - Max 1 signal per London date; max 1 trade/day
  - `SL = 1.5 * ATR_14`, `TP = None (0.0)`, intraday-flat EOD before FundingPips cutoff
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from engine.analysis_engine.python.indicators import calculate_atr
from instruments.xauusd.strategies.h4_calibrated import CalibratedSignal, make_no_signal
from instruments.xauusd.strategies.volatility_breakout import SignalType


def compute_london_session_momentum_signals(
    df: pd.DataFrame,
    atr: np.ndarray,
    *,
    mom_threshold: float = 0.75,
    london_tz: str = "Europe/London",
    open_hour: int = 7,
    close_hour: int = 8,
) -> np.ndarray:
    """Causal London first-2h momentum signal array matching `aeafd4b` identically."""
    n = len(df)
    sig = np.zeros(n, dtype=int)
    if n < 2:
        return sig

    if "ts_utc" in df.columns:
        ts_utc = pd.to_datetime(df["ts_utc"], utc=True)
    elif "timestamp_utc" in df.columns:
        ts_utc = pd.to_datetime(df["timestamp_utc"], utc=True)
    else:
        raise ValueError("DataFrame requires 'ts_utc' or 'timestamp_utc' column")

    o = df["open"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    ldn_ts = ts_utc.dt.tz_convert(ZoneInfo(london_tz))
    ldn_dates = ldn_ts.dt.date.to_numpy()
    ldn_hours = ldn_ts.dt.hour.to_numpy(dtype=np.int32)

    day_bars: dict[Any, list[int]] = {}
    for idx_i, d in enumerate(ldn_dates):
        if ldn_hours[idx_i] in (open_hour, close_hour):
            day_bars.setdefault(d, []).append(idx_i)

    for idxs in day_bars.values():
        if len(idxs) < 2:
            continue
        i0, i1 = idxs[0], idxs[1]
        if ldn_hours[i0] != open_hour or ldn_hours[i1] != close_hour:
            continue
        atr_v = float(atr[i1])
        if not math.isfinite(atr_v) or atr_v <= 0.0:
            continue
        move = float(c[i1] - o[i0])
        if abs(move) > mom_threshold * atr_v:
            sig[i1] = 1 if move > 0.0 else -1
    return sig


class UsdjpyH1SessionMomentumNoTpEodStrategy:
    """USDJPY H1 London 07:00-08:00 local momentum, SL=1.5*ATR, NO_TP, intraday-flat EOD."""

    sleeve_id = "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD"
    strategy_id = "usdjpy_h1_session_momentum_notp_eod_v1"

    def __init__(
        self,
        *,
        atr_period: int = 14,
        mom_threshold: float = 0.75,
        sl_atr_mult: float = 1.5,
        london_tz: str = "Europe/London",
        open_hour: int = 7,
        close_hour: int = 8,
        max_hold_bars: int = 24,
        exit_mode: str = "NO_TP_EOD_FLAT",
    ) -> None:
        self.atr_period = int(atr_period)
        self.mom_threshold = float(mom_threshold)
        self.sl_atr_mult = float(sl_atr_mult)
        self.london_tz = str(london_tz)
        self.open_hour = int(open_hour)
        self.close_hour = int(close_hour)
        self.max_hold_bars = int(max_hold_bars)
        self.exit_mode = str(exit_mode)
        # Validate IANA timezone eagerly (fail-fast).
        ZoneInfo(self.london_tz)

    @classmethod
    def from_ssot_config(
        cls, config_path: Path | str | None = None
    ) -> UsdjpyH1SessionMomentumNoTpEodStrategy:
        """Construct strictly from `baseline4_sleeves.USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD`."""
        from engine.shared.cost_model import load_baseline4_sleeve_spec

        spec = load_baseline4_sleeve_spec(cls.sleeve_id, config_path=config_path)
        return cls(
            atr_period=int(spec.params["atr_period"]),
            mom_threshold=float(spec.params["mom_threshold"]),
            sl_atr_mult=float(spec.sl_atr_mult),
            london_tz=str(spec.params["session_timezone"]),
            open_hour=int(spec.params["session_open_hour"]),
            close_hour=int(spec.params["session_close_hour"]),
            max_hold_bars=int(spec.max_hold_bars),
            exit_mode=spec.exit_policy,
        )

    def evaluate_signal(
        self,
        primary_df: pd.DataFrame,
        h4_df: pd.DataFrame | None = None,
        *,
        closed_only: bool = False,
    ) -> CalibratedSignal:
        """Evaluate zero-lookahead on closed H1 bar (-1 when closed_only, else -2)."""
        del h4_df
        min_bars = max(self.atr_period + 5, 25)
        if len(primary_df) < min_bars:
            return make_no_signal(self.strategy_id)

        h = primary_df["high"].astype(float)
        l = primary_df["low"].astype(float)
        c = primary_df["close"].astype(float)
        atr_arr = calculate_atr(h, l, c, self.atr_period).to_numpy(dtype=float)

        sigs = compute_london_session_momentum_signals(
            primary_df,
            atr_arr,
            mom_threshold=self.mom_threshold,
            london_tz=self.london_tz,
            open_hour=self.open_hour,
            close_hour=self.close_hour,
        )
        idx = -1 if closed_only else -2
        raw_sig = int(sigs[idx])
        if raw_sig == 0:
            return make_no_signal(self.strategy_id)

        atr_v = float(atr_arr[idx])
        if not math.isfinite(atr_v) or atr_v <= 0.0:
            return make_no_signal(self.strategy_id)

        sig = SignalType.BUY if raw_sig > 0 else SignalType.SELL
        if closed_only:
            entry = float(c.iloc[-1])
        else:
            entry = (
                float(primary_df["open"].astype(float).iloc[-1])
                if "open" in primary_df.columns
                else float(c.iloc[-2])
            )

        sl_d = self.sl_atr_mult * atr_v
        sl_px = entry - sl_d if sig == SignalType.BUY else entry + sl_d

        return CalibratedSignal(
            signal_type=sig,
            entry_price=entry,
            sl_price=sl_px,
            tp_price=0.0,  # Explicit NO_TP; closed by SL or intraday-flat EOD
            confidence_score=0.75,
            atr_value=atr_v,
            strategy_id=self.strategy_id,
            exit_mode=self.exit_mode,
            trail_after_r=0.0,
            trail_atr_mult=0.0,
            max_hold_bars=self.max_hold_bars,
        )
