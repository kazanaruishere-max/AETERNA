# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false, reportAttributeAccessIssue=false, reportCallIssue=false, reportReturnType=false
"""Tahap 3 — New Edge Classes: Cross-Sectional Momentum (CSMOM) & Turn-of-the-Month (TOTM).

100% offline, zero parameter tuning (classic academic parameters only), zero production edits,
zero-lookahead (`.shift(1)` signals, entry at `open[t+1]`), gap-adjusted SL fills, FundingPips
Swing cost model (`$10/lot` FX/Metals, `$0/lot` Indices, honest overnight/weekend 3x swap),
and laptop 8 GB RAM friendly.

Baskets & Rules:
  A. Jalur #3 — CSMOM (Vol-Adjusted Ranking, Market-Neutral Long Top / Short Bottom):
     - Basket `MACRO_CROSS`: XAUUSD, XAGUSD, NDX100, USDJPY, GBPUSD (+ USOIL/UKOIL if >= 2020)
     - Basket `FX_ONLY`    : USDJPY, GBPUSD, EURUSD, GBPJPY, EURJPY, AUDJPY
     - Fixed classic params: L in {20, 60} trading days, rebalance in {W (5d), 2W (10d)},
       k in {1 (Top1/Bot1), 2 (Top2/Bot2)} -> M_csmom = 16 primary configs.
     - Primary has hard emergency leg SL = 3.0 * ATR_20 (gap-adjusted) + 0.01 min-lot rounding
       on $50,000 account; `NO_SL` logged strictly as diagnostic comparison.
  B. Jalur #4 — TOTM (Long-Only Calendar Flow on $0-commission Indices):
     - Symbols: SPX500, NDX100, DJI30 (2020..2026) + GER40 (2021-09..2026, SHORT_HISTORY_WARN)
     - Windows: `TOTM_SHORT` (T-1..T+3) and `TOTM_CLASSIC` (T-4..T+3) -> M_totm = 8 primary configs.
     - Mandatory `non-TOTM` control group comparison (bull-market drift falsification).
     - Primary has protective SL = 3.0 * ATR_20 (gap-adjusted); `NO_SL` logged diagnostically.

Outputs saved to `data/research_floating_and_new_edges/xsmom_totm_report.json`
and `xsmom_totm_summary.txt` (uncommitted).
"""

from __future__ import annotations

import calendar
import csv
import gc
import json
import math
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yaml

from engine.shared.cost_model import count_business_rollovers
from scripts.research_falsify_eda_top3 import (
    DEFAULT_FP_YAML,
    INITIAL_EQUITY_USD,
    _corr_pair,
    compute_metrics_r,
)
from scripts.research_floating_dd_and_throttle import ny_trading_day_keys_array

ROOT = Path(__file__).resolve().parents[1]
HIST_DIR = ROOT / "data" / "historical"
TOP3_DIR = ROOT / "data" / "research_falsify_eda_top3"
BREADTH_PROBE_JSON = ROOT / "data" / "research_breadth_frozen" / "probe_inventory.json"
FP_SPECS_JSON = ROOT / "data" / "fundingpips_specs_probe_report.json"
OUT_DIR = ROOT / "data" / "research_floating_and_new_edges"
ENERGY_PROBE_JSON = OUT_DIR / "energy_jp225_probe_report.json"

NY_TZ = ZoneInfo("America/New_York")
IS_END_DATE = date(2023, 12, 31)
OOS_START_DATE = date(2024, 1, 1)
WINDOW_START_DATE = date(2020, 1, 1)
WINDOW_END_DATE = date(2026, 12, 9)
EPOCH_2020 = int(datetime(2020, 1, 1, tzinfo=UTC).timestamp())
EPOCH_2024 = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp())

# Risk per leg on $50k account (4 legs max in Top2/Bot2 -> max 1.0% total open stop risk)
CSMOM_RISK_PER_LEG_PCT = 0.0025  # 0.25% = $125/leg
TOTM_RISK_PER_TRADE_PCT = 0.0050  # 0.50% = $250/trade
MIN_LOT = 0.01
LOT_STEP = 0.01
SL_ATR_MULT = 3.0
ATR_LEN = 20
CORR_THRESHOLD = 0.30

BASELINE_4_FILES: dict[str, str] = {
    "XAUUSD_H4": "xauusd_h4_anchor_gap_adjusted_trades.csv",
    "USDJPY_H4_VOL_COMP_EXP": "c2_usdjpy_h4_vol_comp_exp_swing10_trades.csv",
    "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD": "c1_usdjpy_h1_session_momentum_notp_swing10_trades.csv",
    "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8": "c3_ndx100_h1_vol_comp_exp_notp_160pts_trades.csv",
}


@dataclass(frozen=True)
class AssetMeta:
    """Verified instrument specification & cost parameters for daily/H4 portfolio tests."""

    symbol: str
    asset_class: str  # "fx" | "metal" | "index" | "energy"
    parquet_path: str
    point: float
    ref_bid: float
    usd_per_px_1lot: float
    spread_pts: float
    commission_usd_per_lot_rt: float
    slippage_bps: float
    swap_long_bps_per_night: float
    swap_short_bps_per_night: float
    swap_triple_day: int  # MT5: 1=Mon..3=Wed..5=Fri
    short_history_warn: bool = False
    spread_zero_pct: float = 0.0
    notes: str = ""

    @property
    def triple_py_dow(self) -> int:
        return (self.swap_triple_day - 1) % 7

    @property
    def comm_bps_rt(self) -> float:
        notional = self.ref_bid * self.usd_per_px_1lot
        return (
            (self.commission_usd_per_lot_rt / notional * 10_000.0)
            if notional > 0
            else 0.0
        )

    @property
    def spread_px(self) -> float:
        return self.spread_pts * self.point

    @property
    def spread_bps(self) -> float:
        return (self.spread_px / self.ref_bid * 10_000.0) if self.ref_bid > 0 else 0.0


@dataclass(frozen=True)
class TradeLeg:
    """Single leg/trade record for CSMOM or TOTM."""

    strategy: str
    symbol: str
    entry_date: date
    exit_date: date
    entry_epoch: int
    exit_epoch: int
    year: int
    side: str  # "LONG" | "SHORT"
    entry_px: float
    exit_px: float
    sl_dist: float
    lot: float
    close_reason: str
    swap_units: int
    raw_r: float
    spread_r: float
    slip_r: float
    comm_r: float
    swap_r: float
    net_r: float
    net_bps: float
    pnl_usd: float


# ---------------------------------------------------------------------------
# Pure causal helpers (unit-tested in tests/test_research_floating_and_new_edges.py)
# ---------------------------------------------------------------------------


def compute_csmom_scores_causal(
    close_df: pd.DataFrame,
    *,
    lookback: int,
) -> pd.DataFrame:
    """Compute strictly causal vol-adjusted momentum scores shifted by 1 trading day.

    Score on row ``d`` uses ONLY closes strictly BEFORE day ``d``:
      ``score[d] = (ret_L / (std_L * sqrt(L))).shift(1)``
    """
    if lookback < 2:
        raise ValueError("lookback must be >= 2")
    daily_ret = close_df.pct_change()
    ret_l = close_df.pct_change(lookback)
    std_l = daily_ret.rolling(lookback, min_periods=lookback).std(ddof=1)
    denom = (std_l * math.sqrt(float(lookback))).replace(0.0, np.nan)
    return (ret_l / denom).shift(1)


def compute_daily_atr_causal(
    high_df: pd.DataFrame,
    low_df: pd.DataFrame,
    close_df: pd.DataFrame,
    *,
    period: int = ATR_LEN,
) -> pd.DataFrame:
    """Compute Wilder-free simple rolling ATR shifted by 1 day (strictly causal)."""
    prev_c = close_df.shift(1)
    tr1 = high_df - low_df
    tr2 = (high_df - prev_c).abs()
    tr3 = (low_df - prev_c).abs()
    tr = np.maximum(tr1, np.maximum(tr2, tr3))
    atr = tr.rolling(period, min_periods=period).mean()
    return atr.shift(1)


def month_weekdays(year: int, month: int) -> list[date]:
    """Return all Mon..Fri calendar weekdays in ``(year, month)`` in ascending order."""
    last_day = calendar.monthrange(year, month)[1]
    out: list[date] = []
    for day in range(1, last_day + 1):
        d = date(year, month, day)
        if d.weekday() < 5:
            out.append(d)
    return out


def build_totm_windows(
    start_ym: tuple[int, int],
    end_ym: tuple[int, int],
    *,
    tail_days: int,
    head_days: int = 3,
) -> list[tuple[date, date, str]]:
    """Generate deterministic calendar TOTM windows ``(entry_weekday, exit_weekday, label)``.

    - ``TOTM_SHORT``  : ``tail_days=1, head_days=3`` -> ``T-1`` .. ``T+3``
    - ``TOTM_CLASSIC``: ``tail_days=4, head_days=3`` -> ``T-4`` .. ``T+3``
    Uses 100% deterministic Mon..Fri calendar (zero future price peeking).
    """
    windows: list[tuple[date, date, str]] = []
    y, m = start_ym
    ey, em = end_ym
    while (y, m) <= (ey, em):
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        cur_bd = month_weekdays(y, m)
        nxt_bd = month_weekdays(ny, nm)
        if len(cur_bd) >= tail_days and len(nxt_bd) >= head_days:
            windows.append(
                (cur_bd[-tail_days], nxt_bd[head_days - 1], f"{ny:04d}-{nm:02d}")
            )
        y, m = ny, nm
    return windows


def round_lot_floor(
    raw_lot: float, *, min_lot: float = MIN_LOT, step: float = LOT_STEP
) -> float:
    """Floor position lot to broker step; return 0.0 if below broker minimum."""
    if not math.isfinite(raw_lot) or raw_lot <= 0.0:
        return 0.0
    steps = math.floor((raw_lot + 1e-12) / step)
    lot = round(steps * step, 4)
    return lot if lot >= min_lot else 0.0


def count_totm_swap_nights(
    entry_epoch: int, exit_epoch: int, triple_py_dow: int
) -> int:
    """Count exact overnight/weekend swap units including 3x rollover day (non-24/7)."""
    return count_business_rollovers(
        entry_epoch, exit_epoch, triple_py_dow, is_24_7=False
    )


# ---------------------------------------------------------------------------
# Spec & OHLC Loading
# ---------------------------------------------------------------------------


def _load_asset_registry() -> tuple[dict[str, AssetMeta], str | None]:
    """Load verified FundingPips specs from local probe JSONs & SSOT YAML."""
    fp_yaml = yaml.safe_load(DEFAULT_FP_YAML.read_text(encoding="utf-8"))
    fp_specs = json.loads(FP_SPECS_JSON.read_text(encoding="utf-8"))["symbols"]
    breadth = json.loads(BREADTH_PROBE_JSON.read_text(encoding="utf-8"))["symbols"]

    reg: dict[str, AssetMeta] = {}

    # XAUUSD (2015-2026 Exness H4 prices + FundingPips Swing $10/lot specs)
    xy = fp_yaml["instruments"]["XAUUSD"]
    xp = fp_specs["XAUUSD"]
    reg["XAUUSD"] = AssetMeta(
        symbol="XAUUSD",
        asset_class="metal",
        parquet_path="data/historical/xauusdm_2015_2026_h4.parquet",
        point=float(xp["point"]),
        ref_bid=float(xp["ref_bid"]),
        usd_per_px_1lot=float(xy["contract_size"]),  # 100 oz/lot ($100 per $1 move)
        spread_pts=float(xp["spread"]["median_pts"]),
        commission_usd_per_lot_rt=10.0,
        slippage_bps=float(xy["slippage_bps"]),
        swap_long_bps_per_night=float(xy["swap_long_bps_per_night"]),
        swap_short_bps_per_night=float(xy["swap_short_bps_per_night"]),
        swap_triple_day=int(xy["swap_triple_day"]),
        notes="FP Swing $10/lot; slippage ASSUMPTION_EXNESS_BASELINE; contract_size=100 verified via order_calc_profit",
    )

    # USDJPY (2016-2026 Exness H4 prices + FundingPips Swing $10/lot specs)
    ujy = fp_yaml["instruments"]["USDJPY"]
    ujp = fp_specs["USDJPY"]
    uj_ref = float(ujp["ref_bid"])
    reg["USDJPY"] = AssetMeta(
        symbol="USDJPY",
        asset_class="fx",
        parquet_path="data/historical/usdjpym_2016_2026_h4.parquet",
        point=float(ujp["point"]),
        ref_bid=uj_ref,
        usd_per_px_1lot=float(ujy["contract_size"]) / uj_ref,  # 100,000 JPY / USDJPY
        spread_pts=float(ujp["spread"]["median_pts"]),
        commission_usd_per_lot_rt=10.0,
        slippage_bps=float(ujy["slippage_bps"]),
        swap_long_bps_per_night=float(ujy["swap_long_bps_per_night"]),
        swap_short_bps_per_night=float(ujy["swap_short_bps_per_night"]),
        swap_triple_day=int(ujy["swap_triple_day"]),
        notes="FP Swing $10/lot; slippage ASSUMPTION_EXNESS_BASELINE",
    )

    # EURUSD (2016-2026 Exness H4 prices + FundingPips Swing $10/lot from fx probe)
    fx_probe_path = ROOT / "data" / "fundingpips_fx_candidates_probe.json"
    fx_probe = json.loads(fx_probe_path.read_text(encoding="utf-8"))["symbols"]
    eup = fx_probe["EURUSD"]
    reg["EURUSD"] = AssetMeta(
        symbol="EURUSD",
        asset_class="fx",
        parquet_path="data/historical/eurusdm_2016_2026_h4.parquet",
        point=float(eup["point"]),
        ref_bid=float(eup["ref_bid"]),
        usd_per_px_1lot=float(
            eup["contract_size"]
        ),  # 100,000 EUR -> $100,000 per $1 move
        spread_pts=float(eup["spread"]["median_pts"]),
        commission_usd_per_lot_rt=10.0,
        slippage_bps=0.20,
        swap_long_bps_per_night=float(eup["swap_long_bps_per_night"]),
        swap_short_bps_per_night=float(eup["swap_short_bps_per_night"]),
        swap_triple_day=int(eup["swap_rollover3days"]),
        notes="FP Swing $10/lot; NEEDS_MANUAL_VERIFY; slippage ASSUMPTION_EXNESS_BASELINE",
    )

    # NDX100 (2016-2026 Exness H1 prices + FundingPips $0 comm + 160pts conservative spread)
    ny = fp_yaml["instruments"]["NAS100"]
    npb = fp_specs["NAS100"]
    reg["NDX100"] = AssetMeta(
        symbol="NDX100",
        asset_class="index",
        parquet_path="data/historical/ustecm_2016_2026_h1.parquet",
        point=float(npb["point"]),
        ref_bid=float(npb["ref_bid"]),
        usd_per_px_1lot=float(ny["contract_size"]),  # 20.0
        spread_pts=160.0,  # M15 median 1.60 idx pts (same conservative baseline as aeafd4b)
        commission_usd_per_lot_rt=0.0,
        slippage_bps=float(ny["slippage_bps"]),
        swap_long_bps_per_night=float(ny["swap_long_bps_per_night"]),
        swap_short_bps_per_night=float(ny["swap_short_bps_per_night"]),
        swap_triple_day=int(ny["swap_triple_day"]),
        notes="FP $0 comm; M15 median 160pts (1.60 idx pt); swap mode 5 (3x Fri)",
    )

    # Breadth-probed FundingPips symbols (XAGUSD, GBPUSD, GBPJPY, EURJPY, AUDJPY, SPX500, DJI30, GER40)
    for sym in (
        "XAGUSD",
        "GBPUSD",
        "GBPJPY",
        "EURJPY",
        "AUDJPY",
        "SPX500",
        "DJI30",
        "GER40",
    ):
        bm = breadth[sym]
        h4_info = bm["timeframes"]["h4"]
        par = bm["order_calc_profit_parity"]
        usd_px = float(par["usd_per_px_1lot"])
        ac_raw = str(bm["asset_class"])
        ac = "index" if ac_raw.startswith("index") else ac_raw
        sp_stats = h4_info["spread_bars"]
        short_w = bool(bm.get("history_flags")) or sym == "GER40"
        reg[sym] = AssetMeta(
            symbol=sym,
            asset_class=ac,
            parquet_path=str(h4_info["parquet"]),
            point=float(bm["point"]),
            ref_bid=float(bm["ref_bid"]),
            usd_per_px_1lot=usd_px,
            spread_pts=float(sp_stats["median_pts"] or 0.0),
            commission_usd_per_lot_rt=10.0 if ac in ("fx", "metal") else 0.0,
            slippage_bps=float(bm["slippage_bps_assumption"]),
            swap_long_bps_per_night=float(bm["swap_long_bps_per_night"] or 0.0),
            swap_short_bps_per_night=float(bm["swap_short_bps_per_night"] or 0.0),
            swap_triple_day=int(bm["swap_rollover3days"]),
            short_history_warn=short_w,
            spread_zero_pct=float(sp_stats.get("zero_pct", 0.0)),
            notes="NEEDS_MANUAL_VERIFY; slippage ASSUMPTION_EXNESS_BASELINE; usd_per_px verified via order_calc_profit",
        )

    # Check if Tahap 2 energy probe found an oil symbol with >= 2020-01-15 history
    energy_added: str | None = None
    if ENERGY_PROBE_JSON.exists():
        ep = json.loads(ENERGY_PROBE_JSON.read_text(encoding="utf-8"))
        for cand in ("USOIL", "UKOIL"):
            em = ep.get("energy_symbols", {}).get(cand, {})
            h4e = em.get("timeframes", {}).get("h4", {})
            if (
                em.get("available")
                and h4e.get("available")
                and str(h4e.get("start_utc", "9999")) <= "2020-01-15"
                and not em.get("order_calc_profit_parity", {}).get(
                    "deviation_gt_1pct", True
                )
            ):
                par = em["order_calc_profit_parity"]
                reg[cand] = AssetMeta(
                    symbol=cand,
                    asset_class="energy",
                    parquet_path=str(h4e["parquet"]),
                    point=float(em["point"]),
                    ref_bid=float(em["ref_bid"]),
                    usd_per_px_1lot=float(par["usd_per_px_1lot"]),
                    spread_pts=float(h4e["spread_bars"]["median_pts"] or 0.0),
                    commission_usd_per_lot_rt=0.0,
                    slippage_bps=float(em["slippage_bps_assumption"]),
                    swap_long_bps_per_night=float(em["swap_long_bps_per_night"] or 0.0),
                    swap_short_bps_per_night=float(
                        em["swap_short_bps_per_night"] or 0.0
                    ),
                    swap_triple_day=int(em["swap_rollover3days"]),
                    spread_zero_pct=float(h4e["spread_bars"].get("zero_pct", 0.0)),
                    notes="ENERGY_COMM_NEEDS_MANUAL_VERIFY ($0 primary); slippage ASSUMPTION_EXNESS_BASELINE",
                )
                energy_added = cand
                break

    return reg, energy_added


def _load_daily_from_intraday(parquet_path: str) -> pd.DataFrame:
    """Aggregate H1/H4 UTC parquet into NY-17:00-reset Mon..Fri trading-day OHLC bars.

    Includes exact `open_epoch` (first bar open UTC) and `close_epoch` (last bar open + tf_sec)
    so overnight swap rollovers are counted identically to live execution.
    """
    full_path = ROOT / parquet_path
    df = pd.read_parquet(
        full_path, columns=["timestamp_utc", "open", "high", "low", "close"]
    )
    ts = pd.to_datetime(df["timestamp_utc"], utc=True)
    epoch_origin = pd.Timestamp("1970-01-01", tz=UTC)
    epochs = ((ts - epoch_origin) // pd.Timedelta("1s")).to_numpy(dtype=np.int64)
    tf_sec = 3600 if "_h1" in parquet_path.lower() else 14400
    dkeys = ny_trading_day_keys_array(epochs)
    work = pd.DataFrame(
        {
            "dkey": dkeys,
            "open_epoch": epochs,
            "close_epoch": epochs + tf_sec,
            "open": df["open"].to_numpy(dtype=float),
            "high": df["high"].to_numpy(dtype=float),
            "low": df["low"].to_numpy(dtype=float),
            "close": df["close"].to_numpy(dtype=float),
        }
    ).sort_values("open_epoch")
    del df
    gc.collect()

    daily = (
        work.groupby("dkey", sort=True)
        .agg(
            open_epoch=("open_epoch", "first"),
            close_epoch=("close_epoch", "last"),
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
        )
        .reset_index()
    )
    daily["date"] = pd.to_datetime(daily["dkey"].astype(str), format="%Y%m%d").dt.date
    # Keep strictly Mon..Fri trading days (drop tiny weekend anomalies if any)
    daily = daily[[d.weekday() < 5 for d in daily["date"]]].copy()
    daily = daily[
        (daily["date"] >= date(2019, 6, 1)) & (daily["date"] <= WINDOW_END_DATE)
    ].reset_index(drop=True)
    return daily.set_index("date")


def _load_baseline_4_daily_and_monthly() -> tuple[pd.Series, pd.Series]:
    """Load combined daily-R and monthly-R series of `BASELINE_4` (IS inverse-vol weights)."""
    weights = {
        "XAUUSD_H4": 0.2107,
        "USDJPY_H4_VOL_COMP_EXP": 0.3080,
        "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD": 0.1022,
        "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8": 0.0992,
    }
    dates = pd.date_range(WINDOW_START_DATE, WINDOW_END_DATE, freq="D").date
    daily_pct = pd.Series(0.0, index=dates, dtype=float)
    for sname, fname in BASELINE_4_FILES.items():
        w = weights[sname]
        with (TOP3_DIR / fname).open("r", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                d = datetime.fromtimestamp(int(row["exit_epoch"]), tz=UTC).date()
                if d in daily_pct.index:
                    daily_pct.loc[d] += float(row["net_r"]) * w
    # Filter to weekdays matching strategy return series
    idx_dt = pd.to_datetime(daily_pct.index)
    monthly_pct = daily_pct.groupby(idx_dt.to_period("M")).sum()
    return daily_pct, monthly_pct


# ---------------------------------------------------------------------------
# Gate 1..5 Summary Helper
# ---------------------------------------------------------------------------


def _evaluate_legs_5gates(
    *,
    name: str,
    legs: list[TradeLeg],
    base_daily: pd.Series,
    base_monthly: pd.Series,
    extra_caveats: list[str] | None = None,
    short_history: bool = False,
    min_oos_n_strong: int = 50,
    is_market_neutral: bool = False,
) -> dict[str, Any]:
    """Evaluate a leg list across IS/OOS, yearly breakdown, swap, cost stress, and corr."""
    if not legs:
        empty = compute_metrics_r(np.array([], dtype=float))
        return {
            "name": name,
            "verdict": "NO_GO",
            "reasons_fail": ["NO_TRADES"],
            "caveats": list(extra_caveats or []),
            "all": empty,
            "is_2020_2023": empty,
            "oos_2024_2026": empty,
            "oos_long": empty,
            "oos_short": empty,
            "by_year": {},
            "pos_years": 0,
            "total_years": 0,
            "stress": {
                "base_1_0x": {"all": empty, "oos": empty},
                "combined_1_5x": {"all": empty, "oos": empty},
                "combined_2_0x": {"all": empty, "oos": empty},
            },
            "corr_vs_baseline4": {
                "daily_all": None,
                "daily_oos": None,
                "monthly_all": None,
                "monthly_oos": None,
            },
        }

    is_legs = [lg for lg in legs if lg.entry_date <= IS_END_DATE]
    oos_legs = [lg for lg in legs if lg.entry_date >= OOS_START_DATE]

    def _stats(sub: list[TradeLeg]) -> dict[str, Any]:
        if not sub:
            return compute_metrics_r(np.array([], dtype=float))
        net_r = np.array([x.net_r for x in sub], dtype=float)
        cost_r = np.array([x.spread_r + x.slip_r + x.comm_r for x in sub], dtype=float)
        swap_r = np.array([x.swap_r for x in sub], dtype=float)
        st = compute_metrics_r(net_r, cost_r=cost_r, swap_r=swap_r)
        st["total_pnl_usd"] = round(sum(x.pnl_usd for x in sub), 2)
        st["mean_net_bps"] = round(float(np.mean([x.net_bps for x in sub])), 2)
        return st

    st_all = _stats(legs)
    st_is = _stats(is_legs)
    st_oos = _stats(oos_legs)

    # Yearly breakdown (2020..2026)
    by_year: dict[str, dict[str, Any]] = {}
    for yr in sorted({x.year for x in legs}):
        yl = [x for x in legs if x.year == yr]
        by_year[str(yr)] = _stats(yl)
    pos_years = sum(1 for y in by_year.values() if float(y.get("sum_net_r", 0.0)) > 0.0)
    y25 = by_year.get("2025", {})
    y25_mean = float(y25.get("mean_net_r", 0.0))

    # Fixed-set cost stress (1.5x, 2.0x spread+slip+comm; swap unchanged)
    stress: dict[str, dict[str, Any]] = {}
    for lbl, mult in (
        ("base_1_0x", 1.0),
        ("combined_1_5x", 1.5),
        ("combined_2_0x", 2.0),
    ):
        oos_net = np.array(
            [
                x.raw_r - mult * (x.spread_r + x.slip_r + x.comm_r) + x.swap_r
                for x in oos_legs
            ],
            dtype=float,
        )
        all_net = np.array(
            [
                x.raw_r - mult * (x.spread_r + x.slip_r + x.comm_r) + x.swap_r
                for x in legs
            ],
            dtype=float,
        )
        stress[lbl] = {
            "all": compute_metrics_r(all_net),
            "oos": compute_metrics_r(oos_net),
        }

    # Long vs Short breakdown (OOS)
    oos_l = [x for x in oos_legs if x.side == "LONG"]
    oos_s = [x for x in oos_legs if x.side == "SHORT"]
    st_oos_l = _stats(oos_l)
    st_oos_s = _stats(oos_s)

    # Daily & Monthly correlation vs BASELINE_4
    cand_daily = pd.Series(0.0, index=base_daily.index, dtype=float)
    for x in legs:
        if x.exit_date in cand_daily.index:
            cand_daily.loc[x.exit_date] += x.pnl_usd / INITIAL_EQUITY_USD * 100.0
    cand_monthly = cand_daily.groupby(
        pd.to_datetime(cand_daily.index).to_period("M")
    ).sum()
    oos_d_mask = np.array(
        [isinstance(d, date) and d >= OOS_START_DATE for d in base_daily.index],
        dtype=bool,
    )
    corr_d_all = _corr_pair(base_daily.to_numpy(), cand_daily.to_numpy())
    corr_d_oos = _corr_pair(
        base_daily.to_numpy()[oos_d_mask], cand_daily.to_numpy()[oos_d_mask]
    )
    m_join = pd.concat(
        [base_monthly.rename("b"), cand_monthly.rename("c")], axis=1
    ).fillna(0.0)
    corr_m_all = _corr_pair(m_join["b"].to_numpy(), m_join["c"].to_numpy())
    m_oos = m_join[m_join.index >= pd.Period("2024-01", freq="M")]
    corr_m_oos = _corr_pair(m_oos["b"].to_numpy(), m_oos["c"].to_numpy())

    # Verdict logic (strict & transparent; no tuning!)
    fails: list[str] = []
    cavs: list[str] = list(extra_caveats or [])
    if st_is["mean_net_r"] <= 0.0:
        fails.append(f"IS_meanR={st_is['mean_net_r']:+.4f}<=0")
    if st_oos["mean_net_r"] <= 0.0 or (st_oos["pf"] or 0.0) <= 1.0:
        fails.append(f"OOS_meanR={st_oos['mean_net_r']:+.4f}_PF={st_oos['pf']}")
    c15 = stress["combined_1_5x"]["oos"]
    c20 = stress["combined_2_0x"]["oos"]
    if c15["mean_net_r"] <= 0.0 or (c15["pf"] or 0.0) <= 1.0:
        fails.append(f"stress_1_5x_oos_meanR={c15['mean_net_r']:+.4f}_PF={c15['pf']}")
    if corr_d_oos is not None and abs(corr_d_oos) >= CORR_THRESHOLD:
        fails.append(f"corr_d_oos={corr_d_oos:+.4f}>=0.30")
    if corr_m_oos is not None and abs(corr_m_oos) >= 0.45:
        cavs.append(f"HIGH_MONTHLY_CORR_OOS({corr_m_oos:+.4f})")

    if short_history:
        cavs.append("SHORT_HISTORY_WARN")
    if st_oos["n"] < min_oos_n_strong:
        cavs.append(f"SMALL_OOS_SAMPLE(n={st_oos['n']}<{min_oos_n_strong})")
    if c20["mean_net_r"] <= 0.0:
        cavs.append(f"NEG_2_0X(meanR={c20['mean_net_r']:+.4f})")
    if y25_mean < -0.05:
        cavs.append(f"WEAK_2025(meanR={y25_mean:+.4f})")
    if pos_years < 5:
        cavs.append(f"POS_YEARS={pos_years}/{len(by_year)}")
    if (
        is_market_neutral
        and st_oos_l["n"] >= 10
        and st_oos_s["n"] >= 10
        and (
            (st_oos_l["mean_net_r"] > 0 > st_oos_s["mean_net_r"])
            or (st_oos_s["mean_net_r"] > 0 > st_oos_l["mean_net_r"])
        )
    ):
        cavs.append(
            f"ASYMMETRY_OOS(L={st_oos_l['mean_net_r']:+.4f},S={st_oos_s['mean_net_r']:+.4f})"
        )

    if fails:
        verdict = "NO_GO"
    elif (
        short_history
        or st_oos["n"] < min_oos_n_strong
        or any(c.startswith("ASYMMETRY_OOS") for c in cavs)
        or c20["mean_net_r"] <= 0.0
    ):
        verdict = "CONDITIONAL"
    elif pos_years >= 5 and y25_mean > -0.05 and (st_oos["pf"] or 0.0) >= 1.25:
        verdict = "GO_STRONG"
    else:
        verdict = "GO"

    return {
        "name": name,
        "verdict": verdict,
        "reasons_fail": fails,
        "caveats": cavs,
        "all": st_all,
        "is_2020_2023": st_is,
        "oos_2024_2026": st_oos,
        "oos_long": st_oos_l,
        "oos_short": st_oos_s,
        "by_year": by_year,
        "pos_years": pos_years,
        "total_years": len(by_year),
        "stress": stress,
        "corr_vs_baseline4": {
            "daily_all": corr_d_all,
            "daily_oos": corr_d_oos,
            "monthly_all": corr_m_all,
            "monthly_oos": corr_m_oos,
        },
        "daily_pct_series": cand_daily,
    }


# ---------------------------------------------------------------------------
# Jalur #3 — Cross-Sectional Momentum (CSMOM) Simulator
# ---------------------------------------------------------------------------


def simulate_csmom_basket(
    *,
    name: str,
    symbols: list[str],
    asset_map: dict[str, AssetMeta],
    daily_frames: dict[str, pd.DataFrame],
    lookback: int,
    rebal_days: int,
    top_k: int,
    use_sl: bool = True,
) -> tuple[list[TradeLeg], dict[str, Any]]:
    """Simulate zero-lookahead vol-adjusted CSMOM (Long Top-k, Short Bottom-k).

    Decisions at open of rebalance day ``d`` use strictly ``score.shift(1)`` and
    ``atr20.shift(1)``. Protective leg SL = ``3.0 * ATR_20`` checked on daily H/L
    with gap-adjusted fill (``min(open, stop)`` Long / ``max(open, stop)`` Short).
    """
    # Align all assets on common trading-day index
    common_dates = sorted(
        set.intersection(*(set(daily_frames[s].index) for s in symbols))
    )
    if len(common_dates) < lookback + 30:
        return [], {
            "skipped_min_lot": 0,
            "rebalances": 0,
            "common_days": len(common_dates),
        }

    idx = pd.Index(common_dates)
    open_df = pd.DataFrame({s: daily_frames[s].reindex(idx)["open"] for s in symbols})
    high_df = pd.DataFrame({s: daily_frames[s].reindex(idx)["high"] for s in symbols})
    low_df = pd.DataFrame({s: daily_frames[s].reindex(idx)["low"] for s in symbols})
    close_df = pd.DataFrame({s: daily_frames[s].reindex(idx)["close"] for s in symbols})
    oep_df = pd.DataFrame(
        {s: daily_frames[s].reindex(idx)["open_epoch"] for s in symbols}
    )
    cep_df = pd.DataFrame(
        {s: daily_frames[s].reindex(idx)["close_epoch"] for s in symbols}
    )

    scores = compute_csmom_scores_causal(close_df, lookback=lookback)
    atr_causal = compute_daily_atr_causal(high_df, low_df, close_df, period=ATR_LEN)

    start_pos = next(
        (i for i, d in enumerate(common_dates) if d >= WINDOW_START_DATE),
        len(common_dates),
    )
    target_risk_usd = INITIAL_EQUITY_USD * CSMOM_RISK_PER_LEG_PCT
    legs: list[TradeLeg] = []
    skipped_min_lot = 0
    rebalances = 0
    sl_hits = 0

    pos = start_pos
    while pos < len(common_dates) - 1:
        end_pos = min(pos + rebal_days - 1, len(common_dates) - 1)
        d_entry = common_dates[pos]
        sc_row = scores.iloc[pos].dropna()
        if len(sc_row) < 2 * top_k:
            pos += rebal_days
            continue

        rebalances += 1
        ranked = sc_row.sort_values(ascending=False)
        longs = list(ranked.index[:top_k])
        shorts = list(ranked.index[-top_k:])

        for sym, side_int in [(s, 1) for s in longs] + [(s, -1) for s in shorts]:
            atr_v = float(atr_causal.at[d_entry, sym])
            entry_px = float(open_df.at[d_entry, sym])
            if not (
                math.isfinite(atr_v)
                and atr_v > 0.0
                and math.isfinite(entry_px)
                and entry_px > 0.0
            ):
                continue
            am = asset_map[sym]
            sl_dist = SL_ATR_MULT * atr_v
            raw_lot = target_risk_usd / (sl_dist * am.usd_per_px_1lot)
            lot = round_lot_floor(raw_lot)
            if lot <= 0.0:
                skipped_min_lot += 1
                continue

            stop_px = entry_px - side_int * sl_dist
            exit_pos = end_pos
            exit_px = float(close_df.iloc[end_pos][sym])
            close_reason = "REBAL"

            if use_sl:
                for k in range(pos, end_pos + 1):
                    ok = float(open_df.iloc[k][sym])
                    hk = float(high_df.iloc[k][sym])
                    lk = float(low_df.iloc[k][sym])
                    if side_int == 1:
                        if ok <= stop_px:
                            exit_px = ok
                            exit_pos = k
                            close_reason = "SL_GAP"
                            sl_hits += 1
                            break
                        if lk <= stop_px:
                            exit_px = stop_px
                            exit_pos = k
                            close_reason = "SL"
                            sl_hits += 1
                            break
                    else:
                        if ok >= stop_px:
                            exit_px = ok
                            exit_pos = k
                            close_reason = "SL_GAP"
                            sl_hits += 1
                            break
                        if hk >= stop_px:
                            exit_px = stop_px
                            exit_pos = k
                            close_reason = "SL"
                            sl_hits += 1
                            break

            d_exit = common_dates[exit_pos]
            en_ep = int(oep_df.iloc[pos][sym])
            ex_ep = int(cep_df.iloc[exit_pos][sym])

            # Costs (in price units, then scaled to exact lot & target_risk_usd)
            spread_px = am.spread_px
            slip_px = entry_px * (am.slippage_bps / 10_000.0)
            comm_px = entry_px * (am.comm_bps_rt / 10_000.0)
            swap_units = count_business_rollovers(
                en_ep, ex_ep, am.triple_py_dow, is_24_7=False
            )
            swap_bps = (
                am.swap_long_bps_per_night
                if side_int == 1
                else am.swap_short_bps_per_night
            )
            swap_px = entry_px * (swap_bps / 10_000.0) * float(swap_units)

            gross_px = side_int * (exit_px - entry_px)
            lot_scale = lot * am.usd_per_px_1lot
            raw_r = (gross_px * lot_scale) / target_risk_usd
            spread_r = (spread_px * lot_scale) / target_risk_usd
            slip_r = (slip_px * lot_scale) / target_risk_usd
            comm_r = (comm_px * lot_scale) / target_risk_usd
            swap_r = (swap_px * lot_scale) / target_risk_usd
            net_r = raw_r - spread_r - slip_r - comm_r + swap_r
            pnl_usd = net_r * target_risk_usd
            net_bps = (
                (gross_px - spread_px - slip_px - comm_px + swap_px) / entry_px
            ) * 10_000.0

            legs.append(
                TradeLeg(
                    strategy=name,
                    symbol=sym,
                    entry_date=d_entry,
                    exit_date=d_exit,
                    entry_epoch=en_ep,
                    exit_epoch=ex_ep,
                    year=d_entry.year,
                    side="LONG" if side_int == 1 else "SHORT",
                    entry_px=round(entry_px, 6),
                    exit_px=round(exit_px, 6),
                    sl_dist=round(sl_dist, 6),
                    lot=lot,
                    close_reason=close_reason,
                    swap_units=swap_units,
                    raw_r=round(raw_r, 6),
                    spread_r=round(spread_r, 6),
                    slip_r=round(slip_r, 6),
                    comm_r=round(comm_r, 6),
                    swap_r=round(swap_r, 6),
                    net_r=round(net_r, 6),
                    net_bps=round(net_bps, 2),
                    pnl_usd=round(pnl_usd, 2),
                )
            )
        pos += rebal_days

    return legs, {
        "common_days": len(common_dates),
        "rebalances": rebalances,
        "skipped_min_lot": skipped_min_lot,
        "sl_hits": sl_hits,
        "target_risk_per_leg_usd": target_risk_usd,
    }


# ---------------------------------------------------------------------------
# Jalur #4 — Turn-of-the-Month (TOTM) Simulator & Control Group
# ---------------------------------------------------------------------------


def simulate_totm_index(
    *,
    name: str,
    am: AssetMeta,
    daily_df: pd.DataFrame,
    tail_days: int,
    head_days: int = 3,
    use_sl: bool = True,
) -> tuple[list[TradeLeg], dict[str, Any]]:
    """Simulate Long-only TOTM window on an index with exact swap & non-TOTM control group."""
    dates_list = list(daily_df.index)
    if len(dates_list) < 60:
        return [], {"control_group": {}}

    atr_causal = compute_daily_atr_causal(
        daily_df[["high"]].rename(columns={"high": "x"}),
        daily_df[["low"]].rename(columns={"low": "x"}),
        daily_df[["close"]].rename(columns={"close": "x"}),
        period=ATR_LEN,
    )["x"]

    d0 = max(WINDOW_START_DATE, dates_list[0])
    d1 = dates_list[-1]
    windows = build_totm_windows(
        (d0.year, d0.month),
        (d1.year, d1.month),
        tail_days=tail_days,
        head_days=head_days,
    )
    target_risk_usd = INITIAL_EQUITY_USD * TOTM_RISK_PER_TRADE_PCT
    dates_arr = np.array(dates_list)

    totm_day_set: set[date] = set()
    legs: list[TradeLeg] = []
    sl_hits = 0
    skipped_min_lot = 0

    for w_start, w_end, _ym_lbl in windows:
        # Map calendar weekdays onto actual trading dates without future price peeking
        e_idx = int(np.searchsorted(dates_arr, w_start, side="left"))
        x_idx = int(np.searchsorted(dates_arr, w_end, side="right")) - 1
        if e_idx >= len(dates_list) or x_idx < e_idx:
            continue
        if dates_list[e_idx] < WINDOW_START_DATE:
            continue
        # Guard against truncated last month
        if w_end > d1:
            continue

        for k in range(e_idx, x_idx + 1):
            totm_day_set.add(dates_list[k])

        d_entry = dates_list[e_idx]
        entry_px = float(daily_df.at[d_entry, "open"])
        atr_v = float(atr_causal.at[d_entry])
        if not (
            math.isfinite(atr_v)
            and atr_v > 0.0
            and math.isfinite(entry_px)
            and entry_px > 0.0
        ):
            continue
        sl_dist = SL_ATR_MULT * atr_v
        lot = round_lot_floor(target_risk_usd / (sl_dist * am.usd_per_px_1lot))
        if lot <= 0.0:
            skipped_min_lot += 1
            continue

        stop_px = entry_px - sl_dist
        exit_idx = x_idx
        exit_px = float(daily_df.iloc[x_idx]["close"])
        close_reason = "TOTM_EXIT"
        if use_sl:
            for k in range(e_idx, x_idx + 1):
                ok = float(daily_df.iloc[k]["open"])
                lk = float(daily_df.iloc[k]["low"])
                if ok <= stop_px:
                    exit_px = ok
                    exit_idx = k
                    close_reason = "SL_GAP"
                    sl_hits += 1
                    break
                if lk <= stop_px:
                    exit_px = stop_px
                    exit_idx = k
                    close_reason = "SL"
                    sl_hits += 1
                    break

        d_exit = dates_list[exit_idx]
        en_ep = int(daily_df.at[d_entry, "open_epoch"])
        ex_ep = int(daily_df.at[d_exit, "close_epoch"])

        spread_px = am.spread_px
        slip_px = entry_px * (am.slippage_bps / 10_000.0)
        comm_px = 0.0
        swap_units = count_totm_swap_nights(en_ep, ex_ep, am.triple_py_dow)
        swap_px = entry_px * (am.swap_long_bps_per_night / 10_000.0) * float(swap_units)

        gross_px = exit_px - entry_px
        lot_scale = lot * am.usd_per_px_1lot
        raw_r = (gross_px * lot_scale) / target_risk_usd
        spread_r = (spread_px * lot_scale) / target_risk_usd
        slip_r = (slip_px * lot_scale) / target_risk_usd
        comm_r = (comm_px * lot_scale) / target_risk_usd
        swap_r = (swap_px * lot_scale) / target_risk_usd
        net_r = raw_r - spread_r - slip_r - comm_r + swap_r
        pnl_usd = net_r * target_risk_usd
        net_bps = ((gross_px - spread_px - slip_px + swap_px) / entry_px) * 10_000.0

        legs.append(
            TradeLeg(
                strategy=name,
                symbol=am.symbol,
                entry_date=d_entry,
                exit_date=d_exit,
                entry_epoch=en_ep,
                exit_epoch=ex_ep,
                year=d_entry.year,
                side="LONG",
                entry_px=round(entry_px, 4),
                exit_px=round(exit_px, 4),
                sl_dist=round(sl_dist, 4),
                lot=lot,
                close_reason=close_reason,
                swap_units=swap_units,
                raw_r=round(raw_r, 6),
                spread_r=round(spread_r, 6),
                slip_r=round(slip_r, 6),
                comm_r=round(comm_r, 6),
                swap_r=round(swap_r, 6),
                net_r=round(net_r, 6),
                net_bps=round(net_bps, 2),
                pnl_usd=round(pnl_usd, 2),
            )
        )

    # Mandatory Control Group: close-to-close daily bps TOTM vs NON-TOTM (same window)
    sub = daily_df[daily_df.index >= WINDOW_START_DATE].copy()
    sub["ret_bps"] = sub["close"].pct_change() * 10_000.0
    sub = sub.dropna(subset=["ret_bps"])
    is_totm_mask = np.array([d in totm_day_set for d in sub.index], dtype=bool)
    totm_gross_bps = sub["ret_bps"].to_numpy(dtype=float)[is_totm_mask]
    nontotm_gross_bps = sub["ret_bps"].to_numpy(dtype=float)[~is_totm_mask]

    # Approximate net daily bps during TOTM (subtract swap per night ~1.4x weekday avg for 3x Fri)
    swap_per_weekday_bps = am.swap_long_bps_per_night * 1.4
    mean_totm = float(np.mean(totm_gross_bps)) if len(totm_gross_bps) else 0.0
    mean_non = float(np.mean(nontotm_gross_bps)) if len(nontotm_gross_bps) else 0.0
    excess = mean_totm - mean_non
    se = (
        math.sqrt(
            np.var(totm_gross_bps, ddof=1) / max(len(totm_gross_bps), 1)
            + np.var(nontotm_gross_bps, ddof=1) / max(len(nontotm_gross_bps), 1)
        )
        if len(totm_gross_bps) > 1 and len(nontotm_gross_bps) > 1
        else 0.0
    )
    t_stat = excess / se if se > 0.0 else 0.0

    # OOS control group (2024..2026)
    oos_sub = sub[sub.index >= OOS_START_DATE]
    om = np.array([d in totm_day_set for d in oos_sub.index], dtype=bool)
    tm_oos = oos_sub["ret_bps"].to_numpy(dtype=float)[om]
    nt_oos = oos_sub["ret_bps"].to_numpy(dtype=float)[~om]

    ctrl = {
        "all_totm_days": len(totm_gross_bps),
        "all_nontotm_days": len(nontotm_gross_bps),
        "all_totm_gross_bps_per_day": round(mean_totm, 2),
        "all_nontotm_gross_bps_per_day": round(mean_non, 2),
        "all_excess_gross_bps_per_day": round(excess, 2),
        "all_welch_t_stat": round(t_stat, 2),
        "est_swap_drag_bps_per_trading_day": round(swap_per_weekday_bps, 2),
        "all_totm_est_net_bps_per_day": round(mean_totm + swap_per_weekday_bps, 2),
        "oos_totm_gross_bps_per_day": round(float(np.mean(tm_oos)), 2)
        if len(tm_oos)
        else 0.0,
        "oos_nontotm_gross_bps_per_day": round(float(np.mean(nt_oos)), 2)
        if len(nt_oos)
        else 0.0,
        "oos_excess_gross_bps_per_day": round(
            (float(np.mean(tm_oos)) - float(np.mean(nt_oos))), 2
        )
        if len(tm_oos) and len(nt_oos)
        else 0.0,
        "sl_hits": sl_hits,
        "skipped_min_lot": skipped_min_lot,
    }
    return legs, {"control_group": ctrl}


def _write_legs_csv(path: Path, legs: list[TradeLeg]) -> None:
    if not legs:
        return
    cols = list(TradeLeg.__dataclass_fields__.keys())
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for lg in legs:
            w.writerow({c: getattr(lg, c) for c in cols})


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    trades_dir = OUT_DIR / "trades"
    trades_dir.mkdir(parents=True, exist_ok=True)

    asset_map, energy_added = _load_asset_registry()
    base_daily, base_monthly = _load_baseline_4_daily_and_monthly()

    macro_syms = ["XAUUSD", "XAGUSD", "NDX100", "USDJPY", "GBPUSD"]
    if energy_added:
        macro_syms.append(energy_added)
    fx_syms = ["USDJPY", "GBPUSD", "EURUSD", "GBPJPY", "EURJPY", "AUDJPY"]
    totm_syms = ["SPX500", "NDX100", "DJI30", "GER40"]

    all_needed = sorted(set(macro_syms) | set(fx_syms) | set(totm_syms))
    print(
        f"[Tahap 3] Loading daily bars for {len(all_needed)} symbols: {all_needed}",
        flush=True,
    )
    daily_frames: dict[str, pd.DataFrame] = {}
    for sym in all_needed:
        daily_frames[sym] = _load_daily_from_intraday(asset_map[sym].parquet_path)
        print(
            f"  {sym:8s} days={len(daily_frames[sym]):4d} "
            f"({daily_frames[sym].index[0]}..{daily_frames[sym].index[-1]}) "
            f"usd/px={asset_map[sym].usd_per_px_1lot:.2f} comm=${asset_map[sym].commission_usd_per_lot_rt:.0f} "
            f"sp={asset_map[sym].spread_bps:.2f}bps swL/S={asset_map[sym].swap_long_bps_per_night:.2f}/{asset_map[sym].swap_short_bps_per_night:.2f}",
            flush=True,
        )

    csmom_results: dict[str, Any] = {}
    totm_results: dict[str, Any] = {}
    tested_M = 0

    # ── A. Jalur #3 — CSMOM ──────────────────────────────────────────────────
    print("\n[Tahap 3A] Running CSMOM (16 primary configs, zero tuning)...", flush=True)
    for basket_name, b_syms in (("MACRO_CROSS", macro_syms), ("FX_ONLY", fx_syms)):
        for lb in (20, 60):
            for reb_lbl, reb_d in (("W", 5), ("2W", 10)):
                for top_k in (1, 2):
                    tested_M += 1
                    cname = f"CSMOM_{basket_name}_L{lb}_{reb_lbl}_K{top_k}"
                    legs_sl, meta_sl = simulate_csmom_basket(
                        name=cname,
                        symbols=b_syms,
                        asset_map=asset_map,
                        daily_frames=daily_frames,
                        lookback=lb,
                        rebal_days=reb_d,
                        top_k=top_k,
                        use_sl=True,
                    )
                    legs_nosl, _ = simulate_csmom_basket(
                        name=f"{cname}_NOSL",
                        symbols=b_syms,
                        asset_map=asset_map,
                        daily_frames=daily_frames,
                        lookback=lb,
                        rebal_days=reb_d,
                        top_k=top_k,
                        use_sl=False,
                    )
                    rep = _evaluate_legs_5gates(
                        name=cname,
                        legs=legs_sl,
                        base_daily=base_daily,
                        base_monthly=base_monthly,
                        extra_caveats=[
                            f"BASKET_SIZE={len(b_syms)}",
                            "NEEDS_MANUAL_VERIFY_NEW_SYMS",
                        ],
                        min_oos_n_strong=50,
                        is_market_neutral=True,
                    )
                    rep.pop("daily_pct_series", None)
                    rep["sim_meta"] = meta_sl
                    rep["nosl_diagnostic"] = {
                        "is_mean_r": compute_metrics_r(
                            np.array(
                                [
                                    x.net_r
                                    for x in legs_nosl
                                    if x.entry_date <= IS_END_DATE
                                ]
                            )
                        )["mean_net_r"],
                        "oos_mean_r": compute_metrics_r(
                            np.array(
                                [
                                    x.net_r
                                    for x in legs_nosl
                                    if x.entry_date >= OOS_START_DATE
                                ]
                            )
                        )["mean_net_r"],
                        "oos_pf": compute_metrics_r(
                            np.array(
                                [
                                    x.net_r
                                    for x in legs_nosl
                                    if x.entry_date >= OOS_START_DATE
                                ]
                            )
                        )["pf"],
                    }
                    csmom_results[cname] = rep
                    if rep["verdict"] in ("GO_STRONG", "GO", "CONDITIONAL"):
                        _write_legs_csv(
                            trades_dir / f"{cname.lower()}_trades.csv", legs_sl
                        )

    # ── B. Jalur #4 — TOTM ───────────────────────────────────────────────────
    print(
        "\n[Tahap 3B] Running TOTM (8 primary configs + control group)...", flush=True
    )
    for sym in totm_syms:
        am = asset_map[sym]
        ddf = daily_frames[sym]
        for w_lbl, tail_d in (("TOTM_SHORT_T1_T3", 1), ("TOTM_CLASSIC_T4_T3", 4)):
            tested_M += 1
            tname = f"{sym}__{w_lbl}"
            legs_sl, meta_sl = simulate_totm_index(
                name=tname,
                am=am,
                daily_df=ddf,
                tail_days=tail_d,
                head_days=3,
                use_sl=True,
            )
            legs_nosl, _ = simulate_totm_index(
                name=f"{tname}_NOSL",
                am=am,
                daily_df=ddf,
                tail_days=tail_d,
                head_days=3,
                use_sl=False,
            )
            cavs: list[str] = ["INDEX_SWAP_MODE5_3X_FRI", "NEEDS_MANUAL_VERIFY"]
            if sym == "GER40":
                cavs.append(f"GER40_ZERO_SPREAD_PCT={am.spread_zero_pct}%")
            rep = _evaluate_legs_5gates(
                name=tname,
                legs=legs_sl,
                base_daily=base_daily,
                base_monthly=base_monthly,
                extra_caveats=cavs,
                short_history=am.short_history_warn,
                min_oos_n_strong=50,
                is_market_neutral=False,
            )
            rep.pop("daily_pct_series", None)
            rep["control_group"] = meta_sl["control_group"]
            rep["nosl_diagnostic"] = {
                "is_mean_r": compute_metrics_r(
                    np.array(
                        [x.net_r for x in legs_nosl if x.entry_date <= IS_END_DATE]
                    )
                )["mean_net_r"],
                "oos_mean_r": compute_metrics_r(
                    np.array(
                        [x.net_r for x in legs_nosl if x.entry_date >= OOS_START_DATE]
                    )
                )["mean_net_r"],
                "oos_pf": compute_metrics_r(
                    np.array(
                        [x.net_r for x in legs_nosl if x.entry_date >= OOS_START_DATE]
                    )
                )["pf"],
                "all_swap_r": round(sum(x.swap_r for x in legs_nosl), 3),
            }
            totm_results[tname] = rep
            if rep["verdict"] in ("GO_STRONG", "GO", "CONDITIONAL"):
                _write_legs_csv(trades_dir / f"{tname.lower()}_trades.csv", legs_sl)

    all_res = {**csmom_results, **totm_results}
    counts = {
        v: sum(1 for r in all_res.values() if r["verdict"] == v)
        for v in ("GO_STRONG", "GO", "CONDITIONAL", "NO_GO")
    }
    n_pass = counts["GO_STRONG"] + counts["GO"]

    # Also tally combined M across Tahap 2 energy (if present) + Tahap 3
    energy_M = 0
    energy_k = 0
    if ENERGY_PROBE_JSON.exists():
        ep = json.loads(ENERGY_PROBE_JSON.read_text(encoding="utf-8"))
        mt = ep.get("meta", {}).get("multiple_testing", {})
        energy_M = int(mt.get("total_tests_M", 0))
        energy_k = int(mt.get("pass_GO_STRONG_plus_GO_k", 0))

    report = {
        "meta": {
            "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "macro_cross_basket": macro_syms,
            "energy_added_to_macro": energy_added,
            "fx_only_basket": fx_syms,
            "totm_symbols": totm_syms,
            "csmom_risk_per_leg_pct": CSMOM_RISK_PER_LEG_PCT * 100.0,
            "totm_risk_per_trade_pct": TOTM_RISK_PER_TRADE_PCT * 100.0,
            "min_lot": MIN_LOT,
            "account_usd": INITIAL_EQUITY_USD,
            "multiple_testing_tahap3": {
                "total_tests_M": tested_M,
                "pass_GO_STRONG_plus_GO_k": n_pass,
                "pass_rate_k_over_M_pct": round((n_pass / tested_M * 100.0), 2)
                if tested_M
                else 0.0,
                "counts_by_verdict": counts,
            },
            "multiple_testing_combined_t2_t3": {
                "total_tests_M": tested_M + energy_M,
                "pass_GO_STRONG_plus_GO_k": n_pass + energy_k,
                "pass_rate_k_over_M_pct": round(
                    ((n_pass + energy_k) / (tested_M + energy_M) * 100.0), 2
                )
                if (tested_M + energy_M)
                else 0.0,
            },
        },
        "csmom_results": csmom_results,
        "totm_results": totm_results,
    }
    (OUT_DIR / "xsmom_totm_report.json").write_text(
        json.dumps(report, indent=2, allow_nan=False), encoding="utf-8"
    )

    lines = [
        "=== TAHAP 3: NEW EDGE CLASSES (CSMOM + TOTM) ===",
        f"MACRO_CROSS ({len(macro_syms)}): {macro_syms} | energy_added={energy_added}",
        f"FX_ONLY ({len(fx_syms)}): {fx_syms}",
        f"Multiple testing T3: M={tested_M}, k={n_pass} ({n_pass / tested_M * 100:.1f}%), counts={counts}",
        f"Multiple testing T2+T3 combined: M={tested_M + energy_M}, k={n_pass + energy_k}",
        "",
        "--- JALUR #3: CSMOM (Primary = 3.0 ATR SL, 0.01 min-lot, $10/lot FX/Metals, $0 Indeks, swap) ---",
    ]
    for k, r in csmom_results.items():
        is_s = r["is_2020_2023"]
        oo_s = r["oos_2024_2026"]
        g3 = r["stress"]["combined_1_5x"]["oos"]
        g3_2 = r["stress"]["combined_2_0x"]["oos"]
        y25 = r["by_year"].get("2025", {})
        c = r["corr_vs_baseline4"]
        ns = r["nosl_diagnostic"]
        lines.append(
            f"  [{r['verdict']:11s}] {k:30s} | "
            f"IS n={is_s['n']:3d} mR={is_s['mean_net_r']:+.3f} PF={is_s['pf']} sw={is_s['total_swap_r']:+.1f} | "
            f"OOS n={oo_s['n']:3d} mR={oo_s['mean_net_r']:+.3f} PF={oo_s['pf']} DD={oo_s['max_dd_r']:.1f}R sw={oo_s['total_swap_r']:+.1f} | "
            f"2025={y25.get('mean_net_r', 0):+.3f} | L={r['oos_long']['mean_net_r']:+.3f} S={r['oos_short']['mean_net_r']:+.3f} | "
            f"1.5x={g3['mean_net_r']:+.3f} 2.0x={g3_2['mean_net_r']:+.3f} | "
            f"corrD/M_oos={c['daily_oos']}/{c['monthly_oos']} | noSL_oos={ns['oos_mean_r']:+.3f}(PF={ns['oos_pf']}) | "
            f"skipLot={r['sim_meta']['skipped_min_lot']} fails={r['reasons_fail']}"
        )

    lines.append("")
    lines.append(
        "--- JALUR #4: TOTM (Long-only, $0 comm, 3.0 ATR SL, swap 3x Fri, vs non-TOTM control) ---"
    )
    for k, r in totm_results.items():
        is_s = r["is_2020_2023"]
        oo_s = r["oos_2024_2026"]
        g3 = r["stress"]["combined_1_5x"]["oos"]
        y25 = r["by_year"].get("2025", {})
        c = r["corr_vs_baseline4"]
        cg = r["control_group"]
        ns = r["nosl_diagnostic"]
        lines.append(
            f"  [{r['verdict']:11s}] {k:28s} | "
            f"IS n={is_s['n']:2d} mR={is_s['mean_net_r']:+.3f} PF={is_s['pf']} sw={is_s['total_swap_r']:+.1f} | "
            f"OOS n={oo_s['n']:2d} mR={oo_s['mean_net_r']:+.3f} PF={oo_s['pf']} DD={oo_s['max_dd_r']:.1f}R sw={oo_s['total_swap_r']:+.1f} | "
            f"2025={y25.get('mean_net_r', 0):+.3f} | 1.5x={g3['mean_net_r']:+.3f} | "
            f"ctrl(T/NT/ex/t)={cg['all_totm_gross_bps_per_day']:+.1f}/{cg['all_nontotm_gross_bps_per_day']:+.1f}/{cg['all_excess_gross_bps_per_day']:+.1f}bps(t={cg['all_welch_t_stat']:+.2f}) | "
            f"netT={cg['all_totm_est_net_bps_per_day']:+.1f}bps/d | corrD/M_oos={c['daily_oos']}/{c['monthly_oos']} | "
            f"noSL_oos={ns['oos_mean_r']:+.3f}(PF={ns['oos_pf']}) | fails={r['reasons_fail']}"
        )

    txt = "\n".join(lines) + "\n"
    (OUT_DIR / "xsmom_totm_summary.txt").write_text(txt, encoding="utf-8")
    print(txt, flush=True)


if __name__ == "__main__":
    main()
