# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false, reportAttributeAccessIssue=false, reportCallIssue=false, reportReturnType=false
"""Breadth Expansion #1 — Frozen-Rule Cross-Instrument Falsification.

100% READ-ONLY MT5 (`FundingPips-Trial`, fail-closed on any other server), zero orders,
zero production edits, zero parameter tuning (rules frozen exactly to commit `aeafd4b`),
and laptop 8 GB RAM friendly (one symbol pulled/processed sequentially with `gc.collect()`).

Stages:
  pull  -- Inventory local non-core parquets, read-only MT5 spec probe (including
           `order_calc_profit()` parity check vs `tick_value`), pull H1/H4 history
           (2020-01-01..2026-12-23), normalize server time -> true UTC with audit,
           compute bar-spread median/p90 (`spread > 0`), and build Cost-to-ATR % screen.
  sweep -- Frozen-rule 5-gate falsification across all eligible symbols (`Cost/1.5ATR <= 4.0%`
           primary; expensive symbols still logged in screening table) for Rules A..E.
           Tracks exact multiple-testing ratio `k / M`.
  mc    -- Load the 4 existing `GO` sleeves from `data/research_falsify_eda_top3/`,
           combine with new `GO_STRONG` / `GO` sleeves (dedup Rule A vs B deterministically
           by simplicity: fewer free parameters = `NO_TP`), run 5,000-path Block Bootstrap
           Monte Carlo (seed=42, $50k FundingPips 2-Step), compare equal-risk vs
           IS-only inverse-vol allocation, and compute 25% live-haircut gap to 2%-3%/mo.
  all   -- Run pull -> sweep -> mc sequentially.

Artifacts saved to `data/research_breadth_frozen/` (uncommitted).
Parquets saved to `data/historical/fundingpips_<symbol>_<tf>.parquet` (uncommitted).
"""

from __future__ import annotations

import argparse
import csv
import gc
import importlib
import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from engine.analysis_engine.python.indicators import (
    calculate_atr,
    calculate_donchian_channel,
)
from engine.risk_gate.adapter_contract import estimate_loss_per_lot_mt5
from engine.shared.cost_model import ExecutionProfile, InstrumentCostModel
from scripts.probe_pull_fx_majors import _compute_proportional_swap_bps
from scripts.research_audit_xauusd_h4 import BAR_SECONDS_H4
from scripts.research_eda_h1_h4_sweep import EPOCH_2024
from scripts.research_falsify_eda_top3 import (
    EPOCH_2020,
    FP_MASTER_FLAT_SCHEDULE,
    INITIAL_EQUITY_USD,
    INTERNAL_P95_DD_GUARDRAIL_PCT,
    MC_BLOCK_DAYS,
    MC_PATHS,
    MC_SEED,
    TARGET_MONTHLY_HIGH_PCT,
    TARGET_MONTHLY_LOW_PCT,
    AnchorTrade,
    SimpleCostSpec,
    SimpleTrade,
    _block_bootstrap_mc_portfolio,
    _breakdown_by_year,
    _breakdown_close_reasons,
    _corr_pair,
    _daily_r_series,
    _downside_stats_when_anchor_neg,
    _trade_array_stats,
    _write_trades_csv,
    build_london_session_momentum_signals,
    build_vol_comp_exp_signals,
    compute_fixed_set_cost_stress,
    simulate_simple_trades,
    simulate_xauusd_anchor,
)

ROOT = Path(__file__).resolve().parents[1]
HIST_DIR = ROOT / "data" / "historical"
TOP3_DIR = ROOT / "data" / "research_falsify_eda_top3"
DEFAULT_OUT_DIR = ROOT / "data" / "research_breadth_frozen"

NY_TZ = ZoneInfo("America/New_York")
LDN_TZ = ZoneInfo("Europe/London")
TOKYO_TZ = ZoneInfo("Asia/Tokyo")

BAR_SECONDS_H1 = 3600
PULL_START_DT = datetime(2020, 1, 1, 0, 0)
PULL_END_DT = datetime(2026, 12, 23, 23, 59)
SHORT_HISTORY_CUTOFF = datetime(2020, 3, 1, tzinfo=UTC)
FULL_HISTORY_MIN_YEARS = 6.0
COST_TO_ATR_SCREEN_MAX_PCT = 4.0
CORR_THRESHOLD = 0.30
LIVE_HAIRCUT_FACTOR = 0.75
MIN_IS_ACTIVE_DAYS_INVVOL = 120

CORE_TESTED_STEMS = ("xauusd", "ndx100", "ustec", "usdjpy", "eurusd")

# Frozen rule identifiers & exact `aeafd4b` parameter specs (ZERO TUNING).
FROZEN_RULES: dict[str, dict[str, Any]] = {
    "RULE_A_VOL_COMP_EXP_H4_TP3": {
        "timeframe": "H4",
        "family": "VOL_COMP_EXP",
        "med_win": 100,
        "pct_win": 252,
        "pct_q": 0.25,
        "breakout_lb": 10,
        "sl_atr": 1.5,
        "tp_atr": 3.0,
        "max_hold_bars": 4,
        "hard_intraday_flat": False,
        "force_zero_swap": False,
        "n_free_exit_params": 2,  # TP + MH
    },
    "RULE_B_VOL_COMP_EXP_H4_NOTP": {
        "timeframe": "H4",
        "family": "VOL_COMP_EXP",
        "med_win": 100,
        "pct_win": 252,
        "pct_q": 0.25,
        "breakout_lb": 10,
        "sl_atr": 1.5,
        "tp_atr": None,
        "max_hold_bars": 4,
        "hard_intraday_flat": False,
        "force_zero_swap": False,
        "n_free_exit_params": 1,  # MH only (simpler than Rule A)
    },
    "RULE_C_VOL_COMP_EXP_H1_NOTP": {
        "timeframe": "H1",
        "family": "VOL_COMP_EXP",
        "med_win": 100,
        "pct_win": 252,
        "pct_q": 0.25,
        "breakout_lb": 10,
        "sl_atr": 1.5,
        "tp_atr": None,
        "max_hold_bars": 8,
        "hard_intraday_flat": False,
        "force_zero_swap": False,
        "n_free_exit_params": 1,
    },
    "RULE_D_SESSION_MOMENTUM_H1_NOTP": {
        "timeframe": "H1",
        "family": "SESSION_MOMENTUM",
        "mom_threshold": 0.75,
        "sl_atr": 1.5,
        "tp_atr": None,
        "max_hold_bars": None,
        "hard_intraday_flat": True,
        "force_zero_swap": True,
        "n_free_exit_params": 0,  # Intraday flat only
    },
    "RULE_E_DONCHIAN16_BE_TRAIL_H4": {
        "timeframe": "H4",
        "family": "DONCHIAN_BE_TRAIL",
        "lookback_dc": 16,
        "sl_atr": 2.25,
        "rr_target": 3.0,
        "trail_mult": 1.5,
        "max_hold_bars": 48,
        "warmup_bar": 140,
        "hard_intraday_flat": False,
        "force_zero_swap": False,
        "n_free_exit_params": 3,
    },
}


@dataclass(frozen=True)
class TargetSymbol:
    """Expansion candidate definition and FundingPips symbol resolution aliases."""

    canonical_id: str
    asset_class: str  # "index_us" | "index_eu" | "index_asia" | "metal" | "fx"
    candidates: tuple[str, ...]
    commission_swing_usd_per_lot_rt: float
    commission_std_usd_per_lot_rt: float
    slippage_bps_assumption: float  # ASSUMPTION_EXNESS_BASELINE from FP SSOT YAML
    session_mode: str  # "LONDON" | "NY" | "TOKYO"
    exness_overlap_parquet: str | None = None
    is_24_7: bool = False


# Slippage defaults copied directly from `config/cost_models_fundingpips_50k.yaml`
# (FX=0.20 bps USDJPY, Metal=0.38 bps XAUUSD, Index=0.18 bps NDX100).
# Every new symbol's commission/swap/slippage stays flagged NEEDS_MANUAL_VERIFY.
TARGET_SYMBOLS: tuple[TargetSymbol, ...] = (
    # Indices ($0 commission target, verify via broker spec)
    TargetSymbol(
        "SPX500",
        "index_us",
        ("SPX500", "US500", "SP500"),
        0.0,
        0.0,
        0.18,
        "NY",
    ),
    TargetSymbol(
        "DJI30",
        "index_us",
        ("DJI30", "US30", "WS30", "DJ30"),
        0.0,
        0.0,
        0.18,
        "NY",
    ),
    TargetSymbol(
        "GER40",
        "index_eu",
        ("GER40", "DE40", "DAX40"),
        0.0,
        0.0,
        0.18,
        "LONDON",
    ),
    TargetSymbol(
        "FTSE100",
        "index_eu",
        ("FTSE100", "UK100"),
        0.0,
        0.0,
        0.18,
        "LONDON",
    ),
    TargetSymbol(
        "JP225",
        "index_asia",
        ("JP225", "JPN225", "NIKKEI"),
        0.0,
        0.0,
        0.18,
        "TOKYO",
    ),
    # Metals (Swing $10/lot vs Standard $5/lot)
    TargetSymbol(
        "XAGUSD",
        "metal",
        ("XAGUSD", "SILVER"),
        10.0,
        5.0,
        0.38,
        "NY",
    ),
    # FX Crosses & Majors (Swing $10/lot vs Standard $5/lot)
    TargetSymbol(
        "GBPJPY",
        "fx",
        ("GBPJPY",),
        10.0,
        5.0,
        0.20,
        "LONDON",
    ),
    TargetSymbol(
        "EURJPY",
        "fx",
        ("EURJPY",),
        10.0,
        5.0,
        0.20,
        "LONDON",
    ),
    TargetSymbol(
        "AUDJPY",
        "fx",
        ("AUDJPY",),
        10.0,
        5.0,
        0.20,
        "LONDON",
    ),
    TargetSymbol(
        "GBPUSD",
        "fx",
        ("GBPUSD",),
        10.0,
        5.0,
        0.20,
        "LONDON",
        exness_overlap_parquet="gbpusdm_h1.parquet",
    ),
    TargetSymbol(
        "EURGBP",
        "fx",
        ("EURGBP",),
        10.0,
        5.0,
        0.20,
        "LONDON",
    ),
)

EXISTING_SLEEVE_FILES: dict[str, str] = {
    "XAUUSD_H4": "xauusd_h4_anchor_gap_adjusted_trades.csv",
    "USDJPY_H4_VOL_COMP_EXP": "c2_usdjpy_h4_vol_comp_exp_swing10_trades.csv",
    "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD": "c1_usdjpy_h1_session_momentum_notp_swing10_trades.csv",
    "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8": "c3_ndx100_h1_vol_comp_exp_notp_160pts_trades.csv",
}


# ---------------------------------------------------------------------------
# Pure causal signal & clock helpers (unit-tested in test_research_breadth_frozen.py)
# ---------------------------------------------------------------------------


def build_ny_session_momentum_signals(
    df: pd.DataFrame,
    atr: np.ndarray,
    *,
    mom_threshold: float = 0.75,
) -> np.ndarray:
    """Causal NY first-2h momentum signal (IANA DST-safe).

    Uses H1 bars opening at 09:00 and 10:00 ``America/New_York`` local time.
    Caveat: H1 ``09:00 ET`` bar blends 30m pre-cash + 30m post-open vs cash open 09:30 ET.
    Evaluated strictly at close of the 10:00 ET bar; entry occurs at ``open[idx+1]``.
    """
    return _build_tz_session_momentum_signals(
        df, atr, tz=NY_TZ, start_hours=(9, 10), mom_threshold=mom_threshold
    )


def build_tokyo_session_momentum_signals(
    df: pd.DataFrame,
    atr: np.ndarray,
    *,
    mom_threshold: float = 0.75,
) -> np.ndarray:
    """Causal Tokyo first-2h momentum signal (``09:00`` and ``10:00 Asia/Tokyo``)."""
    return _build_tz_session_momentum_signals(
        df, atr, tz=TOKYO_TZ, start_hours=(9, 10), mom_threshold=mom_threshold
    )


def _build_tz_session_momentum_signals(
    df: pd.DataFrame,
    atr: np.ndarray,
    *,
    tz: ZoneInfo,
    start_hours: tuple[int, int],
    mom_threshold: float,
) -> np.ndarray:
    n = len(df)
    sig = np.zeros(n, dtype=int)
    o = df["open"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    local_ts = df["ts_utc"].dt.tz_convert(tz)
    local_dates = local_ts.dt.date.to_numpy()
    local_hours = local_ts.dt.hour.to_numpy(dtype=np.int32)
    h0, h1 = start_hours

    day_bars: dict[Any, list[int]] = {}
    for idx_i, d in enumerate(local_dates):
        if local_hours[idx_i] in (h0, h1):
            day_bars.setdefault(d, []).append(idx_i)

    for idxs in day_bars.values():
        if len(idxs) < 2:
            continue
        i0, i1 = idxs[0], idxs[1]
        if local_hours[i0] != h0 or local_hours[i1] != h1:
            continue
        atr_v = float(atr[i1])
        if not math.isfinite(atr_v) or atr_v <= 0.0:
            continue
        move = float(c[i1] - o[i0])
        if abs(move) > mom_threshold * atr_v:
            sig[i1] = 1 if move > 0.0 else -1
    return sig


def build_donchian_signals(
    h: np.ndarray,
    l: np.ndarray,
    c: np.ndarray,
    *,
    lookback_dc: int = 16,
    warmup_bar: int = 140,
) -> np.ndarray:
    """Zero-lookahead Donchian breakout signal matching `h4_calibrated.py` & `aeafd4b`.

    Uses `calculate_donchian_channel` (shifted by 1 internally) so `close[i]` is compared
    strictly against `[i - lookback_dc .. i - 1]` extremes.
    """
    up_s, _, lo_s = calculate_donchian_channel(
        pd.Series(h, dtype=float), pd.Series(l, dtype=float), lookback_dc
    )
    up = up_s.to_numpy(dtype=float)
    lo = lo_s.to_numpy(dtype=float)
    sig = np.zeros(len(c), dtype=int)
    start = min(warmup_bar, len(c))
    for i in range(start, len(c)):
        if np.isfinite(up[i]) and c[i] > up[i]:
            sig[i] = 1
        elif np.isfinite(lo[i]) and c[i] < lo[i]:
            sig[i] = -1
    return sig


def convert_fundingpips_server_to_utc(
    server_epoch: np.ndarray,
    *,
    asset_class: str,
) -> tuple[pd.Series, dict[str, Any]]:
    """Convert FundingPips MT5 raw server timestamps to true UTC.

    Empirically verified on FundingPips-Trial (2026-12-24):
    - FX & Metals pre-2025-03-09: server ran ``NY + 8h`` (UTC+3 winter / UTC+4 summer),
      evidenced by Monday 01:00 raw open and NFP/Exness `r=0.995+` lag-0 alignment.
    - FX & Metals from 2025-03-09 onward and US Indices 2020..2026: server runs
      ``NY + 7h`` (UTC+2 winter / UTC+3 summer; Monday 00:00 raw open for FX).
    We detect the +1h regime shift per ISO week from the actual Monday opening hour
    (no hardcoded date cutoff needed for FX/Metals; indices default to ``NY + 7h``).
    """
    s_raw = pd.Series(pd.to_datetime(server_epoch, unit="s"))
    extra_h = np.zeros(len(s_raw), dtype=np.int64)
    shifted_weeks = 0
    total_weeks = 0

    if asset_class in ("fx", "metal"):
        iso = s_raw.dt.isocalendar()
        wk_key = iso.year.astype(str) + "-W" + iso.week.astype(str).str.zfill(2)
        dow = s_raw.dt.day_of_week.to_numpy()
        hr = s_raw.dt.hour.to_numpy()
        expected_base_mon_hr = 0 if asset_class == "fx" else 1
        wk_arr = wk_key.to_numpy()
        unique_wks = pd.unique(wk_arr)
        total_weeks = len(unique_wks)
        week_extra: dict[str, int] = {}
        for wk in unique_wks:
            m_mask = (wk_arr == wk) & (dow == 0)
            if not np.any(m_mask):
                week_extra[str(wk)] = 0
                continue
            mon_min = int(np.min(hr[m_mask]))
            # Detect +1h shifted server clock (FX Mon opens 01:00 vs 00:00; XAG 02:00 vs 01:00)
            eh = 1 if mon_min == expected_base_mon_hr + 1 else 0
            week_extra[str(wk)] = eh
            shifted_weeks += eh
        extra_h = np.array([week_extra[str(w)] for w in wk_arr], dtype=np.int64)

    # NY local naive = server_raw - (7 + extra_h) hours
    ny_naive = s_raw - pd.to_timedelta(7 + extra_h, unit="h")
    ts_utc = ny_naive.dt.tz_localize(
        NY_TZ, ambiguous="NaT", nonexistent="NaT"
    ).dt.tz_convert(UTC)

    # Fallback for rare DST-ambiguous/nonexistent hours using fixed offset from neighbor
    nat_mask = ts_utc.isna()
    n_dst_fallback = int(nat_mask.sum())
    if n_dst_fallback > 0:
        # Use EU/US standard UTC+2/+3 fallback via fixed offset around March/Nov transitions
        fixed_off = (
            2 + extra_h + np.where(s_raw.dt.month.isin([4, 5, 6, 7, 8, 9, 10]), 1, 0)
        )
        fallback_utc = (s_raw - pd.to_timedelta(fixed_off, unit="h")).dt.tz_localize(
            UTC
        )
        ts_utc = ts_utc.fillna(fallback_utc)

    meta = {
        "method": "NY_PLUS_7H_WITH_WEEKLY_MON_OPEN_EXTRA_H",
        "total_weeks": int(total_weeks),
        "shifted_plus1h_weeks": int(shifted_weeks),
        "dst_fallback_bars": n_dst_fallback,
    }
    return ts_utc, meta


def compute_bar_spread_stats(spread_col: pd.Series) -> dict[str, Any]:
    """Compute spread median/p90 separating strictly positive bars from zero bars."""
    vals = pd.to_numeric(spread_col, errors="coerce").dropna().to_numpy(dtype=float)
    n_total = len(vals)
    if n_total == 0:
        return {
            "n_bars": 0,
            "n_positive": 0,
            "n_zero": 0,
            "zero_pct": 0.0,
            "median_pts": None,
            "p90_pts": None,
            "max_pts": None,
        }
    pos = vals[vals > 0.0]
    n_pos = len(pos)
    n_zero = int(np.sum(vals == 0.0))
    if n_pos == 0:
        return {
            "n_bars": n_total,
            "n_positive": 0,
            "n_zero": n_zero,
            "zero_pct": round(n_zero / n_total * 100.0, 2),
            "median_pts": 0.0,
            "p90_pts": 0.0,
            "max_pts": 0.0,
        }
    return {
        "n_bars": n_total,
        "n_positive": n_pos,
        "n_zero": n_zero,
        "zero_pct": round(n_zero / n_total * 100.0, 2),
        "median_pts": round(float(np.median(pos)), 2),
        "p90_pts": round(float(np.percentile(pos, 90)), 2),
        "max_pts": round(float(np.max(pos)), 2),
    }


def select_non_duplicate_candidates(
    evaluated: dict[str, dict[str, Any]],
    *,
    allowed_verdicts: frozenset[str],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Select max 1 sleeve per ``(symbol, strategy_family)`` deterministically.

    Rule A (`VOL_COMP_EXP_H4_TP3`) and Rule B (`VOL_COMP_EXP_H4_NOTP`) are near-twins.
    To avoid OOS cherry-picking, if BOTH pass on the same symbol, select the one with
    strictly fewer free exit parameters (Rule B: `n_free_exit_params=1` vs Rule A: `2`).
    """
    grouped: dict[tuple[str, str], list[tuple[str, int]]] = {}
    for key, rep in evaluated.items():
        verdict = rep["gate5_verdict"]["verdict"]
        if verdict not in allowed_verdicts:
            continue
        sym = str(rep["symbol"])
        rule_id = str(rep["rule_id"])
        tf = str(rep["timeframe"])
        family = str(FROZEN_RULES[rule_id]["family"])
        # Distinct timeframes (H1 vs H4) remain distinct types; only Rule A/B collide
        group_key = (sym, f"{family}_{tf}")
        n_free = int(FROZEN_RULES[rule_id]["n_free_exit_params"])
        grouped.setdefault(group_key, []).append((key, n_free))

    selected: list[str] = []
    dedup_log: list[dict[str, Any]] = []
    for (sym, fam_tf), items in sorted(grouped.items()):
        # Sort by fewest free exit params, then deterministic key order
        items_sorted = sorted(items, key=lambda x: (x[1], x[0]))
        winner = items_sorted[0][0]
        selected.append(winner)
        if len(items_sorted) > 1:
            dedup_log.append(
                {
                    "symbol": sym,
                    "group": fam_tf,
                    "kept": winner,
                    "dropped": [k for k, _ in items_sorted[1:]],
                    "reason": "FEWER_FREE_EXIT_PARAMS_NO_OOS_CHERRY_PICK",
                }
            )
    return selected, dedup_log


def compute_is_inverse_vol_weights(
    daily_map: dict[str, np.ndarray],
    dates_all: list[str],
    *,
    sleeve_first_dates: dict[str, str] | None = None,
    avg_target_risk: float,
) -> tuple[dict[str, float], dict[str, Any]]:
    """Compute inverse-vol sleeve weights using STRICTLY IS `2020-2023` daily-R std.

    Zero allocation lookahead: NO bar or trade from `>= 2024-01-01` is read.
    """
    is_mask = np.array([d < "2024-01-01" for d in dates_all], dtype=bool)
    stds: dict[str, float] = {}
    meta_days: dict[str, int] = {}
    for sname, arr in daily_map.items():
        first_d = (sleeve_first_dates or {}).get(sname, "2020-01-01")
        active_is_mask = is_mask & np.array(
            [d >= first_d for d in dates_all], dtype=bool
        )
        sub = arr[active_is_mask]
        meta_days[sname] = len(sub)
        if len(sub) >= MIN_IS_ACTIVE_DAYS_INVVOL:
            sd = float(np.std(sub, ddof=1))
            stds[sname] = sd if sd > 1e-9 else float("nan")
        else:
            stds[sname] = float("nan")

    valid_inv = {k: (1.0 / v) for k, v in stds.items() if math.isfinite(v) and v > 0.0}
    if not valid_inv:
        eq = {k: avg_target_risk for k in daily_map}
        return eq, {
            "method": "FALLBACK_EQUAL_RISK",
            "is_active_days": meta_days,
            "is_daily_r_std": {},
        }

    med_inv = float(np.median(list(valid_inv.values())))
    raw_inv = {k: valid_inv.get(k, med_inv) for k in daily_map}
    mean_raw = float(np.mean(list(raw_inv.values())))
    weights = {k: float(avg_target_risk * (v / mean_raw)) for k, v in raw_inv.items()}
    info = {
        "method": "IS_2020_2023_INVERSE_VOL",
        "is_window": "2020-01-01..2023-12-31",
        "lookahead_free": True,
        "is_active_days": meta_days,
        "is_daily_r_std": {
            k: (round(v, 5) if math.isfinite(v) else None) for k, v in stds.items()
        },
        "normalized_multipliers": {
            k: round(v / mean_raw, 4) for k, v in raw_inv.items()
        },
    }
    return weights, info


# ---------------------------------------------------------------------------
# Tahap 1: Local Inventory & Read-Only MT5 FundingPips-Trial Probe/Pull
# ---------------------------------------------------------------------------


def inventory_local_non_core_parquets() -> list[dict[str, Any]]:
    """List local historical parquets outside the 4 already-tested core symbols."""
    rows: list[dict[str, Any]] = []
    if not HIST_DIR.exists():
        return rows
    for f in sorted(HIST_DIR.glob("*.parquet")):
        lname = f.name.lower()
        if any(stem in lname for stem in CORE_TESTED_STEMS):
            continue
        try:
            df = pd.read_parquet(f)
            tcol = next(
                (
                    c
                    for c in ("timestamp_utc", "ts_utc", "time", "timestamp")
                    if c in df.columns
                ),
                None,
            )
            t0 = str(df[tcol].min())[:19] if tcol and len(df) else None
            t1 = str(df[tcol].max())[:19] if tcol and len(df) else None
            sp_stats = (
                compute_bar_spread_stats(df["spread"])
                if "spread" in df.columns
                else None
            )
            rows.append(
                {
                    "file": f.name,
                    "n_rows": len(df),
                    "start": t0,
                    "end": t1,
                    "spread_median_pts": sp_stats["median_pts"] if sp_stats else None,
                    "spread_p90_pts": sp_stats["p90_pts"] if sp_stats else None,
                }
            )
            del df
        except (OSError, ValueError, KeyError) as exc:  # pragma: no cover
            rows.append({"file": f.name, "error": str(exc)})
    gc.collect()
    return rows


def _verify_fundingpips_server_strict(mt5: Any) -> dict[str, Any]:
    """Fail-closed: only permit `FundingPips-Trial` (never Exness or live accounts)."""
    ai = mt5.account_info()
    if ai is None:
        raise RuntimeError(f"MT5 account_info() returned None: {mt5.last_error()}")
    server = str(getattr(ai, "server", "") or "")
    company = str(getattr(ai, "company", "") or "")
    if server != "FundingPips-Trial":
        raise RuntimeError(
            f"FAIL_CLOSED: Connected server '{server}' ({company}) != 'FundingPips-Trial'"
        )
    return {
        "server": server,
        "company": company,
        "currency": str(getattr(ai, "currency", "")),
        "trade_mode": int(getattr(ai, "trade_mode", -1)),
        "balance": float(getattr(ai, "balance", 0.0)),
    }


def _resolve_mt5_symbol(
    mt5: Any, candidates: tuple[str, ...]
) -> tuple[str | None, Any]:
    for cand in candidates:
        info = mt5.symbol_info(cand)
        if info is not None:
            return cand, info
    all_syms = mt5.symbols_get() or []
    upper_map = {s.name.upper(): s.name for s in all_syms}
    for cand in candidates:
        hit = upper_map.get(cand.upper())
        if hit is not None:
            return hit, mt5.symbol_info(hit)
    return None, None


def _pull_rates_chunked(
    mt5: Any,
    symbol: str,
    timeframe: int,
    start_dt: datetime,
    end_dt: datetime,
) -> pd.DataFrame:
    """Pull MT5 historical bars in yearly chunks (RAM-friendly, deduplicated)."""
    chunks: list[pd.DataFrame] = []
    cur = start_dt
    while cur < end_dt:
        nxt = min(datetime(cur.year + 1, 1, 1, 0, 0), end_dt)
        rates = mt5.copy_rates_range(symbol, timeframe, cur, nxt)
        if rates is not None and len(rates) > 0:
            chunks.append(pd.DataFrame(rates))
        cur = nxt
    if not chunks:
        return pd.DataFrame()
    df = pd.concat(chunks, ignore_index=True)
    df = df.drop_duplicates(subset=["time"]).sort_values("time").reset_index(drop=True)
    return df


def _save_normalized_parquet(
    df_raw: pd.DataFrame,
    *,
    asset_class: str,
    out_path: Path,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    ts_utc, clk_meta = convert_fundingpips_server_to_utc(
        df_raw["time"].to_numpy(dtype=np.int64), asset_class=asset_class
    )
    out = pd.DataFrame(
        {
            "timestamp_utc": ts_utc.dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "server_time_raw": pd.to_datetime(df_raw["time"], unit="s").dt.strftime(
                "%Y-%m-%dT%H:%M:%S"
            ),
            "open": df_raw["open"].astype(float),
            "high": df_raw["high"].astype(float),
            "low": df_raw["low"].astype(float),
            "close": df_raw["close"].astype(float),
            "tick_volume": df_raw["tick_volume"].astype(np.int64),
            "spread": df_raw["spread"].astype(np.int64),
            "real_volume": df_raw["real_volume"].astype(np.int64),
        }
    )
    out = (
        out.drop_duplicates(subset=["timestamp_utc"])
        .sort_values("timestamp_utc")
        .reset_index(drop=True)
    )
    # Trim strictly to <= 2026-12-23T23:59:59Z
    out = out[out["timestamp_utc"] <= "2026-12-23T23:59:59Z"].reset_index(drop=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out.to_parquet(out_path, index=False)
    return out, clk_meta


def _audit_utc_clock(
    df: pd.DataFrame,
    *,
    asset_class: str,
    exness_overlap_file: str | None,
) -> dict[str, Any]:
    """Quick UTC clock sanity check: session high-range peak hour & Exness lag=0 corr."""
    ts = pd.to_datetime(df["timestamp_utc"], utc=True)
    rng = (df["high"] - df["low"]).astype(float)
    hr_range = rng.groupby(ts.dt.hour).mean()
    top_hours = [
        int(h) for h in hr_range.sort_values(ascending=False).head(4).index.tolist()
    ]
    dow = ts.dt.day_of_week
    fri_last_hr = int(ts[dow == 4].dt.hour.max()) if (dow == 4).any() else None
    mon_first_hr = int(ts[dow == 0].dt.hour.min()) if (dow == 0).any() else None

    overlap_corr: dict[str, Any] | None = None
    if exness_overlap_file:
        ex_path = HIST_DIR / exness_overlap_file
        if ex_path.exists():
            ex = pd.read_parquet(ex_path)
            ex["ts"] = pd.to_datetime(ex["timestamp_utc"], utc=True)
            fp_sub = pd.DataFrame({"ts": ts, "c_fp": df["close"].astype(float)})
            # Compare lag -1, 0, +1 on contiguous 2026 sample (and full overlap)
            mg = fp_sub.merge(
                ex[["ts", "close"]].rename(columns={"close": "c_ex"}), on="ts"
            ).sort_values("ts")
            if len(mg) > 200:
                r_fp = mg["c_fp"].pct_change()
                r_ex = mg["c_ex"].pct_change()
                lags = {
                    f"lag_{lg:+d}h": round(float(r_fp.corr(r_ex.shift(lg))), 4)
                    for lg in (-1, 0, 1)
                }
                overlap_corr = {
                    "n_bars": len(mg),
                    "lags": lags,
                    "lag0_best": lags["lag_+0h"]
                    >= max(lags["lag_-1h"], lags["lag_+1h"]),
                }
            del ex, fp_sub, mg

    # Basic session peak sanity (London/NY hours ~7..16 UTC for FX/EU/US; Tokyo ~0..6 for JP225)
    if asset_class == "index_asia":
        session_ok = any(h in top_hours for h in (0, 1, 2, 13, 14, 15))
    else:
        session_ok = any(h in top_hours for h in (12, 13, 14, 15))
    status = (
        "PASS_UTC_VERIFIED"
        if (session_ok and (overlap_corr is None or overlap_corr["lag0_best"]))
        else "WARN_CHECK_CLOCK"
    )
    return {
        "status": status,
        "top_range_utc_hours": top_hours,
        "fri_last_utc_hour": fri_last_hr,
        "mon_first_utc_hour": mon_first_hr,
        "exness_overlap": overlap_corr,
    }


def _check_order_calc_parity(
    mt5: Any,
    broker_sym: str,
    info: Any,
    ref_bid: float,
    ref_ask: float,
) -> dict[str, Any]:
    """Compare MT5 `order_calc_profit(1.0 lot)` vs `tick_value` formula and derive notional USD/lot."""
    digits = int(info.digits)
    tick_size = float(info.trade_tick_size)
    tick_val = float(info.trade_tick_value)
    tick_val_loss = float(getattr(info, "trade_tick_value_loss", 0.0) or 0.0)
    eff_tv = tick_val_loss if tick_val_loss > 0.0 else tick_val
    # Choose ~0.5% price move rounded cleanly to tick_size
    raw_delta = max(tick_size * 50.0, ref_bid * 0.005)
    sl_dist = round(round(raw_delta / tick_size) * tick_size, digits)
    formula_loss = (sl_dist / tick_size) * eff_tv if tick_size > 0.0 else 0.0

    mt5_loss_buy = estimate_loss_per_lot_mt5(
        mt5,
        venue_symbol=broker_sym,
        direction="BUY",
        entry_price=Decimal(str(round(ref_ask if ref_ask > 0 else ref_bid, digits))),
        sl_price=Decimal(
            str(round((ref_ask if ref_ask > 0 else ref_bid) - sl_dist, digits))
        ),
        lot=Decimal("1.0"),
    )
    mt5_loss_sell = estimate_loss_per_lot_mt5(
        mt5,
        venue_symbol=broker_sym,
        direction="SELL",
        entry_price=Decimal(str(round(ref_bid, digits))),
        sl_price=Decimal(str(round(ref_bid + sl_dist, digits))),
        lot=Decimal("1.0"),
    )
    vals = [
        float(v)
        for v in (mt5_loss_buy, mt5_loss_sell)
        if isinstance(v, Decimal) and v > 0
    ]
    if not vals:
        return {
            "status": "ERROR",
            "sl_dist": sl_dist,
            "formula_loss_1lot_usd": round(formula_loss, 4),
            "buy_result": str(mt5_loss_buy),
            "sell_result": str(mt5_loss_sell),
            "deviation_gt_1pct": None,
            "notional_usd_1lot": None,
        }
    mt5_loss = float(np.mean(vals))
    dev_pct = ((formula_loss - mt5_loss) / mt5_loss) * 100.0 if mt5_loss > 0 else None
    usd_per_px_1lot = mt5_loss / sl_dist if sl_dist > 0 else 0.0
    notional_usd_1lot = ref_bid * usd_per_px_1lot
    return {
        "status": "DEVIATION_GT_1PCT"
        if (dev_pct is not None and abs(dev_pct) > 1.0)
        else "OK",
        "sl_dist": sl_dist,
        "formula_loss_1lot_usd": round(formula_loss, 4),
        "mt5_order_calc_loss_1lot_usd": round(mt5_loss, 4),
        "deviation_pct": round(dev_pct, 4) if dev_pct is not None else None,
        "deviation_gt_1pct": bool(dev_pct is not None and abs(dev_pct) > 1.0),
        "usd_per_px_1lot": round(usd_per_px_1lot, 4),
        "notional_usd_1lot": round(notional_usd_1lot, 2),
    }


def run_tahap1_pull_and_probe(out_dir: Path) -> dict[str, Any]:
    """Run Stage 1 inventory + read-only FundingPips-Trial probe/pull sequentially."""
    out_dir.mkdir(parents=True, exist_ok=True)
    local_inv = inventory_local_non_core_parquets()

    mt5: Any = None
    mt5_online = False
    account_info: dict[str, Any] = {}
    symbols_report: dict[str, Any] = {}

    try:
        mt5 = importlib.import_module("MetaTrader5")
        if mt5.initialize():
            account_info = _verify_fundingpips_server_strict(mt5)
            mt5_online = True
        else:
            account_info = {"status": "OFFLINE", "error": str(mt5.last_error())}
    except RuntimeError:
        if mt5 is not None:
            mt5.shutdown()
        raise
    except (ImportError, OSError) as exc:
        account_info = {"status": "OFFLINE", "error": str(exc)}

    try:
        for tsym in TARGET_SYMBOLS:
            cid = tsym.canonical_id
            print(f"[Tahap 1] Probing {cid} ({tsym.asset_class})...", flush=True)
            if not mt5_online:
                symbols_report[cid] = {"available": False, "reason": "MT5_OFFLINE"}
                continue

            resolved, info = _resolve_mt5_symbol(mt5, tsym.candidates)
            if resolved is None or info is None:
                symbols_report[cid] = {
                    "available": False,
                    "candidates_tried": list(tsym.candidates),
                    "reason": "NOT_FOUND_ON_BROKER",
                }
                continue
            if not mt5.symbol_select(resolved, True):
                symbols_report[cid] = {
                    "available": False,
                    "broker_symbol": resolved,
                    "reason": f"SYMBOL_SELECT_FAILED: {mt5.last_error()}",
                }
                continue
            info = mt5.symbol_info(resolved)
            tick = mt5.symbol_info_tick(resolved)
            ref_bid = (
                float(tick.bid)
                if tick and float(tick.bid) > 0
                else float(getattr(info, "bid", 0.0))
            )
            ref_ask = (
                float(tick.ask)
                if tick and float(tick.ask) > 0
                else float(getattr(info, "ask", 0.0))
            )
            point = float(info.point)

            # Pull H1 & H4 sequentially (or reuse saved parquet), save, free memory right away
            tf_data: dict[str, Any] = {}
            hist_flags: list[str] = []
            last_h1_close: float | None = None
            last_h1_spread_pts: float | None = None
            for tf_label, tf_const in (
                ("h1", mt5.TIMEFRAME_H1),
                ("h4", mt5.TIMEFRAME_H4),
            ):
                pq_path = HIST_DIR / f"fundingpips_{cid.lower()}_{tf_label}.parquet"
                if pq_path.exists():
                    norm_df = pd.read_parquet(pq_path)
                    clk_meta = {"method": "REUSED_EXISTING_PARQUET"}
                else:
                    raw_df = _pull_rates_chunked(
                        mt5, resolved, tf_const, PULL_START_DT, PULL_END_DT
                    )
                    if raw_df.empty:
                        tf_data[tf_label] = {"available": False, "n_bars": 0}
                        continue
                    norm_df, clk_meta = _save_normalized_parquet(
                        raw_df, asset_class=tsym.asset_class, out_path=pq_path
                    )
                    del raw_df
                spread_stats = compute_bar_spread_stats(norm_df["spread"])
                med_sp_pts = float(spread_stats["median_pts"] or 0.0)
                if tf_label == "h1":
                    last_h1_close = float(norm_df["close"].iloc[-1])
                    last_h1_spread_pts = med_sp_pts
                t0_dt = pd.to_datetime(
                    norm_df["timestamp_utc"].iloc[0], utc=True
                ).to_pydatetime()
                t1_dt = pd.to_datetime(
                    norm_df["timestamp_utc"].iloc[-1], utc=True
                ).to_pydatetime()
                span_yrs = (t1_dt - t0_dt).total_seconds() / (365.25 * 86400.0)
                if t0_dt > SHORT_HISTORY_CUTOFF:
                    flag = f"SHORT_HISTORY_WARN_{tf_label.upper()}"
                    if flag not in hist_flags:
                        hist_flags.append(flag)

                clock_audit = (
                    _audit_utc_clock(
                        norm_df,
                        asset_class=tsym.asset_class,
                        exness_overlap_file=tsym.exness_overlap_parquet,
                    )
                    if tf_label == "h1"
                    else {"status": "SAME_CONVERSION_AS_H1"}
                )
                tf_data[tf_label] = {
                    "available": True,
                    "parquet": str(pq_path.relative_to(ROOT)).replace("\\", "/"),
                    "n_bars": len(norm_df),
                    "start_utc": norm_df["timestamp_utc"].iloc[0],
                    "end_utc": norm_df["timestamp_utc"].iloc[-1],
                    "span_years": round(span_yrs, 2),
                    "spread_bars": spread_stats,
                    "clock_conversion": clk_meta,
                    "clock_audit": clock_audit,
                    "_ref_close_median": float(norm_df["close"].median()),
                    "_atr14_median_px": float(
                        calculate_atr(
                            norm_df["high"], norm_df["low"], norm_df["close"], 14
                        )
                        .dropna()
                        .median()
                    ),
                }
                del norm_df
                gc.collect()

            # Use live tick if positive; on holiday/unsubscribed symbols fall back to last real H1 bar close
            if ref_bid > 0.0:
                ref_price_source = "LIVE_TICK"
            elif last_h1_close is not None and last_h1_close > 0.0:
                ref_bid = last_h1_close
                ref_ask = last_h1_close + ((last_h1_spread_pts or 0.0) * point)
                ref_price_source = "LAST_H1_BAR_CLOSE_2026_12_23"
            else:
                raise ValueError(f"No valid ref price available for {cid}")

            parity = _check_order_calc_parity(mt5, resolved, info, ref_bid, ref_ask)
            notional_usd = parity["notional_usd_1lot"]
            if notional_usd is None or notional_usd <= 0.0:
                # Fallback strictly from broker tick_value_loss / tick_size (flag clearly)
                eff_tv = float(
                    getattr(info, "trade_tick_value_loss", 0.0) or 0.0
                ) or float(info.trade_tick_value)
                ts_sz = float(info.trade_tick_size)
                if eff_tv > 0.0 and ts_sz > 0.0:
                    notional_usd = ref_bid * (eff_tv / ts_sz)
                    parity["notional_usd_1lot_fallback"] = round(notional_usd, 2)
            if notional_usd and notional_usd > 0.0:
                comm_swing_bps = (
                    tsym.commission_swing_usd_per_lot_rt / notional_usd
                ) * 10_000.0
                comm_std_bps = (
                    tsym.commission_std_usd_per_lot_rt / notional_usd
                ) * 10_000.0
            else:
                raise ValueError(f"Cannot compute notional USD/lot for {cid}")
            if tsym.asset_class in ("fx", "metal") and comm_swing_bps <= 0.0:
                raise ValueError(f"FX/Metal commission bps unexpectedly <= 0 for {cid}")

            swap_mode = int(getattr(info, "swap_mode", -1))
            swap_long_raw = float(info.swap_long)
            swap_short_raw = float(info.swap_short)
            swap_long_bps, swap_method = _compute_proportional_swap_bps(
                swap_raw=swap_long_raw,
                swap_mode=swap_mode,
                point=point,
                ref_price=ref_bid,
            )
            swap_short_bps, _ = _compute_proportional_swap_bps(
                swap_raw=swap_short_raw,
                swap_mode=swap_mode,
                point=point,
                ref_price=ref_bid,
            )

            # Finalize Cost-to-ATR % using verified non-zero comm_swing_bps / comm_std_bps
            for tf_label in ("h1", "h4"):
                tinfo = tf_data.get(tf_label, {})
                if not tinfo.get("available"):
                    continue
                rc_med = float(tinfo.pop("_ref_close_median"))
                atr_med = float(tinfo.pop("_atr14_median_px"))
                med_sp_pts = float(tinfo["spread_bars"]["median_pts"] or 0.0)
                sl_15atr_bps = ((1.5 * atr_med) / rc_med) * 10_000.0
                sp_bps_med = ((med_sp_pts * point) / rc_med) * 10_000.0
                c_sw_bps = sp_bps_med + comm_swing_bps + tsym.slippage_bps_assumption
                c_st_bps = sp_bps_med + comm_std_bps + tsym.slippage_bps_assumption
                tinfo["cost_to_atr"] = {
                    "ref_close_median": round(rc_med, 5),
                    "atr14_median_px": round(atr_med, 6),
                    "atr14_median_bps": round((atr_med / rc_med) * 10_000.0, 2),
                    "sl_1_5_atr_bps": round(sl_15atr_bps, 2),
                    "spread_bps_at_med_px": round(sp_bps_med, 3),
                    "cost_swing_bps": round(c_sw_bps, 3),
                    "cost_std_bps": round(c_st_bps, 3),
                    "cost_to_1_5atr_swing_pct": round(
                        (c_sw_bps / sl_15atr_bps) * 100.0, 2
                    ),
                    "cost_to_1_5atr_std_pct": round(
                        (c_st_bps / sl_15atr_bps) * 100.0, 2
                    ),
                }

            h1_c_pct = (
                tf_data.get("h1", {})
                .get("cost_to_atr", {})
                .get("cost_to_1_5atr_swing_pct")
            )
            h4_c_pct = (
                tf_data.get("h4", {})
                .get("cost_to_atr", {})
                .get("cost_to_1_5atr_swing_pct")
            )
            eligible_h1 = (
                h1_c_pct is not None and h1_c_pct <= COST_TO_ATR_SCREEN_MAX_PCT
            )
            eligible_h4 = (
                h4_c_pct is not None and h4_c_pct <= COST_TO_ATR_SCREEN_MAX_PCT
            )

            symbols_report[cid] = {
                "available": True,
                "canonical_id": cid,
                "broker_symbol": resolved,
                "asset_class": tsym.asset_class,
                "session_mode": tsym.session_mode,
                "digits": int(info.digits),
                "point": point,
                "contract_size": float(info.trade_contract_size),
                "tick_size": float(info.trade_tick_size),
                "tick_value": float(info.trade_tick_value),
                "trade_tick_value_loss": float(
                    getattr(info, "trade_tick_value_loss", 0.0) or 0.0
                ),
                "trade_calc_mode": int(getattr(info, "trade_calc_mode", -1)),
                "currency_profit": str(getattr(info, "currency_profit", "")),
                "ref_bid": round(ref_bid, int(info.digits)),
                "ref_ask": round(ref_ask, int(info.digits)),
                "ref_price_source": ref_price_source,
                "swap_mode": swap_mode,
                "swap_long": swap_long_raw,
                "swap_short": swap_short_raw,
                "swap_rollover3days": int(getattr(info, "swap_rollover3days", 3)),
                "swap_long_bps_per_night": swap_long_bps,
                "swap_short_bps_per_night": swap_short_bps,
                "swap_bps_method": swap_method,
                "order_calc_profit_parity": parity,
                "commission_swing_usd_per_lot_rt": tsym.commission_swing_usd_per_lot_rt,
                "commission_std_usd_per_lot_rt": tsym.commission_std_usd_per_lot_rt,
                "commission_swing_bps_rt": round(comm_swing_bps, 4),
                "commission_std_bps_rt": round(comm_std_bps, 4),
                "slippage_bps_assumption": tsym.slippage_bps_assumption,
                "slippage_source": "ASSUMPTION_EXNESS_BASELINE",
                "ssot_verify_flag": "NEEDS_MANUAL_VERIFY",
                "history_flags": hist_flags,
                "eligible_h1_le_4pct": bool(eligible_h1),
                "eligible_h4_le_4pct": bool(eligible_h4),
                "timeframes": tf_data,
            }
            print(
                f"  -> {resolved} ref={ref_bid:.{int(info.digits)}f}({ref_price_source[:4]}) "
                f"dev={parity.get('deviation_pct')}% comm={comm_swing_bps:.3f}bps "
                f"swapL/S={swap_long_bps}/{swap_short_bps} "
                f"H1_c={h1_c_pct}%({eligible_h1}) H4_c={h4_c_pct}%({eligible_h4})",
                flush=True,
            )
            gc.collect()
    finally:
        if mt5_online and mt5 is not None:
            mt5.shutdown()

    probe_out = {
        "meta": {
            "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mt5_online": mt5_online,
            "holiday_note": "2026-12-24 holiday: spread stats use historical bar spread > 0 through 2026-12-23, not live tick spread.",
            "cost_to_atr_screen_threshold_pct": COST_TO_ATR_SCREEN_MAX_PCT,
            "slippage_note": "ASSUMPTION_EXNESS_BASELINE (not live FundingPips trial-fill verified)",
            "ssot_note": "All new symbols carry NEEDS_MANUAL_VERIFY for commission/swap/slippage in YAML SSOT.",
        },
        "account": account_info,
        "local_non_core_inventory": local_inv,
        "symbols": symbols_report,
    }
    (out_dir / "probe_inventory.json").write_text(
        json.dumps(probe_out, indent=2, allow_nan=False), encoding="utf-8"
    )
    return probe_out


# ---------------------------------------------------------------------------
# Tahap 2: Frozen-Rule Cross-Instrument Falsification (5 Gates, Zero Tuning)
# ---------------------------------------------------------------------------


def _load_existing_4_sleeves() -> dict[str, list[dict[str, Any]]]:
    """Load realized trades of the 4 existing `GO` sleeves from `aeafd4b` artifacts."""
    out: dict[str, list[dict[str, Any]]] = {}
    for sname, fname in EXISTING_SLEEVE_FILES.items():
        fpath = TOP3_DIR / fname
        if not fpath.exists():
            raise FileNotFoundError(f"Missing existing sleeve CSV: {fpath}")
        rows: list[dict[str, Any]] = []
        with fpath.open("r", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                rows.append(
                    {
                        "entry_epoch": int(r["entry_epoch"]),
                        "exit_epoch": int(r["exit_epoch"]),
                        "net_r": float(r["net_r"]),
                    }
                )
        out[sname] = rows
    return out


def _daily_r_from_dicts(
    trades: list[dict[str, Any]], start_dt: datetime, end_dt: datetime
) -> np.ndarray:
    d0 = start_dt.date()
    d1 = end_dt.date()
    n_days = (d1 - d0).days + 1
    arr = np.zeros(n_days, dtype=float)
    for t in trades:
        dk = datetime.fromtimestamp(int(t["exit_epoch"]), tz=UTC).date()
        pos = (dk - d0).days
        if 0 <= pos < n_days:
            arr[pos] += float(t["net_r"])
    return arr


def _build_simple_spec_from_probe(
    sym_meta: dict[str, Any],
    *,
    spread_pts: float,
    use_std_comm: bool = False,
) -> SimpleCostSpec:
    comm_usd = float(
        sym_meta["commission_std_usd_per_lot_rt"]
        if use_std_comm
        else sym_meta["commission_swing_usd_per_lot_rt"]
    )
    comm_bps = float(
        sym_meta["commission_std_bps_rt"]
        if use_std_comm
        else sym_meta["commission_swing_bps_rt"]
    )
    point = float(sym_meta["point"])
    ref_bid = float(sym_meta["ref_bid"])
    spread_fixed_px = spread_pts * point
    spread_bps = (spread_fixed_px / ref_bid) * 10_000.0 if ref_bid > 0 else 0.0
    return SimpleCostSpec(
        symbol=str(sym_meta["broker_symbol"]),
        contract_size=float(sym_meta["contract_size"]),
        point=point,
        ref_bid=ref_bid,
        is_24_7=False,
        spread_pts=spread_pts,
        spread_fixed_px=spread_fixed_px,
        spread_bps=spread_bps,
        commission_usd_per_lot_rt=comm_usd,
        commission_bps_rt=comm_bps,
        slippage_bps=float(sym_meta["slippage_bps_assumption"]),
        slippage_source="ASSUMPTION_EXNESS_BASELINE",
        swap_long_bps_per_night=float(sym_meta["swap_long_bps_per_night"] or 0.0),
        swap_short_bps_per_night=float(sym_meta["swap_short_bps_per_night"] or 0.0),
        swap_triple_day=int(sym_meta["swap_rollover3days"]),
    )


def _cost_model_from_spec(
    spec: SimpleCostSpec,
    *,
    asset_class: str,
    tick_size: float,
) -> InstrumentCostModel:
    """Convert `SimpleCostSpec` into `InstrumentCostModel` for `simulate_xauusd_anchor`.

    Matches `_load_fp_xauusd_model`: folds round-trip commission bps into `slippage_bps`
    so `compute_symmetrical_cost_r` charges exact `spread + slippage + commission`.
    """
    return InstrumentCostModel(
        symbol=spec.symbol,
        instrument_id=spec.symbol,
        asset_class=asset_class,
        tick_size=tick_size,
        contract_size=spec.contract_size,
        is_24_7=spec.is_24_7,
        spread_bps=spec.spread_bps,
        slippage_bps=spec.slippage_bps + spec.commission_bps_rt,
        swap_long_bps_per_night=spec.swap_long_bps_per_night,
        swap_short_bps_per_night=spec.swap_short_bps_per_night,
        swap_triple_day=spec.swap_triple_day,
        execution_profile=ExecutionProfile(
            exit_policy="BE_TRAIL_1_5",
            trail_atr_mult=1.5,
            min_rr=2.0,
            max_hold_bars=48,
            time_invalidation_bars=192,
            atr_trailing_timeframe="TIMEFRAME_H4",
            max_positions_per_instrument=1,
            risk_per_trade_pct=0.0018,
        ),
    )


def _load_fp_parquet(rel_path: str) -> pd.DataFrame:
    df = pd.read_parquet(ROOT / rel_path)
    df["ts_utc"] = pd.to_datetime(df["timestamp_utc"], utc=True)
    epoch_origin = pd.Timestamp("1970-01-01", tz=UTC)
    df["epoch"] = ((df["ts_utc"] - epoch_origin) // pd.Timedelta("1s")).astype(np.int64)
    return df.sort_values("epoch").reset_index(drop=True)


def _evaluate_rule_gates(
    *,
    symbol: str,
    rule_id: str,
    timeframe: str,
    trades: list[SimpleTrade] | list[AnchorTrade],
    plateau_cells: list[dict[str, Any]],
    span_all_weeks: float,
    span_is_weeks: float,
    span_oos_weeks: float,
    span_years_actual: float,
    short_history: bool,
    existing_daily_all: dict[str, np.ndarray],
    existing_daily_oos: dict[str, np.ndarray],
    cand_daily_all: np.ndarray,
    cand_daily_oos: np.ndarray,
    stress_override: dict[str, dict[str, Any]] | None = None,
    alt_cost_label: str | None = None,
    alt_cost_trades: list[SimpleTrade] | None = None,
    primary_cost_label: str,
    extra_notes: list[str] | None = None,
) -> dict[str, Any]:
    """Run all 5 mandatory gates objectively (GO_STRONG / GO / CONDITIONAL / NO_GO)."""
    is_tr = [t for t in trades if t.entry_epoch < EPOCH_2024]
    oos_tr = [t for t in trades if t.entry_epoch >= EPOCH_2024]
    oos_long = [t for t in oos_tr if t.side == "LONG"]
    oos_short = [t for t in oos_tr if t.side == "SHORT"]

    stats_all = _trade_array_stats(trades, span_weeks=span_all_weeks)
    stats_is = _trade_array_stats(is_tr, span_weeks=span_is_weeks)
    stats_oos = _trade_array_stats(oos_tr, span_weeks=span_oos_weeks)
    by_year = _breakdown_by_year(trades)
    close_reasons = _breakdown_close_reasons(trades)
    close_reasons_oos = _breakdown_close_reasons(oos_tr)

    # Gate 1: IS vs OOS
    g1_n_oos_ok = stats_oos["n"] >= 50
    g1_is_ok = stats_is["mean_net_r"] > 0.0
    g1_oos_ok = (stats_oos["mean_net_r"] > 0.0) and ((stats_oos["pf"] or 0.0) > 1.0)
    gate1_pass = g1_n_oos_ok and g1_is_ok and g1_oos_ok

    # Gate 2: Plateau around frozen params (NO replacement!)
    if plateau_cells:
        pos_frac = sum(1 for c in plateau_cells if c["oos_mean_net_r"] > 0.0) / len(
            plateau_cells
        )
        pfs = [float(c["oos_pf"]) for c in plateau_cells if c["oos_pf"] is not None]
        med_pf = float(np.median(pfs)) if pfs else 0.0
        med_mean_r = float(
            np.median([float(c["oos_mean_net_r"]) for c in plateau_cells])
        )
    else:
        pos_frac, med_pf, med_mean_r = 0.0, 0.0, 0.0
    gate2_pass = (pos_frac >= 0.60) and (med_pf > 1.10)

    # Gate 3: Fixed-set cost stress (no re-filtering)
    if stress_override is not None:
        stress_primary = stress_override
    elif trades and isinstance(trades[0], SimpleTrade):
        stress_primary = compute_fixed_set_cost_stress(trades)  # type: ignore[arg-type]
    else:
        stress_primary = compute_fixed_set_cost_stress([])
    c15_oos = stress_primary["combined_1_5x"]["oos"]
    c20_oos = stress_primary["combined_2_0x"]["oos"]
    gate3_pass = (c15_oos["mean_net_r"] > 0.0) and ((c15_oos["pf"] or 0.0) > 1.0)

    alt_cost_block: dict[str, Any] | None = None
    if alt_cost_label and alt_cost_trades is not None:
        a_is = [t for t in alt_cost_trades if t.entry_epoch < EPOCH_2024]
        a_oos = [t for t in alt_cost_trades if t.entry_epoch >= EPOCH_2024]
        alt_cost_block = {
            "label": alt_cost_label,
            "is": _trade_array_stats(a_is, span_weeks=span_is_weeks),
            "oos": _trade_array_stats(a_oos, span_weeks=span_oos_weeks),
            "stress": compute_fixed_set_cost_stress(alt_cost_trades),
        }

    # Gate 4: Symmetry & Correlation vs ALL 4 existing GO sleeves
    long_oos_stats = _trade_array_stats(oos_long)
    short_oos_stats = _trade_array_stats(oos_short)
    corr_vs_existing: dict[str, dict[str, Any]] = {}
    max_abs_corr_all = 0.0
    max_abs_corr_oos = 0.0
    for ex_name, ex_all_arr in existing_daily_all.items():
        c_all = _corr_pair(ex_all_arr, cand_daily_all)
        c_oos = _corr_pair(existing_daily_oos[ex_name], cand_daily_oos)
        d_all = _downside_stats_when_anchor_neg(ex_all_arr, cand_daily_all)
        d_oos = _downside_stats_when_anchor_neg(
            existing_daily_oos[ex_name], cand_daily_oos
        )
        if c_all is not None:
            max_abs_corr_all = max(max_abs_corr_all, abs(c_all))
        if c_oos is not None:
            max_abs_corr_oos = max(max_abs_corr_oos, abs(c_oos))
        corr_vs_existing[ex_name] = {
            "corr_all": c_all,
            "corr_oos": c_oos,
            "downside_corr_all": d_all["corr_when_anchor_neg"],
            "downside_corr_oos": d_oos["corr_when_anchor_neg"],
        }

    corr_ok = (max_abs_corr_all < CORR_THRESHOLD) and (
        max_abs_corr_oos < CORR_THRESHOLD
    )
    severe_asymmetry = (
        long_oos_stats["mean_net_r"] > 0.0 and short_oos_stats["mean_net_r"] < 0.0
    ) or (short_oos_stats["mean_net_r"] > 0.0 and long_oos_stats["mean_net_r"] < 0.0)
    both_sides_ok = (
        long_oos_stats["n"] >= 10
        and short_oos_stats["n"] >= 10
        and long_oos_stats["mean_net_r"] >= 0.0
        and short_oos_stats["mean_net_r"] >= 0.0
    )

    pos_years = sum(
        1 for y_st in by_year.values() if float(y_st.get("sum_net_r", 0.0)) > 0.0
    )
    total_years_present = len(by_year)
    y25 = by_year.get("2025", {})
    y25_mean = float(y25.get("mean_net_r", 0.0))
    y25_not_crushed = y25_mean > -0.05
    c20_ok = (c20_oos["mean_net_r"] > 0.0) and ((c20_oos["pf"] or 0.0) > 1.0)

    # Gate 5: Strict honest verdict
    reasons_fail: list[str] = []
    caveats: list[str] = list(extra_notes or [])
    if not g1_n_oos_ok:
        reasons_fail.append(f"n_oos={stats_oos['n']}<50")
    if not g1_is_ok:
        reasons_fail.append(f"IS_meanR={stats_is['mean_net_r']}<=0")
    if not g1_oos_ok:
        reasons_fail.append(f"OOS_meanR={stats_oos['mean_net_r']}_PF={stats_oos['pf']}")
    if not gate2_pass:
        reasons_fail.append(f"plateau_pos={pos_frac * 100:.1f}%_medPF={med_pf:.3f}")
    if not gate3_pass:
        reasons_fail.append(
            f"stress_1_5x_oos_meanR={c15_oos['mean_net_r']}_PF={c15_oos['pf']}"
        )
    if not corr_ok:
        reasons_fail.append(
            f"max_abs_corr_all={max_abs_corr_all:.4f}_oos={max_abs_corr_oos:.4f}>=0.30"
        )

    if short_history:
        caveats.append(f"SHORT_HISTORY_WARN(span={span_years_actual:.2f}y)")
    if severe_asymmetry:
        caveats.append(
            f"ASYMMETRY_OOS(L={long_oos_stats['mean_net_r']:+.4f}/n={long_oos_stats['n']},"
            f"S={short_oos_stats['mean_net_r']:+.4f}/n={short_oos_stats['n']})"
        )
    if not c20_ok:
        caveats.append(f"NEG_2_0X(meanR={c20_oos['mean_net_r']:+.4f})")
    if not y25_not_crushed:
        caveats.append(f"WEAK_2025(meanR={y25_mean:+.4f})")
    if pos_years < 5:
        caveats.append(f"POS_YEARS={pos_years}/{total_years_present}")

    if reasons_fail:
        verdict = "NO_GO"
    elif severe_asymmetry:
        verdict = "CONDITIONAL"
    elif (
        (not short_history)
        and span_years_actual >= FULL_HISTORY_MIN_YEARS
        and pos_years >= 5
        and y25_not_crushed
        and c20_ok
        and both_sides_ok
        and corr_ok
    ):
        verdict = "GO_STRONG"
    else:
        verdict = "GO"

    return {
        "symbol": symbol,
        "rule_id": rule_id,
        "timeframe": timeframe,
        "primary_cost_label": primary_cost_label,
        "span_years_actual": round(span_years_actual, 2),
        "short_history_warn": short_history,
        "pos_years": pos_years,
        "total_years_present": total_years_present,
        "ssot_verify_flag": "NEEDS_MANUAL_VERIFY",
        "gate1_oos_wfa": {
            "pass": gate1_pass,
            "all": stats_all,
            "is_2020_2023": stats_is,
            "oos_2024_2026": stats_oos,
            "by_year": by_year,
            "close_reasons_all": close_reasons,
            "close_reasons_oos": close_reasons_oos,
        },
        "gate2_plateau": {
            "pass": gate2_pass,
            "n_cells": len(plateau_cells),
            "positive_oos_frac": round(pos_frac, 4),
            "median_oos_pf": round(med_pf, 3),
            "median_oos_mean_net_r": round(med_mean_r, 4),
        },
        "gate3_cost_stress": {
            "pass": gate3_pass,
            "primary": stress_primary,
            "alt_cost_comparison": alt_cost_block,
        },
        "gate4_symmetry_corr": {
            "corr_pass": corr_ok,
            "max_abs_corr_existing_all": round(max_abs_corr_all, 4),
            "max_abs_corr_existing_oos": round(max_abs_corr_oos, 4),
            "corr_vs_existing": corr_vs_existing,
            "oos_long": long_oos_stats,
            "oos_short": short_oos_stats,
            "both_sides_ok": both_sides_ok,
            "severe_asymmetry_oos": severe_asymmetry,
        },
        "gate5_verdict": {
            "verdict": verdict,
            "reasons_fail": reasons_fail,
            "caveats": caveats,
        },
    }


def _anchor_fixed_set_cost_stress(
    trades: list[AnchorTrade],
    spec: SimpleCostSpec,
) -> dict[str, dict[str, Any]]:
    """Re-price `AnchorTrade` (Rule E) across exact fixed-set multipliers."""
    from scripts.research_falsify_eda_top3 import (
        COST_STRESS_SCENARIOS,
        compute_metrics_r,
    )

    out: dict[str, dict[str, Any]] = {}
    if not trades:
        empty = compute_metrics_r(np.array([], dtype=float))
        for label, *_ in COST_STRESS_SCENARIOS:
            out[label] = {"all": empty, "oos": empty}
        return out

    base_total_cost = spec.spread_bps + spec.slippage_bps + spec.commission_bps_rt
    w_sp = spec.spread_bps / base_total_cost if base_total_cost > 0 else 0.0
    w_sl = spec.slippage_bps / base_total_cost if base_total_cost > 0 else 0.0
    w_cm = spec.commission_bps_rt / base_total_cost if base_total_cost > 0 else 0.0
    oos_mask = np.array([t.entry_epoch >= EPOCH_2024 for t in trades], dtype=bool)
    swap_all = np.array([t.swap_r for t in trades], dtype=float)
    raw_all = np.array([t.raw_r for t in trades], dtype=float)
    c1_all = np.array([t.spread_slip_comm_r for t in trades], dtype=float)

    for label, sm, slm, cm in COST_STRESS_SCENARIOS:
        eff_mult = sm * w_sp + slm * w_sl + cm * w_cm
        cost_s = eff_mult * c1_all
        net_s = raw_all - cost_s + swap_all
        out[label] = {
            "multipliers": {"spread": sm, "slippage": slm, "commission": cm},
            "all": compute_metrics_r(net_s, cost_r=cost_s, swap_r=swap_all),
            "oos": compute_metrics_r(
                net_s[oos_mask], cost_r=cost_s[oos_mask], swap_r=swap_all[oos_mask]
            ),
        }
    return out


def run_tahap2_sweep(out_dir: Path, probe_report: dict[str, Any]) -> dict[str, Any]:
    """Run all 5 frozen rules across eligible symbols sequentially (low RAM)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    trades_dir = out_dir / "trades"
    trades_dir.mkdir(parents=True, exist_ok=True)

    existing_trades = _load_existing_4_sleeves()
    start_dt = datetime(2020, 1, 1, tzinfo=UTC)
    end_ep = min(max(t["exit_epoch"] for t in trs) for trs in existing_trades.values())
    # Align end_dt cleanly to shared window capped at 2026-12-09 (same as aeafd4b)
    end_dt = datetime.fromtimestamp(end_ep, tz=UTC)
    dates_all, _ = _daily_r_series([], start_dt, end_dt)
    oos_mask = np.array([d >= "2024-01-01" for d in dates_all], dtype=bool)
    existing_daily_all = {
        k: _daily_r_from_dicts(v, start_dt, end_dt) for k, v in existing_trades.items()
    }
    existing_daily_oos = {k: v[oos_mask] for k, v in existing_daily_all.items()}
    span_is_weeks_full = (EPOCH_2024 - EPOCH_2020) / (7.0 * 86400.0)

    evaluated: dict[str, dict[str, Any]] = {}
    skipped: list[dict[str, Any]] = []
    tested_count = 0

    for cid, sym_meta in probe_report["symbols"].items():
        if not sym_meta.get("available"):
            skipped.append(
                {"symbol": cid, "reason": sym_meta.get("reason", "UNAVAILABLE")}
            )
            continue

        is_fx_or_metal = sym_meta["asset_class"] in ("fx", "metal")
        elig_h1 = bool(sym_meta.get("eligible_h1_le_4pct"))
        elig_h4 = bool(sym_meta.get("eligible_h4_le_4pct"))
        short_hist = bool(sym_meta.get("history_flags"))

        # ── H4 Rules: A, B, E ────────────────────────────────────────────────
        h4_info = sym_meta["timeframes"].get("h4", {})
        if h4_info.get("available") and elig_h4:
            print(f"[Tahap 2] {cid} H4 (Rules A, B, E)...", flush=True)
            df4 = _load_fp_parquet(h4_info["parquet"])
            o4 = df4["open"].to_numpy(dtype=float)
            h4 = df4["high"].to_numpy(dtype=float)
            l4 = df4["low"].to_numpy(dtype=float)
            c4 = df4["close"].to_numpy(dtype=float)
            ep4 = df4["epoch"].to_numpy(dtype=np.int64)
            atr4 = calculate_atr(df4["high"], df4["low"], df4["close"], 14).to_numpy(
                dtype=float
            )
            sp4_pts = float(h4_info["spread_bars"]["median_pts"] or 0.0)
            spec4_sw = _build_simple_spec_from_probe(
                sym_meta, spread_pts=sp4_pts, use_std_comm=False
            )
            spec4_st = _build_simple_spec_from_probe(
                sym_meta, spread_pts=sp4_pts, use_std_comm=True
            )
            min_ep4 = max(EPOCH_2020, int(ep4[0]))
            span_all_w4 = (int(ep4[-1]) - min_ep4) / (7.0 * 86400.0)
            span_is_w4 = max(
                0.01, (min(EPOCH_2024, int(ep4[-1])) - min_ep4) / (7.0 * 86400.0)
            )
            span_oos_w4 = max(0.01, (int(ep4[-1]) - EPOCH_2024) / (7.0 * 86400.0))
            span_yrs4 = float(h4_info["span_years"])
            cost_lbl4 = (
                f"FP Swing ${spec4_sw.commission_usd_per_lot_rt:.0f}/lot + "
                f"barSpread={sp4_pts:.1f}pts + slip={spec4_sw.slippage_bps:.2f}bps(EXNESS_ASSUMP) + swap"
            )

            sig_vce4 = build_vol_comp_exp_signals(
                h4, l4, c4, atr4, med_win=100, pct_win=252, pct_q=0.25, breakout_lb=10
            )
            # Precompute plateau signals once per symbol/TF
            pq_sigs4 = {
                pq: build_vol_comp_exp_signals(
                    h4, l4, c4, atr4, med_win=100, pct_win=252, pct_q=pq, breakout_lb=10
                )
                for pq in (0.20, 0.25, 0.30)
            }

            # Rule A & Rule B
            for rule_id, tp_val in (
                ("RULE_A_VOL_COMP_EXP_H4_TP3", 3.0),
                ("RULE_B_VOL_COMP_EXP_H4_NOTP", None),
            ):
                tested_count += 1
                key = f"{cid}__{rule_id}"
                trs = simulate_simple_trades(
                    candidate_name=key,
                    o=o4,
                    h=h4,
                    l=l4,
                    c=c4,
                    atr=atr4,
                    epochs=ep4,
                    signals=sig_vce4,
                    spec=spec4_sw,
                    sl_atr=1.5,
                    tp_atr=tp_val,
                    max_hold_bars=4,
                    bar_seconds=BAR_SECONDS_H4,
                    hard_intraday_flat=False,
                    force_zero_swap=False,
                    min_entry_epoch=EPOCH_2020,
                )
                alt_trs = (
                    simulate_simple_trades(
                        candidate_name=f"{key}_STD5",
                        o=o4,
                        h=h4,
                        l=l4,
                        c=c4,
                        atr=atr4,
                        epochs=ep4,
                        signals=sig_vce4,
                        spec=spec4_st,
                        sl_atr=1.5,
                        tp_atr=tp_val,
                        max_hold_bars=4,
                        bar_seconds=BAR_SECONDS_H4,
                        hard_intraday_flat=False,
                        force_zero_swap=False,
                        min_entry_epoch=EPOCH_2020,
                    )
                    if is_fx_or_metal
                    else None
                )
                plateau: list[dict[str, Any]] = []
                for pq, spq in pq_sigs4.items():
                    for sl_a in (1.25, 1.50, 1.75):
                        for mh in (4, 5, 6):
                            ptrs = simulate_simple_trades(
                                candidate_name="P",
                                o=o4,
                                h=h4,
                                l=l4,
                                c=c4,
                                atr=atr4,
                                epochs=ep4,
                                signals=spq,
                                spec=spec4_sw,
                                sl_atr=sl_a,
                                tp_atr=tp_val,
                                max_hold_bars=mh,
                                bar_seconds=BAR_SECONDS_H4,
                                hard_intraday_flat=False,
                                force_zero_swap=False,
                                min_entry_epoch=EPOCH_2024,
                            )
                            st = _trade_array_stats(ptrs, span_weeks=span_oos_w4)
                            plateau.append(
                                {"oos_mean_net_r": st["mean_net_r"], "oos_pf": st["pf"]}
                            )
                _, cd_all = _daily_r_series(trs, start_dt, end_dt)
                rep = _evaluate_rule_gates(
                    symbol=cid,
                    rule_id=rule_id,
                    timeframe="H4",
                    trades=trs,
                    plateau_cells=plateau,
                    span_all_weeks=span_all_w4,
                    span_is_weeks=span_is_w4,
                    span_oos_weeks=span_oos_w4,
                    span_years_actual=span_yrs4,
                    short_history=short_hist,
                    existing_daily_all=existing_daily_all,
                    existing_daily_oos=existing_daily_oos,
                    cand_daily_all=cd_all,
                    cand_daily_oos=cd_all[oos_mask],
                    alt_cost_label=(
                        f"FP Standard ${spec4_st.commission_usd_per_lot_rt:.0f}/lot"
                        if is_fx_or_metal
                        else None
                    ),
                    alt_cost_trades=alt_trs,
                    primary_cost_label=cost_lbl4,
                )
                evaluated[key] = rep
                if rep["gate5_verdict"]["verdict"] in (
                    "GO_STRONG",
                    "GO",
                    "CONDITIONAL",
                ):
                    _write_trades_csv(trades_dir / f"{key.lower()}_trades.csv", trs)

            # Rule E: DONCHIAN16_BE_TRAIL_H4
            tested_count += 1
            rule_e = "RULE_E_DONCHIAN16_BE_TRAIL_H4"
            key_e = f"{cid}__{rule_e}"
            sig_dc = build_donchian_signals(h4, l4, c4, lookback_dc=16, warmup_bar=140)
            model_e = _cost_model_from_spec(
                spec4_sw,
                asset_class=str(sym_meta["asset_class"]),
                tick_size=float(sym_meta["tick_size"]),
            )
            trs_e = simulate_xauusd_anchor(
                o=o4,
                h=h4,
                l=l4,
                c=c4,
                atr=atr4,
                epochs=ep4,
                signals=sig_dc,
                model=model_e,
                sl_mult=2.25,
                rr_target=3.0,
                trail_mult=1.5,
                max_hold=48,
                min_entry_epoch=EPOCH_2020,
                gap_adjusted_sl=True,
            )
            dc_sigs = {
                dc: build_donchian_signals(h4, l4, c4, lookback_dc=dc, warmup_bar=140)
                for dc in (12, 16, 20)
            }
            plateau_e: list[dict[str, Any]] = []
            for sdc in dc_sigs.values():
                for sl_m in (1.75, 2.25, 2.75):
                    for tr_m in (1.25, 1.50, 1.75):
                        ptrs_e = simulate_xauusd_anchor(
                            o=o4,
                            h=h4,
                            l=l4,
                            c=c4,
                            atr=atr4,
                            epochs=ep4,
                            signals=sdc,
                            model=model_e,
                            sl_mult=sl_m,
                            rr_target=3.0,
                            trail_mult=tr_m,
                            max_hold=48,
                            min_entry_epoch=EPOCH_2024,
                            gap_adjusted_sl=True,
                        )
                        st = _trade_array_stats(ptrs_e, span_weeks=span_oos_w4)
                        plateau_e.append(
                            {"oos_mean_net_r": st["mean_net_r"], "oos_pf": st["pf"]}
                        )
            _, cd_e_all = _daily_r_series(trs_e, start_dt, end_dt)
            stress_e = _anchor_fixed_set_cost_stress(trs_e, spec4_sw)
            rep_e = _evaluate_rule_gates(
                symbol=cid,
                rule_id=rule_e,
                timeframe="H4",
                trades=trs_e,
                plateau_cells=plateau_e,
                span_all_weeks=span_all_w4,
                span_is_weeks=span_is_w4,
                span_oos_weeks=span_oos_w4,
                span_years_actual=span_yrs4,
                short_history=short_hist,
                existing_daily_all=existing_daily_all,
                existing_daily_oos=existing_daily_oos,
                cand_daily_all=cd_e_all,
                cand_daily_oos=cd_e_all[oos_mask],
                stress_override=stress_e,
                primary_cost_label=cost_lbl4,
            )
            evaluated[key_e] = rep_e
            if rep_e["gate5_verdict"]["verdict"] in ("GO_STRONG", "GO", "CONDITIONAL"):
                _write_trades_csv(trades_dir / f"{key_e.lower()}_trades.csv", trs_e)

            del df4, o4, h4, l4, c4, ep4, atr4, sig_vce4, pq_sigs4, sig_dc, dc_sigs
            gc.collect()
        elif h4_info.get("available"):
            skipped.append(
                {
                    "symbol": cid,
                    "timeframe": "H4",
                    "reason": f"COST_TO_1_5ATR_GT_4PCT ({h4_info.get('cost_to_atr', {}).get('cost_to_1_5atr_swing_pct')}%)",
                }
            )

        # ── H1 Rules: C, D ───────────────────────────────────────────────────
        h1_info = sym_meta["timeframes"].get("h1", {})
        if h1_info.get("available") and elig_h1:
            print(f"[Tahap 2] {cid} H1 (Rules C, D)...", flush=True)
            df1 = _load_fp_parquet(h1_info["parquet"])
            o1 = df1["open"].to_numpy(dtype=float)
            h1 = df1["high"].to_numpy(dtype=float)
            l1 = df1["low"].to_numpy(dtype=float)
            c1 = df1["close"].to_numpy(dtype=float)
            ep1 = df1["epoch"].to_numpy(dtype=np.int64)
            atr1 = calculate_atr(df1["high"], df1["low"], df1["close"], 14).to_numpy(
                dtype=float
            )
            sp1_pts = float(h1_info["spread_bars"]["median_pts"] or 0.0)
            spec1_sw = _build_simple_spec_from_probe(
                sym_meta, spread_pts=sp1_pts, use_std_comm=False
            )
            spec1_st = _build_simple_spec_from_probe(
                sym_meta, spread_pts=sp1_pts, use_std_comm=True
            )
            min_ep1 = max(EPOCH_2020, int(ep1[0]))
            span_all_w1 = (int(ep1[-1]) - min_ep1) / (7.0 * 86400.0)
            span_is_w1 = max(
                0.01, (min(EPOCH_2024, int(ep1[-1])) - min_ep1) / (7.0 * 86400.0)
            )
            span_oos_w1 = max(0.01, (int(ep1[-1]) - EPOCH_2024) / (7.0 * 86400.0))
            span_yrs1 = float(h1_info["span_years"])
            cost_lbl1 = (
                f"FP Swing ${spec1_sw.commission_usd_per_lot_rt:.0f}/lot + "
                f"barSpread={sp1_pts:.1f}pts + slip={spec1_sw.slippage_bps:.2f}bps(EXNESS_ASSUMP)"
            )

            # Rule C: VOL_COMP_EXP_H1_NOTP (MH=8)
            tested_count += 1
            rule_c = "RULE_C_VOL_COMP_EXP_H1_NOTP"
            key_c = f"{cid}__{rule_c}"
            sig_c = build_vol_comp_exp_signals(
                h1, l1, c1, atr1, med_win=100, pct_win=252, pct_q=0.25, breakout_lb=10
            )
            trs_c = simulate_simple_trades(
                candidate_name=key_c,
                o=o1,
                h=h1,
                l=l1,
                c=c1,
                atr=atr1,
                epochs=ep1,
                signals=sig_c,
                spec=spec1_sw,
                sl_atr=1.5,
                tp_atr=None,
                max_hold_bars=8,
                bar_seconds=BAR_SECONDS_H1,
                hard_intraday_flat=False,
                force_zero_swap=False,
                min_entry_epoch=EPOCH_2020,
            )
            alt_c = (
                simulate_simple_trades(
                    candidate_name=f"{key_c}_STD5",
                    o=o1,
                    h=h1,
                    l=l1,
                    c=c1,
                    atr=atr1,
                    epochs=ep1,
                    signals=sig_c,
                    spec=spec1_st,
                    sl_atr=1.5,
                    tp_atr=None,
                    max_hold_bars=8,
                    bar_seconds=BAR_SECONDS_H1,
                    hard_intraday_flat=False,
                    force_zero_swap=False,
                    min_entry_epoch=EPOCH_2020,
                )
                if is_fx_or_metal
                else None
            )
            plateau_c: list[dict[str, Any]] = []
            for pq in (0.20, 0.25, 0.30):
                spq = build_vol_comp_exp_signals(
                    h1, l1, c1, atr1, med_win=100, pct_win=252, pct_q=pq, breakout_lb=10
                )
                for sl_a in (1.25, 1.50, 1.75):
                    for mh in (6, 8, 10):
                        ptrs = simulate_simple_trades(
                            candidate_name="P",
                            o=o1,
                            h=h1,
                            l=l1,
                            c=c1,
                            atr=atr1,
                            epochs=ep1,
                            signals=spq,
                            spec=spec1_sw,
                            sl_atr=sl_a,
                            tp_atr=None,
                            max_hold_bars=mh,
                            bar_seconds=BAR_SECONDS_H1,
                            hard_intraday_flat=False,
                            force_zero_swap=False,
                            min_entry_epoch=EPOCH_2024,
                        )
                        st = _trade_array_stats(ptrs, span_weeks=span_oos_w1)
                        plateau_c.append(
                            {"oos_mean_net_r": st["mean_net_r"], "oos_pf": st["pf"]}
                        )
            _, cd_c_all = _daily_r_series(trs_c, start_dt, end_dt)
            rep_c = _evaluate_rule_gates(
                symbol=cid,
                rule_id=rule_c,
                timeframe="H1",
                trades=trs_c,
                plateau_cells=plateau_c,
                span_all_weeks=span_all_w1,
                span_is_weeks=span_is_w1,
                span_oos_weeks=span_oos_w1,
                span_years_actual=span_yrs1,
                short_history=short_hist,
                existing_daily_all=existing_daily_all,
                existing_daily_oos=existing_daily_oos,
                cand_daily_all=cd_c_all,
                cand_daily_oos=cd_c_all[oos_mask],
                alt_cost_label=(
                    f"FP Standard ${spec1_st.commission_usd_per_lot_rt:.0f}/lot"
                    if is_fx_or_metal
                    else None
                ),
                alt_cost_trades=alt_c,
                primary_cost_label=f"{cost_lbl1} + swap",
            )
            evaluated[key_c] = rep_c
            if rep_c["gate5_verdict"]["verdict"] in ("GO_STRONG", "GO", "CONDITIONAL"):
                _write_trades_csv(trades_dir / f"{key_c.lower()}_trades.csv", trs_c)

            # Rule D: SESSION_MOMENTUM_H1_NOTP (intraday-flat EOD, 0 swap)
            tested_count += 1
            rule_d = "RULE_D_SESSION_MOMENTUM_H1_NOTP"
            key_d = f"{cid}__{rule_d}"
            smode = str(sym_meta["session_mode"])
            extra_d: list[str] = []
            if smode == "NY":
                sig_fn = build_ny_session_momentum_signals
                if sym_meta["asset_class"] == "index_us":
                    extra_d.append("NY_H1_09ET_BLENDS_PREMARKET_VS_CASH_0930ET")
            elif smode == "TOKYO":
                sig_fn = build_tokyo_session_momentum_signals
                extra_d.append("TOKYO_09_10_SESSION_RULE_D")
            else:
                sig_fn = build_london_session_momentum_signals

            sig_d = sig_fn(df1, atr1, mom_threshold=0.75)
            trs_d = simulate_simple_trades(
                candidate_name=key_d,
                o=o1,
                h=h1,
                l=l1,
                c=c1,
                atr=atr1,
                epochs=ep1,
                signals=sig_d,
                spec=spec1_sw,
                sl_atr=1.5,
                tp_atr=None,
                max_hold_bars=None,
                bar_seconds=BAR_SECONDS_H1,
                hard_intraday_flat=True,
                flat_schedule=FP_MASTER_FLAT_SCHEDULE,
                force_zero_swap=True,
                min_entry_epoch=EPOCH_2020,
            )
            alt_d = (
                simulate_simple_trades(
                    candidate_name=f"{key_d}_STD5",
                    o=o1,
                    h=h1,
                    l=l1,
                    c=c1,
                    atr=atr1,
                    epochs=ep1,
                    signals=sig_d,
                    spec=spec1_st,
                    sl_atr=1.5,
                    tp_atr=None,
                    max_hold_bars=None,
                    bar_seconds=BAR_SECONDS_H1,
                    hard_intraday_flat=True,
                    flat_schedule=FP_MASTER_FLAT_SCHEDULE,
                    force_zero_swap=True,
                    min_entry_epoch=EPOCH_2020,
                )
                if is_fx_or_metal
                else None
            )
            plateau_d: list[dict[str, Any]] = []
            for mt in (0.60, 0.75, 0.90):
                smd = sig_fn(df1, atr1, mom_threshold=mt)
                for sl_a in (1.25, 1.50, 1.75, 2.00):
                    ptrs = simulate_simple_trades(
                        candidate_name="P",
                        o=o1,
                        h=h1,
                        l=l1,
                        c=c1,
                        atr=atr1,
                        epochs=ep1,
                        signals=smd,
                        spec=spec1_sw,
                        sl_atr=sl_a,
                        tp_atr=None,
                        max_hold_bars=None,
                        bar_seconds=BAR_SECONDS_H1,
                        hard_intraday_flat=True,
                        flat_schedule=FP_MASTER_FLAT_SCHEDULE,
                        force_zero_swap=True,
                        min_entry_epoch=EPOCH_2024,
                    )
                    st = _trade_array_stats(ptrs, span_weeks=span_oos_w1)
                    plateau_d.append(
                        {"oos_mean_net_r": st["mean_net_r"], "oos_pf": st["pf"]}
                    )
            _, cd_d_all = _daily_r_series(trs_d, start_dt, end_dt)
            rep_d = _evaluate_rule_gates(
                symbol=cid,
                rule_id=rule_d,
                timeframe="H1",
                trades=trs_d,
                plateau_cells=plateau_d,
                span_all_weeks=span_all_w1,
                span_is_weeks=span_is_w1,
                span_oos_weeks=span_oos_w1,
                span_years_actual=span_yrs1,
                short_history=short_hist,
                existing_daily_all=existing_daily_all,
                existing_daily_oos=existing_daily_oos,
                cand_daily_all=cd_d_all,
                cand_daily_oos=cd_d_all[oos_mask],
                alt_cost_label=(
                    f"FP Standard ${spec1_st.commission_usd_per_lot_rt:.0f}/lot (0 swap)"
                    if is_fx_or_metal
                    else None
                ),
                alt_cost_trades=alt_d,
                primary_cost_label=f"{cost_lbl1} + 0 swap EOD flat",
                extra_notes=extra_d,
            )
            evaluated[key_d] = rep_d
            if rep_d["gate5_verdict"]["verdict"] in ("GO_STRONG", "GO", "CONDITIONAL"):
                _write_trades_csv(trades_dir / f"{key_d.lower()}_trades.csv", trs_d)

            del df1, o1, h1, l1, c1, ep1, atr1, sig_c, sig_d
            gc.collect()
        elif h1_info.get("available"):
            skipped.append(
                {
                    "symbol": cid,
                    "timeframe": "H1",
                    "reason": f"COST_TO_1_5ATR_GT_4PCT ({h1_info.get('cost_to_atr', {}).get('cost_to_1_5atr_swing_pct')}%)",
                }
            )

    counts = {
        v: sum(1 for r in evaluated.values() if r["gate5_verdict"]["verdict"] == v)
        for v in ("GO_STRONG", "GO", "CONDITIONAL", "NO_GO")
    }
    n_pass = counts["GO_STRONG"] + counts["GO"]
    sweep_out = {
        "meta": {
            "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "shared_window_end_utc": end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "multiple_testing": {
                "total_tests_M": tested_count,
                "pass_GO_STRONG_plus_GO_k": n_pass,
                "pass_rate_k_over_M_pct": round((n_pass / tested_count * 100.0), 2)
                if tested_count
                else 0.0,
                "counts_by_verdict": counts,
                "caveat": "Multiple-testing transparency: with M tests and no tuning, evaluate k/M honestly against random chance.",
            },
            "frozen_rules": FROZEN_RULES,
            "is_window": "2020-01-01..2023-12-31 (or since symbol start if SHORT_HISTORY_WARN)",
            "oos_window": f"2024-01-01..{end_dt.date().isoformat()}",
        },
        "skipped": skipped,
        "results": evaluated,
        "span_is_weeks_full": round(span_is_weeks_full, 2),
    }
    (out_dir / "sweep_report.json").write_text(
        json.dumps(sweep_out, indent=2, allow_nan=False), encoding="utf-8"
    )
    return sweep_out


# ---------------------------------------------------------------------------
# Tahap 3: Expanded Portfolio Block Bootstrap MC (5,000 Paths, Live Haircut)
# ---------------------------------------------------------------------------


def _run_weighted_mc_sweep(
    *,
    label: str,
    daily_map: dict[str, np.ndarray],
    dates_all: list[str],
    sleeve_first_dates: dict[str, str],
    trade_counts_full: dict[str, int],
    trade_counts_oos: dict[str, int],
    risk_grid: tuple[float, ...],
) -> dict[str, Any]:
    oos_mask = np.array([d >= "2024-01-01" for d in dates_all], dtype=bool)
    n_days_full = len(dates_all)
    n_days_oos = int(np.sum(oos_mask))
    total_full = sum(trade_counts_full.values())
    total_oos = sum(trade_counts_oos.values())
    snames = list(daily_map.keys())

    # Inter-sleeve correlation (full & OOS)
    max_pair_all = 0.0
    max_pair_oos = 0.0
    pair_corrs: dict[str, dict[str, float | None]] = {}
    for a in snames:
        pair_corrs[a] = {}
        for b in snames:
            ca = _corr_pair(daily_map[a], daily_map[b])
            co = _corr_pair(daily_map[a][oos_mask], daily_map[b][oos_mask])
            pair_corrs[a][b] = ca
            if a != b:
                if ca is not None:
                    max_pair_all = max(max_pair_all, abs(ca))
                if co is not None:
                    max_pair_oos = max(max_pair_oos, abs(co))

    out_modes: dict[str, Any] = {}
    for mode in ("equal_risk", "is_inverse_vol"):
        sweep: dict[str, Any] = {}
        inv_meta: dict[str, Any] | None = None
        for r_avg in risk_grid:
            if mode == "equal_risk":
                w_map = {s: r_avg for s in snames}
            else:
                w_map, inv_meta = compute_is_inverse_vol_weights(
                    daily_map,
                    dates_all,
                    sleeve_first_dates=sleeve_first_dates,
                    avg_target_risk=r_avg,
                )
            port_all = np.zeros(n_days_full, dtype=float)
            for s in snames:
                port_all += daily_map[s] * w_map[s]
            port_oos = port_all[oos_mask]
            mc_full = _block_bootstrap_mc_portfolio(
                port_all, n_paths=MC_PATHS, block_days=MC_BLOCK_DAYS, seed=MC_SEED
            )
            mc_oos = _block_bootstrap_mc_portfolio(
                port_oos, n_paths=MC_PATHS, block_days=MC_BLOCK_DAYS, seed=MC_SEED
            )
            sweep[f"{r_avg * 100:.2f}%"] = {
                "avg_risk_pct": round(r_avg * 100.0, 2),
                "sleeve_risk_pct": {k: round(v * 100.0, 4) for k, v in w_map.items()},
                "full": mc_full,
                "oos": mc_oos,
            }

        safe_keys = [
            k for k, v in sweep.items() if v["full"]["pass_internal_p95_dd_lt_6"]
        ]
        best_key = safe_keys[-1] if safe_keys else None
        best_summary: dict[str, Any] | None = None
        if best_key is not None:
            bf = sweep[best_key]["full"]
            bo = sweep[best_key]["oos"]
            full_live = bf["mc_median_monthly_pct"] * LIVE_HAIRCUT_FACTOR
            oos_live = bo["mc_median_monthly_pct"] * LIVE_HAIRCUT_FACTOR
            best_summary = {
                "max_safe_avg_risk_pct": best_key,
                "sleeve_risk_pct": sweep[best_key]["sleeve_risk_pct"],
                "full_med_pct_mo": bf["mc_median_monthly_pct"],
                "full_med_usd_mo": bf["mc_median_monthly_usd"],
                "full_live_25pct_haircut_pct_mo": round(full_live, 3),
                "full_gap_to_2_0_pct_after_haircut": round(
                    TARGET_MONTHLY_LOW_PCT - full_live, 3
                ),
                "full_gap_to_3_0_pct_after_haircut": round(
                    TARGET_MONTHLY_HIGH_PCT - full_live, 3
                ),
                "oos_med_pct_mo": bo["mc_median_monthly_pct"],
                "oos_med_usd_mo": bo["mc_median_monthly_usd"],
                "oos_live_25pct_haircut_pct_mo": round(oos_live, 3),
                "oos_gap_to_2_0_pct_after_haircut": round(
                    TARGET_MONTHLY_LOW_PCT - oos_live, 3
                ),
                "oos_gap_to_3_0_pct_after_haircut": round(
                    TARGET_MONTHLY_HIGH_PCT - oos_live, 3
                ),
                "full_p95_dd_pct": bf["mc_p95_max_dd_pct"],
                "oos_p95_dd_pct": bo["mc_p95_max_dd_pct"],
                "full_p99_day_pct": bf["p99_daily_loss_active_days_pct"],
                "oos_p99_day_pct": bo["p99_daily_loss_active_days_pct"],
                "full_p_breach_pct": bf["p_breach_fp_full_pct"],
                "oos_p_breach_pct": bo["p_breach_fp_full_pct"],
                "full_pass_6m_pct": bf["p_pass_p1_p2_6m_pct"],
                "full_pass_12m_pct": bf["p_pass_p1_p2_12m_pct"],
                "oos_pass_6m_pct": bo["p_pass_p1_p2_6m_pct"],
                "oos_pass_12m_pct": bo["p_pass_p1_p2_12m_pct"],
            }
        out_modes[mode] = {
            "inv_vol_meta": inv_meta,
            "best_safe_full_p95_lt_6": best_summary,
            "risk_sweep": sweep,
        }

    return {
        "scenario": label,
        "n_sleeves": len(snames),
        "sleeves": snames,
        "trades_per_week_full": round(total_full / max(n_days_full / 7.0, 1.0), 2),
        "trades_per_month_full": round(total_full / max(n_days_full / 30.4375, 1.0), 2),
        "trades_per_week_oos": round(total_oos / max(n_days_oos / 7.0, 1.0), 2),
        "trades_per_month_oos": round(total_oos / max(n_days_oos / 30.4375, 1.0), 2),
        "max_offdiag_corr_all": round(max_pair_all, 4),
        "max_offdiag_corr_oos": round(max_pair_oos, 4),
        "modes": out_modes,
    }


def _load_new_sleeve_dicts(trades_csv: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with trades_csv.open("r", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            rows.append(
                {
                    "entry_epoch": int(r["entry_epoch"]),
                    "exit_epoch": int(r["exit_epoch"]),
                    "net_r": float(r["net_r"]),
                }
            )
    return rows


def run_tahap3_portfolio_mc(
    out_dir: Path,
    probe_report: dict[str, Any],
    sweep_report: dict[str, Any],
) -> dict[str, Any]:
    """Combine 4 existing `GO` sleeves with new `GO_STRONG` / `GO` sleeves and run MC."""
    existing_trades = _load_existing_4_sleeves()
    start_dt = datetime(2020, 1, 1, tzinfo=UTC)
    end_dt = datetime.fromisoformat(sweep_report["meta"]["shared_window_end_utc"])
    dates_all, _ = _daily_r_series([], start_dt, end_dt)

    sel_strong, dedup_strong = select_non_duplicate_candidates(
        sweep_report["results"], allowed_verdicts=frozenset({"GO_STRONG"})
    )
    sel_all_go, dedup_all_go = select_non_duplicate_candidates(
        sweep_report["results"], allowed_verdicts=frozenset({"GO_STRONG", "GO"})
    )

    risk_grid: tuple[float, ...] = (
        0.0006,
        0.0008,
        0.0010,
        0.0012,
        0.0014,
        0.0016,
        0.0018,
        0.0020,
        0.0025,
        0.0030,
    )

    scenarios: dict[str, Any] = {}
    trades_dir = out_dir / "trades"
    for label, new_keys in (
        ("BASELINE_4_EXISTING", []),
        ("SCENARIO_1_4_PLUS_GO_STRONG", sel_strong),
        ("SCENARIO_2_4_PLUS_GO_STRONG_AND_GO", sel_all_go),
    ):
        daily_map: dict[str, np.ndarray] = {}
        first_dates: dict[str, str] = {}
        cnt_full: dict[str, int] = {}
        cnt_oos: dict[str, int] = {}

        for ek, etrs in existing_trades.items():
            daily_map[ek] = _daily_r_from_dicts(etrs, start_dt, end_dt)
            first_dates[ek] = "2020-01-01"
            cnt_full[ek] = len(etrs)
            cnt_oos[ek] = sum(1 for t in etrs if t["entry_epoch"] >= EPOCH_2024)

        for nk in new_keys:
            csv_p = trades_dir / f"{nk.lower()}_trades.csv"
            if not csv_p.exists():
                continue
            ntrs = _load_new_sleeve_dicts(csv_p)
            rep_n = sweep_report["results"][nk]
            tf_l = str(rep_n["timeframe"]).lower()
            sym_start = probe_report["symbols"][rep_n["symbol"]]["timeframes"][tf_l][
                "start_utc"
            ][:10]
            daily_map[nk] = _daily_r_from_dicts(ntrs, start_dt, end_dt)
            first_dates[nk] = max("2020-01-01", sym_start)
            cnt_full[nk] = len(ntrs)
            cnt_oos[nk] = sum(1 for t in ntrs if t["entry_epoch"] >= EPOCH_2024)

        print(
            f"[Tahap 3] MC 5,000 paths for {label} ({len(daily_map)} sleeves)...",
            flush=True,
        )
        scenarios[label] = _run_weighted_mc_sweep(
            label=label,
            daily_map=daily_map,
            dates_all=dates_all,
            sleeve_first_dates=first_dates,
            trade_counts_full=cnt_full,
            trade_counts_oos=cnt_oos,
            risk_grid=risk_grid,
        )

    mc_out = {
        "meta": {
            "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "account_usd": INITIAL_EQUITY_USD,
            "mc_paths": MC_PATHS,
            "mc_block_days": MC_BLOCK_DAYS,
            "mc_seed": MC_SEED,
            "intraday_floating_caveat": "MC_INTRADAY_FLOATING:UNAVAILABLE_TRADE_CLOSE_ONLY",
            "live_haircut_factor": LIVE_HAIRCUT_FACTOR,
            "target_monthly_pct": [TARGET_MONTHLY_LOW_PCT, TARGET_MONTHLY_HIGH_PCT],
            "p95_dd_guardrail_pct": INTERNAL_P95_DD_GUARDRAIL_PCT,
            "selected_go_strong": sel_strong,
            "dedup_go_strong": dedup_strong,
            "selected_go_strong_and_go": sel_all_go,
            "dedup_go_strong_and_go": dedup_all_go,
        },
        "scenarios": scenarios,
    }
    (out_dir / "portfolio_mc_report.json").write_text(
        json.dumps(mc_out, indent=2, allow_nan=False), encoding="utf-8"
    )
    return mc_out


def write_human_summary(
    out_dir: Path,
    probe: dict[str, Any],
    sweep: dict[str, Any],
    mc: dict[str, Any],
) -> str:
    """Write compact audit-grade summary text to `summary.txt`."""
    lines: list[str] = []
    lines.append("=== TAHAP 1: PROBE & COST-TO-ATR SCREEN (FUNDINGPIPS-TRIAL) ===")
    lines.append(
        f"MT5 online={probe['meta']['mt5_online']} account={probe['account'].get('server')}"
    )
    for cid, s in probe["symbols"].items():
        if not s.get("available"):
            lines.append(f"  {cid:8s}: UNAVAILABLE ({s.get('reason')})")
            continue
        p = s["order_calc_profit_parity"]
        h1 = s["timeframes"].get("h1", {})
        h4 = s["timeframes"].get("h4", {})
        h1_c = h1.get("cost_to_atr", {}).get("cost_to_1_5atr_swing_pct")
        h4_c = h4.get("cost_to_atr", {}).get("cost_to_1_5atr_swing_pct")
        lines.append(
            f"  {cid:8s} ({s['broker_symbol']:7s}) dev={p.get('deviation_pct')}% "
            f"H1_sp={h1.get('spread_bars', {}).get('median_pts')}p/p90={h1.get('spread_bars', {}).get('p90_pts')} "
            f"H1_C/1.5ATR={h1_c}% H4_C/1.5ATR={h4_c}% "
            f"rng={str(h1.get('start_utc', ''))[:10]}..{str(h1.get('end_utc', ''))[:10]} "
            f"clk={h1.get('clock_audit', {}).get('status')} flags={s['history_flags']}"
        )

    mt = sweep["meta"]["multiple_testing"]
    lines.append(
        f"\n=== TAHAP 2: FROZEN-RULE FALSIFICATION (M={mt['total_tests_M']}, "
        f"k={mt['pass_GO_STRONG_plus_GO_k']}, k/M={mt['pass_rate_k_over_M_pct']:.1f}%, "
        f"counts={mt['counts_by_verdict']}) ==="
    )
    for k, r in sorted(
        sweep["results"].items(),
        key=lambda kv: (
            {"GO_STRONG": 0, "GO": 1, "CONDITIONAL": 2, "NO_GO": 3}[
                kv[1]["gate5_verdict"]["verdict"]
            ],
            -float(kv[1]["gate1_oos_wfa"]["oos_2024_2026"]["mean_net_r"]),
        ),
    ):
        g1, g2, g3, g4, g5 = (
            r["gate1_oos_wfa"],
            r["gate2_plateau"],
            r["gate3_cost_stress"],
            r["gate4_symmetry_corr"],
            r["gate5_verdict"],
        )
        si, so = g1["is_2020_2023"], g1["oos_2024_2026"]
        y25 = g1["by_year"].get("2025", {})
        c15 = g3["primary"]["combined_1_5x"]["oos"]
        c20 = g3["primary"]["combined_2_0x"]["oos"]
        if g5["verdict"] == "NO_GO":
            continue
        lines.append(
            f"  [{g5['verdict']:11s}] {k:42s} | IS n={si['n']:3d} mR={si['mean_net_r']:+.4f} PF={si['pf']} | "
            f"OOS n={so['n']:3d} mR={so['mean_net_r']:+.4f} PF={so['pf']} DD={so['max_dd_r']:.1f}R | "
            f"2025={y25.get('mean_net_r', 0):+.3f}(PF={y25.get('pf')}) | "
            f"L={g4['oos_long']['mean_net_r']:+.3f}({g4['oos_long']['n']}) "
            f"S={g4['oos_short']['mean_net_r']:+.3f}({g4['oos_short']['n']}) | "
            f"pl={g2['positive_oos_frac'] * 100:.0f}%/mPF={g2['median_oos_pf']} | "
            f"1.5x={c15['mean_net_r']:+.3f} 2.0x={c20['mean_net_r']:+.3f} | "
            f"maxCorr={g4['max_abs_corr_existing_all']:.3f}/{g4['max_abs_corr_existing_oos']:.3f} | "
            f"yrs+={r['pos_years']}/{r['total_years_present']} cav={g5['caveats']}"
        )

    lines.append(
        "\n=== TAHAP 3: PORTFOLIO BLOCK BOOTSTRAP MC (5,000 PATHS, SEED 42, $50K) ==="
    )
    lines.append(
        f"Selected GO_STRONG: {mc['meta']['selected_go_strong']} (dedup={mc['meta']['dedup_go_strong']})"
    )
    lines.append(
        f"Selected GO_STRONG+GO: {mc['meta']['selected_go_strong_and_go']} (dedup={mc['meta']['dedup_go_strong_and_go']})"
    )
    for sk, sr in mc["scenarios"].items():
        lines.append(
            f"\nScenario [{sk}] sleeves={sr['n_sleeves']} "
            f"tr/w={sr['trades_per_week_full']}(full)/{sr['trades_per_week_oos']}(oos) "
            f"maxPairCorr={sr['max_offdiag_corr_all']}/{sr['max_offdiag_corr_oos']}"
        )
        for mode, mv in sr["modes"].items():
            bs = mv["best_safe_full_p95_lt_6"]
            if bs is None:
                lines.append(f"  {mode:15s}: NO RISK LEVEL < 6.0% FULL p95 DD IN GRID")
                continue
            lines.append(
                f"  {mode:15s} @ avgRisk={bs['max_safe_avg_risk_pct']:>5s} | "
                f"FULL={bs['full_med_pct_mo']:+.2f}%/mo (0.75x={bs['full_live_25pct_haircut_pct_mo']:+.2f}%, "
                f"gap={bs['full_gap_to_2_0_pct_after_haircut']:+.2f}..{bs['full_gap_to_3_0_pct_after_haircut']:+.2f}%) "
                f"p95DD={bs['full_p95_dd_pct']:.2f}% breach={bs['full_p_breach_pct']:.2f}% pass6/12={bs['full_pass_6m_pct']:.1f}/{bs['full_pass_12m_pct']:.1f}% | "
                f"OOS={bs['oos_med_pct_mo']:+.2f}%/mo (0.75x={bs['oos_live_25pct_haircut_pct_mo']:+.2f}%) "
                f"p95DD={bs['oos_p95_dd_pct']:.2f}% p99Day={bs['oos_p99_day_pct']:.2f}% pass6/12={bs['oos_pass_6m_pct']:.1f}/{bs['oos_pass_12m_pct']:.1f}%"
            )

    text = "\n".join(lines) + "\n"
    (out_dir / "summary.txt").write_text(text, encoding="utf-8")
    return text


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Breadth Expansion #1 Frozen-Rule Sweep"
    )
    parser.add_argument(
        "--stage",
        choices=("pull", "sweep", "mc", "all"),
        default="all",
        help="Execution stage (default: all)",
    )
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = parser.parse_args()
    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.stage in ("pull", "all"):
        probe = run_tahap1_pull_and_probe(out_dir)
    else:
        probe = json.loads(
            (out_dir / "probe_inventory.json").read_text(encoding="utf-8")
        )

    if args.stage in ("sweep", "all"):
        sweep = run_tahap2_sweep(out_dir, probe)
    elif args.stage == "mc":
        sweep = json.loads((out_dir / "sweep_report.json").read_text(encoding="utf-8"))
    else:
        return 0

    if args.stage in ("mc", "all"):
        mc = run_tahap3_portfolio_mc(out_dir, probe, sweep)
        summary = write_human_summary(out_dir, probe, sweep, mc)
        print("\n" + summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
