"""4-Instrument Quantitative Character & Feasibility Profiler (Research-only, 0 orders).

Module: scripts.profile_four_instruments
Responsibility:
1. Ensure btcusdm_h1.parquet and btcusdm_h4.parquet exist in UTC (resampled
   deterministically from data/historical/btcusdm_m15_probe.parquet when needed).
2. Run SSoT Wilder-ATR character profiling across XAUUSD, EURUSD, NAS100, BTCUSD
   (Cost-to-ATR, Hurst exponent, Variance Ratio, OU half-life, 1h..12h MFE/MAE,
   hourly spread/range, and session-mark drifts).
3. Emit empirical Markdown report to docs/aeterna/FOUR_INSTRUMENT_CHARACTER_REPORT.md.
"""

from __future__ import annotations

import math
from pathlib import Path

import pandas as pd

from engine.analysis_engine.python.character_profiler import InstrumentCharacterProfile
from instruments.btcusd.instrument_character import build_profile as profile_btcusd
from instruments.eurusd.instrument_character import build_profile as profile_eurusd
from instruments.nas100.instrument_character import build_profile as profile_nas100
from instruments.xauusd.instrument_character import build_profile as profile_xauusd

DATA_DIR = Path("data/historical")
REPORT_PATH = Path("docs/aeterna/FOUR_INSTRUMENT_CHARACTER_REPORT.md")


def resample_ohlcv_utc(m15_df: pd.DataFrame, rule: str) -> pd.DataFrame:
    """Deterministically resample M15 UTC OHLCV bars to H1 ('1h') or H4 ('4h')."""
    df = m15_df.copy()
    ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "ts"
    df["ts"] = pd.to_datetime(df[ts_col], utc=True)
    df = df.sort_values("ts").drop_duplicates(subset=["ts"]).set_index("ts")

    agg: dict[str, str] = {
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
    }
    if "tick_volume" in df.columns:
        agg["tick_volume"] = "sum"
    if "spread" in df.columns:
        agg["spread"] = "median"

    res = df.resample(rule, label="left", closed="left").agg(agg).dropna(
        subset=["open", "high", "low", "close"]
    )
    res = res.reset_index()
    res["timestamp_utc"] = res["ts"].dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    cols = ["timestamp_utc", "open", "high", "low", "close"]
    if "tick_volume" in res.columns:
        cols.append("tick_volume")
    if "spread" in res.columns:
        cols.append("spread")
    return res[cols]


def ensure_btcusd_higher_timeframes(data_dir: Path = DATA_DIR) -> tuple[Path, Path]:
    """Ensure btcusdm_h1.parquet and btcusdm_h4.parquet exist in UTC."""
    m15_path = data_dir / "btcusdm_m15_probe.parquet"
    if not m15_path.is_file():
        raise FileNotFoundError(f"Missing BTCUSD M15 source parquet: {m15_path}")
    h1_path = data_dir / "btcusdm_h1.parquet"
    h4_path = data_dir / "btcusdm_h4.parquet"
    m15_df = pd.read_parquet(m15_path)
    if not h1_path.is_file():
        resample_ohlcv_utc(m15_df, "1h").to_parquet(h1_path, index=False)
    if not h4_path.is_file():
        resample_ohlcv_utc(m15_df, "4h").to_parquet(h4_path, index=False)
    return h1_path, h4_path


def _format_profile_section(prof: InstrumentCharacterProfile) -> list[str]:
    dyn = prof.dynamics
    lines: list[str] = [
        f"### {prof.instrument_id}",
        f"- **Bars (M15)**: `{prof.n_bars:,}` (`{prof.start_utc}` -> `{prof.end_utc}`)",
        f"- **Years**: `{list(prof.years)}`",
    ]
    if dyn is not None:
        hl_str = (
            f"{dyn.ou_half_life_bars:.1f} bars ({dyn.ou_half_life_bars * 0.25:.2f}h)"
            if math.isfinite(dyn.ou_half_life_bars)
            else "inf (non-stationary / trending)"
        )
        lines.extend(
            [
                f"- **Median Wilder ATR(14) M15**: `{dyn.median_atr14:.6g}` | **Median Spread Price**: `{dyn.median_spread_price:.6g}` | **Cost-to-ATR**: `{dyn.cost_to_atr_pct:.2f}%`",
                f"- **Hurst Exponent (R/S)**: `{dyn.hurst_exponent:.3f}` | **Variance Ratio VR(4)**: `{dyn.variance_ratio_q4:.3f}` | **OU Half-Life**: `{hl_str}`",
            ]
        )

    active_hours = sorted(
        (h for h in prof.hourly if h.n_bars > 0),
        key=lambda row: row.median_range,
        reverse=True,
    )[:5]
    if active_hours:
        top_str = ", ".join(
            f"{h.hour_utc:02d}:00 UTC (range={h.median_range:.5g}, cost/ATR={h.cost_to_atr_pct:.1f}%)"
            for h in active_hours
        )
        lines.append(f"- **Top-5 Active Hours (UTC)**: {top_str}")

    if prof.excursions:
        lines.append("")
        lines.append("| Horizon | Bars | Samples | Median MFE (ATR) | P75 MFE (ATR) | Median MAE (ATR) | P75 MAE (ATR) | MFE/MAE |")
        lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for ex in prof.excursions:
            lines.append(
                f"| {ex.horizon_hours:.2f}h | {ex.horizon_bars} | {ex.n_samples:,} "
                f"| {ex.median_mfe_atr:.3f} | {ex.p75_mfe_atr:.3f} "
                f"| {ex.median_mae_atr:.3f} | {ex.p75_mae_atr:.3f} | {ex.mfe_to_mae_ratio:.2f} |"
            )
    lines.append("")
    return lines


def run_profiling(
    data_dir: Path = DATA_DIR,
    report_path: Path = REPORT_PATH,
) -> list[InstrumentCharacterProfile]:
    """Profile all 4 sector instruments and write empirical report."""
    ensure_btcusd_higher_timeframes(data_dir)
    specs = [
        ("XAUUSD", data_dir / "xauusdm_m15.parquet", profile_xauusd),
        ("EURUSD", data_dir / "eurusdm_m15.parquet", profile_eurusd),
        ("NAS100", data_dir / "ustecm_m15.parquet", profile_nas100),
        ("BTCUSD", data_dir / "btcusdm_m15_probe.parquet", profile_btcusd),
    ]
    profiles: list[InstrumentCharacterProfile] = []
    for _name, path, fn in specs:
        df = pd.read_parquet(path)
        profiles.append(fn(df))

    lines = [
        "# Four-Instrument Quantitative Character Report (Task Packet #2)",
        "",
        "> Auto-generated by `scripts/profile_four_instruments.py` using Wilder ATR(14) SSoT (`engine/analysis_engine/python/indicators.py`). Zero optimization, zero order execution.",
        "",
    ]
    for prof in profiles:
        lines.extend(_format_profile_section(prof))

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines), encoding="utf-8")
    return profiles


if __name__ == "__main__":
    profs = run_profiling()
    for p in profs:
        dyn = p.dynamics
        cost_pct = f"{dyn.cost_to_atr_pct:.2f}%" if dyn else "N/A"
        hurst = f"{dyn.hurst_exponent:.3f}" if dyn else "N/A"
        print(f"{p.instrument_id}: bars={p.n_bars}, cost_to_atr={cost_pct}, hurst={hurst}")
