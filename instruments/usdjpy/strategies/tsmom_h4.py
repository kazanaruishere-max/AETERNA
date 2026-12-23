# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportArgumentType=false
"""Calibrated USDJPY H4 ARCH06_LS_BE_TRAIL (Volatility-Scaled TSMOM) Strategy.

Ported strictly from scripts/falsify_usdjpy_h4.py (`_build_arch06_signals`) with
zero-lookahead evaluation on closed H4 bar (-2).
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from engine.analysis_engine.python.indicators import calculate_atr
from instruments.xauusd.strategies.h4_calibrated import CalibratedSignal, make_no_signal
from instruments.xauusd.strategies.volatility_breakout import SignalType


def compute_arch06_signals(
    closes: np.ndarray,
    atr: np.ndarray,
    *,
    mom_lb: int = 120,
    z_thresh: float = 0.5,
    vol_pct_floor: float = 0.25,
    long_only: bool = False,
) -> np.ndarray:
    """Causal volatility-scaled TSMOM signal array matching falsify_usdjpy_h4.py."""
    c_arr = np.asarray(closes, dtype=float)
    atr_arr = np.asarray(atr, dtype=float)
    if len(c_arr) == 0:
        return np.zeros(0, dtype=int)
    log_c = np.log(np.maximum(c_arr, 1e-12))
    ret1 = np.diff(log_c, prepend=log_c[0])
    vol = (
        pd.Series(ret1)
        .rolling(mom_lb, min_periods=max(20, mom_lb // 2))
        .std()
        .to_numpy(dtype=float)
    )
    mom = np.full(len(c_arr), np.nan, dtype=float)
    mom[mom_lb:] = log_c[mom_lb:] - log_c[:-mom_lb]
    denom = vol * math.sqrt(float(mom_lb))
    z_mom = np.where(denom > 1e-12, mom / denom, np.nan)

    atr_pct = (
        pd.Series(atr_arr)
        .rolling(240, min_periods=60)
        .rank(pct=True)
        .to_numpy(dtype=float)
    )
    sig = np.zeros(len(c_arr), dtype=int)
    start = max(mom_lb + 20, 250)
    for i in range(start, len(c_arr)):
        if not (
            math.isfinite(z_mom[i])
            and math.isfinite(z_mom[i - 1])
            and math.isfinite(atr_pct[i])
        ):
            continue
        if atr_pct[i] < vol_pct_floor:
            continue
        if z_mom[i] > z_thresh and z_mom[i - 1] <= z_thresh:
            sig[i] = 1
        elif not long_only and z_mom[i] < -z_thresh and z_mom[i - 1] >= -z_thresh:
            sig[i] = -1
    return sig


class UsdjpyH4TsmomStrategy:
    """USDJPY H4 ARCH06_LONG_SHORT_BE_TRAIL_1_5 (TSMOM 120b, z=0.5, SL=2.5, RR=3.0)."""

    strategy_id = "usdjpy_h4_arch06_ls_be_trail_v1"

    def __init__(
        self,
        *,
        mom_lb: int = 120,
        z_thresh: float = 0.5,
        vol_pct_floor: float = 0.25,
        long_only: bool = False,
        sl_atr_mult: float = 2.5,
        tp_rr: float = 3.0,
        trail_after_r: float = 1.0,
        trail_atr_mult: float = 1.5,
        max_hold_bars: int = 48,
    ) -> None:
        self.mom_lb = mom_lb
        self.z_thresh = z_thresh
        self.vol_pct_floor = vol_pct_floor
        self.long_only = long_only
        self.sl_atr_mult = sl_atr_mult
        self.tp_rr = tp_rr
        self.trail_after_r = trail_after_r
        self.trail_atr_mult = trail_atr_mult
        self.max_hold_bars = max_hold_bars

    def evaluate_signal(
        self,
        primary_df: pd.DataFrame,
        h4_df: pd.DataFrame | None = None,
        *,
        closed_only: bool = False,
    ) -> CalibratedSignal:
        """Evaluate zero-lookahead on closed H4 bar (-1 when closed_only, else -2)."""
        min_bars = max(self.mom_lb + 20, 250) + (1 if closed_only else 2)
        if h4_df is not None:
            if len(h4_df) < min_bars:
                return make_no_signal(self.strategy_id)
            df = h4_df
        else:
            if len(primary_df) < min_bars:
                return make_no_signal(self.strategy_id)
            df = primary_df

        h = df["high"].astype(float)
        l_ser = df["low"].astype(float)
        c = df["close"].astype(float)
        atr_s = calculate_atr(h, l_ser, c, 14)

        c_arr = c.to_numpy(dtype=float)
        atr_arr = atr_s.to_numpy(dtype=float)
        sigs = compute_arch06_signals(
            c_arr,
            atr_arr,
            mom_lb=self.mom_lb,
            z_thresh=self.z_thresh,
            vol_pct_floor=self.vol_pct_floor,
            long_only=self.long_only,
        )

        idx = -1 if closed_only else -2
        raw_sig = int(sigs[idx])
        atr_v = float(atr_arr[idx])
        if raw_sig == 0 or not math.isfinite(atr_v) or atr_v <= 0.0:
            return make_no_signal(self.strategy_id)

        sig = SignalType.BUY if raw_sig > 0 else SignalType.SELL
        log_c = np.log(np.maximum(c_arr, 1e-12))
        ret1 = np.diff(log_c, prepend=log_c[0])
        vol = float(
            pd.Series(ret1)
            .rolling(self.mom_lb, min_periods=max(20, self.mom_lb // 2))
            .std()
            .iloc[idx]
        )
        mom_v = float(log_c[idx] - log_c[idx - self.mom_lb])
        denom = vol * math.sqrt(float(self.mom_lb))
        z_abs = abs(mom_v / denom) if math.isfinite(denom) and denom > 1e-12 else 0.0
        conf = max(0.50, min(0.92, 0.50 + max(0.0, z_abs - self.z_thresh) * 0.12))

        sl_d = self.sl_atr_mult * atr_v
        tp_d = self.tp_rr * sl_d
        entry = float(c.iloc[-1])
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
            exit_mode="BE_TRAIL_1_5",
            trail_after_r=self.trail_after_r,
            trail_atr_mult=self.trail_atr_mult,
            max_hold_bars=self.max_hold_bars,
        )
