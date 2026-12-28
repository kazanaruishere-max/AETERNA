# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false, reportAttributeAccessIssue=false, reportCallIssue=false, reportReturnType=false
"""Tahap 1 — Offline H1 Mark-to-Market Floating DD, Watchdog Conflict & DD-Throttle Audit.

100% offline (zero MT5 imports), zero production edits, zero parameter tuning,
RAM-friendly (processes parquets sequentially and drops unused columns).

Evaluates `BASELINE_4` (from `data/research_falsify_eda_top3/`, baseline `aeafd4b` / `37b002d`):
  - `XAUUSD_H4` (anchor gap-adjusted; H1 reconstructed from M15 2022-09+ & H4 fallback pre-2022-09)
  - `USDJPY_H4_VOL_COMP_EXP` (Swing $10/lot + swap 3x Wed; exact H1 bars)
  - `USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD` (Swing $10/lot, 0 swap; exact H1 bars)
  - `NDX100_H1_VOL_COMP_EXP_NO_TP_MH8` ($0 comm, 160pts + swap 3x Fri; exact H1 bars)
(`GER40` excluded per `zero_pct=65.8%`.)

Outputs saved to `data/research_floating_and_new_edges/floating_dd_report.json`
and `floating_dd_summary.txt` (uncommitted).
"""

from __future__ import annotations

import csv
import gc
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from engine.shared.cost_model import count_business_rollovers
from scripts.calibrate_xau_btc import EPOCH_2020, precompute_bars
from scripts.research_audit_xauusd_h4 import _load_fp_xauusd_model
from scripts.research_falsify_eda_top3 import (
    INITIAL_EQUITY_USD,
    simulate_xauusd_anchor,
)
from scripts.walkforward_long_horizon import RATES_CSV, _load_rate_regime_series

ROOT = Path(__file__).resolve().parents[1]
HIST_DIR = ROOT / "data" / "historical"
TOP3_DIR = ROOT / "data" / "research_falsify_eda_top3"
OUT_DIR = ROOT / "data" / "research_floating_and_new_edges"

NY_TZ = ZoneInfo("America/New_York")
FP_DAILY_LIMIT_PCT = 5.0
INTERNAL_DAILY_LIMIT_PCT = 2.0
FP_STATIC_MAX_DD_LIMIT_PCT = 10.0

WINDOW_START_EPOCH = int(datetime(2020, 1, 1, 0, 0, tzinfo=UTC).timestamp())
WINDOW_END_EPOCH = int(datetime(2026, 12, 9, 11, 0, tzinfo=UTC).timestamp())

# Exact `is_inverse_vol` risk weights from `37b002d` (IS 2020-2023 only, avg = 0.18%)
IS_INV_VOL_WEIGHTS_PCT: dict[str, float] = {
    "XAUUSD_H4": 0.2107,
    "USDJPY_H4_VOL_COMP_EXP": 0.3080,
    "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD": 0.1022,
    "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8": 0.0992,
}
EQUAL_RISK_010_PCT: dict[str, float] = {k: 0.10 for k in IS_INV_VOL_WEIGHTS_PCT}

SLEEVE_SYMBOL: dict[str, str] = {
    "XAUUSD_H4": "XAUUSD",
    "USDJPY_H4_VOL_COMP_EXP": "USDJPY",
    "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD": "USDJPY",
    "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8": "NDX100",
}

SLEEVE_SWAP_TRIPLE_PY_DOW: dict[str, int] = {
    "XAUUSD_H4": 2,  # Wednesday
    "USDJPY_H4_VOL_COMP_EXP": 2,  # Wednesday
    "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD": 2,  # Zero swap anyway
    "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8": 4,  # Friday
}

SLEEVE_TIMEFRAME_SEC: dict[str, int] = {
    "XAUUSD_H4": 14_400,
    "USDJPY_H4_VOL_COMP_EXP": 14_400,
    "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD": 3_600,
    "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8": 3_600,
}

SLEEVE_CSV_FILES: dict[str, str] = {
    "XAUUSD_H4": "xauusd_h4_anchor_gap_adjusted_trades.csv",
    "USDJPY_H4_VOL_COMP_EXP": "c2_usdjpy_h4_vol_comp_exp_swing10_trades.csv",
    "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD": "c1_usdjpy_h1_session_momentum_notp_swing10_trades.csv",
    "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8": "c3_ndx100_h1_vol_comp_exp_notp_160pts_trades.csv",
}


@dataclass(frozen=True)
class MTMTrade:
    """Normalized trade record required for exact H1 mark-to-market replay."""

    trade_id: str
    sleeve: str
    symbol: str
    tf_sec: int
    entry_epoch: int
    exit_epoch: int
    direction: int  # +1 Long, -1 Short
    entry_px: float
    exit_px: float
    sl_dist: float
    close_reason: str
    entry_fee_r: float  # spread + slip + comm in R (positive cost)
    swap_total_r: float  # negative cost / positive carry
    swap_units_total: int
    triple_py_dow: int
    raw_r: float
    net_r: float


def ny_trading_day_key(epoch_sec: int) -> int:
    """Return integer YYYYMMDD trading-day key reset at ``17:00 America/New_York``.

    DST-safe via IANA ``America/New_York``: adding 7 hours shifts 17:00 ET -> 00:00 next day.
    """
    dt_ny = datetime.fromtimestamp(epoch_sec, tz=UTC).astimezone(NY_TZ)
    # Shift by +7h in naive local wall-clock time so 17:00 ET becomes midnight of next day
    naive_shifted = dt_ny.replace(tzinfo=None) + pd.Timedelta(hours=7)
    return naive_shifted.year * 10_000 + naive_shifted.month * 100 + naive_shifted.day


def ny_trading_day_keys_array(epochs: np.ndarray) -> np.ndarray:
    """Vectorized trading-day key array reset at ``17:00 America/New_York``."""
    ts_ny = pd.to_datetime(epochs, unit="s", utc=True).tz_convert(NY_TZ)
    shifted = ts_ny.tz_localize(None) + pd.Timedelta(hours=7)
    return (
        shifted.year.to_numpy(dtype=np.int32) * 10_000
        + shifted.month.to_numpy(dtype=np.int32) * 100
        + shifted.day.to_numpy(dtype=np.int32)
    )


def _recover_xauusd_anchor_trades() -> tuple[list[MTMTrade], dict[str, Any]]:
    """Recover exact `entry_px`/`sl_dist` for XAUUSD H4 anchor and verify parity vs CSV."""
    csv_path = TOP3_DIR / SLEEVE_CSV_FILES["XAUUSD_H4"]
    csv_rows: list[dict[str, str]] = []
    with csv_path.open("r", encoding="utf-8") as f:
        csv_rows = list(csv.DictReader(f))

    # Re-run exact anchor simulator on `xauusdm_2015_2026_h4.parquet` (same as aeafd4b)
    rate_events = _load_rate_regime_series() if RATES_CSV.exists() else []
    xau_h4 = pd.read_parquet(HIST_DIR / "xauusdm_2015_2026_h4.parquet")
    xb = precompute_bars(
        xau_h4, lookbacks=(16,), is_24_7=False, rate_events=rate_events
    )
    x_up, x_lo = xb.donchian[16]
    sigs = np.zeros(len(xb.c), dtype=int)
    for i in range(140, len(xb.c)):
        if np.isfinite(x_up[i]) and xb.c[i] > x_up[i]:
            sigs[i] = 1
        elif np.isfinite(x_lo[i]) and xb.c[i] < x_lo[i]:
            sigs[i] = -1
    model = _load_fp_xauusd_model(commission_usd_per_lot_rt=10.0)
    o = xb.o
    h = xb.h
    l = xb.l
    c = xb.c
    atr_arr = xb.atr
    epochs_arr = xb.epochs
    anchor_trades = simulate_xauusd_anchor(
        o=o,
        h=h,
        l=l,
        c=c,
        atr=atr_arr,
        epochs=epochs_arr,
        signals=sigs,
        model=model,
        sl_mult=2.25,
        rr_target=3.0,
        trail_mult=1.5,
        max_hold=48,
        min_entry_epoch=EPOCH_2020,
        gap_adjusted_sl=True,
    )
    epoch_to_idx = {int(ep): i for i, ep in enumerate(epochs_arr)}

    # Verify exact parity against CSV
    if len(anchor_trades) != len(csv_rows):
        raise ValueError(
            f"XAUUSD anchor parity mismatch: sim={len(anchor_trades)} vs csv={len(csv_rows)}"
        )
    max_r_diff = 0.0
    out: list[MTMTrade] = []
    for k, (tr, row) in enumerate(zip(anchor_trades, csv_rows, strict=True)):
        csv_ep = int(row["entry_epoch"])
        csv_ex = int(row["exit_epoch"])
        csv_net_r = float(row["net_r"])
        if tr.entry_epoch != csv_ep or tr.exit_epoch != csv_ex:
            raise ValueError(
                f"XAUUSD anchor bar mismatch at idx={k}: {tr.entry_epoch}!={csv_ep}"
            )
        max_r_diff = max(max_r_diff, abs(tr.net_r - csv_net_r))
        idx_entry = epoch_to_idx[tr.entry_epoch]
        idx_sig = idx_entry - 1
        entry_px = float(o[idx_entry])
        sl_dist = 2.25 * float(atr_arr[idx_sig])
        if tr.exit_epoch > WINDOW_END_EPOCH:
            continue
        out.append(
            MTMTrade(
                trade_id=f"XAUUSD_H4#{k}",
                sleeve="XAUUSD_H4",
                symbol="XAUUSD",
                tf_sec=14_400,
                entry_epoch=tr.entry_epoch,
                exit_epoch=tr.exit_epoch,
                direction=1 if tr.side == "LONG" else -1,
                entry_px=entry_px,
                exit_px=float(tr.exit_px),
                sl_dist=sl_dist,
                close_reason=tr.close_reason,
                entry_fee_r=float(tr.spread_slip_comm_r),
                swap_total_r=float(tr.swap_r),
                swap_units_total=int(tr.swap_units),
                triple_py_dow=SLEEVE_SWAP_TRIPLE_PY_DOW["XAUUSD_H4"],
                raw_r=float(tr.raw_r),
                net_r=csv_net_r,
            )
        )

    del xau_h4, xb
    gc.collect()
    meta = {
        "csv_rows": len(csv_rows),
        "kept_in_window": len(out),
        "max_abs_net_r_diff_vs_csv": round(max_r_diff, 8),
        "parity_exact": max_r_diff < 1e-4,
    }
    return out, meta


def _load_simple_csv_trades(sleeve: str) -> tuple[list[MTMTrade], dict[str, Any]]:
    csv_path = TOP3_DIR / SLEEVE_CSV_FILES[sleeve]
    out: list[MTMTrade] = []
    total_rows = 0
    with csv_path.open("r", encoding="utf-8") as f:
        for k, row in enumerate(csv.DictReader(f)):
            total_rows += 1
            ex_ep = int(row["exit_epoch"])
            if ex_ep > WINDOW_END_EPOCH:
                continue
            fee_r = float(row["spread_r"]) + float(row["slip_r"]) + float(row["comm_r"])
            out.append(
                MTMTrade(
                    trade_id=f"{sleeve}#{k}",
                    sleeve=sleeve,
                    symbol=SLEEVE_SYMBOL[sleeve],
                    tf_sec=SLEEVE_TIMEFRAME_SEC[sleeve],
                    entry_epoch=int(row["entry_epoch"]),
                    exit_epoch=ex_ep,
                    direction=1 if row["side"] == "LONG" else -1,
                    entry_px=float(row["entry_px"]),
                    exit_px=float(row["exit_px"]),
                    sl_dist=float(row["sl_dist"]),
                    close_reason=str(row["close_reason"]),
                    entry_fee_r=fee_r,
                    swap_total_r=float(row["swap_r"]),
                    swap_units_total=int(row["swap_units"]),
                    triple_py_dow=SLEEVE_SWAP_TRIPLE_PY_DOW[sleeve],
                    raw_r=float(row["raw_r"]),
                    net_r=float(row["net_r"]),
                )
            )
    return out, {"csv_rows": total_rows, "kept_in_window": len(out)}


def _load_symbol_h1_bars() -> tuple[
    np.ndarray, dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]], dict[str, Any]
]:
    """Load H1 bar matrices aligned on the union UTC timeline (`2020-01-01..2026-12-09`).

    XAUUSD uses exact M15->H1 resampling from `xauusdm_m15.parquet` (`2022-09-16+`) and
    explicitly documented H4-bar fallback from `xauusdm_2015_2026_h4.parquet` pre-`2022-09-16`.
    """
    epoch_origin = pd.Timestamp("1970-01-01", tz=UTC)

    def _to_epoch_series(ts_col: pd.Series) -> pd.Series:
        ts = pd.to_datetime(ts_col, utc=True)
        return ((ts - epoch_origin) // pd.Timedelta("1s")).astype(np.int64)

    # 1. USDJPY exact H1
    uj = pd.read_parquet(
        HIST_DIR / "usdjpym_2016_2026_h1.parquet",
        columns=["timestamp_utc", "high", "low", "close"],
    )
    uj["epoch"] = _to_epoch_series(uj["timestamp_utc"])
    uj = uj[
        (uj["epoch"] >= WINDOW_START_EPOCH) & (uj["epoch"] <= WINDOW_END_EPOCH)
    ].drop_duplicates("epoch")
    uj = uj.set_index("epoch")[["high", "low", "close"]].astype(float).sort_index()

    # 2. NDX100 exact H1
    ndx = pd.read_parquet(
        HIST_DIR / "ustecm_2016_2026_h1.parquet",
        columns=["timestamp_utc", "high", "low", "close"],
    )
    ndx["epoch"] = _to_epoch_series(ndx["timestamp_utc"])
    ndx = ndx[
        (ndx["epoch"] >= WINDOW_START_EPOCH) & (ndx["epoch"] <= WINDOW_END_EPOCH)
    ].drop_duplicates("epoch")
    ndx = ndx.set_index("epoch")[["high", "low", "close"]].astype(float).sort_index()

    # 3. XAUUSD: M15 -> exact H1 where available (2022-09-16+), H4 fallback before that
    xau_m15 = pd.read_parquet(
        HIST_DIR / "xauusdm_m15.parquet",
        columns=["timestamp_utc", "high", "low", "close"],
    )
    xau_m15["ts"] = pd.to_datetime(xau_m15["timestamp_utc"], utc=True)
    xau_m15 = xau_m15.set_index("ts")[["high", "low", "close"]].astype(float)
    xau_h1_from_m15 = (
        xau_m15.resample("1h", label="left", closed="left")
        .agg({"high": "max", "low": "min", "close": "last"})
        .dropna()
    )
    del xau_m15
    gc.collect()
    xau_h1_from_m15["epoch"] = (
        (xau_h1_from_m15.index - epoch_origin) // pd.Timedelta("1s")
    ).astype(np.int64)
    xau_h1_from_m15 = xau_h1_from_m15[
        (xau_h1_from_m15["epoch"] >= WINDOW_START_EPOCH)
        & (xau_h1_from_m15["epoch"] <= WINDOW_END_EPOCH)
    ].set_index("epoch")[["high", "low", "close"]]
    m15_h1_start_ep = int(xau_h1_from_m15.index.min())

    # Pre-M15 H4 fallback (expanded across its H1 sub-hours with conservative H4 H/L)
    xau_h4 = pd.read_parquet(
        HIST_DIR / "xauusdm_2015_2026_h4.parquet",
        columns=["timestamp_utc", "high", "low", "close"],
    )
    xau_h4["epoch"] = _to_epoch_series(xau_h4["timestamp_utc"])
    xau_h4_pre = xau_h4[
        (xau_h4["epoch"] >= WINDOW_START_EPOCH) & (xau_h4["epoch"] < m15_h1_start_ep)
    ].drop_duplicates("epoch")
    # Expand each H4 bar to 4 H1 ticks (bar_open + {0, 1, 2, 3}h) with H4 H/L/C
    exp_epochs: list[np.ndarray] = []
    exp_h: list[np.ndarray] = []
    exp_l: list[np.ndarray] = []
    exp_c: list[np.ndarray] = []
    base_ep = xau_h4_pre["epoch"].to_numpy(dtype=np.int64)
    for offset_h in (0, 3600, 7200, 10800):
        exp_epochs.append(base_ep + offset_h)
        exp_h.append(xau_h4_pre["high"].to_numpy(dtype=float))
        exp_l.append(xau_h4_pre["low"].to_numpy(dtype=float))
        exp_c.append(xau_h4_pre["close"].to_numpy(dtype=float))
    xau_pre_df = pd.DataFrame(
        {
            "epoch": np.concatenate(exp_epochs),
            "high": np.concatenate(exp_h),
            "low": np.concatenate(exp_l),
            "close": np.concatenate(exp_c),
        }
    )
    xau_pre_df = xau_pre_df[xau_pre_df["epoch"] < m15_h1_start_ep].drop_duplicates(
        "epoch"
    )
    xau_pre_df = xau_pre_df.set_index("epoch")[["high", "low", "close"]]
    xau = pd.concat([xau_pre_df, xau_h1_from_m15]).sort_index()
    del xau_h4, xau_h4_pre, xau_pre_df, xau_h1_from_m15
    gc.collect()

    # Master union timeline of H1 bars
    timeline = np.array(
        sorted(set(uj.index) | set(ndx.index) | set(xau.index)), dtype=np.int64
    )
    timeline = timeline[
        (timeline >= WINDOW_START_EPOCH) & (timeline <= WINDOW_END_EPOCH)
    ]

    price_map: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    for sym, df_s in (("USDJPY", uj), ("NDX100", ndx), ("XAUUSD", xau)):
        reidx = df_s.reindex(timeline)
        # Forward-fill close for closed market hours; H/L fall back to ffilled close (no phantom move)
        c_ff = reidx["close"].ffill().bfill().to_numpy(dtype=float)
        h_arr = reidx["high"].to_numpy(dtype=float, copy=True)
        l_arr = reidx["low"].to_numpy(dtype=float, copy=True)
        nan_mask = ~np.isfinite(h_arr)
        h_arr[nan_mask] = c_ff[nan_mask]
        l_arr[~np.isfinite(l_arr)] = c_ff[~np.isfinite(l_arr)]
        price_map[sym] = (h_arr, l_arr, c_ff)

    meta = {
        "n_h1_bars_union": len(timeline),
        "window_start_utc": datetime.fromtimestamp(int(timeline[0]), tz=UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "window_end_utc": datetime.fromtimestamp(int(timeline[-1]), tz=UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "xauusd_m15_to_h1_start_utc": datetime.fromtimestamp(
            m15_h1_start_ep, tz=UTC
        ).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "xauusd_pre_2022_09_source": "H4_BAR_OHLC_FALLBACK_CONSERVATIVE_HL",
        "usdjpy_source": "usdjpym_2016_2026_h1.parquet",
        "ndx100_source": "ustecm_2016_2026_h1.parquet",
    }
    del uj, ndx, xau
    gc.collect()
    return timeline, price_map, meta


def filter_watchdog_symbol_conflicts(
    trades: list[MTMTrade],
    *,
    mode: str = "none",
    max_per_symbol: int = 1,
) -> tuple[list[MTMTrade], dict[str, Any]]:
    """Audit & optionally enforce per-symbol concurrency cap (e.g. watchdog `max_per_symbol=1`).

    Modes:
      - ``none``: keep all trades; still count exact overlap events.
      - ``fcfs``: first-come-first-served (skip any entry while same symbol already has open position).
      - ``h4_priority``: if `USDJPY_H1` arrives while `USDJPY_H4` is open, block H1;
        if `USDJPY_H4` arrives while `USDJPY_H1` is open, allow H4 (counterfactual benchmark).
    """
    ordered = sorted(
        trades,
        key=lambda t: (t.entry_epoch, 0 if t.tf_sec == 14_400 else 1, t.trade_id),
    )
    active_by_sym: dict[str, list[MTMTrade]] = {}
    kept: list[MTMTrade] = []
    skipped_by_sleeve: dict[str, int] = {}
    conflict_pairs: list[tuple[str, str]] = []
    h1_blocked_by_h4 = 0
    h4_blocked_by_h1 = 0
    overlap_entries_total = 0

    for t in ordered:
        # Release closed trades strictly before current entry
        cur_active = [
            a for a in active_by_sym.get(t.symbol, []) if a.exit_epoch > t.entry_epoch
        ]
        active_by_sym[t.symbol] = cur_active

        if len(cur_active) >= max_per_symbol:
            overlap_entries_total += 1
            for a in cur_active:
                conflict_pairs.append((a.sleeve, t.sleeve))
                if a.tf_sec == 14_400 and t.tf_sec == 3_600:
                    h1_blocked_by_h4 += 1
                elif a.tf_sec == 3_600 and t.tf_sec == 14_400:
                    h4_blocked_by_h1 += 1

            if mode == "fcfs":
                skipped_by_sleeve[t.sleeve] = skipped_by_sleeve.get(t.sleeve, 0) + 1
                continue
            if (
                mode == "h4_priority"
                and t.tf_sec == 3_600
                and any(a.tf_sec == 14_400 for a in cur_active)
            ):
                skipped_by_sleeve[t.sleeve] = skipped_by_sleeve.get(t.sleeve, 0) + 1
                continue

        cur_active.append(t)
        active_by_sym[t.symbol] = cur_active
        kept.append(t)

    stats = {
        "mode": mode,
        "total_input_trades": len(ordered),
        "kept_trades": len(kept),
        "skipped_total": len(ordered) - len(kept),
        "skipped_by_sleeve": skipped_by_sleeve,
        "overlap_entries_usdjpy_or_same_sym": overlap_entries_total,
        "usdjpy_h1_arrived_during_open_h4": h1_blocked_by_h4,
        "usdjpy_h4_arrived_during_open_h1": h4_blocked_by_h1,
    }
    return kept, stats


def _accrued_swap_r_at_bar(t: MTMTrade, bar_end_epoch: int) -> float:
    """Prorate trade swap honestly across business rollovers elapsed by ``bar_end_epoch``."""
    if t.swap_total_r == 0.0 or t.swap_units_total <= 0:
        return 0.0
    elapsed_units = count_business_rollovers(
        t.entry_epoch, bar_end_epoch, t.triple_py_dow, is_24_7=False
    )
    frac = min(1.0, max(0.0, elapsed_units / float(t.swap_units_total)))
    return t.swap_total_r * frac


def simulate_h1_floating_mtm(
    *,
    trades: list[MTMTrade],
    timeline: np.ndarray,
    price_map: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    risk_pct_map: dict[str, float],
    initial_equity: float = INITIAL_EQUITY_USD,
    throttle_dd_on_pct: float | None = None,
    throttle_dd_off_pct: float | None = None,
    throttle_mult: float = 0.5,
    throttle_basis: str = "close",  # "close" | "worst_intrabar"
    compounding: bool = True,
) -> dict[str, Any]:
    """Replay trades on H1 bars to compute exact mark-to-market floating equity & daily DD.

    Guarantees:
      1. Zero lookahead: DD-throttle state at bar ``t`` reads strictly ``prev_dd_pct`` from bar ``t-1``.
      2. Daily loss resets at ``17:00 America/New_York`` using ``max(day_open_balance, day_open_equity)``.
      3. Exit bar ``worst_intrabar`` is capped at actual filled exit price (gap already in ``exit_px``).
      4. Final realized balance matches pure trade-close balance to machine precision.
    """
    n_bars = len(timeline)
    if n_bars == 0:
        raise ValueError("Empty H1 timeline")

    day_keys = ny_trading_day_keys_array(timeline)
    # Map entry/exit timestamps onto bar indices via searchsorted (exact <= or next bar)
    ordered = sorted(trades, key=lambda t: (t.entry_epoch, t.exit_epoch, t.trade_id))
    entries_by_bar: dict[int, list[MTMTrade]] = {}
    for t in ordered:
        idx = int(np.searchsorted(timeline, t.entry_epoch, side="left"))
        if idx >= n_bars:
            continue
        entries_by_bar.setdefault(idx, []).append(t)

    # Active open trades: list of (trade, risk_usd, exit_bar_idx)
    active: list[tuple[MTMTrade, float, int]] = []

    balance = float(initial_equity)
    tc_balance = float(initial_equity)
    tc_peak = float(initial_equity)
    tc_max_dd_pct = 0.0
    tc_max_floor_below_init_pct = 0.0

    eq_close_arr = np.empty(n_bars, dtype=float)
    eq_worst_arr = np.empty(n_bars, dtype=float)
    conc_arr = np.zeros(n_bars, dtype=np.int16)

    peak_close = float(initial_equity)
    peak_worst = float(initial_equity)
    max_dd_close_pct = 0.0
    max_dd_worst_pct = 0.0
    max_floor_close_pct = 0.0
    max_floor_worst_pct = 0.0

    # Recovery tracking (bars spent below peak)
    peak_close_idx = 0
    longest_uw_close_bars = 0
    peak_worst_idx = 0
    longest_uw_worst_bars = 0

    # Daily loss tracking (reset 17:00 America/New_York)
    cur_day = -1
    day_basis = float(initial_equity)
    day_worst_close_loss_pct = 0.0
    day_worst_intrabar_loss_pct = 0.0
    worst_daily_close_pct = 0.0
    worst_daily_intrabar_pct = 0.0
    worst_daily_close_day = 0
    worst_daily_intrabar_day = 0
    daily_breach_5_close = 0
    daily_breach_2_close = 0
    daily_breach_5_worst = 0
    daily_breach_2_worst = 0
    prev_eq_close = float(initial_equity)

    # Causal DD-throttle state (updated strictly AFTER bar t-1 completes)
    throttled = False
    throttle_episodes = 0
    trades_throttled = 0
    trades_executed = 0
    throttle_bars = 0
    prev_dd_for_throttle = 0.0

    def _finalize_day(d_id: int, wc: float, wi: float) -> None:
        nonlocal worst_daily_close_pct, worst_daily_intrabar_pct
        nonlocal worst_daily_close_day, worst_daily_intrabar_day
        nonlocal daily_breach_5_close, daily_breach_2_close
        nonlocal daily_breach_5_worst, daily_breach_2_worst
        if d_id < 0:
            return
        if wc > worst_daily_close_pct:
            worst_daily_close_pct = wc
            worst_daily_close_day = d_id
        if wi > worst_daily_intrabar_pct:
            worst_daily_intrabar_pct = wi
            worst_daily_intrabar_day = d_id
        if wc >= FP_DAILY_LIMIT_PCT:
            daily_breach_5_close += 1
        if wc >= INTERNAL_DAILY_LIMIT_PCT:
            daily_breach_2_close += 1
        if wi >= FP_DAILY_LIMIT_PCT:
            daily_breach_5_worst += 1
        if wi >= INTERNAL_DAILY_LIMIT_PCT:
            daily_breach_2_worst += 1

    # Also record pure trade-close curve ordered by exit_epoch for exact apples-to-apples comparison
    tc_events: list[tuple[int, float]] = []

    for i in range(n_bars):
        bar_ep = int(timeline[i])
        d_key = int(day_keys[i])
        if d_key != cur_day:
            _finalize_day(
                cur_day, day_worst_close_loss_pct, day_worst_intrabar_loss_pct
            )
            cur_day = d_key
            day_basis = max(balance, prev_eq_close)
            day_worst_close_loss_pct = 0.0
            day_worst_intrabar_loss_pct = 0.0

        # 1. Causal throttle update strictly from previous bar's DD (bar i-1)
        if throttle_dd_on_pct is not None and throttle_dd_off_pct is not None:
            if not throttled and prev_dd_for_throttle >= throttle_dd_on_pct:
                throttled = True
                throttle_episodes += 1
            elif throttled and prev_dd_for_throttle < throttle_dd_off_pct:
                throttled = False
        if throttled:
            throttle_bars += 1

        # 2. Enter any trades opening at bar i (using equity/balance BEFORE bar i movement)
        if i in entries_by_bar:
            for t in entries_by_bar[i]:
                base_rpct = risk_pct_map[t.sleeve] / 100.0
                eff_rpct = base_rpct * (throttle_mult if throttled else 1.0)
                if throttled:
                    trades_throttled += 1
                trades_executed += 1
                size_basis = balance if compounding else float(initial_equity)
                risk_usd = max(0.0, size_basis) * eff_rpct
                # Determine bar index where trade closes
                exit_idx = int(np.searchsorted(timeline, t.exit_epoch, side="left"))
                if exit_idx >= n_bars:
                    exit_idx = n_bars - 1
                active.append((t, risk_usd, exit_idx))

        # 3. Track concurrent open positions during bar i
        conc_arr[i] = len(active)

        # 4. Evaluate unrealized PnL (worst intrabar & close) and process exits
        unreal_close = 0.0
        unreal_worst = 0.0
        realized_this_bar = 0.0
        still_open: list[tuple[MTMTrade, float, int]] = []
        bar_end_ep = bar_ep + 3600

        for t, risk_usd, exit_idx in active:
            if t.sl_dist <= 0.0:
                still_open.append((t, risk_usd, exit_idx))
                continue
            h_arr, l_arr, c_arr = price_map[t.symbol]
            hi = float(h_arr[i])
            lo = float(l_arr[i])
            cl = float(c_arr[i])
            swap_acc = _accrued_swap_r_at_bar(t, bar_end_ep)

            if i < exit_idx:
                # Position fully open throughout bar i
                raw_c = (t.direction * (cl - t.entry_px)) / t.sl_dist
                adv_px = lo if t.direction == 1 else hi
                raw_w = (t.direction * (adv_px - t.entry_px)) / t.sl_dist
                unreal_close += risk_usd * (raw_c - t.entry_fee_r + swap_acc)
                unreal_worst += risk_usd * (raw_w - t.entry_fee_r + swap_acc)
                still_open.append((t, risk_usd, exit_idx))
            else:
                # Exit occurs on bar i:
                # - Worst intrabar before exit cannot be worse than filled exit price (gap already in exit_px)
                #   OR entry bar adverse move if non-stop exit (e.g. TIME_STOP / EOD_FLAT / TP)
                raw_exit = t.raw_r
                if t.close_reason in (
                    "SL",
                    "SL_GAP",
                    "BE",
                    "BE_GAP",
                    "TRAIL",
                    "TRAIL_GAP",
                ):
                    w_r = min(0.0, raw_exit) - t.entry_fee_r + t.swap_total_r
                else:
                    adv_px = lo if t.direction == 1 else hi
                    raw_w = (t.direction * (adv_px - t.entry_px)) / t.sl_dist
                    w_r = min(raw_w, raw_exit) - t.entry_fee_r + t.swap_total_r
                unreal_worst += risk_usd * w_r
                pnl_usd = risk_usd * t.net_r
                realized_this_bar += pnl_usd
                tc_events.append((t.exit_epoch, pnl_usd))

        # Apply realized closes after computing worst_intrabar (note: open trade w_r already counted in unreal_worst)
        eq_worst = balance + unreal_worst
        balance += realized_this_bar
        eq_close = balance + unreal_close
        active = still_open

        eq_close_arr[i] = eq_close
        eq_worst_arr[i] = eq_worst

        if eq_close > peak_close:
            peak_close = eq_close
            peak_close_idx = i
        else:
            longest_uw_close_bars = max(longest_uw_close_bars, i - peak_close_idx)
        dd_c = ((peak_close - eq_close) / peak_close * 100.0) if peak_close > 0 else 0.0
        max_dd_close_pct = max(max_dd_close_pct, dd_c)
        fl_c = ((float(initial_equity) - eq_close) / float(initial_equity)) * 100.0
        max_floor_close_pct = max(max_floor_close_pct, fl_c)

        peak_worst = max(peak_worst, peak_close, eq_worst)
        if eq_worst >= peak_worst:
            peak_worst_idx = i
        else:
            longest_uw_worst_bars = max(longest_uw_worst_bars, i - peak_worst_idx)
        dd_w = ((peak_worst - eq_worst) / peak_worst * 100.0) if peak_worst > 0 else 0.0
        max_dd_worst_pct = max(max_dd_worst_pct, dd_w)
        fl_w = ((float(initial_equity) - eq_worst) / float(initial_equity)) * 100.0
        max_floor_worst_pct = max(max_floor_worst_pct, fl_w)

        # Daily loss vs max(day_open_balance, day_open_equity)
        if day_basis > 0.0:
            dl_c = max(0.0, (day_basis - eq_close) / day_basis * 100.0)
            dl_w = max(0.0, (day_basis - eq_worst) / day_basis * 100.0)
            day_worst_close_loss_pct = max(day_worst_close_loss_pct, dl_c)
            day_worst_intrabar_loss_pct = max(day_worst_intrabar_loss_pct, dl_w)

        prev_eq_close = eq_close
        prev_dd_for_throttle = dd_w if throttle_basis == "worst_intrabar" else dd_c

    # Flush final day
    _finalize_day(cur_day, day_worst_close_loss_pct, day_worst_intrabar_loss_pct)

    # Flush any still-open trades (should be 0 since filtered by WINDOW_END_EPOCH)
    for t, risk_usd, _ in active:
        pnl_usd = risk_usd * t.net_r
        balance += pnl_usd
        tc_events.append((t.exit_epoch, pnl_usd))

    # Pure trade-close DD from exact realized PnLs
    tc_events.sort(key=lambda x: x[0])
    for _, pnl in tc_events:
        tc_balance += pnl
        tc_peak = max(tc_peak, tc_balance)
        dd_tc = ((tc_peak - tc_balance) / tc_peak * 100.0) if tc_peak > 0 else 0.0
        tc_max_dd_pct = max(tc_max_dd_pct, dd_tc)
        fl_tc = ((float(initial_equity) - tc_balance) / float(initial_equity)) * 100.0
        tc_max_floor_below_init_pct = max(tc_max_floor_below_init_pct, fl_tc)

    total_ret_pct = ((balance - float(initial_equity)) / float(initial_equity)) * 100.0
    span_months = (int(timeline[-1]) - int(timeline[0])) / (30.4375 * 86_400.0)
    cagr_monthly_pct = (
        (((balance / float(initial_equity)) ** (1.0 / span_months)) - 1.0) * 100.0
        if balance > 0 and span_months > 0
        else -100.0
    )

    conc_dist = {
        str(k): int(np.sum(conc_arr == k)) for k in range(int(conc_arr.max()) + 1)
    }

    return {
        "trades_executed": trades_executed,
        "trades_throttled": trades_throttled,
        "pct_trades_throttled": round(
            (trades_throttled / trades_executed * 100.0) if trades_executed else 0.0, 2
        ),
        "throttle_episodes": throttle_episodes,
        "pct_bars_throttled": round(throttle_bars / n_bars * 100.0, 2),
        "final_balance_usd": round(balance, 2),
        "balance_parity_diff_usd": round(abs(balance - tc_balance), 8),
        "total_return_pct": round(total_ret_pct, 2),
        "cagr_monthly_pct": round(cagr_monthly_pct, 3),
        "trade_close": {
            "max_peak_to_trough_dd_pct": round(tc_max_dd_pct, 2),
            "max_below_50k_floor_pct": round(tc_max_floor_below_init_pct, 2),
            "return_over_max_dd": round(total_ret_pct / tc_max_dd_pct, 2)
            if tc_max_dd_pct > 0
            else None,
        },
        "floating_close_h1": {
            "max_peak_to_trough_dd_pct": round(max_dd_close_pct, 2),
            "max_below_50k_floor_pct": round(max_floor_close_pct, 2),
            "return_over_max_dd": round(total_ret_pct / max_dd_close_pct, 2)
            if max_dd_close_pct > 0
            else None,
            "worst_daily_loss_pct": round(worst_daily_close_pct, 2),
            "worst_daily_loss_ny_day": worst_daily_close_day,
            "daily_breach_days_fp_5pct": daily_breach_5_close,
            "daily_breach_days_internal_2pct": daily_breach_2_close,
            "longest_underwater_days": round(longest_uw_close_bars / 24.0, 1),
        },
        "floating_worst_intrabar_h1": {
            "max_peak_to_trough_dd_pct": round(max_dd_worst_pct, 2),
            "max_below_50k_floor_pct": round(max_floor_worst_pct, 2),
            "return_over_max_dd": round(total_ret_pct / max_dd_worst_pct, 2)
            if max_dd_worst_pct > 0
            else None,
            "worst_daily_loss_pct": round(worst_daily_intrabar_pct, 2),
            "worst_daily_loss_ny_day": worst_daily_intrabar_day,
            "daily_breach_days_fp_5pct": daily_breach_5_worst,
            "daily_breach_days_internal_2pct": daily_breach_2_worst,
            "longest_underwater_days": round(longest_uw_worst_bars / 24.0, 1),
        },
        "dd_expansion_ratio_close_vs_tc": round(max_dd_close_pct / tc_max_dd_pct, 2)
        if tc_max_dd_pct > 0
        else None,
        "dd_expansion_ratio_worst_vs_tc": round(max_dd_worst_pct / tc_max_dd_pct, 2)
        if tc_max_dd_pct > 0
        else None,
        "concurrent_positions": {
            "max": int(conc_arr.max()),
            "mean_all_bars": round(float(conc_arr.mean()), 3),
            "bars_with_ge_2": int(np.sum(conc_arr >= 2)),
            "bars_with_ge_3": int(np.sum(conc_arr >= 3)),
            "bars_with_ge_4": int(np.sum(conc_arr >= 4)),
            "distribution_bars": conc_dist,
        },
    }


def _scale_weights(base: dict[str, float], target_avg_pct: float) -> dict[str, float]:
    cur_avg = sum(base.values()) / len(base)
    return {k: v * (target_avg_pct / cur_avg) for k, v in base.items()}


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print("[Tahap 1] Recovering BASELINE_4 trade records...", flush=True)
    all_trades: list[MTMTrade] = []
    load_meta: dict[str, Any] = {}

    xau_trs, xau_meta = _recover_xauusd_anchor_trades()
    all_trades.extend(xau_trs)
    load_meta["XAUUSD_H4"] = xau_meta
    print(
        f"  XAUUSD_H4 parity_exact={xau_meta['parity_exact']} n={len(xau_trs)}",
        flush=True,
    )

    for sleeve in (
        "USDJPY_H4_VOL_COMP_EXP",
        "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD",
        "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8",
    ):
        trs, sm = _load_simple_csv_trades(sleeve)
        all_trades.extend(trs)
        load_meta[sleeve] = sm
        print(f"  {sleeve} n={len(trs)}", flush=True)

    print("[Tahap 1] Loading H1 price bars (offline)...", flush=True)
    timeline, price_map, bar_meta = _load_symbol_h1_bars()
    print(
        f"  timeline={bar_meta['n_h1_bars_union']} bars "
        f"({bar_meta['window_start_utc']} .. {bar_meta['window_end_utc']})",
        flush=True,
    )

    # 1. Watchdog conflict audit & simulations
    _, conflict_none = filter_watchdog_symbol_conflicts(all_trades, mode="none")
    trades_fcfs, conflict_fcfs = filter_watchdog_symbol_conflicts(
        all_trades, mode="fcfs"
    )
    trades_h4pri, conflict_h4pri = filter_watchdog_symbol_conflicts(
        all_trades, mode="h4_priority"
    )

    # 2. Core comparisons on full unconstrained BASELINE_4
    scenarios: dict[str, Any] = {}
    configs: list[tuple[str, list[MTMTrade], dict[str, float], dict[str, Any]]] = [
        ("is_inv_vol_0_18_unconstrained", all_trades, IS_INV_VOL_WEIGHTS_PCT, {}),
        ("equal_risk_0_10_unconstrained", all_trades, EQUAL_RISK_010_PCT, {}),
        ("is_inv_vol_0_18_watchdog_fcfs", trades_fcfs, IS_INV_VOL_WEIGHTS_PCT, {}),
        (
            "is_inv_vol_0_18_watchdog_h4_priority",
            trades_h4pri,
            IS_INV_VOL_WEIGHTS_PCT,
            {},
        ),
        (
            "is_inv_vol_0_18_dd_throttle_3_1_5_half_close",
            all_trades,
            IS_INV_VOL_WEIGHTS_PCT,
            {
                "throttle_dd_on_pct": 3.0,
                "throttle_dd_off_pct": 1.5,
                "throttle_mult": 0.5,
                "throttle_basis": "close",
            },
        ),
        (
            "is_inv_vol_0_18_dd_throttle_3_1_5_half_worst",
            all_trades,
            IS_INV_VOL_WEIGHTS_PCT,
            {
                "throttle_dd_on_pct": 3.0,
                "throttle_dd_off_pct": 1.5,
                "throttle_mult": 0.5,
                "throttle_basis": "worst_intrabar",
            },
        ),
        (
            "is_inv_vol_0_18_watchdog_fcfs_plus_throttle",
            trades_fcfs,
            IS_INV_VOL_WEIGHTS_PCT,
            {
                "throttle_dd_on_pct": 3.0,
                "throttle_dd_off_pct": 1.5,
                "throttle_mult": 0.5,
                "throttle_basis": "close",
            },
        ),
    ]
    for name, tr_list, wmap, kwargs in configs:
        res = simulate_h1_floating_mtm(
            trades=tr_list,
            timeline=timeline,
            price_map=price_map,
            risk_pct_map=wmap,
            **kwargs,
        )
        res["risk_pct_map"] = {k: round(v, 4) for k, v in wmap.items()}
        scenarios[name] = res

    # 3. Safe upper-bound sweep (IS-inverse-vol weights scaled by avg risk)
    safe_sweep: dict[str, Any] = {}
    for avg_r in (0.12, 0.15, 0.18, 0.20, 0.22, 0.25, 0.30):
        wmap = _scale_weights(IS_INV_VOL_WEIGHTS_PCT, avg_r)
        res = simulate_h1_floating_mtm(
            trades=all_trades,
            timeline=timeline,
            price_map=price_map,
            risk_pct_map=wmap,
        )
        safe_sweep[f"{avg_r:.2f}%"] = {
            "avg_risk_pct": avg_r,
            "total_return_pct": res["total_return_pct"],
            "cagr_monthly_pct": res["cagr_monthly_pct"],
            "tc_dd_pct": res["trade_close"]["max_peak_to_trough_dd_pct"],
            "fl_close_dd_pct": res["floating_close_h1"]["max_peak_to_trough_dd_pct"],
            "fl_worst_dd_pct": res["floating_worst_intrabar_h1"][
                "max_peak_to_trough_dd_pct"
            ],
            "worst_daily_close_pct": res["floating_close_h1"]["worst_daily_loss_pct"],
            "worst_daily_worst_pct": res["floating_worst_intrabar_h1"][
                "worst_daily_loss_pct"
            ],
            "pass_fl_worst_lt_6": res["floating_worst_intrabar_h1"][
                "max_peak_to_trough_dd_pct"
            ]
            < 6.0,
            "pass_fl_worst_lt_10": res["floating_worst_intrabar_h1"][
                "max_peak_to_trough_dd_pct"
            ]
            < FP_STATIC_MAX_DD_LIMIT_PCT,
        }

    # 4. Also check 2022-09..2026-12 pure-H1 window (zero H4 fallback for XAUUSD)
    pure_start_ep = int(
        datetime.fromisoformat(bar_meta["xauusd_m15_to_h1_start_utc"]).timestamp()
    )
    pure_mask = timeline >= pure_start_ep
    pure_timeline = timeline[pure_mask]
    pure_prices = {
        s: (h[pure_mask], l[pure_mask], c[pure_mask])
        for s, (h, l, c) in price_map.items()
    }
    pure_trades = [t for t in all_trades if t.entry_epoch >= pure_start_ep]
    pure_h1_check = simulate_h1_floating_mtm(
        trades=pure_trades,
        timeline=pure_timeline,
        price_map=pure_prices,
        risk_pct_map=IS_INV_VOL_WEIGHTS_PCT,
    )

    report = {
        "meta": {
            "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mt5_used": False,
            "offline_only": True,
            "ger40_excluded": True,
            "baseline_commit": "37b002d / aeafd4b",
            "daily_reset_rule": "17:00 America/New_York (IANA DST-safe), basis=max(day_open_balance, day_open_equity)",
            "exit_bar_worst_intrabar_rule": "Stop/Trail/BE exits capped at filled exit_px (gap already in exit_px); open bars strictly before exit use full H/L.",
            "trade_load_meta": load_meta,
            "bar_meta": bar_meta,
        },
        "watchdog_conflicts": {
            "audit_unconstrained": conflict_none,
            "fcfs": conflict_fcfs,
            "h4_priority": conflict_h4pri,
        },
        "scenarios": scenarios,
        "safe_risk_sweep_is_inv_vol": safe_sweep,
        "pure_h1_2022_09_onwards_check": pure_h1_check,
    }
    (OUT_DIR / "floating_dd_report.json").write_text(
        json.dumps(report, indent=2, allow_nan=False), encoding="utf-8"
    )

    # Human-readable summary
    lines = [
        "=== TAHAP 1: FLOATING H1 DD, WATCHDOG CONFLICT & DD-THROTTLE (BASELINE_4) ===",
        f"Window: {bar_meta['window_start_utc']} .. {bar_meta['window_end_utc']} ({bar_meta['n_h1_bars_union']} H1 bars)",
        f"XAUUSD pre-2022-09 fallback: {bar_meta['xauusd_pre_2022_09_source']}",
        (
            f"Watchdog overlaps (max_per_symbol=1): total={conflict_none['overlap_entries_usdjpy_or_same_sym']} "
            f"| H1_during_H4={conflict_none['usdjpy_h1_arrived_during_open_h4']} "
            f"| H4_during_H1={conflict_none['usdjpy_h4_arrived_during_open_h1']}"
        ),
        "",
        "Scenario | Ret% | CAGR/m | TC_DD | FlClose_DD | FlWorst_DD | Ret/FlW | WorstDay(C/W) | Br5%(W) | Br2%(W) | MaxConc",
    ]
    for name, r in scenarios.items():
        lines.append(
            f"{name:45s} | {r['total_return_pct']:+6.2f}% | {r['cagr_monthly_pct']:+.3f}% "
            f"| {r['trade_close']['max_peak_to_trough_dd_pct']:5.2f}% "
            f"| {r['floating_close_h1']['max_peak_to_trough_dd_pct']:5.2f}% "
            f"| {r['floating_worst_intrabar_h1']['max_peak_to_trough_dd_pct']:5.2f}% "
            f"| {r['floating_worst_intrabar_h1']['return_over_max_dd']} "
            f"| {r['floating_close_h1']['worst_daily_loss_pct']:.2f}%/{r['floating_worst_intrabar_h1']['worst_daily_loss_pct']:.2f}% "
            f"| {r['floating_worst_intrabar_h1']['daily_breach_days_fp_5pct']} "
            f"| {r['floating_worst_intrabar_h1']['daily_breach_days_internal_2pct']} "
            f"| {r['concurrent_positions']['max']}"
        )
    lines.append("")
    lines.append("Safe Risk Sweep (IS inverse-vol scaled):")
    for k, v in safe_sweep.items():
        lines.append(
            f"  avg={k:6s} ret={v['total_return_pct']:+6.2f}% ({v['cagr_monthly_pct']:+.3f}%/m) "
            f"TC={v['tc_dd_pct']:5.2f}% FlC={v['fl_close_dd_pct']:5.2f}% FlW={v['fl_worst_dd_pct']:5.2f}% "
            f"wDayC/W={v['worst_daily_close_pct']:.2f}%/{v['worst_daily_worst_pct']:.2f}% "
            f"[<6%={v['pass_fl_worst_lt_6']}, <10%={v['pass_fl_worst_lt_10']}]"
        )
    summary_txt = "\n".join(lines) + "\n"
    (OUT_DIR / "floating_dd_summary.txt").write_text(summary_txt, encoding="utf-8")
    print(summary_txt, flush=True)


if __name__ == "__main__":
    main()
