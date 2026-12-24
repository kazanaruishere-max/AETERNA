# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportAttributeAccessIssue=false, reportArgumentType=false, reportOperatorIssue=false
"""Shared deterministic M15 intraday research engine for FundingPips 2-Step Standard.

RESEARCH-ONLY module:
- Does NOT import or modify production execution code (`order_send`, `PositionModify`).
- Reads FundingPips Standard non-Swing ($5/lot RT FX/Metals) specs strictly from SSOT:
  `config/cost_models_fundingpips_50k.yaml`, `data/fundingpips_fx_candidates_probe.json`,
  and `config/cost_models.yaml` (solely for `ASSUMPTION_EXNESS_BASELINE` slippage).
- Closed-bar evaluation, next-bar open entry, pessimistic intrabar SL-first,
  cost-compensated breakeven move after +1.0R on bar close, DST-aware session cutoffs.
- Memory-light vectorized NumPy/pandas helpers sized for an 8 GB RAM laptop.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parents[1]
FP_COST_YAML = ROOT / "config" / "cost_models_fundingpips_50k.yaml"
EXNESS_COST_YAML = ROOT / "config" / "cost_models.yaml"
FP_PROBE_JSON = ROOT / "data" / "fundingpips_fx_candidates_probe.json"

LONDON_TZ = ZoneInfo("Europe/London")
NEW_YORK_TZ = ZoneInfo("America/New_York")

HONESTY_FLAG_NEWS = "NEWS_BLACKOUT_UNAVAILABLE_IN_HISTORY"
HONESTY_FLAG_TICK_VOL = "ASSUMPTION_TICK_VOLUME_PROXY"
HONESTY_FLAG_SLIPPAGE = "ASSUMPTION_EXNESS_BASELINE / NEEDS_TRIAL_FILL_CHECK"

UNIFIED_TRADE_COLUMNS: tuple[str, ...] = (
    "trade_id",
    "strategy_id",
    "strategy_version",
    "symbol",
    "timeframe",
    "direction",
    "session_id",
    "entry_ts",
    "exit_ts",
    "hold_minutes",
    "sl_price",
    "tp_price",
    "sl_pips",
    "tp_pips",
    "realized_pips",
    "planned_rr",
    "realized_rr",
    "spread_bps",
    "comm_bps",
    "slippage_bps",
    "swap_r",
    "gross_r",
    "net_r",
    "cost_to_sl_pct",
    "mae_r",
    "mfe_r",
    "close_reason",
)


@dataclass(frozen=True)
class StandardSymbolSpec:
    """FundingPips 2-Step Standard (non-Swing) symbol specification loaded from SSOT."""

    symbol: str
    digits: int
    point: float
    pip_size: float
    contract_size: float
    commission_usd_per_lot_rt: float
    probe_median_spread_pts: float
    probe_p90_spread_pts: float
    slippage_bps_baseline: float
    slippage_source: str
    ref_price: float
    tick_value_warning: str | None


@dataclass(frozen=True)
class CostMultipliers:
    """Stress multipliers for round-trip execution costs."""

    spread_mult: float = 1.0
    slippage_mult: float = 1.0
    commission_mult: float = 1.0


@dataclass(frozen=True)
class TradeRecord:
    """Unified trade log schema across all intraday M15 research strategies."""

    trade_id: str
    strategy_id: str
    strategy_version: str
    symbol: str
    timeframe: str
    direction: str
    session_id: str
    entry_ts: str
    exit_ts: str
    hold_minutes: int
    sl_price: float
    tp_price: float
    sl_pips: float
    tp_pips: float
    realized_pips: float
    planned_rr: float
    realized_rr: float
    spread_bps: float
    comm_bps: float
    slippage_bps: float
    swap_r: float
    gross_r: float
    net_r: float
    cost_to_sl_pct: float
    mae_r: float
    mfe_r: float
    close_reason: str


@dataclass(frozen=True)
class SimResult:
    """Result of simulating a candidate signal set."""

    trades: list[TradeRecord]
    diagnostics: dict[str, int]


@dataclass(frozen=True)
class M15Dataset:
    """Prepared UTC-sorted M15 OHLCV arrays for fast single-symbol simulation."""

    symbol: str
    source_path: str
    ts_ns: np.ndarray
    ts_utc: pd.DatetimeIndex
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    tick_volume: np.ndarray
    spread_pts: np.ndarray
    atr14: np.ndarray
    audit: dict[str, Any]


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Required SSOT YAML missing: {path}")
    raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError(f"Invalid YAML root in {path}")
    return cast(dict[str, Any], raw)


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Required probe JSON missing: {path}")
    raw: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError(f"Invalid JSON root in {path}")
    return cast(dict[str, Any], raw)


def load_fundingpips_standard_spec(
    symbol: str,
    *,
    root: Path = ROOT,
    fp_yaml: Path | None = None,
    exness_yaml: Path | None = None,
    probe_json: Path | None = None,
) -> StandardSymbolSpec:
    """Load Standard non-Swing ($5/lot RT) spec for XAUUSD, EURUSD, or GBPUSD fail-closed."""
    sym = symbol.strip().upper()
    fp_doc = _read_yaml(
        fp_yaml or (root / "config" / "cost_models_fundingpips_50k.yaml")
    )
    ex_doc = _read_yaml(exness_yaml or (root / "config" / "cost_models.yaml"))
    probe_doc = _read_json(
        probe_json or (root / "data" / "fundingpips_fx_candidates_probe.json")
    )

    probe_syms = cast(dict[str, Any], probe_doc.get("symbols") or {})
    if sym not in probe_syms or not isinstance(probe_syms[sym], dict):
        raise KeyError(f"Symbol {sym} missing from FundingPips probe JSON")
    p_blk = cast(dict[str, Any], probe_syms[sym])

    fp_insts = cast(dict[str, Any], fp_doc.get("instruments") or {})
    fp_cands = cast(dict[str, Any], fp_doc.get("candidate_research_instruments") or {})
    if sym in fp_insts:
        y_blk = cast(dict[str, Any], fp_insts[sym])
        comm_rt = float(y_blk["commission_usd_per_lot_rt_eval"])
        slip_raw = y_blk.get("slippage_bps")
        slip_src = str(y_blk.get("slippage_source") or HONESTY_FLAG_SLIPPAGE)
        tick_warn = y_blk.get("tick_value_parity_warning")
    elif sym in fp_cands:
        y_blk = cast(dict[str, Any], fp_cands[sym])
        comm_rt = float(y_blk["commission_usd_per_lot_rt_standard"])
        slip_raw = y_blk.get("slippage_bps")
        slip_src = str(y_blk.get("slippage_source") or HONESTY_FLAG_SLIPPAGE)
        tick_warn = None
    else:
        raise KeyError(f"Symbol {sym} missing from FundingPips cost YAML")

    if isinstance(slip_raw, (int, float)) and not isinstance(slip_raw, bool):
        slip_bps = float(slip_raw)
    else:
        ex_insts = cast(dict[str, Any], ex_doc.get("instruments") or {})
        ex_key = f"{sym}m"
        if ex_key not in ex_insts:
            raise KeyError(
                f"Slippage baseline missing in both FundingPips and Exness YAML for {sym}"
            )
        slip_bps = float(cast(dict[str, Any], ex_insts[ex_key])["slippage_bps"])
        slip_src = f"{slip_src} (from config/cost_models.yaml#{ex_key})"

    point = float(p_blk["point"])
    digits = int(p_blk["digits"])
    # Standard FX pip = 10 points for 5-digit quotes; for 2-digit XAUUSD 1 pip = $0.10 (10 points).
    pip_size = point * 10.0 if digits in (3, 5, 2) else point
    spr_blk = cast(dict[str, Any], p_blk.get("spread") or {})
    med_pts = float(spr_blk["median_pts"])
    p90_pts = float(spr_blk["p90_pts"])
    contract_size = float(p_blk["contract_size"])
    ref_price = float(p_blk["ref_bid"])

    if point <= 0 or contract_size <= 0 or comm_rt < 0 or slip_bps < 0 or med_pts < 0:
        raise ValueError(f"Invalid non-positive spec values loaded for {sym}")

    return StandardSymbolSpec(
        symbol=sym,
        digits=digits,
        point=point,
        pip_size=pip_size,
        contract_size=contract_size,
        commission_usd_per_lot_rt=comm_rt,
        probe_median_spread_pts=med_pts,
        probe_p90_spread_pts=p90_pts,
        slippage_bps_baseline=slip_bps,
        slippage_source=slip_src,
        ref_price=ref_price,
        tick_value_warning=str(tick_warn) if tick_warn else None,
    )


def compute_wilder_atr(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    period: int = 14,
) -> np.ndarray:
    """Causal Wilder ATR(period); bar `i` only uses bars `<= i`."""
    n = len(close)
    atr = np.full(n, np.nan, dtype=np.float64)
    if n < period + 1:
        return atr
    tr = np.empty(n, dtype=np.float64)
    tr[0] = high[0] - low[0]
    prev_c = close[:-1]
    tr[1:] = np.maximum(
        high[1:] - low[1:],
        np.maximum(np.abs(high[1:] - prev_c), np.abs(low[1:] - prev_c)),
    )
    atr[period] = float(np.mean(tr[1 : period + 1]))
    alpha = 1.0 / float(period)
    for i in range(period + 1, n):
        atr[i] = (1.0 - alpha) * atr[i - 1] + alpha * tr[i]
    return atr


def audit_m15_dataframe(
    df: pd.DataFrame,
    *,
    symbol: str,
    source_path: str,
    bar_spread_note: str = "",
) -> dict[str, Any]:
    """Summarize actual coverage, tick_volume/spread presence, duplicates, and gaps."""
    ts = pd.to_datetime(df["timestamp_utc"], utc=True)
    ts_sorted = ts.sort_values()
    diffs = ts_sorted.diff().dropna()
    n = len(df)
    has_tv = "tick_volume" in df.columns
    has_spr = "spread" in df.columns
    tv_nz = (
        int((pd.to_numeric(df["tick_volume"], errors="coerce").fillna(0) > 0).sum())
        if has_tv
        else 0
    )
    spr_s = (
        pd.to_numeric(df["spread"], errors="coerce").fillna(0.0) if has_spr else None
    )
    spr_nz = int((spr_s > 0).sum()) if spr_s is not None else 0
    gaps_gt_3d = int((diffs > pd.Timedelta(days=3)).sum()) if len(diffs) else 0
    gaps_gt_1h_weekday = 0
    if len(diffs):
        prev_dow = ts_sorted.iloc[:-1].dt.day_of_week.to_numpy()
        next_dow = ts_sorted.iloc[1:].dt.day_of_week.to_numpy()
        d_sec = diffs.dt.total_seconds().to_numpy()
        # Exclude normal weekend close (Fri->Sun/Mon).
        midweek = (prev_dow < 4) & (next_dow == prev_dow)
        gaps_gt_1h_weekday = int(np.sum(midweek & (d_sec > 3600.0)))

    span_days = (
        float((ts_sorted.iloc[-1] - ts_sorted.iloc[0]).total_seconds() / 86400.0)
        if n > 1
        else 0.0
    )
    return {
        "symbol": symbol,
        "source_path": source_path,
        "rows": n,
        "start_utc": ts_sorted.iloc[0].strftime("%Y-%m-%dT%H:%M:%SZ") if n else None,
        "end_utc": ts_sorted.iloc[-1].strftime("%Y-%m-%dT%H:%M:%SZ") if n else None,
        "span_years": round(span_days / 365.25, 3),
        "span_months": round(span_days / 30.4375, 2),
        "duplicates": int(ts.duplicated().sum()),
        "has_tick_volume": has_tv,
        "tick_volume_nonzero": tv_nz,
        "has_spread": has_spr,
        "spread_nonzero": spr_nz,
        "spread_nonzero_pct": round(100.0 * spr_nz / n, 2) if n else 0.0,
        "spread_pts_median": round(float(spr_s.median()), 2)
        if spr_s is not None and n
        else None,
        "spread_pts_p90": round(float(spr_s.quantile(0.90)), 2)
        if spr_s is not None and n
        else None,
        "max_gap": str(diffs.max()) if len(diffs) else None,
        "gaps_gt_3d": gaps_gt_3d,
        "midweek_gaps_gt_1h": gaps_gt_1h_weekday,
        "note": bar_spread_note,
    }


def load_m15_dataset(path: Path, symbol: str) -> M15Dataset:
    """Load a single M15 Parquet/CSV file into contiguous float64/int64 arrays."""
    if not path.is_file():
        raise FileNotFoundError(f"M15 data file not found: {path}")
    if path.suffix.lower() == ".parquet":
        df = pd.read_parquet(path)
    else:
        df = pd.read_csv(path)
    ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "ts"
    df = df.copy()
    df["timestamp_utc"] = pd.to_datetime(df[ts_col], utc=True)
    df = (
        df.sort_values("timestamp_utc")
        .drop_duplicates("timestamp_utc")
        .reset_index(drop=True)
    )

    ts_idx = pd.DatetimeIndex(df["timestamp_utc"])
    ts_ns = ts_idx.as_unit("ns").asi8.astype(np.int64, copy=False)
    o = df["open"].to_numpy(dtype=np.float64, copy=True)
    h = df["high"].to_numpy(dtype=np.float64, copy=True)
    lo = df["low"].to_numpy(dtype=np.float64, copy=True)
    c = df["close"].to_numpy(dtype=np.float64, copy=True)
    tv = (
        pd.to_numeric(df["tick_volume"], errors="coerce")
        .fillna(0.0)
        .to_numpy(dtype=np.float64, copy=True)
        if "tick_volume" in df.columns
        else np.zeros(len(df), dtype=np.float64)
    )
    spr = (
        pd.to_numeric(df["spread"], errors="coerce")
        .fillna(0.0)
        .to_numpy(dtype=np.float64, copy=True)
        if "spread" in df.columns
        else np.zeros(len(df), dtype=np.float64)
    )
    atr14 = compute_wilder_atr(h, lo, c, 14)
    audit = audit_m15_dataframe(
        df,
        symbol=symbol,
        source_path=str(path).replace("\\", "/"),
        bar_spread_note="Zero/missing bar spread floored to FundingPips probe median_pts without double-counting.",
    )
    return M15Dataset(
        symbol=symbol,
        source_path=str(path).replace("\\", "/"),
        ts_ns=ts_ns,
        ts_utc=ts_idx,
        open=o,
        high=h,
        low=lo,
        close=c,
        tick_volume=tv,
        spread_pts=spr,
        atr14=atr14,
        audit=audit,
    )


def compute_rt_costs(
    entry_price: float,
    bar_spread_pts: float,
    spec: StandardSymbolSpec,
    mults: CostMultipliers,
) -> tuple[float, float, float, float]:
    """Return ``(spread_bps, comm_bps, slip_bps, total_cost_price)`` for one RT trade.

    Bid/Ask parity without double-counting:
    - Bar OHLC is Bid.
    - Spread is floored at `probe_median_spread_pts` when historical bar spread is 0.
    - Spread price is charged ONCE per round-trip (Long buys Ask/sells Bid; Short sells Bid/buys Ask).
    - Commission ($5/lot RT Standard non-Swing) is converted dynamically using actual `entry_price`.
    """
    eff_spread_pts = (
        max(float(bar_spread_pts), spec.probe_median_spread_pts) * mults.spread_mult
    )
    spread_price = eff_spread_pts * spec.point
    spread_bps = (spread_price / entry_price) * 10_000.0 if entry_price > 0 else 0.0

    notional_per_lot = spec.contract_size * entry_price
    comm_rt_usd = spec.commission_usd_per_lot_rt * mults.commission_mult
    comm_bps = (
        (comm_rt_usd / notional_per_lot) * 10_000.0 if notional_per_lot > 0 else 0.0
    )
    comm_price = entry_price * (comm_bps / 10_000.0)

    slip_bps = spec.slippage_bps_baseline * mults.slippage_mult
    slip_price = entry_price * (slip_bps / 10_000.0)

    total_cost_price = spread_price + comm_price + slip_price
    return spread_bps, comm_bps, slip_bps, total_cost_price


def ny_hard_flat_utc_ns(
    entry_dt_utc: datetime,
    *,
    ny_cutoff_hhmm: tuple[int, int] = (16, 30),
    shift_minutes: int = 0,
) -> int:
    """Return UTC epoch ns for `16:30 America/New_York` (20:30 UTC EDT / 21:30 UTC EST)."""
    ny_dt = entry_dt_utc.astimezone(NEW_YORK_TZ)
    base_dt = datetime.combine(
        ny_dt.date(), time(ny_cutoff_hhmm[0], ny_cutoff_hhmm[1]), tzinfo=NEW_YORK_TZ
    )
    shifted = base_dt + timedelta(minutes=shift_minutes)
    return int(shifted.astimezone(UTC).timestamp() * 1e9)


def london_time_utc_ns(
    local_date: Any,
    hhmm: tuple[int, int],
    *,
    shift_minutes: int = 0,
) -> int:
    """Return UTC epoch ns for an IANA `Europe/London` wall-clock time (DST-safe)."""
    dt_lon = datetime.combine(local_date, time(hhmm[0], hhmm[1]), tzinfo=LONDON_TZ)
    shifted = dt_lon + timedelta(minutes=shift_minutes)
    return int(shifted.astimezone(UTC).timestamp() * 1e9)


def simulate_intraday_trade(
    *,
    ds: M15Dataset,
    spec: StandardSymbolSpec,
    mults: CostMultipliers,
    strategy_id: str,
    strategy_version: str,
    session_id: str,
    trade_seq: int,
    entry_idx: int,
    direction: str,
    sl_price: float,
    tp_price: float,
    hard_flat_utc_ns: int,
    max_hold_bars: int = 6,
    be_trigger_r: float = 1.0,
    max_cost_to_sl_pct: float = 10.0,
    min_planned_rr: float = 1.20,
    bar_minutes: int = 15,
) -> tuple[TradeRecord | None, int, str | None]:
    """Simulate a single intraday trade with strict causal, pessimistic execution rules.

    Returns ``(trade_record_or_none, last_bar_idx_consumed, reject_reason_or_none)``.
    Rules:
    - Entry at `open[entry_idx]` (open of the bar immediately following the closed signal bar).
    - Intrabar SL-first: if a bar touches both SL and TP (or BE stop), SL wins.
    - BE activates only on a bar **close** reaching `>= +be_trigger_r`, shifting SL for
      *subsequent* bars to `entry +/- total_cost_price` (RT cost-compensated, so hitting BE
      yields ~0.0R net, not magic 0R gross).
    - Gaps beyond an active stop fill at the worse `open[i]`.
    - Time-stop exits at the close of bar `entry_idx + max_hold_bars - 1`.
    - Hard flat exits at `open[i]` when `ts_ns[i] >= hard_flat_utc_ns` (or prior close across gap).
    """
    n = len(ds.close)
    if entry_idx < 0 or entry_idx >= n:
        return None, entry_idx, "OUT_OF_RANGE"
    if ds.ts_ns[entry_idx] >= hard_flat_utc_ns:
        return None, entry_idx, "PAST_HARD_FLAT"

    entry_price = float(ds.open[entry_idx])
    if not (math.isfinite(entry_price) and entry_price > 0.0):
        return None, entry_idx, "INVALID_ENTRY"

    is_long = direction == "LONG"
    risk_px = (entry_price - sl_price) if is_long else (sl_price - entry_price)
    reward_px = (tp_price - entry_price) if is_long else (entry_price - tp_price)
    if not (
        math.isfinite(risk_px)
        and risk_px > 0.0
        and math.isfinite(reward_px)
        and reward_px > 0.0
    ):
        return None, entry_idx, "INVALID_SL_TP"

    planned_rr = reward_px / risk_px
    if planned_rr < min_planned_rr:
        return None, entry_idx, "MIN_RR_REJECT"

    spread_bps, comm_bps, slip_bps, cost_px = compute_rt_costs(
        entry_price, float(ds.spread_pts[entry_idx]), spec, mults
    )
    cost_to_sl_pct = (cost_px / risk_px) * 100.0
    if cost_to_sl_pct > max_cost_to_sl_pct:
        return None, entry_idx, "COST_TO_SL_REJECT"

    active_sl = float(sl_price)
    be_active = False
    mae_r = 0.0
    mfe_r = 0.0
    exit_idx = entry_idx
    exit_price = entry_price
    close_reason = "TIME_STOP"

    last_hold_idx = min(n - 1, entry_idx + max_hold_bars - 1)
    for i in range(entry_idx, last_hold_idx + 1):
        bar_ts_ns = int(ds.ts_ns[i])
        if bar_ts_ns >= hard_flat_utc_ns:
            if i == entry_idx:
                return None, entry_idx, "PAST_HARD_FLAT"
            # Flatten at open of cutoff bar (or prior close if a large session gap occurred).
            prev_ts_ns = int(ds.ts_ns[i - 1])
            gap_sec = (bar_ts_ns - prev_ts_ns) / 1e9
            if gap_sec > bar_minutes * 60 * 3:
                exit_idx = i - 1
                exit_price = float(ds.close[i - 1])
                close_reason = "HARD_FLAT_GAP"
            else:
                exit_idx = i
                exit_price = float(ds.open[i])
                close_reason = "HARD_FLAT"
            break

        bar_o = float(ds.open[i])
        bar_h = float(ds.high[i])
        bar_l = float(ds.low[i])
        bar_c = float(ds.close[i])

        # Track MAE/MFE conservatively on current bar.
        if is_long:
            fav = (bar_h - entry_price) / risk_px
            adv = (bar_l - entry_price) / risk_px
            sl_gap = i > entry_idx and bar_o <= active_sl
            hit_sl = bar_l <= active_sl
            hit_tp = bar_h >= tp_price
        else:
            fav = (entry_price - bar_l) / risk_px
            adv = (entry_price - bar_h) / risk_px
            sl_gap = i > entry_idx and bar_o >= active_sl
            hit_sl = bar_h >= active_sl
            hit_tp = bar_l <= tp_price

        mfe_r = max(mfe_r, fav)
        mae_r = min(mae_r, adv)

        # Pessimistic intrabar ordering: SL checked BEFORE TP on the same bar.
        if sl_gap:
            exit_idx = i
            exit_price = bar_o
            close_reason = "BE" if be_active else "SL"
            break
        if hit_sl:
            exit_idx = i
            exit_price = active_sl
            close_reason = "BE" if be_active else "SL"
            break
        if hit_tp:
            exit_idx = i
            exit_price = tp_price
            close_reason = "TP"
            break

        # Time-stop at bar close of the final allowed hold bar.
        if i == last_hold_idx:
            exit_idx = i
            exit_price = bar_c
            close_reason = "TIME_STOP"
            break

        # BE move strictly evaluated on bar close for *next* bar onward.
        if not be_active and be_trigger_r > 0.0:
            close_r = (
                ((bar_c - entry_price) / risk_px)
                if is_long
                else ((entry_price - bar_c) / risk_px)
            )
            if close_r >= be_trigger_r:
                be_sl = (entry_price + cost_px) if is_long else (entry_price - cost_px)
                if (is_long and be_sl > active_sl) or (
                    (not is_long) and be_sl < active_sl
                ):
                    active_sl = be_sl
                    be_active = True

    gross_px = (exit_price - entry_price) if is_long else (entry_price - exit_price)
    gross_r = gross_px / risk_px
    cost_r = cost_px / risk_px
    net_r = gross_r - cost_r

    entry_dt = datetime.fromtimestamp(int(ds.ts_ns[entry_idx]) / 1e9, tz=UTC)
    if close_reason in ("TIME_STOP", "HARD_FLAT_GAP"):
        exit_dt = datetime.fromtimestamp(
            int(ds.ts_ns[exit_idx]) / 1e9 + bar_minutes * 60.0, tz=UTC
        )
    else:
        exit_dt = datetime.fromtimestamp(int(ds.ts_ns[exit_idx]) / 1e9, tz=UTC)
    hold_minutes = max(bar_minutes, round((exit_dt - entry_dt).total_seconds() / 60.0))

    rec = TradeRecord(
        trade_id=f"{strategy_id}_{spec.symbol}_{trade_seq:05d}",
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        symbol=spec.symbol,
        timeframe="M15",
        direction=direction,
        session_id=session_id,
        entry_ts=entry_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        exit_ts=exit_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        hold_minutes=hold_minutes,
        sl_price=round(sl_price, spec.digits + 1),
        tp_price=round(tp_price, spec.digits + 1),
        sl_pips=round(risk_px / spec.pip_size, 2),
        tp_pips=round(reward_px / spec.pip_size, 2),
        realized_pips=round((gross_px - cost_px) / spec.pip_size, 2),
        planned_rr=round(planned_rr, 4),
        realized_rr=round(net_r, 4),
        spread_bps=round(spread_bps, 4),
        comm_bps=round(comm_bps, 4),
        slippage_bps=round(slip_bps, 4),
        swap_r=0.0,  # Purely intraday-flat: no overnight/weekend hold.
        gross_r=round(gross_r, 5),
        net_r=round(net_r, 5),
        cost_to_sl_pct=round(cost_to_sl_pct, 3),
        mae_r=round(mae_r, 4),
        mfe_r=round(mfe_r, 4),
        close_reason=close_reason,
    )
    return rec, exit_idx, None


def trades_to_dataframe(trades: Sequence[TradeRecord]) -> pd.DataFrame:
    """Convert trades to a DataFrame strictly adhering to UNIFIED_TRADE_COLUMNS."""
    if not trades:
        return pd.DataFrame(columns=list(UNIFIED_TRADE_COLUMNS))
    df = pd.DataFrame([asdict(t) for t in trades])
    return df.loc[:, list(UNIFIED_TRADE_COLUMNS)]


def compute_trade_metrics(
    trades: Sequence[TradeRecord],
    *,
    span_weeks: float | None = None,
) -> dict[str, Any]:
    """Compute core trade statistics including PF, RF, Sharpe-per-trade, and breakdowns."""
    n = len(trades)
    if n == 0:
        return {
            "n_trades": 0,
            "trades_per_week": 0.0,
            "win_rate_pct": 0.0,
            "mean_gross_r": 0.0,
            "mean_net_r": 0.0,
            "avg_win_r": 0.0,
            "avg_loss_r": 0.0,
            "realized_payoff_ratio": 0.0,
            "sum_net_r": 0.0,
            "profit_factor": 0.0,
            "max_dd_r": 0.0,
            "recovery_factor": 0.0,
            "sharpe_trade": 0.0,
            "avg_planned_rr": 0.0,
            "avg_realized_rr": 0.0,
            "avg_hold_minutes": 0.0,
            "avg_sl_pips": 0.0,
            "avg_tp_pips": 0.0,
            "avg_cost_to_sl_pct": 0.0,
            "avg_mae_r": 0.0,
            "avg_mfe_r": 0.0,
            "close_reasons": {},
            "by_direction": {},
            "by_year": {},
        }

    net = np.array([t.net_r for t in trades], dtype=np.float64)
    gross = np.array([t.gross_r for t in trades], dtype=np.float64)
    win_arr = net[net > 0.0]
    loss_arr = net[net < 0.0]
    wins = float(np.sum(win_arr))
    losses = float(abs(np.sum(loss_arr)))
    avg_win_r = float(np.mean(win_arr)) if len(win_arr) else 0.0
    avg_loss_r = float(np.mean(loss_arr)) if len(loss_arr) else 0.0
    realized_payoff_ratio = (
        (avg_win_r / abs(avg_loss_r)) if abs(avg_loss_r) > 1e-12 else 0.0
    )
    pf = (wins / losses) if losses > 0.0 else (99.0 if wins > 0.0 else 0.0)

    eq = np.cumsum(net)
    peak = np.maximum.accumulate(np.insert(eq, 0, 0.0))[1:]
    dd = peak - eq
    max_dd_r = float(np.max(dd)) if len(dd) else 0.0
    sum_net_r = float(np.sum(net))
    rf = (sum_net_r / max_dd_r) if max_dd_r > 0.0 else 0.0
    std = float(np.std(net, ddof=1)) if n > 1 else 0.0
    sharpe_tr = (float(np.mean(net)) / std) if std > 1e-12 else 0.0

    if span_weeks is None:
        t0 = datetime.fromisoformat(trades[0].entry_ts)
        t1 = datetime.fromisoformat(trades[-1].exit_ts)
        span_weeks = max((t1 - t0).total_seconds() / (7.0 * 86400.0), 1.0)

    reasons: dict[str, int] = {}
    by_dir_lists: dict[str, list[float]] = {}
    by_yr_lists: dict[str, list[float]] = {}
    for t in trades:
        reasons[t.close_reason] = reasons.get(t.close_reason, 0) + 1
        by_dir_lists.setdefault(t.direction, []).append(t.net_r)
        yr = t.entry_ts[:4]
        by_yr_lists.setdefault(yr, []).append(t.net_r)

    def _mini(vals: list[float]) -> dict[str, Any]:
        arr = np.array(vals, dtype=np.float64)
        w = float(np.sum(arr[arr > 0.0]))
        ls = float(abs(np.sum(arr[arr < 0.0])))
        return {
            "n": len(vals),
            "mean_r": round(float(np.mean(arr)), 4),
            "sum_r": round(float(np.sum(arr)), 3),
            "wr_pct": round(100.0 * float(np.sum(arr > 0.0)) / len(vals), 2),
            "pf": round(w / ls, 3) if ls > 0.0 else (None if w > 0.0 else 0.0),
        }

    return {
        "n_trades": n,
        "trades_per_week": round(n / max(span_weeks, 1e-6), 2),
        "win_rate_pct": round(100.0 * float(np.sum(net > 0.0)) / n, 2),
        "mean_gross_r": round(float(np.mean(gross)), 4),
        "mean_net_r": round(float(np.mean(net)), 4),
        "avg_win_r": round(avg_win_r, 4),
        "avg_loss_r": round(avg_loss_r, 4),
        "realized_payoff_ratio": round(realized_payoff_ratio, 3),
        "sum_net_r": round(sum_net_r, 3),
        "profit_factor": round(pf, 3),
        "max_dd_r": round(max_dd_r, 3),
        "recovery_factor": round(rf, 3),
        "sharpe_trade": round(sharpe_tr, 4),
        "avg_planned_rr": round(float(np.mean([t.planned_rr for t in trades])), 3),
        "avg_realized_rr": round(float(np.mean([t.realized_rr for t in trades])), 3),
        "avg_hold_minutes": round(float(np.mean([t.hold_minutes for t in trades])), 1),
        "avg_sl_pips": round(float(np.mean([t.sl_pips for t in trades])), 2),
        "avg_tp_pips": round(float(np.mean([t.tp_pips for t in trades])), 2),
        "avg_cost_to_sl_pct": round(
            float(np.mean([t.cost_to_sl_pct for t in trades])), 2
        ),
        "avg_mae_r": round(float(np.mean([t.mae_r for t in trades])), 3),
        "avg_mfe_r": round(float(np.mean([t.mfe_r for t in trades])), 3),
        "close_reasons": reasons,
        "by_direction": {k: _mini(v) for k, v in sorted(by_dir_lists.items())},
        "by_year": {k: _mini(v) for k, v in sorted(by_yr_lists.items())},
    }


def _add_months(dt: datetime, months: int) -> datetime:
    yr = dt.year + (dt.month - 1 + months) // 12
    mo = (dt.month - 1 + months) % 12 + 1
    day = min(dt.day, 28)
    return datetime(yr, mo, day, dt.hour, dt.minute, dt.second, tzinfo=UTC)


def run_walk_forward(
    trades: Sequence[TradeRecord],
    *,
    data_start_utc: datetime,
    data_end_utc: datetime,
    is_months: int = 36,
    oos_months: int = 6,
    step_months: int = 6,
    max_hold_minutes: int = 90,
    anchored: bool = False,
) -> dict[str, Any]:
    """Evaluate fixed-rule trades across Rolling or Anchored WFA windows with strict embargo.

    Embargo = `max(2 * max_hold_minutes, 1440 minutes [1 trading day])`.
    WFE_E and WFE_Sharpe are reported ONLY when the IS denominator is positive and stable
    (`is_mean_r > 0.01` and `is_sharpe > 0.10`), otherwise ``None`` with explicit reason.
    """
    embargo = timedelta(minutes=max(2 * max_hold_minutes, 24 * 60))
    parsed = [
        (
            t,
            datetime.fromisoformat(t.entry_ts),
            datetime.fromisoformat(t.exit_ts),
        )
        for t in trades
    ]

    folds: list[dict[str, Any]] = []
    oos_all: list[TradeRecord] = []
    cursor_is_start = data_start_utc
    fold_idx = 0
    while True:
        is_start = data_start_utc if anchored else cursor_is_start
        is_end = _add_months(cursor_is_start, is_months)
        oos_start = is_end
        oos_end = _add_months(oos_start, oos_months)
        if oos_start >= data_end_utc:
            break
        actual_oos_end = min(oos_end, data_end_utc)
        # Skip tiny trailing fold (< 2 months) so fold diagnostics aren't noisy.
        if (actual_oos_end - oos_start).days < 60:
            break

        is_cutoff = is_end - embargo
        is_tr = [t for t, en, ex in parsed if is_start <= en and ex <= is_cutoff]
        oos_tr = [t for t, en, _ in parsed if oos_start <= en < actual_oos_end]
        oos_all.extend(oos_tr)

        is_m = compute_trade_metrics(
            is_tr,
            span_weeks=max((is_cutoff - is_start).total_seconds() / (7 * 86400), 1.0),
        )
        oos_m = compute_trade_metrics(
            oos_tr,
            span_weeks=max(
                (actual_oos_end - oos_start).total_seconds() / (7 * 86400), 1.0
            ),
        )

        wfe_e: float | None = None
        wfe_sh: float | None = None
        wfe_reason = "OK"
        # Require meaningful IS sample and non-marginal denominator to avoid noisy ratio explosions.
        if is_m["n_trades"] < 30 or is_m["mean_net_r"] < 0.05:
            wfe_reason = "IS_DENOMINATOR_UNSTABLE_OR_LOW_N"
        else:
            wfe_e = round(oos_m["mean_net_r"] / is_m["mean_net_r"], 3)
        if is_m["n_trades"] >= 30 and is_m["sharpe_trade"] >= 0.15:
            wfe_sh = round(oos_m["sharpe_trade"] / is_m["sharpe_trade"], 3)

        folds.append(
            {
                "fold": fold_idx + 1,
                "is_start": is_start.strftime("%Y-%m-%d"),
                "is_end_embargoed": is_cutoff.strftime("%Y-%m-%d"),
                "oos_start": oos_start.strftime("%Y-%m-%d"),
                "oos_end": actual_oos_end.strftime("%Y-%m-%d"),
                "is_n": is_m["n_trades"],
                "is_mean_r": is_m["mean_net_r"],
                "is_pf": is_m["profit_factor"],
                "oos_n": oos_m["n_trades"],
                "oos_mean_r": oos_m["mean_net_r"],
                "oos_sum_r": oos_m["sum_net_r"],
                "oos_pf": oos_m["profit_factor"],
                "oos_wr_pct": oos_m["win_rate_pct"],
                "oos_n_ge_30": oos_m["n_trades"] >= 30,
                "wfe_expectancy": wfe_e,
                "wfe_sharpe": wfe_sh,
                "wfe_note": wfe_reason,
            }
        )
        fold_idx += 1
        cursor_is_start = _add_months(cursor_is_start, step_months)

    # Deduplicate overlapping OOS trades (none expected for non-overlapping step==oos_months).
    seen_ids: set[str] = set()
    uniq_oos: list[TradeRecord] = []
    for t in oos_all:
        if t.trade_id not in seen_ids:
            seen_ids.add(t.trade_id)
            uniq_oos.append(t)

    total_oos_days = (
        sum(
            (
                datetime.fromisoformat(f["oos_end"] + "T00:00:00+00:00")
                - datetime.fromisoformat(f["oos_start"] + "T00:00:00+00:00")
            ).days
            for f in folds
        )
        if folds
        else 1
    )
    agg_oos = compute_trade_metrics(uniq_oos, span_weeks=max(total_oos_days / 7.0, 1.0))

    # Aggregate WFE across folds with valid denominators.
    valid_wfe_e = [
        f["wfe_expectancy"] for f in folds if f["wfe_expectancy"] is not None
    ]
    valid_wfe_s = [f["wfe_sharpe"] for f in folds if f["wfe_sharpe"] is not None]
    positive_folds = sum(1 for f in folds if f["oos_mean_r"] > 0.0)

    return {
        "mode": "ANCHORED" if anchored else "ROLLING",
        "is_months": is_months,
        "oos_months": oos_months,
        "step_months": step_months,
        "embargo_minutes": int(embargo.total_seconds() / 60),
        "n_folds": len(folds),
        "positive_folds": positive_folds,
        "oos_trades_total": agg_oos["n_trades"],
        "oos_ge_200_trades": agg_oos["n_trades"] >= 200,
        "wfe_expectancy_median": round(float(np.median(valid_wfe_e)), 3)
        if valid_wfe_e
        else None,
        "wfe_sharpe_median": round(float(np.median(valid_wfe_s)), 3)
        if valid_wfe_s
        else None,
        "oos_metrics": agg_oos,
        "folds": folds,
        "oos_trades": uniq_oos,
    }


def _filter_oos_window(
    trades: Sequence[TradeRecord],
    oos_start_iso: str | None,
    oos_end_iso: str | None = None,
) -> list[TradeRecord]:
    out: list[TradeRecord] = []
    for t in trades:
        if oos_start_iso is not None and t.entry_ts < oos_start_iso:
            continue
        if oos_end_iso is not None and t.entry_ts >= oos_end_iso:
            continue
        out.append(t)
    return out


def _reprice_fixed_trade_set(
    base_trades: Sequence[TradeRecord],
    mults: CostMultipliers,
) -> list[TradeRecord]:
    """Re-price an exact 1x trade set under scaled RT costs without re-filtering (no selection bias)."""
    out: list[TradeRecord] = []
    for t in base_trades:
        base_rt_bps = t.spread_bps + t.comm_bps + t.slippage_bps
        new_sp = t.spread_bps * mults.spread_mult
        new_cm = t.comm_bps * mults.commission_mult
        new_sl = t.slippage_bps * mults.slippage_mult
        new_rt_bps = new_sp + new_cm + new_sl
        scale = (new_rt_bps / base_rt_bps) if base_rt_bps > 0.0 else 1.0
        new_cost_to_sl_pct = t.cost_to_sl_pct * scale
        new_cost_r = new_cost_to_sl_pct / 100.0
        # BE exits shift stop by cost compensation if armed at new cost; conservative check keeps gross_r fixed.
        new_net_r = t.gross_r - new_cost_r
        out.append(
            TradeRecord(
                trade_id=t.trade_id,
                strategy_id=t.strategy_id,
                strategy_version=t.strategy_version,
                symbol=t.symbol,
                timeframe=t.timeframe,
                direction=t.direction,
                session_id=t.session_id,
                entry_ts=t.entry_ts,
                exit_ts=t.exit_ts,
                hold_minutes=t.hold_minutes,
                sl_price=t.sl_price,
                tp_price=t.tp_price,
                sl_pips=t.sl_pips,
                tp_pips=t.tp_pips,
                realized_pips=t.realized_pips,
                planned_rr=t.planned_rr,
                realized_rr=round(new_net_r, 4),
                spread_bps=round(new_sp, 4),
                comm_bps=round(new_cm, 4),
                slippage_bps=round(new_sl, 4),
                swap_r=t.swap_r,
                gross_r=t.gross_r,
                net_r=round(new_net_r, 5),
                cost_to_sl_pct=round(new_cost_to_sl_pct, 3),
                mae_r=t.mae_r,
                mfe_r=t.mfe_r,
                close_reason=t.close_reason,
            )
        )
    return out


def evaluate_cost_sensitivity(
    run_fn: Callable[[CostMultipliers], SimResult],
    *,
    base_oos_trades: Sequence[TradeRecord] | None = None,
    oos_start_iso: str | None = None,
    oos_end_iso: str | None = None,
) -> dict[str, Any]:
    """Run spread/slippage/commission stress matrix reporting BOTH fixed-set (primary) and re-filtered."""
    scenarios: tuple[tuple[str, CostMultipliers], ...] = (
        ("base_1x", CostMultipliers(1.0, 1.0, 1.0)),
        ("spread_1_5x", CostMultipliers(1.5, 1.0, 1.0)),
        ("spread_2_0x", CostMultipliers(2.0, 1.0, 1.0)),
        ("slippage_1_5x", CostMultipliers(1.0, 1.5, 1.0)),
        ("slippage_2_0x", CostMultipliers(1.0, 2.0, 1.0)),
        ("comm_plus_20pct", CostMultipliers(1.0, 1.0, 1.2)),
        ("combined_1_5x", CostMultipliers(1.5, 1.5, 1.2)),
        ("combined_2_0x", CostMultipliers(2.0, 2.0, 1.2)),
    )
    if base_oos_trades is None:
        base_res = run_fn(CostMultipliers(1.0, 1.0, 1.0))
        fixed_base = _filter_oos_window(base_res.trades, oos_start_iso, oos_end_iso)
    else:
        fixed_base = list(base_oos_trades)

    out: dict[str, Any] = {}
    for label, mults in scenarios:
        # Primary: fixed 1x trade set repriced (NO selection-bias re-filtering!).
        fixed_trs = _reprice_fixed_trade_set(fixed_base, mults)
        mf = compute_trade_metrics(fixed_trs)
        exceed_10 = sum(1 for t in fixed_trs if t.cost_to_sl_pct > 10.0)

        # Secondary: policy re-filtered simulation (shows live rejection impact under wider costs).
        res = run_fn(mults)
        refilt_trs = _filter_oos_window(res.trades, oos_start_iso, oos_end_iso)
        mr = compute_trade_metrics(refilt_trs)
        out[label] = {
            "n_trades": mf["n_trades"],
            "mean_net_r": mf["mean_net_r"],
            "sum_net_r": mf["sum_net_r"],
            "pf": mf["profit_factor"],
            "avg_cost_to_sl_pct": mf["avg_cost_to_sl_pct"],
            "fixed_exceed_10pct_count": exceed_10,
            "refiltered_n_trades": mr["n_trades"],
            "refiltered_mean_net_r": mr["mean_net_r"],
            "refiltered_pf": mr["profit_factor"],
            "rejected_cost_to_sl": res.diagnostics.get("COST_TO_SL_REJECT", 0),
        }
    return out


def compute_legacy_portfolio_correlation(
    trades_by_series: dict[str, Sequence[TradeRecord]],
    *,
    root: Path = ROOT,
) -> dict[str, Any]:
    """Compute daily return Pearson correlation & downside-day correlation vs XAU H4 / NDX100 H1."""
    legacy_paths = {
        "XAUUSD_H4": root / "data" / "historical" / "xauusdm_2015_2026_h4.parquet",
        "NDX100_H1": root / "data" / "historical" / "ustecm_2016_2026_h1.parquet",
    }
    legacy_daily: dict[str, pd.Series] = {}
    for name, path in legacy_paths.items():
        if not path.is_file():
            continue
        df = pd.read_parquet(path, columns=["timestamp_utc", "close"])
        ts = pd.to_datetime(df["timestamp_utc"], utc=True)
        ser = pd.Series(df["close"].to_numpy(dtype=np.float64), index=ts).sort_index()
        daily_close = ser.resample("1D").last().dropna()
        ret = daily_close.pct_change().dropna()
        ret.index = ret.index.normalize()
        legacy_daily[name] = ret

    out: dict[str, Any] = {}
    for s_name, trs in trades_by_series.items():
        if not trs:
            out[s_name] = {"status": "NO_TRADES"}
            continue
        day_r: dict[str, float] = {}
        for t in trs:
            dk = t.exit_ts[:10]
            day_r[dk] = day_r.get(dk, 0.0) + float(t.net_r)
        strat_s = pd.Series(
            list(day_r.values()),
            index=pd.to_datetime(list(day_r.keys()), utc=True),
        ).sort_index()
        entry_res: dict[str, Any] = {}
        for l_name, l_ret in legacy_daily.items():
            joined = pd.concat(
                [strat_s.rename("strat"), l_ret.rename("legacy")], axis=1, join="inner"
            )
            if len(joined) < 30:
                entry_res[l_name] = {
                    "status": "INSUFFICIENT_OVERLAP",
                    "n_days": len(joined),
                }
                continue
            corr_all = float(joined["strat"].corr(joined["legacy"]))
            down = joined[joined["legacy"] < 0.0]
            corr_down = (
                float(down["strat"].corr(down["legacy"])) if len(down) >= 20 else None
            )
            entry_res[l_name] = {
                "n_days": len(joined),
                "window": f"{joined.index.min().strftime('%Y-%m-%d')}..{joined.index.max().strftime('%Y-%m-%d')}",
                "daily_corr": round(corr_all, 4) if math.isfinite(corr_all) else None,
                "downside_days_n": len(down),
                "downside_corr": round(corr_down, 4)
                if (corr_down is not None and math.isfinite(corr_down))
                else None,
                "below_0_30": bool(math.isfinite(corr_all) and abs(corr_all) < 0.30),
            }
        out[s_name] = entry_res
    return out


def _build_daily_r_series(
    trades: Sequence[TradeRecord],
    start_date: Any,
    end_date: Any,
) -> np.ndarray:
    """Build weekday trading-day net-R series (Monday-Friday) preserving zero-trade days."""
    all_days = pd.bdate_range(start=start_date, end=end_date)
    if len(all_days) == 0:
        return np.zeros(0, dtype=np.float64)
    day_to_idx = {d.strftime("%Y-%m-%d"): i for i, d in enumerate(all_days)}
    arr = np.zeros(len(all_days), dtype=np.float64)
    for t in trades:
        idx = day_to_idx.get(t.exit_ts[:10])
        if idx is not None:
            arr[idx] += float(t.net_r)
    return arr


def run_fundingpips_2step_mc(
    trades: Sequence[TradeRecord],
    *,
    data_start_utc: datetime,
    data_end_utc: datetime,
    risk_levels_pct: Sequence[float] = (0.10, 0.20, 0.30),
    daily_loss_caps_pct: Sequence[float] = (3.0, 5.0),
    static_max_loss_pct: float = 10.0,
    phase1_target_pct: float = 8.0,
    phase2_target_pct: float = 5.0,
    block_days: int = 5,
    n_paths: int = 5000,
    max_sim_days: int = 756,  # ~3 trading years (36 months)
    seed: int = 42,
    initial_balance_usd: float = 50_000.0,
) -> dict[str, Any]:
    """Vectorized daily/weekly block bootstrap Monte Carlo for FundingPips 2-Step Standard.

    Rules modeled honestly:
    - Phase 1 target `+8%` -> HARD reset balance/equity/peak to `initial_balance_usd` -> Phase 2 target `+5%`.
    - Static Max Loss `10%` floor (`initial_balance * (1 - 0.10)`).
    - Daily Loss `3%` (`$288` account tier) & `5%` (`$349` account tier) using
      `max(opening_balance, opening_equity)` (note: historical M15 bootstrap uses trade-close
      daily equity, flagged `UNAVAILABLE_TRADE_CLOSE_ONLY`).
    - Median & p90 time-to-pass (months) computed **strictly from passing paths only**.
    """
    daily_r = _build_daily_r_series(trades, data_start_utc.date(), data_end_utc.date())
    n_hist = len(daily_r)
    if n_hist < block_days or not trades:
        return {
            "status": "INSUFFICIENT_DATA",
            "n_trades": len(trades),
            "n_hist_days": n_hist,
        }

    rng = np.random.default_rng(seed)
    n_blocks = math.ceil(max_sim_days / block_days)
    max_start = n_hist - block_days + 1

    # Chunked to stay well under 8 GB RAM even if n_paths grows large.
    chunk_size = 1000
    results: dict[str, Any] = {}

    for risk_pct in risk_levels_pct:
        risk_key = f"risk_{risk_pct:.2f}pct"
        risk_frac = risk_pct / 100.0
        max_dd_all = np.empty(n_paths, dtype=np.float64)
        p99_daily_source = np.empty(n_paths, dtype=np.float64)

        cap_stats: dict[str, dict[str, Any]] = {}
        for dcap in daily_loss_caps_pct:
            ck = f"daily_{int(dcap)}pct"
            fee_usd = 288 if int(dcap) == 3 else (349 if int(dcap) == 5 else None)
            pass_p1 = np.zeros(n_paths, dtype=bool)
            pass_p2 = np.zeros(n_paths, dtype=bool)
            breach_static = np.zeros(n_paths, dtype=bool)
            breach_daily = np.zeros(n_paths, dtype=bool)
            pass_day_p2 = np.full(n_paths, -1, dtype=np.int32)
            cap_stats[ck] = {
                "daily_loss_cap_pct": dcap,
                "reference_fee_50k_usd": fee_usd,
                "pass_p1": pass_p1,
                "pass_p2": pass_p2,
                "breach_static": breach_static,
                "breach_daily": breach_daily,
                "pass_day_p2": pass_day_p2,
            }

        for offset in range(0, n_paths, chunk_size):
            m = min(chunk_size, n_paths - offset)
            starts = rng.integers(0, max_start, size=(m, n_blocks))
            # Gather (m, n_blocks * block_days) then slice to max_sim_days.
            idx = starts[:, :, None] + np.arange(block_days)[None, None, :]
            sampled_r = daily_r[idx.reshape(m, -1)[:, :max_sim_days]]
            # Daily return fraction (fixed risk fraction of initial balance per FundingPips static sizing).
            daily_ret = sampled_r * risk_frac

            # Track unconstrained max DD / daily loss for risk telemetry over a 1-year horizon (252 trading days).
            eq_1y = np.cumsum(daily_ret[:, :252], axis=1) + 1.0
            peaks_1y = np.maximum.accumulate(
                np.hstack([np.ones((m, 1)), eq_1y]), axis=1
            )[:, 1:]
            dd_1y = ((peaks_1y - eq_1y) / peaks_1y) * 100.0
            max_dd_all[offset : offset + m] = np.max(dd_1y, axis=1)
            worst_d_loss = np.max(np.maximum(0.0, -daily_ret[:, :252]) * 100.0, axis=1)
            p99_daily_source[offset : offset + m] = worst_d_loss

            for dcap in daily_loss_caps_pct:
                ck = f"daily_{int(dcap)}pct"
                cs = cap_stats[ck]
                # Exact 2-Step sequential simulation with baseline reset after Phase 1 pass.
                bal = np.full(m, initial_balance_usd, dtype=np.float64)
                open_eq = np.full(m, initial_balance_usd, dtype=np.float64)
                phase = np.ones(
                    m, dtype=np.int8
                )  # 1=P1, 2=P2, 3=PASS, -1=FAIL_STATIC, -2=FAIL_DAILY
                p1_done = np.zeros(m, dtype=bool)
                p2_day = np.full(m, -1, dtype=np.int32)
                static_floor = initial_balance_usd * (1.0 - static_max_loss_pct / 100.0)
                p1_goal = initial_balance_usd * (1.0 + phase1_target_pct / 100.0)
                p2_goal = initial_balance_usd * (1.0 + phase2_target_pct / 100.0)

                for d_i in range(max_sim_days):
                    active = (phase == 1) | (phase == 2)
                    if not np.any(active):
                        break
                    daily_base = np.maximum(bal, open_eq)
                    # Static risk sizing anchored to phase initial balance (standard prop risk practice).
                    pnl_usd = initial_balance_usd * daily_ret[:, d_i]
                    new_bal = np.where(active, bal + pnl_usd, bal)
                    day_loss_usd = np.maximum(0.0, daily_base - new_bal)
                    daily_limit_usd = daily_base * (dcap / 100.0)

                    hit_static = active & (new_bal <= static_floor)
                    hit_daily = (
                        active & (~hit_static) & (day_loss_usd >= daily_limit_usd)
                    )
                    phase = np.where(hit_static, -1, phase)
                    phase = np.where(hit_daily, -2, phase)
                    bal = new_bal

                    hit_p1 = (phase == 1) & (bal >= p1_goal)
                    if np.any(hit_p1):
                        p1_done = p1_done | hit_p1
                        phase = np.where(hit_p1, 2, phase)
                        # HARD RESET baseline for Phase 2!
                        bal = np.where(hit_p1, initial_balance_usd, bal)
                        open_eq = np.where(hit_p1, initial_balance_usd, open_eq)

                    hit_p2 = (phase == 2) & (bal >= p2_goal) & (~hit_p1)
                    if np.any(hit_p2):
                        phase = np.where(hit_p2, 3, phase)
                        p2_day = np.where(hit_p2, d_i + 1, p2_day)

                    # Intraday-flat strategy: closing equity == closing balance at NY 17:00 rollover.
                    open_eq = bal

                cs["pass_p1"][offset : offset + m] = p1_done
                cs["pass_p2"][offset : offset + m] = phase == 3
                cs["breach_static"][offset : offset + m] = phase == -1
                cs["breach_daily"][offset : offset + m] = phase == -2
                cs["pass_day_p2"][offset : offset + m] = p2_day

        caps_out: dict[str, Any] = {}
        for ck, cs in cap_stats.items():
            pass_days = cs["pass_day_p2"][cs["pass_p2"]]
            # Convert trading days (21/month) strictly from PASSING paths only!
            pass_months = pass_days.astype(np.float64) / 21.0
            caps_out[ck] = {
                "daily_loss_cap_pct": cs["daily_loss_cap_pct"],
                "reference_fee_50k_usd": cs["reference_fee_50k_usd"],
                "p_breach_static_10pct": round(
                    100.0 * float(np.mean(cs["breach_static"])), 2
                ),
                "p_breach_daily_pct": round(
                    100.0 * float(np.mean(cs["breach_daily"])), 2
                ),
                "p_pass_p1_pct": round(100.0 * float(np.mean(cs["pass_p1"])), 2),
                "p_pass_p1_p2_pct": round(100.0 * float(np.mean(cs["pass_p2"])), 2),
                "p_pass_le_3m_pct": round(
                    100.0 * float(np.mean((cs["pass_p2"]) & (cs["pass_day_p2"] <= 63))),
                    2,
                ),
                "p_pass_le_12m_pct": round(
                    100.0
                    * float(np.mean((cs["pass_p2"]) & (cs["pass_day_p2"] <= 252))),
                    2,
                ),
                "p_pass_le_24m_pct": round(
                    100.0
                    * float(np.mean((cs["pass_p2"]) & (cs["pass_day_p2"] <= 504))),
                    2,
                ),
                "median_time_to_pass_months_passers_only": round(
                    float(np.median(pass_months)), 2
                )
                if len(pass_months)
                else None,
                "p90_time_to_pass_months_passers_only": round(
                    float(np.percentile(pass_months, 90)), 2
                )
                if len(pass_months)
                else None,
                "passers_count": len(pass_months),
            }

        results[risk_key] = {
            "risk_per_trade_pct": risk_pct,
            "dd_1y_p50_pct": round(float(np.percentile(max_dd_all, 50)), 2),
            "dd_1y_p95_pct": round(float(np.percentile(max_dd_all, 95)), 2),
            "dd_1y_p99_pct": round(float(np.percentile(max_dd_all, 99)), 2),
            "p99_daily_loss_1y_pct": round(
                float(np.percentile(p99_daily_source, 99)), 2
            ),
            "caps": caps_out,
        }

    return {
        "status": "OK",
        "method": "DAILY_BLOCK_BOOTSTRAP_VECTORIZED_NUMPY",
        "intraday_floating_status": "UNAVAILABLE_TRADE_CLOSE_ONLY",
        "basis_formula": "max(opening_balance, opening_equity)",
        "block_days": block_days,
        "n_paths": n_paths,
        "max_sim_days": max_sim_days,
        "seed": seed,
        "n_hist_days": n_hist,
        "by_risk": results,
    }


def determine_honest_verdict(
    *,
    oos_metrics: dict[str, Any],
    plateau_pass: bool,
    cost_1_5x_positive: bool,
    wfa_positive_folds: int,
    wfa_total_folds: int,
    mc_p95_dd_020: float | None,
    mc_pass_p1p2_020: float | None,
) -> tuple[str, list[str]]:
    """Return unvarnished ``(GO | WARNING | NO_GO, reasons)`` verdict."""
    reasons: list[str] = []
    n_oos = int(oos_metrics.get("n_trades") or 0)
    mean_r = float(oos_metrics.get("mean_net_r") or 0.0)
    pf = float(oos_metrics.get("profit_factor") or 0.0)

    if n_oos < 30:
        reasons.append(f"LOW_OOS_SAMPLE({n_oos})")
    if mean_r <= 0.0:
        reasons.append(f"NEGATIVE_OR_ZERO_OOS_EXPECTANCY({mean_r:+.4f}R)")
    if pf <= 1.0:
        reasons.append(f"OOS_PF_LE_1({pf:.3f})")
    if not cost_1_5x_positive:
        reasons.append("NEGATIVE_AT_1_5X_COSTS")
    if not plateau_pass:
        reasons.append("PLATEAU_CHECK_FAILED")
    if wfa_total_folds > 0 and wfa_positive_folds < math.ceil(wfa_total_folds * 0.6):
        reasons.append(f"WEAK_FOLD_STABILITY({wfa_positive_folds}/{wfa_total_folds})")
    if mc_p95_dd_020 is not None and mc_p95_dd_020 >= 6.0:
        reasons.append(f"MC_P95_DD_GE_6({mc_p95_dd_020:.2f}%)")

    if (
        n_oos >= 200
        and mean_r > 0.0
        and pf > 1.15
        and cost_1_5x_positive
        and plateau_pass
        and wfa_total_folds >= 2
        and wfa_positive_folds >= math.ceil(wfa_total_folds * 0.7)
        and (mc_p95_dd_020 is None or mc_p95_dd_020 < 6.0)
    ):
        return "GO", reasons
    if mean_r > 0.0 and pf > 1.05 and cost_1_5x_positive:
        return "WARNING", reasons
    return "NO_GO", reasons


def build_lab_report_payload(
    *,
    strategy_id: str,
    symbol: str,
    verdict: str,
    oos_metrics: dict[str, Any],
    wfa_primary: dict[str, Any],
    mc_block: dict[str, Any],
    cost_sensitivity: dict[str, Any],
    honesty_flags: list[str],
    meta: dict[str, Any],
    extra: dict[str, Any],
) -> dict[str, Any]:
    """Build normalized payload compatible with `lab_history.record_and_rebuild_lab`."""
    r020 = (mc_block.get("by_risk") or {}).get("risk_0.20pct") or {}
    c5 = (r020.get("caps") or {}).get("daily_5pct") or {}
    sleeve_blk = {
        symbol: {
            "symbol": symbol,
            "rt_bps": extra.get("avg_rt_cost_bps"),
            "n_trades": oos_metrics.get("n_trades"),
            "mean_net_1x_r": oos_metrics.get("mean_net_r"),
            "sum_net_1x_r": oos_metrics.get("sum_net_r"),
            "mean_swap_r": 0.0,
            "pf_1x": oos_metrics.get("profit_factor"),
            "win_rate_pct": oos_metrics.get("win_rate_pct"),
        }
    }
    portfolio_blk = {
        "total_trades": oos_metrics.get("n_trades"),
        "trades_per_week": oos_metrics.get("trades_per_week"),
        "win_rate_pct": oos_metrics.get("win_rate_pct"),
        "planned_rr": oos_metrics.get("avg_planned_rr"),
        "realized_rr": oos_metrics.get("realized_payoff_ratio"),
        "avg_win_r": oos_metrics.get("avg_win_r"),
        "avg_loss_r": oos_metrics.get("avg_loss_r"),
        "realized_payoff_ratio": oos_metrics.get("realized_payoff_ratio"),
        "mean_net_r": oos_metrics.get("mean_net_r"),
        "hold_minutes": oos_metrics.get("avg_hold_minutes"),
        "avg_sl_pips": oos_metrics.get("avg_sl_pips"),
        "avg_tp_pips": oos_metrics.get("avg_tp_pips"),
        "cost_to_sl_pct": oos_metrics.get("avg_cost_to_sl_pct"),
        "mean_r": oos_metrics.get("mean_net_r"),
        "profit_factor": oos_metrics.get("profit_factor"),
        "recovery_factor": oos_metrics.get("recovery_factor"),
        "max_dd_r": oos_metrics.get("max_dd_r"),
        "mc_p95_max_dd_pct": r020.get("dd_1y_p95_pct"),
        "mc_p99_daily_loss_pct": r020.get("p99_daily_loss_1y_pct"),
        "mc_p_pass_p1_p2_pct": c5.get("p_pass_p1_p2_pct"),
        "wfe_expectancy_median": wfa_primary.get("wfe_expectancy_median"),
        "wfe_sharpe_median": wfa_primary.get("wfe_sharpe_median"),
    }
    return {
        "meta": meta,
        "verdict": verdict,
        "honesty_flags": honesty_flags,
        "metrics": {
            "primary_profile": "fundingpips_standard_0.20pct",
            "portfolio": portfolio_blk,
            "sleeves": sleeve_blk,
            "profiles": {},
            "series": None,
        },
        "oos_metrics": oos_metrics,
        "wfa_primary": {k: v for k, v in wfa_primary.items() if k != "oos_trades"},
        "mc_fundingpips_2step": mc_block,
        "cost_sensitivity": cost_sensitivity,
        "extra": extra,
    }


def json_dump_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False),
        encoding="utf-8",
    )
    tmp.replace(path)
