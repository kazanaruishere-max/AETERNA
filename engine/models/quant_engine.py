# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportArgumentType=false
"""Deterministic Multi-Horizon Quant Engine (H4 / D1 / W1 + Macro + ADX[3]/EMA).

Module: engine.models.quant_engine
Responsibility: Provide weekly/daily/4-hour directional market context and regime
    permissions (`allow_long`, `allow_short`) for the Algo execution layer without
    any lookahead leakage.
Owner: aeterna-research
Tier: Tier A
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from engine.analysis_engine.python.indicators import calculate_adx, calculate_ema
from engine.analysis_engine.python.types import CandleDict, MacroFeatures


@dataclass(frozen=True)
class QuantContextSnapshot:
    """Multi-horizon market state emitted by MultiHorizonQuantEngine."""

    h4_regime: str
    d1_bias: str
    w1_bias: str
    adx_h4: float
    alignment_score: float
    macro_spread_pct: float | None
    allow_long: bool
    allow_short: bool
    source: str = "MULTI_HORIZON_QUANT_V1"


def _ema_bias(closes: pd.Series, fast: int, slow: int) -> str:
    if len(closes) < slow:
        return "NEUTRAL"
    ef = float(calculate_ema(closes, period=fast).iloc[-1])
    es = float(calculate_ema(closes, period=slow).iloc[-1])
    if pd.isna(ef) or pd.isna(es):
        return "NEUTRAL"
    if ef > es:
        return "BULLISH"
    if ef < es:
        return "BEARISH"
    return "NEUTRAL"


def _resample_closes(h4_df: pd.DataFrame, rule: str) -> pd.Series:
    if h4_df.empty:
        return pd.Series(dtype=float)
    indexed = h4_df.set_index("ts")["close"].astype(float)
    return indexed.resample(rule, label="left", closed="left").last().dropna()


class MultiHorizonQuantEngine:
    """Computes H4/D1/W1 trend alignment + Wilder ADX[3] regime + optional macro bias."""

    def __init__(self, adx_trend_threshold: float = 20.0) -> None:
        self.adx_trend_threshold = float(adx_trend_threshold)

    def evaluate(
        self,
        h4_candles: list[CandleDict] | pd.DataFrame,
        *,
        macro: MacroFeatures | None = None,
    ) -> QuantContextSnapshot:
        """Evaluate closed H4 (plus resampled D1/W1) context strictly up to last bar."""
        if isinstance(h4_candles, pd.DataFrame):
            df = h4_candles.copy()
        else:
            df = pd.DataFrame(h4_candles)

        if df.empty or len(df) < 30:
            return QuantContextSnapshot(
                h4_regime="RANGING_LOW_VOL",
                d1_bias="NEUTRAL",
                w1_bias="NEUTRAL",
                adx_h4=0.0,
                alignment_score=0.0,
                macro_spread_pct=macro.real_yield_change_20d if macro else None,
                allow_long=False,
                allow_short=False,
            )

        ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "ts"
        df["ts"] = pd.to_datetime(df[ts_col], utc=True)
        df = df.sort_values("ts").reset_index(drop=True)

        highs = df["high"].astype(float)
        lows = df["low"].astype(float)
        closes = df["close"].astype(float)

        # Wilder ADX SSoT (index [3] in return tuple)
        _, _, _, adx_series = calculate_adx(highs, lows, closes, period=14)
        adx_val = float(adx_series.iloc[-1])
        if pd.isna(adx_val):
            adx_val = 0.0

        h4_bias = _ema_bias(closes, fast=20, slow=50)
        d1_closes = _resample_closes(df, "1D")
        w1_closes = _resample_closes(df, "1W")
        d1_bias = _ema_bias(d1_closes, fast=10, slow=20)
        w1_bias = _ema_bias(w1_closes, fast=4, slow=12)

        if adx_val >= self.adx_trend_threshold and h4_bias == "BULLISH":
            h4_regime = "TRENDING_BULLISH"
        elif adx_val >= self.adx_trend_threshold and h4_bias == "BEARISH":
            h4_regime = "TRENDING_BEARISH"
        else:
            h4_regime = "RANGING_LOW_VOL"

        score = 0.0
        for weight, b in ((0.4, h4_bias), (0.35, d1_bias), (0.25, w1_bias)):
            if b == "BULLISH":
                score += weight
            elif b == "BEARISH":
                score -= weight

        macro_spread = macro.real_yield_change_20d if macro is not None else None
        allow_long = h4_regime == "TRENDING_BULLISH" and score >= 0.35
        allow_short = h4_regime == "TRENDING_BEARISH" and score <= -0.35

        return QuantContextSnapshot(
            h4_regime=h4_regime,
            d1_bias=d1_bias,
            w1_bias=w1_bias,
            adx_h4=adx_val,
            alignment_score=score,
            macro_spread_pct=macro_spread,
            allow_long=allow_long,
            allow_short=allow_short,
        )
