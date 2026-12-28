# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportArgumentType=false
"""Calibrated NAS100 H1 NY-Session Donchian-20 + BE_TRAIL_1_5 Strategy (Task Packet #8/#9)."""

from __future__ import annotations

import math

import pandas as pd

from engine.analysis_engine.python.indicators import (
    calculate_adx,
    calculate_atr,
    calculate_donchian_channel,
)
from instruments.xauusd.strategies.h4_calibrated import CalibratedSignal, make_no_signal
from instruments.xauusd.strategies.volatility_breakout import SignalType


class Nas100H1NyDonchianStrategy:
    """NAS100 H1 Donchian(20) breakout during 13:00-20:00 UTC + ADX>=18 + BE_TRAIL_1_5."""

    strategy_id = "nas100_h1_donchian20_ny_be_trail_v1"

    def __init__(
        self,
        *,
        lookback_dc: int = 20,
        sl_atr_mult: float = 2.25,
        tp_rr: float = 2.5,
        min_adx: float = 18.0,
        ny_start_hour_utc: int = 13,
        ny_end_hour_utc: int = 20,
    ) -> None:
        self.lookback_dc = lookback_dc
        self.sl_atr_mult = sl_atr_mult
        self.tp_rr = tp_rr
        self.min_adx = min_adx
        self.ny_start_hour_utc = ny_start_hour_utc
        self.ny_end_hour_utc = ny_end_hour_utc

    def evaluate_signal(
        self,
        primary_df: pd.DataFrame,
        h4_df: pd.DataFrame | None = None,
        *,
        closed_only: bool = False,
    ) -> CalibratedSignal:
        """Evaluate zero-lookahead on closed H1 bar (-1 when closed_only, else -2)."""
        del h4_df
        if len(primary_df) < max(self.lookback_dc + 5, 25):
            return make_no_signal(self.strategy_id)

        idx = -1 if closed_only else -2
        ts_col = (
            "timestamp_utc"
            if "timestamp_utc" in primary_df.columns
            else ("time" if "time" in primary_df.columns else None)
        )
        if ts_col is not None:
            bar_ts = pd.to_datetime(primary_df[ts_col].iloc[idx], utc=True)
            hr = int(bar_ts.hour)
            if not (self.ny_start_hour_utc <= hr <= self.ny_end_hour_utc):
                return make_no_signal(self.strategy_id)

        h = primary_df["high"].astype(float)
        l = primary_df["low"].astype(float)
        c = primary_df["close"].astype(float)

        atr_s = calculate_atr(h, l, c, 14)
        _, _, _, adx_s = calculate_adx(h, l, c, 14)
        up_s, _, lo_s = calculate_donchian_channel(h, l, self.lookback_dc)
        close_v = float(c.iloc[idx])
        atr_v = float(atr_s.iloc[idx])
        adx_v = float(adx_s.iloc[idx])
        up_v = float(up_s.iloc[idx])
        lo_v = float(lo_s.iloc[idx])

        if (
            not all(math.isfinite(x) for x in (close_v, atr_v, adx_v, up_v, lo_v))
            or atr_v <= 0.0
            or adx_v < self.min_adx
        ):
            return make_no_signal(self.strategy_id)

        sig: SignalType | None = None
        if close_v > up_v:
            sig = SignalType.BUY
        elif close_v < lo_v:
            sig = SignalType.SELL
        if sig is None:
            return make_no_signal(self.strategy_id)

        sl_d = self.sl_atr_mult * atr_v
        tp_d = self.tp_rr * sl_d
        entry = float(c.iloc[-1])
        sl_px = entry - sl_d if sig == SignalType.BUY else entry + sl_d
        tp_px = entry + tp_d if sig == SignalType.BUY else entry - tp_d
        conf = max(0.50, min(0.92, 0.50 + max(0.0, adx_v - 16.0) * 0.012))

        return CalibratedSignal(
            signal_type=sig,
            entry_price=entry,
            sl_price=sl_px,
            tp_price=tp_px,
            confidence_score=round(conf, 4),
            atr_value=atr_v,
            strategy_id=self.strategy_id,
            max_hold_bars=36,
        )
