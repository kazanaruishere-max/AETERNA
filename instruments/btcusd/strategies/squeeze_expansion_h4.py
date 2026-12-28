# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportArgumentType=false
"""Calibrated BTCUSD H4 BTC_SQUEEZE_EXPANSION_V1 Strategy (WP-6).

Ported strictly from scripts/research_btcusd_alpha.py (`BTC_SQUEEZE_EXPANSION_V1`,
LB16, SL2.0, RR3.0, FIXED, Hurst>0.50, MH36) and
scripts/compare_exness_vs_prop_4sleeve.py with zero-lookahead evaluation on closed
H4 bar (-2).
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from engine.analysis_engine.python.character_profiler import _compute_hurst  # pyright: ignore[reportPrivateUsage]
from engine.analysis_engine.python.indicators import (
    calculate_adx,
    calculate_atr,
    calculate_donchian_channel,
    calculate_ema,
)
from instruments.xauusd.strategies.h4_calibrated import CalibratedSignal, make_no_signal
from instruments.xauusd.strategies.volatility_breakout import SignalType


def compute_btc_squeeze_signals(
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    *,
    lookback_dc: int = 16,
    ema_fast_period: int = 20,
    ema_slow_period: int = 50,
    hurst_min: float = 0.50,
    hurst_window: int = 128,
    atr_rank_window: int = 200,
    atr_rank_min_periods: int = 50,
    squeeze_lookback: int = 7,
    squeeze_rank_max: float = 0.35,
    start_bar: int = 140,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Compute causal BTC_SQUEEZE_EXPANSION_V1 arrays matching research_btcusd_alpha.py.

    Returns ``(signals, atr, adx, hurst)``.
    """
    h_s = pd.Series(np.asarray(highs, dtype=float))
    l_s = pd.Series(np.asarray(lows, dtype=float))
    c_s = pd.Series(np.asarray(closes, dtype=float))
    c_arr = c_s.to_numpy(dtype=float)
    n = len(c_arr)

    atr_s = calculate_atr(h_s, l_s, c_s, 14)
    atr_rank = (
        atr_s.rolling(atr_rank_window, min_periods=atr_rank_min_periods)
        .rank(pct=True)
        .to_numpy(dtype=float)
    )
    _, _, _, adx_s = calculate_adx(h_s, l_s, c_s, 14)
    up_s, _, lo_s = calculate_donchian_channel(h_s, l_s, lookback_dc)
    ema_fast = calculate_ema(c_s, ema_fast_period).to_numpy(dtype=float)
    ema_slow = calculate_ema(c_s, ema_slow_period).to_numpy(dtype=float)

    atr_arr = atr_s.to_numpy(dtype=float)
    adx_arr = adx_s.to_numpy(dtype=float)
    up_arr = up_s.to_numpy(dtype=float)
    lo_arr = lo_s.to_numpy(dtype=float)

    log_c = np.log(np.maximum(c_arr, 1e-12))
    hurst_arr = np.full(n, 0.50, dtype=float)
    h_start = max(hurst_window + 2, 130)
    for i in range(h_start, n):
        hurst_arr[i] = _compute_hurst(np.diff(log_c[i - hurst_window : i + 1]))

    sig = np.zeros(n, dtype=int)
    eff_start = max(lookback_dc + 10, start_bar)
    win_back = max(1, squeeze_lookback) - 1
    for i in range(eff_start, n):
        atr_v = float(atr_arr[i])
        adx_v = float(adx_arr[i])
        es_v = float(ema_slow[i])
        if (
            not math.isfinite(atr_v)
            or atr_v <= 0.0
            or not math.isfinite(adx_v)
            or not math.isfinite(es_v)
        ):
            continue
        sq_slice = atr_rank[max(0, i - win_back) : i + 1]
        if not np.any(np.isfinite(sq_slice)):
            continue
        recent_squeeze = bool(np.nanmin(sq_slice) <= squeeze_rank_max)
        if recent_squeeze and float(hurst_arr[i]) > hurst_min:
            ef_v = float(ema_fast[i])
            if not math.isfinite(ef_v):
                continue
            if np.isfinite(up_arr[i]) and c_arr[i] > up_arr[i] and ef_v > es_v:
                sig[i] = 1
            elif np.isfinite(lo_arr[i]) and c_arr[i] < lo_arr[i] and ef_v < es_v:
                sig[i] = -1
    return sig, atr_arr, adx_arr, hurst_arr


class BtcusdH4SqueezeExpansionStrategy:
    """BTCUSD H4 BTC_SQUEEZE_EXPANSION_V1 (LB16, SL2.0, RR3.0, FIXED, Hurst>0.50)."""

    strategy_id = "btcusd_h4_squeeze_expansion_v1"

    def __init__(
        self,
        *,
        lookback_dc: int = 16,
        ema_fast_period: int = 20,
        ema_slow_period: int = 50,
        sl_atr_mult: float = 2.0,
        tp_rr: float = 3.0,
        hurst_min: float = 0.50,
        squeeze_lookback: int = 7,
        squeeze_rank_max: float = 0.35,
        max_hold_bars: int = 36,
    ) -> None:
        self.lookback_dc = lookback_dc
        self.ema_fast_period = ema_fast_period
        self.ema_slow_period = ema_slow_period
        self.sl_atr_mult = sl_atr_mult
        self.tp_rr = tp_rr
        self.hurst_min = hurst_min
        self.squeeze_lookback = squeeze_lookback
        self.squeeze_rank_max = squeeze_rank_max
        self.max_hold_bars = max_hold_bars

    def evaluate_signal(
        self,
        primary_df: pd.DataFrame,
        h4_df: pd.DataFrame | None = None,
        *,
        closed_only: bool = False,
    ) -> CalibratedSignal:
        """Evaluate zero-lookahead on closed H4 bar (-1 when closed_only, else -2)."""
        min_bars = max(self.lookback_dc + 10, 140) + (1 if closed_only else 2)
        if h4_df is not None:
            if len(h4_df) < min_bars:
                return make_no_signal(self.strategy_id)
            df = h4_df
        else:
            if len(primary_df) < min_bars:
                return make_no_signal(self.strategy_id)
            df = primary_df

        h = df["high"].astype(float).to_numpy(dtype=float)
        l_arr = df["low"].astype(float).to_numpy(dtype=float)
        c = df["close"].astype(float).to_numpy(dtype=float)

        sigs, atr_arr, adx_arr, hurst_arr = compute_btc_squeeze_signals(
            h,
            l_arr,
            c,
            lookback_dc=self.lookback_dc,
            ema_fast_period=self.ema_fast_period,
            ema_slow_period=self.ema_slow_period,
            hurst_min=self.hurst_min,
            squeeze_lookback=self.squeeze_lookback,
            squeeze_rank_max=self.squeeze_rank_max,
        )

        idx = -1 if closed_only else -2
        raw_sig = int(sigs[idx])
        atr_v = float(atr_arr[idx])
        if raw_sig == 0 or not math.isfinite(atr_v) or atr_v <= 0.0:
            return make_no_signal(self.strategy_id)

        sig = SignalType.BUY if raw_sig > 0 else SignalType.SELL
        adx_v = float(adx_arr[idx])
        hurst_v = float(hurst_arr[idx])
        conf = max(
            0.50,
            min(
                0.92,
                0.50
                + max(0.0, adx_v - 15.0) * 0.008
                + max(0.0, hurst_v - self.hurst_min) * 0.40,
            ),
        )

        sl_d = self.sl_atr_mult * atr_v
        tp_d = self.tp_rr * sl_d
        entry = float(c[-1])
        sl_px = entry - sl_d if sig == SignalType.BUY else entry + sl_d
        tp_px = entry + tp_d if sig == SignalType.BUY else entry - tp_d

        return CalibratedSignal(
            signal_type=sig,
            entry_price=entry,
            sl_price=sl_px,
            tp_price=tp_px,
            confidence_score=round(conf, 4),
            atr_value=atr_v,
            strategy_id=self.strategy_id,
            exit_mode="FIXED",
            trail_after_r=0.0,
            trail_atr_mult=0.0,
            max_hold_bars=self.max_hold_bars,
        )
