# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportArgumentType=false
"""USDJPY H4 Volatility Compression -> Expansion Strategy (BASELINE_4).

Exact 1:1 parity with `scripts/research_falsify_eda_top3.py` (`aeafd4b`):
  - Wilder ATR(14) via `engine.analysis_engine.python.indicators.calculate_atr`
  - `ratio = atr / rolling_median(atr, 100, min_periods=max(20, med_win // 2))`
  - `q_thr = ratio.shift(1).rolling(252, min_periods=max(60, pct_win // 2)).quantile(0.25)`
  - `compressed = ratio < q_thr`
  - Breakout above shifted 10-bar high or below shifted 10-bar low
  - Zero-lookahead evaluation strictly on closed bar `t`; entry at `open[t+1]`
  - Default geometry loaded from SSOT YAML (`SL = 1.5 * ATR`, `TP = 3.0 * ATR`, `MAX_HOLD = 4` H4 bars)
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pandas as pd

from engine.analysis_engine.python.indicators import calculate_atr
from instruments.xauusd.strategies.h4_calibrated import CalibratedSignal, make_no_signal
from instruments.xauusd.strategies.volatility_breakout import SignalType


def compute_vol_comp_exp_signals(
    h: np.ndarray,
    l: np.ndarray,
    c: np.ndarray,
    atr: np.ndarray,
    *,
    med_win: int = 100,
    pct_win: int = 252,
    pct_q: float = 0.25,
    breakout_lb: int = 10,
) -> np.ndarray:
    """Strictly causal VOL_COMP_EXP signal array matching `aeafd4b` identically."""
    n = len(c)
    atr_s = pd.Series(atr, dtype=float)
    atr_med = atr_s.rolling(med_win, min_periods=max(20, med_win // 2)).median()
    ratio = atr_s / atr_med.replace(0.0, np.nan)
    q_thr = (
        ratio.shift(1)
        .rolling(pct_win, min_periods=max(60, pct_win // 2))
        .quantile(pct_q)
    )
    compressed = (ratio < q_thr).to_numpy(dtype=bool)
    high_lb = (
        pd.Series(h, dtype=float)
        .shift(1)
        .rolling(breakout_lb)
        .max()
        .to_numpy(dtype=float)
    )
    low_lb = (
        pd.Series(l, dtype=float)
        .shift(1)
        .rolling(breakout_lb)
        .min()
        .to_numpy(dtype=float)
    )

    sig = np.zeros(n, dtype=int)
    start = max(med_win, pct_win, breakout_lb) + 2
    if start >= n:
        return sig
    up_mask = compressed & np.isfinite(high_lb) & (c > high_lb)
    dn_mask = compressed & np.isfinite(low_lb) & (c < low_lb)
    sig[start:] = np.where(up_mask[start:], 1, np.where(dn_mask[start:], -1, 0))
    return sig


class UsdjpyH4VolCompExpStrategy:
    """USDJPY H4 VOL_COMP_EXP breakout with fixed ATR SL/TP and 4-bar H4 max hold."""

    sleeve_id = "USDJPY_H4_VOL_COMP_EXP"
    strategy_id = "usdjpy_h4_vol_comp_exp_v1"

    def __init__(
        self,
        *,
        atr_period: int = 14,
        med_win: int = 100,
        pct_win: int = 252,
        pct_q: float = 0.25,
        breakout_lb: int = 10,
        sl_atr_mult: float = 1.5,
        tp_atr_mult: float = 3.0,
        max_hold_bars: int = 4,
        exit_mode: str = "FIXED_TP3_MH4",
    ) -> None:
        self.atr_period = int(atr_period)
        self.med_win = int(med_win)
        self.pct_win = int(pct_win)
        self.pct_q = float(pct_q)
        self.breakout_lb = int(breakout_lb)
        self.sl_atr_mult = float(sl_atr_mult)
        self.tp_atr_mult = float(tp_atr_mult)
        self.max_hold_bars = int(max_hold_bars)
        self.exit_mode = str(exit_mode)

    @classmethod
    def from_ssot_config(
        cls, config_path: Path | str | None = None
    ) -> UsdjpyH4VolCompExpStrategy:
        """Construct strictly from `baseline4_sleeves.USDJPY_H4_VOL_COMP_EXP` YAML SSOT."""
        from engine.shared.cost_model import load_baseline4_sleeve_spec

        spec = load_baseline4_sleeve_spec(cls.sleeve_id, config_path=config_path)
        if spec.tp_atr_mult is None:
            raise ValueError(f"{cls.sleeve_id} requires tp_atr_mult in SSOT config")
        return cls(
            atr_period=int(spec.params["atr_period"]),
            med_win=int(spec.params["med_win"]),
            pct_win=int(spec.params["pct_win"]),
            pct_q=float(spec.params["pct_q"]),
            breakout_lb=int(spec.params["breakout_lb"]),
            sl_atr_mult=float(spec.sl_atr_mult),
            tp_atr_mult=float(spec.tp_atr_mult),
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
        """Evaluate zero-lookahead on closed H4 bar (-1 when closed_only, else -2)."""
        df = h4_df if h4_df is not None else primary_df
        min_bars = max(self.med_win, self.pct_win, self.breakout_lb) + (
            3 if closed_only else 4
        )
        if len(df) < min_bars:
            return make_no_signal(self.strategy_id)

        h = df["high"].astype(float)
        l = df["low"].astype(float)
        c = df["close"].astype(float)
        atr_arr = calculate_atr(h, l, c, self.atr_period).to_numpy(dtype=float)

        sigs = compute_vol_comp_exp_signals(
            h.to_numpy(dtype=float),
            l.to_numpy(dtype=float),
            c.to_numpy(dtype=float),
            atr_arr,
            med_win=self.med_win,
            pct_win=self.pct_win,
            pct_q=self.pct_q,
            breakout_lb=self.breakout_lb,
        )
        idx = -1 if closed_only else -2
        raw_sig = int(sigs[idx])
        if raw_sig == 0:
            return make_no_signal(self.strategy_id)

        atr_v = float(atr_arr[idx])
        if not math.isfinite(atr_v) or atr_v <= 0.0:
            return make_no_signal(self.strategy_id)

        sig = SignalType.BUY if raw_sig > 0 else SignalType.SELL
        # closed_only=True means last row is closed signal bar t (entry ~ close[t] / next open).
        # closed_only=False means row -1 is the open[t+1] execution bar.
        if closed_only:
            entry = float(c.iloc[-1])
        else:
            entry = (
                float(df["open"].astype(float).iloc[-1])
                if "open" in df.columns
                else float(c.iloc[-2])
            )

        sl_d = self.sl_atr_mult * atr_v
        tp_d = self.tp_atr_mult * atr_v
        sl_px = entry - sl_d if sig == SignalType.BUY else entry + sl_d
        tp_px = entry + tp_d if sig == SignalType.BUY else entry - tp_d

        return CalibratedSignal(
            signal_type=sig,
            entry_price=entry,
            sl_price=sl_px,
            tp_price=tp_px,
            confidence_score=0.75,
            atr_value=atr_v,
            strategy_id=self.strategy_id,
            exit_mode=self.exit_mode,
            trail_after_r=0.0,
            trail_atr_mult=0.0,
            max_hold_bars=self.max_hold_bars,
        )
