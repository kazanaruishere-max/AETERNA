# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportArgumentType=false
"""Calibrated XAUUSD H4 Donchian-16 + BE_TRAIL_1_5 Strategy (Task Packet #6/#9)."""

from __future__ import annotations

import math
from dataclasses import dataclass

import pandas as pd

from engine.analysis_engine.python.indicators import (
    calculate_adx,
    calculate_atr,
    calculate_donchian_channel,
)
from instruments.xauusd.strategies.volatility_breakout import SignalType


@dataclass(frozen=True)
class CalibratedSignal:
    """Immutable signal compatible with DataFrameStrategyAdapter."""

    signal_type: SignalType
    entry_price: float
    sl_price: float
    tp_price: float
    confidence_score: float
    atr_value: float
    strategy_id: str
    exit_mode: str = "BE_TRAIL_1_5"
    trail_after_r: float = 1.0
    trail_atr_mult: float = 1.5
    max_hold_bars: int = 48

    @property
    def stop_loss(self) -> float:
        """Loop B SignalLike compatibility alias for sl_price."""
        return self.sl_price

    @property
    def take_profit(self) -> float:
        """Loop B SignalLike compatibility alias for tp_price."""
        return self.tp_price


def make_no_signal(strategy_id: str) -> CalibratedSignal:
    return CalibratedSignal(
        signal_type=SignalType.NO_SIGNAL,
        entry_price=0.0,
        sl_price=0.0,
        tp_price=0.0,
        confidence_score=0.0,
        atr_value=0.0,
        strategy_id=strategy_id,
    )


class XauusdH4CalibratedStrategy:
    """XAUUSD H4 Donchian(16) breakout with SL=2.25*ATR, TP=3.0R, and BE+ATR trail."""

    strategy_id = "xauusd_h4_donchian16_be_trail_v1"

    def __init__(
        self,
        *,
        lookback_dc: int = 16,
        sl_atr_mult: float = 2.25,
        tp_rr: float = 3.0,
    ) -> None:
        self.lookback_dc = lookback_dc
        self.sl_atr_mult = sl_atr_mult
        self.tp_rr = tp_rr

    def evaluate_signal(
        self,
        primary_df: pd.DataFrame,
        h4_df: pd.DataFrame | None = None,
        *,
        closed_only: bool = False,
    ) -> CalibratedSignal:
        """Evaluate zero-lookahead on closed H4 bar (-1 when closed_only, else -2)."""
        min_bars = max(self.lookback_dc + 5, 25)
        if h4_df is not None:
            if len(h4_df) < min_bars:
                return make_no_signal(self.strategy_id)
            df = h4_df
        else:
            if len(primary_df) < min_bars:
                return make_no_signal(self.strategy_id)
            df = primary_df

        h = df["high"].astype(float)
        l = df["low"].astype(float)
        c = df["close"].astype(float)

        atr_s = calculate_atr(h, l, c, 14)
        _, _, _, adx_s = calculate_adx(h, l, c, 14)
        up_s, _, lo_s = calculate_donchian_channel(h, l, self.lookback_dc)

        idx = -1 if closed_only else -2
        close_v = float(c.iloc[idx])
        atr_v = float(atr_s.iloc[idx])
        adx_v = float(adx_s.iloc[idx])
        up_v = float(up_s.iloc[idx])
        lo_v = float(lo_s.iloc[idx])

        if (
            not all(math.isfinite(x) for x in (close_v, atr_v, adx_v, up_v, lo_v))
            or atr_v <= 0.0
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
        conf = max(0.50, min(0.92, 0.50 + max(0.0, adx_v - 15.0) * 0.012))

        return CalibratedSignal(
            signal_type=sig,
            entry_price=entry,
            sl_price=sl_px,
            tp_price=tp_px,
            confidence_score=round(conf, 4),
            atr_value=atr_v,
            strategy_id=self.strategy_id,
        )
