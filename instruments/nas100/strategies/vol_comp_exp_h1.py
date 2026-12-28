# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportArgumentType=false
"""NDX100 H1 Volatility Compression -> Expansion NO_TP MH8 Strategy (BASELINE_4).

Exact 1:1 parity with `scripts/research_falsify_eda_top3.py` (`aeafd4b`):
  - Reuses `compute_vol_comp_exp_signals` identically on H1 bars
  - Wilder ATR(14) via `engine.analysis_engine.python.indicators.calculate_atr`
  - `SL = 1.5 * ATR_14`, `TP = None (0.0)`, `MAX_HOLD = 8` H1 bars
  - Broker symbol (`NDX100` vs `USTECm`) resolved strictly via `instrument_registry.py`
"""

from __future__ import annotations

import math
from pathlib import Path

import pandas as pd

from engine.analysis_engine.python.indicators import calculate_atr
from instruments.usdjpy.strategies.vol_comp_exp_h4 import compute_vol_comp_exp_signals
from instruments.xauusd.strategies.h4_calibrated import CalibratedSignal, make_no_signal
from instruments.xauusd.strategies.volatility_breakout import SignalType


class Nas100H1VolCompExpNoTpMh8Strategy:
    """NDX100 H1 VOL_COMP_EXP breakout, SL=1.5*ATR, NO_TP, MAX_HOLD=8 H1 bars."""

    sleeve_id = "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8"
    strategy_id = "ndx100_h1_vol_comp_exp_notp_mh8_v1"

    def __init__(
        self,
        *,
        atr_period: int = 14,
        med_win: int = 100,
        pct_win: int = 252,
        pct_q: float = 0.25,
        breakout_lb: int = 10,
        sl_atr_mult: float = 1.5,
        max_hold_bars: int = 8,
        exit_mode: str = "NO_TP_MH8",
    ) -> None:
        self.atr_period = int(atr_period)
        self.med_win = int(med_win)
        self.pct_win = int(pct_win)
        self.pct_q = float(pct_q)
        self.breakout_lb = int(breakout_lb)
        self.sl_atr_mult = float(sl_atr_mult)
        self.max_hold_bars = int(max_hold_bars)
        self.exit_mode = str(exit_mode)

    @classmethod
    def from_ssot_config(
        cls, config_path: Path | str | None = None
    ) -> Nas100H1VolCompExpNoTpMh8Strategy:
        """Construct strictly from `baseline4_sleeves.NDX100_H1_VOL_COMP_EXP_NO_TP_MH8`."""
        from engine.shared.cost_model import load_baseline4_sleeve_spec

        spec = load_baseline4_sleeve_spec(cls.sleeve_id, config_path=config_path)
        return cls(
            atr_period=int(spec.params["atr_period"]),
            med_win=int(spec.params["med_win"]),
            pct_win=int(spec.params["pct_win"]),
            pct_q=float(spec.params["pct_q"]),
            breakout_lb=int(spec.params["breakout_lb"]),
            sl_atr_mult=float(spec.sl_atr_mult),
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
        min_bars = max(self.med_win, self.pct_win, self.breakout_lb) + (
            3 if closed_only else 4
        )
        if len(primary_df) < min_bars:
            return make_no_signal(self.strategy_id)

        h = primary_df["high"].astype(float)
        l = primary_df["low"].astype(float)
        c = primary_df["close"].astype(float)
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
            tp_price=0.0,  # Explicit NO_TP; closed by SL or MAX_HOLD=8 H1 bars
            confidence_score=0.75,
            atr_value=atr_v,
            strategy_id=self.strategy_id,
            exit_mode=self.exit_mode,
            trail_after_r=0.0,
            trail_atr_mult=0.0,
            max_hold_bars=self.max_hold_bars,
        )
