# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false, reportAttributeAccessIssue=false, reportCallIssue=false, reportReturnType=false
"""Full falsification suite for top-3 EDA candidates + XAUUSD H4 gap-fill anchor.

100% offline, zero-dummy, zero production mutations, RAM-friendly (<8 GB).
Stages:
  1. XAUUSD H4 anchor audit: before vs after gap-adjusted SL fill (Swing $10/lot + swap).
  2. Full 5-gate falsification of:
     - Candidate 1: USDJPY H1 SESSION_MOMENTUM (intraday-flat, 0 swap, $10 vs $5/lot)
     - Candidate 2: USDJPY H4 VOL_COMP_EXP (time-stop 4b, honest swap 3x Wed, $10 vs $5/lot)
     - Candidate 3: NDX100 H1 VOL_COMP_EXP (time-stop 8b, $0 comm, 100pts vs 160pts spread)
  3. Portfolio combination & 5,000-path Block Bootstrap Monte Carlo (seed=42)
     on $50,000 FundingPips 2-Step rules (trade-close-only; honest caveat).

Artifacts written to `data/research_falsify_eda_top3/` (uncommitted).
"""

from __future__ import annotations

import csv
import json
import math
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yaml

from engine.analysis_engine.python.indicators import calculate_atr
from engine.shared.cost_model import (
    InstrumentCostModel,
    IntradayFlatSchedule,
    compute_symmetrical_cost_r,
    count_business_rollovers,
    is_at_or_after_intraday_flat_open,
    is_intraday_flat_bar_close,
)
from scripts.calibrate_xau_btc import EPOCH_2020, precompute_bars
from scripts.research_audit_xauusd_h4 import (
    BAR_SECONDS_H4,
    _load_fp_xauusd_model,
    simulate_xauusd_h4_detailed,
)
from scripts.research_eda_h1_h4_sweep import EPOCH_2024, load_ohlc_df
from scripts.walkforward_long_horizon import RATES_CSV, _load_rate_regime_series

ROOT = Path(__file__).resolve().parents[1]
NY_TZ = ZoneInfo("America/New_York")
LDN_TZ = ZoneInfo("Europe/London")

DEFAULT_FP_YAML = ROOT / "config" / "cost_models_fundingpips_50k.yaml"
DEFAULT_EXNESS_YAML = ROOT / "config" / "cost_models.yaml"
DEFAULT_FP_PROBE_JSON = ROOT / "data" / "fundingpips_specs_probe_report.json"
DEFAULT_OUT_DIR = ROOT / "data" / "research_falsify_eda_top3"

INITIAL_EQUITY_USD = 50_000.0
FP_P1_TARGET_PCT = 0.08
FP_P2_TARGET_PCT = 0.05
FP_DAILY_LOSS_PCT = 0.05
FP_MAX_TOTAL_LOSS_PCT = 0.10
FP_MIN_TRADING_DAYS = 3
INTERNAL_P95_DD_GUARDRAIL_PCT = 6.0
TARGET_MONTHLY_LOW_PCT = 2.0
TARGET_MONTHLY_HIGH_PCT = 3.0

MC_PATHS = 5000
MC_BLOCK_DAYS = 5
MC_SEED = 42
MC_CHUNK_PATHS = 500

COST_STRESS_SCENARIOS: tuple[tuple[str, float, float, float], ...] = (
    ("base_1_0x", 1.0, 1.0, 1.0),
    ("spread_1_5x", 1.5, 1.0, 1.0),
    ("spread_2_0x", 2.0, 1.0, 1.0),
    ("combined_1_5x", 1.5, 1.5, 1.5),
    ("combined_2_0x", 2.0, 2.0, 2.0),
)

FP_MASTER_FLAT_SCHEDULE = IntradayFlatSchedule(
    timezone="America/New_York",
    weekday_cutoff_edt_hour=20,
    weekday_cutoff_edt_minute=30,
    weekday_cutoff_est_hour=21,
    weekday_cutoff_est_minute=30,
    friday_early_close_minutes=60,
)


@dataclass(frozen=True)
class SimpleCostSpec:
    """Explicit FundingPips execution cost components (no hidden constants)."""

    symbol: str
    contract_size: float
    point: float
    ref_bid: float
    is_24_7: bool
    spread_pts: float
    spread_fixed_px: (
        float | None
    )  # If set, spread cost uses fixed price units (e.g. 1.60 index pts)
    spread_bps: float  # Used when spread_fixed_px is None
    commission_usd_per_lot_rt: float
    commission_bps_rt: float
    slippage_bps: float
    slippage_source: str
    swap_long_bps_per_night: float
    swap_short_bps_per_night: float
    swap_triple_day: int  # MT5: 1=Mon..3=Wed..5=Fri

    @property
    def triple_python_weekday(self) -> int:
        return (self.swap_triple_day - 1) % 7


@dataclass(frozen=True)
class SimpleTrade:
    """Single deterministic trade with decomposed costs and gap telemetry."""

    candidate: str
    entry_bar: int
    exit_bar: int
    entry_epoch: int
    exit_epoch: int
    entry_utc: str
    exit_utc: str
    year: int
    side: str
    entry_px: float
    stop_px_initial: float
    exit_px: float
    sl_dist: float
    close_reason: str
    gap_slip_r: float  # Positive = extra loss beyond stop_px from open gap
    hold_bars: int
    swap_units: int
    raw_r: float
    spread_r: float
    slip_r: float
    comm_r: float
    swap_r: float  # Negative = cost paid, positive = carry earned
    net_r: float
    mae_r: float
    mfe_r: float


@dataclass(frozen=True)
class AnchorTrade:
    """Detailed XAUUSD H4 anchor trade with gap-fill comparison telemetry."""

    entry_epoch: int
    exit_epoch: int
    entry_utc: str
    exit_utc: str
    year: int
    side: str
    close_reason: str
    stop_px_exit: float
    exit_px: float
    gap_slip_r: float
    swap_units: int
    raw_r: float
    spread_slip_comm_r: float
    swap_r: float
    net_r: float
    mae_r: float
    mfe_r: float


def load_fp_simple_cost_spec(
    instrument_key: str,
    *,
    commission_usd_per_lot_rt: float,
    spread_pts_override: float | None = None,
    use_fixed_spread_px: bool = False,
    fp_yaml: Path = DEFAULT_FP_YAML,
    probe_json: Path = DEFAULT_FP_PROBE_JSON,
) -> SimpleCostSpec:
    """Load exact FundingPips cost spec fail-fast from SSOT YAML + MT5 probe JSON."""
    fp_doc = yaml.safe_load(fp_yaml.read_text(encoding="utf-8"))
    probe_doc = json.loads(probe_json.read_text(encoding="utf-8"))
    blk = fp_doc["instruments"][instrument_key]
    p_blk = probe_doc["symbols"][instrument_key]

    contract_size = float(blk["contract_size"])
    point = float(p_blk["point"])
    ref_bid = float(p_blk["ref_bid"])
    if contract_size <= 0.0 or point <= 0.0 or ref_bid <= 0.0:
        raise ValueError(f"Invalid positive spec check for {instrument_key}")

    spread_pts = (
        float(spread_pts_override)
        if spread_pts_override is not None
        else float(p_blk["spread"]["median_pts"])
    )
    spread_fixed_px = (spread_pts * point) if use_fixed_spread_px else None
    spread_bps = (
        ((spread_pts * point) / ref_bid) * 10_000.0
        if spread_pts_override is not None
        else float(blk["spread_bps"])
    )

    base_comm_bps = float(blk["commission_bps_rt"])
    base_comm_usd = float(blk.get("commission_usd_per_lot_rt_master_swing", 0.0))
    comm_bps_rt = (
        base_comm_bps * (commission_usd_per_lot_rt / base_comm_usd)
        if base_comm_usd > 0.0
        else 0.0
    )

    return SimpleCostSpec(
        symbol=str(blk["broker_symbol"]),
        contract_size=contract_size,
        point=point,
        ref_bid=ref_bid,
        is_24_7=bool(blk["is_24_7"]),
        spread_pts=spread_pts,
        spread_fixed_px=spread_fixed_px,
        spread_bps=spread_bps,
        commission_usd_per_lot_rt=float(commission_usd_per_lot_rt),
        commission_bps_rt=comm_bps_rt,
        slippage_bps=float(blk["slippage_bps"]),
        slippage_source=str(blk["slippage_source"]),
        swap_long_bps_per_night=float(blk["swap_long_bps_per_night"]),
        swap_short_bps_per_night=float(blk["swap_short_bps_per_night"]),
        swap_triple_day=int(blk["swap_triple_day"]),
    )


def compute_decomposed_cost_r(
    *,
    entry_px: float,
    sl_dist: float,
    entry_epoch: int,
    exit_epoch: int,
    direction: int,
    spec: SimpleCostSpec,
    force_zero_swap: bool = False,
) -> tuple[float, float, float, float, int]:
    """Return ``(spread_r, slip_r, comm_r, swap_r, swap_units)`` at 1.0x multiplier."""
    if entry_px <= 0.0 or sl_dist <= 0.0:
        raise ValueError("entry_px and sl_dist must be strictly positive")
    if spec.spread_fixed_px is not None:
        spread_px = spec.spread_fixed_px
    else:
        spread_px = entry_px * (spec.spread_bps / 10_000.0)
    slip_px = entry_px * (spec.slippage_bps / 10_000.0)
    comm_px = entry_px * (spec.commission_bps_rt / 10_000.0)

    swap_units = (
        0
        if force_zero_swap
        else count_business_rollovers(
            entry_epoch,
            exit_epoch,
            spec.triple_python_weekday,
            is_24_7=spec.is_24_7,
        )
    )
    swap_bps = (
        spec.swap_long_bps_per_night
        if direction >= 0
        else spec.swap_short_bps_per_night
    )
    swap_px = entry_px * (swap_bps / 10_000.0) * float(swap_units)
    return (
        spread_px / sl_dist,
        slip_px / sl_dist,
        comm_px / sl_dist,
        swap_px / sl_dist,
        swap_units,
    )


def simulate_xauusd_anchor(
    *,
    o: np.ndarray,
    h: np.ndarray,
    l: np.ndarray,
    c: np.ndarray,
    atr: np.ndarray,
    epochs: np.ndarray,
    signals: np.ndarray,
    model: InstrumentCostModel,
    sl_mult: float = 2.25,
    rr_target: float = 3.0,
    trail_mult: float = 1.5,
    max_hold: int = 48,
    min_entry_epoch: int = EPOCH_2020,
    gap_adjusted_sl: bool = True,
) -> list[AnchorTrade]:
    """XAUUSD H4 Donchian-16 + BE_TRAIL_1_5 simulator with optional gap-adjusted SL fill."""
    n_bars = len(c)
    next_free = 0
    trades: list[AnchorTrade] = []

    for i in range(n_bars - 2):
        if i < next_free:
            continue
        sig = int(signals[i])
        if sig == 0:
            continue
        entry_ep = int(epochs[i + 1])
        if entry_ep < min_entry_epoch:
            continue
        atr_v = float(atr[i])
        if not math.isfinite(atr_v) or atr_v <= 0.0:
            continue

        entry = float(o[i + 1])
        sl_d = sl_mult * atr_v
        tp_d = rr_target * sl_d
        stop_px = entry - sig * sl_d
        tp_px = entry + sig * tp_d
        peak_px = entry
        be_armed = False
        trail_moved_past_be = False

        max_fav_dist = 0.0
        max_adv_dist = 0.0
        exit_k = min(n_bars - 1, i + max_hold)
        exit_px = float(c[exit_k])
        close_reason = "MAX_HOLD"
        gap_slip_r = 0.0

        for k in range(i + 1, exit_k + 1):
            hk, lk, ok = float(h[k]), float(l[k]), float(o[k])
            if sig == 1:
                max_adv_dist = max(max_adv_dist, max(0.0, entry - lk))
                if lk <= stop_px or (gap_adjusted_sl and ok <= stop_px):
                    fill_px = min(ok, stop_px) if gap_adjusted_sl else stop_px
                    exit_px = fill_px
                    exit_k = k
                    gapped = gap_adjusted_sl and ok < stop_px - 1e-12
                    gap_slip_r = ((stop_px - fill_px) / sl_d) if gapped else 0.0
                    if not be_armed:
                        close_reason = "SL_GAP" if gapped else "SL"
                    elif trail_moved_past_be:
                        close_reason = "TRAIL_GAP" if gapped else "TRAIL"
                    else:
                        close_reason = "BE_GAP" if gapped else "BE"
                    break
                max_fav_dist = max(max_fav_dist, max(0.0, hk - entry))
                if hk >= tp_px:
                    exit_px = tp_px
                    exit_k = k
                    close_reason = "TP"
                    break
                if trail_mult > 0.0:
                    peak_px = max(peak_px, hk)
                    if (peak_px - entry) >= sl_d and math.isfinite(atr[k]):
                        be_armed = True
                        cand = max(entry, peak_px - trail_mult * float(atr[k]))
                        if cand > stop_px:
                            if cand > entry + 1e-9:
                                trail_moved_past_be = True
                            stop_px = cand
            else:
                max_adv_dist = max(max_adv_dist, max(0.0, hk - entry))
                if hk >= stop_px or (gap_adjusted_sl and ok >= stop_px):
                    fill_px = max(ok, stop_px) if gap_adjusted_sl else stop_px
                    exit_px = fill_px
                    exit_k = k
                    gapped = gap_adjusted_sl and ok > stop_px + 1e-12
                    gap_slip_r = ((fill_px - stop_px) / sl_d) if gapped else 0.0
                    if not be_armed:
                        close_reason = "SL_GAP" if gapped else "SL"
                    elif trail_moved_past_be:
                        close_reason = "TRAIL_GAP" if gapped else "TRAIL"
                    else:
                        close_reason = "BE_GAP" if gapped else "BE"
                    break
                max_fav_dist = max(max_fav_dist, max(0.0, entry - lk))
                if lk <= tp_px:
                    exit_px = tp_px
                    exit_k = k
                    close_reason = "TP"
                    break
                if trail_mult > 0.0:
                    peak_px = min(peak_px, lk)
                    if (entry - peak_px) >= sl_d and math.isfinite(atr[k]):
                        be_armed = True
                        cand = min(entry, peak_px + trail_mult * float(atr[k]))
                        if cand < stop_px:
                            if cand < entry - 1e-9:
                                trail_moved_past_be = True
                            stop_px = cand

        if close_reason == "MAX_HOLD":
            exit_px = float(c[exit_k])

        raw_r = (sig * (exit_px - entry)) / sl_d
        exit_ep = int(epochs[exit_k])
        c1_r, swap_r, tot1_r = compute_symmetrical_cost_r(
            entry_px=entry,
            sl_dist=sl_d,
            entry_epoch=entry_ep,
            exit_epoch=exit_ep,
            direction=sig,
            model=model,
            cost_mult=1.0,
        )
        units = count_business_rollovers(
            entry_ep, exit_ep, model.triple_python_weekday, is_24_7=model.is_24_7
        )
        entry_dt = datetime.fromtimestamp(entry_ep, tz=UTC)
        exit_dt = datetime.fromtimestamp(exit_ep, tz=UTC)
        trades.append(
            AnchorTrade(
                entry_epoch=entry_ep,
                exit_epoch=exit_ep,
                entry_utc=entry_dt.strftime("%Y-%m-%d %H:%M"),
                exit_utc=exit_dt.strftime("%Y-%m-%d %H:%M"),
                year=exit_dt.year,
                side="LONG" if sig == 1 else "SHORT",
                close_reason=close_reason,
                stop_px_exit=round(stop_px, 5),
                exit_px=round(exit_px, 5),
                gap_slip_r=round(float(gap_slip_r), 6),
                swap_units=int(units),
                raw_r=round(float(raw_r), 6),
                spread_slip_comm_r=round(float(c1_r), 6),
                swap_r=round(float(swap_r), 6),
                net_r=round(float(raw_r - tot1_r), 6),
                mae_r=round(float(max_adv_dist / sl_d), 6),
                mfe_r=round(float(max_fav_dist / sl_d), 6),
            )
        )
        next_free = exit_k + 1

    return trades


def simulate_simple_trades(
    *,
    candidate_name: str,
    o: np.ndarray,
    h: np.ndarray,
    l: np.ndarray,
    c: np.ndarray,
    atr: np.ndarray,
    epochs: np.ndarray,
    signals: np.ndarray,
    spec: SimpleCostSpec,
    sl_atr: float,
    tp_atr: float | None,
    max_hold_bars: int | None,
    bar_seconds: int,
    hard_intraday_flat: bool = False,
    flat_schedule: IntradayFlatSchedule | None = None,
    force_zero_swap: bool = False,
    min_entry_epoch: int = EPOCH_2020,
    max_entry_epoch: int | None = None,
) -> list[SimpleTrade]:
    """Causal, SL-first, gap-adjusted SL-fill simulator with NO BE/trailing.

    - Signal evaluated at closed bar ``i``; entry at ``open[i + 1]``.
    - SL-first intrabar: if bar touches SL and TP together, SL fills first.
    - Gap-adjusted SL fill: Long ``min(open[k], stop_px)``, Short ``max(open[k], stop_px)``.
    - TP fills conservatively at ``tp_px`` (no favorable gap bonus).
    - Intraday-flat: exits at ``open[k]`` on the first bar whose close >= cutoff (strictly
      pre-cutoff on normal days) or whose UTC date > entry_date (data/weekend gap).
    - Max 1 open position per candidate (``next_free = exit_k + 1``).
    """
    if sl_atr <= 0.0:
        raise ValueError("sl_atr must be strictly positive")
    if tp_atr is not None and tp_atr <= 0.0:
        raise ValueError("tp_atr must be strictly positive when provided")
    if max_hold_bars is not None and max_hold_bars <= 0:
        raise ValueError("max_hold_bars must be strictly positive when provided")
    if hard_intraday_flat and flat_schedule is None:
        raise ValueError("flat_schedule is required when hard_intraday_flat=True")

    n_bars = len(c)
    next_free = 0
    trades: list[SimpleTrade] = []

    for i in range(n_bars - 2):
        if i < next_free:
            continue
        sig = int(signals[i])
        if sig == 0:
            continue
        entry_idx = i + 1
        entry_ep = int(epochs[entry_idx])
        if entry_ep < min_entry_epoch:
            continue
        if max_entry_epoch is not None and entry_ep > max_entry_epoch:
            break
        if (
            hard_intraday_flat
            and flat_schedule is not None
            and (
                is_at_or_after_intraday_flat_open(entry_ep, flat_schedule)
                or is_intraday_flat_bar_close(entry_ep, bar_seconds, flat_schedule)
            )
        ):
            continue

        atr_v = float(atr[i])
        entry_px = float(o[entry_idx])
        if not (math.isfinite(atr_v) and atr_v > 0.0 and entry_px > 0.0):
            continue

        sl_d = sl_atr * atr_v
        stop_px = entry_px - sig * sl_d
        tp_px = (entry_px + sig * tp_atr * atr_v) if tp_atr is not None else None

        end_k = (
            min(n_bars - 1, entry_idx + max_hold_bars - 1)
            if max_hold_bars is not None
            else (n_bars - 1)
        )
        entry_dt = datetime.fromtimestamp(entry_ep, tz=UTC)
        entry_date = entry_dt.date()

        exit_k = end_k
        exit_px = float(c[end_k])
        close_reason = "TIME_STOP" if max_hold_bars is not None else "EOD_FALLBACK"
        gap_slip_r = 0.0
        max_adv_dist = 0.0
        max_fav_dist = 0.0

        for k in range(entry_idx, end_k + 1):
            ok, hk, lk = float(o[k]), float(h[k]), float(l[k])
            ep_k = int(epochs[k])
            dt_k = datetime.fromtimestamp(ep_k, tz=UTC)

            if hard_intraday_flat and flat_schedule is not None:
                if dt_k.date() > entry_date:
                    exit_k = k
                    exit_px = ok
                    close_reason = "INTRADAY_FLAT_GAP"
                    break
                if is_at_or_after_intraday_flat_open(
                    ep_k, flat_schedule
                ) or is_intraday_flat_bar_close(ep_k, bar_seconds, flat_schedule):
                    # Exit at open[k] (= close[k-1]), strictly before cutoff on normal days
                    exit_k = k
                    exit_px = ok
                    close_reason = "INTRADAY_FLAT"
                    break

            if sig == 1:
                max_adv_dist = max(max_adv_dist, max(0.0, entry_px - lk))
                if ok <= stop_px or lk <= stop_px:
                    fill_px = min(ok, stop_px)
                    gapped = ok < stop_px - 1e-12
                    exit_k = k
                    exit_px = fill_px
                    gap_slip_r = ((stop_px - fill_px) / sl_d) if gapped else 0.0
                    close_reason = "SL_GAP" if gapped else "SL"
                    break
                max_fav_dist = max(max_fav_dist, max(0.0, hk - entry_px))
                if tp_px is not None and hk >= tp_px:
                    exit_k = k
                    exit_px = tp_px
                    close_reason = "TP"
                    break
            else:
                max_adv_dist = max(max_adv_dist, max(0.0, hk - entry_px))
                if ok >= stop_px or hk >= stop_px:
                    fill_px = max(ok, stop_px)
                    gapped = ok > stop_px + 1e-12
                    exit_k = k
                    exit_px = fill_px
                    gap_slip_r = ((fill_px - stop_px) / sl_d) if gapped else 0.0
                    close_reason = "SL_GAP" if gapped else "SL"
                    break
                max_fav_dist = max(max_fav_dist, max(0.0, entry_px - lk))
                if tp_px is not None and lk <= tp_px:
                    exit_k = k
                    exit_px = tp_px
                    close_reason = "TP"
                    break

        if close_reason in ("TIME_STOP", "EOD_FALLBACK"):
            exit_px = float(c[exit_k])

        exit_ep = int(epochs[exit_k])
        exit_dt = datetime.fromtimestamp(exit_ep, tz=UTC)
        raw_r = (sig * (exit_px - entry_px)) / sl_d
        spread_r, slip_r, comm_r, swap_r, swap_units = compute_decomposed_cost_r(
            entry_px=entry_px,
            sl_dist=sl_d,
            entry_epoch=entry_ep,
            exit_epoch=exit_ep,
            direction=sig,
            spec=spec,
            force_zero_swap=force_zero_swap,
        )
        net_r = raw_r - (spread_r + slip_r + comm_r) + swap_r
        hold_bars = (
            (exit_k - entry_idx)
            if close_reason.startswith("INTRADAY_FLAT")
            else (exit_k - entry_idx + 1)
        )

        trades.append(
            SimpleTrade(
                candidate=candidate_name,
                entry_bar=entry_idx,
                exit_bar=exit_k,
                entry_epoch=entry_ep,
                exit_epoch=exit_ep,
                entry_utc=entry_dt.strftime("%Y-%m-%d %H:%M"),
                exit_utc=exit_dt.strftime("%Y-%m-%d %H:%M"),
                year=exit_dt.year,
                side="LONG" if sig == 1 else "SHORT",
                entry_px=round(entry_px, 6),
                stop_px_initial=round(stop_px, 6),
                exit_px=round(exit_px, 6),
                sl_dist=round(sl_d, 6),
                close_reason=close_reason,
                gap_slip_r=round(float(gap_slip_r), 6),
                hold_bars=int(max(0, hold_bars)),
                swap_units=int(swap_units),
                raw_r=round(float(raw_r), 6),
                spread_r=round(float(spread_r), 6),
                slip_r=round(float(slip_r), 6),
                comm_r=round(float(comm_r), 6),
                swap_r=round(float(swap_r), 6),
                net_r=round(float(net_r), 6),
                mae_r=round(float(max_adv_dist / sl_d), 6),
                mfe_r=round(float(max_fav_dist / sl_d), 6),
            )
        )
        # If exited at open[k], bar k is already past flat cutoff; resume strictly after k
        next_free = exit_k + 1

    return trades


def build_london_session_momentum_signals(
    df: pd.DataFrame,
    atr: np.ndarray,
    *,
    mom_threshold: float = 0.75,
) -> np.ndarray:
    """Causal London first-2h momentum signal (IANA DST-safe).

    Uses bars opening at 07:00 and 08:00 ``Europe/London`` local time.
    Evaluated strictly at close of the 08:00 bar; entry occurs at ``open[idx+1]``.
    Max 1 signal per London date.
    """
    n = len(df)
    sig = np.zeros(n, dtype=int)
    o = df["open"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    ldn_ts = df["ts_utc"].dt.tz_convert(LDN_TZ)
    ldn_dates = ldn_ts.dt.date.to_numpy()
    ldn_hours = ldn_ts.dt.hour.to_numpy(dtype=np.int32)

    day_bars: dict[Any, list[int]] = {}
    for idx_i, d in enumerate(ldn_dates):
        if ldn_hours[idx_i] in (7, 8):
            day_bars.setdefault(d, []).append(idx_i)

    for idxs in day_bars.values():
        if len(idxs) < 2:
            continue
        i0, i1 = idxs[0], idxs[1]
        if ldn_hours[i0] != 7 or ldn_hours[i1] != 8:
            continue
        atr_v = float(atr[i1])
        if not math.isfinite(atr_v) or atr_v <= 0.0:
            continue
        move = float(c[i1] - o[i0])
        if abs(move) > mom_threshold * atr_v:
            sig[i1] = 1 if move > 0.0 else -1
    return sig


def build_vol_comp_exp_signals(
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
    """Strictly causal VOL_COMP_EXP signal: ATR ratio < shifted rolling quantile + Donchian break."""
    n = len(c)
    atr_s = pd.Series(atr)
    atr_med = atr_s.rolling(med_win, min_periods=max(20, med_win // 2)).median()
    ratio = atr_s / atr_med.replace(0.0, np.nan)
    q_thr = (
        ratio.shift(1)
        .rolling(pct_win, min_periods=max(60, pct_win // 2))
        .quantile(pct_q)
    )
    compressed = (ratio < q_thr).to_numpy(dtype=bool)
    high_lb = pd.Series(h).shift(1).rolling(breakout_lb).max().to_numpy(dtype=float)
    low_lb = pd.Series(l).shift(1).rolling(breakout_lb).min().to_numpy(dtype=float)

    sig = np.zeros(n, dtype=int)
    start = max(med_win, pct_win, breakout_lb) + 2
    if start >= n:
        return sig
    up_mask = compressed & np.isfinite(high_lb) & (c > high_lb)
    dn_mask = compressed & np.isfinite(low_lb) & (c < low_lb)
    sig[start:] = np.where(up_mask[start:], 1, np.where(dn_mask[start:], -1, 0))
    return sig


def compute_metrics_r(
    net_r: np.ndarray,
    *,
    span_weeks: float | None = None,
    swap_r: np.ndarray | None = None,
    cost_r: np.ndarray | None = None,
    gap_r: np.ndarray | None = None,
) -> dict[str, Any]:
    """Compute transparent R-space performance & drawdown metrics."""
    n = len(net_r)
    if n == 0:
        return {
            "n": 0,
            "trades_per_week": 0.0,
            "win_rate_pct": 0.0,
            "avg_win_r": 0.0,
            "avg_loss_r": 0.0,
            "realized_payoff_ratio": None,
            "mean_net_r": 0.0,
            "sum_net_r": 0.0,
            "pf": None,
            "max_dd_r": 0.0,
            "recovery_factor": None,
            "total_cost_r": 0.0,
            "total_swap_r": 0.0,
            "total_gap_slip_r": 0.0,
        }
    wins = net_r[net_r > 0.0]
    losses = net_r[net_r < 0.0]
    gross_win = float(np.sum(wins)) if len(wins) else 0.0
    gross_loss = float(abs(np.sum(losses))) if len(losses) else 0.0
    avg_win = float(np.mean(wins)) if len(wins) else 0.0
    avg_loss = float(np.mean(np.abs(losses))) if len(losses) else 0.0

    eq = np.cumsum(net_r)
    peaks = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    dd = peaks - eq
    max_dd = float(np.max(dd)) if len(dd) else 0.0
    sum_r = float(np.sum(net_r))

    return {
        "n": int(n),
        "trades_per_week": (
            round(n / max(span_weeks, 1e-6), 2) if span_weeks is not None else None
        ),
        "win_rate_pct": round(float(len(wins) / n * 100.0), 2),
        "avg_win_r": round(avg_win, 4),
        "avg_loss_r": round(-avg_loss, 4),
        "realized_payoff_ratio": (
            round(avg_win / avg_loss, 3) if avg_loss > 0.0 else None
        ),
        "mean_net_r": round(float(np.mean(net_r)), 4),
        "sum_net_r": round(sum_r, 3),
        "pf": round(gross_win / gross_loss, 3) if gross_loss > 0.0 else None,
        "max_dd_r": round(max_dd, 3),
        "recovery_factor": round(sum_r / max_dd, 2) if max_dd > 1e-9 else None,
        "total_cost_r": (
            round(float(np.sum(cost_r)), 3) if cost_r is not None else 0.0
        ),
        "total_swap_r": (
            round(float(np.sum(swap_r)), 3) if swap_r is not None else 0.0
        ),
        "total_gap_slip_r": (
            round(float(np.sum(gap_r)), 3) if gap_r is not None else 0.0
        ),
    }


def compute_fixed_set_cost_stress(
    trades: list[SimpleTrade],
) -> dict[str, dict[str, Any]]:
    """Re-price the EXACT SAME trade set across spread/slip/comm stress multipliers."""
    out: dict[str, dict[str, Any]] = {}
    for label, sm, slm, cm in COST_STRESS_SCENARIOS:
        if not trades:
            out[label] = {
                "all": compute_metrics_r(np.array([], dtype=float)),
                "oos": compute_metrics_r(np.array([], dtype=float)),
            }
            continue
        stressed_all = np.array(
            [
                t.raw_r - (sm * t.spread_r + slm * t.slip_r + cm * t.comm_r) + t.swap_r
                for t in trades
            ],
            dtype=float,
        )
        oos_mask = np.array([t.entry_epoch >= EPOCH_2024 for t in trades], dtype=bool)
        stressed_oos = stressed_all[oos_mask]
        cost_all = np.array(
            [sm * t.spread_r + slm * t.slip_r + cm * t.comm_r for t in trades],
            dtype=float,
        )
        swap_all = np.array([t.swap_r for t in trades], dtype=float)
        out[label] = {
            "multipliers": {"spread": sm, "slippage": slm, "commission": cm},
            "all": compute_metrics_r(stressed_all, cost_r=cost_all, swap_r=swap_all),
            "oos": compute_metrics_r(
                stressed_oos, cost_r=cost_all[oos_mask], swap_r=swap_all[oos_mask]
            ),
        }
    return out


def _trade_array_stats(
    trades: list[SimpleTrade] | list[AnchorTrade],
    *,
    span_weeks: float | None = None,
) -> dict[str, Any]:
    if not trades:
        return compute_metrics_r(np.array([], dtype=float), span_weeks=span_weeks)
    net_r = np.array([t.net_r for t in trades], dtype=float)
    swap_r = np.array([t.swap_r for t in trades], dtype=float)
    gap_r = np.array([t.gap_slip_r for t in trades], dtype=float)
    if isinstance(trades[0], SimpleTrade):
        cost_r = np.array(
            [t.spread_r + t.slip_r + t.comm_r for t in trades],  # type: ignore[union-attr]
            dtype=float,
        )
    else:
        cost_r = np.array(
            [t.spread_slip_comm_r for t in trades],  # type: ignore[union-attr]
            dtype=float,
        )
    return compute_metrics_r(
        net_r,
        span_weeks=span_weeks,
        swap_r=swap_r,
        cost_r=cost_r,
        gap_r=gap_r,
    )


def _breakdown_close_reasons(
    trades: list[SimpleTrade] | list[AnchorTrade],
) -> dict[str, Any]:
    reasons = sorted({t.close_reason for t in trades})
    return {
        r: _trade_array_stats([t for t in trades if t.close_reason == r])
        for r in reasons
    }


def _breakdown_by_year(
    trades: list[SimpleTrade] | list[AnchorTrade],
) -> dict[str, Any]:
    years = sorted({t.year for t in trades})
    return {
        str(yr): _trade_array_stats([t for t in trades if t.year == yr]) for yr in years
    }


def _daily_r_series(
    trades: list[SimpleTrade] | list[AnchorTrade],
    start_date: datetime,
    end_date: datetime,
) -> tuple[list[str], np.ndarray]:
    """Map realized trade net_r onto contiguous UTC calendar date grid."""
    d0 = start_date.date()
    d1 = end_date.date()
    n_days = (d1 - d0).days + 1
    dates = [(d0 + timedelta(days=k)).isoformat() for k in range(n_days)]
    idx_map = {d: k for k, d in enumerate(dates)}
    arr = np.zeros(n_days, dtype=float)
    for t in trades:
        dk = datetime.fromtimestamp(t.exit_epoch, tz=UTC).date().isoformat()
        pos = idx_map.get(dk)
        if pos is not None:
            arr[pos] += float(t.net_r)
    return dates, arr


def _corr_pair(x: np.ndarray, y: np.ndarray) -> float | None:
    if len(x) < 10 or np.std(x) <= 1e-12 or np.std(y) <= 1e-12:
        return None
    val = float(np.corrcoef(x, y)[0, 1])
    return round(val, 4) if math.isfinite(val) else None


def _downside_corr_pair(x: np.ndarray, y: np.ndarray) -> float | None:
    """Correlation conditioned strictly on anchor losing days (x < 0) — avoids collider bias."""
    mask = x < 0.0
    if int(np.sum(mask)) < 15:
        return None
    return _corr_pair(x[mask], y[mask])


def _downside_stats_when_anchor_neg(x: np.ndarray, y: np.ndarray) -> dict[str, Any]:
    """Conditional candidate behavior on days where anchor (x) realizes a negative R."""
    mask = x < 0.0
    n_neg = int(np.sum(mask))
    if n_neg == 0:
        return {
            "n_anchor_neg_days": 0,
            "corr_when_anchor_neg": None,
            "mean_cand_r_when_anchor_neg": 0.0,
            "joint_neg_days": 0,
            "pct_cand_neg_when_anchor_neg": 0.0,
        }
    y_sub = y[mask]
    joint_neg = int(np.sum(y_sub < 0.0))
    return {
        "n_anchor_neg_days": n_neg,
        "corr_when_anchor_neg": _downside_corr_pair(x, y),
        "mean_cand_r_when_anchor_neg": round(float(np.mean(y_sub)), 4),
        "joint_neg_days": joint_neg,
        "pct_cand_neg_when_anchor_neg": round(joint_neg / n_neg * 100.0, 2),
    }


def _write_trades_csv(
    path: Path, trades: list[SimpleTrade] | list[AnchorTrade]
) -> None:
    if not trades:
        path.write_text("", encoding="utf-8")
        return
    rows = [asdict(t) for t in trades]
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def run_tahap1_xauusd_anchor(out_dir: Path) -> tuple[dict[str, Any], list[AnchorTrade]]:
    """Compare XAUUSD H4 before vs after gap-adjusted SL fill (FundingPips Swing $10/lot)."""
    rate_events = _load_rate_regime_series() if RATES_CSV.exists() else []
    df = pd.read_parquet(ROOT / "data" / "historical" / "xauusdm_2015_2026_h4.parquet")
    xb = precompute_bars(df, lookbacks=(16,), is_24_7=False, rate_events=rate_events)
    x_up, x_lo = xb.donchian[16]
    xs = np.zeros(len(xb.c), dtype=int)
    for i in range(140, len(xb.c)):
        if np.isfinite(x_up[i]) and xb.c[i] > x_up[i]:
            xs[i] = 1
        elif np.isfinite(x_lo[i]) and xb.c[i] < x_lo[i]:
            xs[i] = -1

    model_swing = _load_fp_xauusd_model(commission_usd_per_lot_rt=10.0)
    # Exact legacy baseline (no gap adjustment)
    legacy_trades = simulate_xauusd_h4_detailed(
        o=xb.o,
        h=xb.h,
        l=xb.l,
        c=xb.c,
        atr=xb.atr,
        epochs=xb.epochs,
        signals=xs,
        model=model_swing,
    )
    anchor_no_gap = simulate_xauusd_anchor(
        o=xb.o,
        h=xb.h,
        l=xb.l,
        c=xb.c,
        atr=xb.atr,
        epochs=xb.epochs,
        signals=xs,
        model=model_swing,
        gap_adjusted_sl=False,
    )
    anchor_gap = simulate_xauusd_anchor(
        o=xb.o,
        h=xb.h,
        l=xb.l,
        c=xb.c,
        atr=xb.atr,
        epochs=xb.epochs,
        signals=xs,
        model=model_swing,
        gap_adjusted_sl=True,
    )

    span_all_weeks = (int(xb.epochs[-1]) - EPOCH_2020) / (7.0 * 86400.0)
    span_oos_weeks = (int(xb.epochs[-1]) - EPOCH_2024) / (7.0 * 86400.0)
    oos_no_gap = [t for t in anchor_no_gap if t.entry_epoch >= EPOCH_2024]
    oos_gap = [t for t in anchor_gap if t.entry_epoch >= EPOCH_2024]
    is_gap = [t for t in anchor_gap if t.entry_epoch < EPOCH_2024]

    gap_events = [t for t in anchor_gap if t.gap_slip_r > 0.0]
    worst_gap = max(gap_events, key=lambda t: t.gap_slip_r) if gap_events else None

    stats_before = _trade_array_stats(anchor_no_gap, span_weeks=span_all_weeks)
    stats_after = _trade_array_stats(anchor_gap, span_weeks=span_all_weeks)
    yr_before = _breakdown_by_year(anchor_no_gap)
    yr_after = _breakdown_by_year(anchor_gap)

    yr_diff: dict[str, Any] = {}
    for yr in sorted(set(yr_before) | set(yr_after)):
        b_sum = yr_before.get(yr, {}).get("sum_net_r", 0.0)
        a_sum = yr_after.get(yr, {}).get("sum_net_r", 0.0)
        yr_diff[yr] = {
            "before": yr_before.get(yr, {}),
            "after": yr_after.get(yr, {}),
            "delta_sum_r": round(float(a_sum - b_sum), 3),
        }

    # Verify no-gap matches legacy 57b75e7 audit exactly
    legacy_sum = round(float(sum(t.net_r for t in legacy_trades)), 3)
    nogap_sum = round(float(sum(t.net_r for t in anchor_no_gap)), 3)

    report = {
        "parity_check_vs_57b75e7": {
            "legacy_n": len(legacy_trades),
            "anchor_nogap_n": len(anchor_no_gap),
            "legacy_sum_r": legacy_sum,
            "anchor_nogap_sum_r": nogap_sum,
            "exact_match": (
                len(legacy_trades) == len(anchor_no_gap)
                and abs(legacy_sum - nogap_sum) < 0.005
            ),
        },
        "before_no_gap_all": stats_before,
        "after_gap_adjusted_all": stats_after,
        "delta_all": {
            "delta_n": stats_after["n"] - stats_before["n"],
            "delta_wr_pct": round(
                stats_after["win_rate_pct"] - stats_before["win_rate_pct"], 2
            ),
            "delta_mean_net_r": round(
                stats_after["mean_net_r"] - stats_before["mean_net_r"], 4
            ),
            "delta_sum_net_r": round(
                stats_after["sum_net_r"] - stats_before["sum_net_r"], 3
            ),
            "delta_pf": round(
                (stats_after["pf"] or 0.0) - (stats_before["pf"] or 0.0), 3
            ),
            "delta_max_dd_r": round(
                stats_after["max_dd_r"] - stats_before["max_dd_r"], 3
            ),
        },
        "is_2020_2023_gap_adjusted": _trade_array_stats(
            is_gap, span_weeks=(EPOCH_2024 - EPOCH_2020) / (7.0 * 86400.0)
        ),
        "oos_2024_2026_no_gap": _trade_array_stats(
            oos_no_gap, span_weeks=span_oos_weeks
        ),
        "oos_2024_2026_gap_adjusted": _trade_array_stats(
            oos_gap, span_weeks=span_oos_weeks
        ),
        "gap_events_summary": {
            "count": len(gap_events),
            "total_gap_slip_r": round(float(sum(t.gap_slip_r for t in gap_events)), 3),
            "mean_gap_slip_r": (
                round(float(np.mean([t.gap_slip_r for t in gap_events])), 4)
                if gap_events
                else 0.0
            ),
            "worst_event": (
                {
                    "entry_utc": worst_gap.entry_utc,
                    "exit_utc": worst_gap.exit_utc,
                    "side": worst_gap.side,
                    "close_reason": worst_gap.close_reason,
                    "gap_slip_r": worst_gap.gap_slip_r,
                    "net_r": worst_gap.net_r,
                }
                if worst_gap is not None
                else None
            ),
            "all_events": [
                {
                    "entry_utc": t.entry_utc,
                    "exit_utc": t.exit_utc,
                    "side": t.side,
                    "close_reason": t.close_reason,
                    "gap_slip_r": t.gap_slip_r,
                    "net_r": t.net_r,
                }
                for t in gap_events
            ],
        },
        "close_reasons_after": _breakdown_close_reasons(anchor_gap),
        "by_year_comparison": yr_diff,
    }
    _write_trades_csv(out_dir / "xauusd_h4_anchor_gap_adjusted_trades.csv", anchor_gap)
    return report, anchor_gap


def _evaluate_candidate_full(
    *,
    name: str,
    trades_primary: list[SimpleTrade],
    trades_alt_variants: dict[str, list[SimpleTrade]],
    plateau_cells: list[dict[str, Any]],
    span_all_weeks: float,
    span_is_weeks: float,
    span_oos_weeks: float,
    xau_daily_all: np.ndarray,
    cand_daily_all: np.ndarray,
    xau_daily_oos: np.ndarray,
    cand_daily_oos: np.ndarray,
    primary_cost_label: str,
    alt_cost_label: str | None = None,
    alt_cost_trades: list[SimpleTrade] | None = None,
) -> dict[str, Any]:
    """Run all 5 mandatory falsification gates objectively on a candidate."""
    is_tr = [t for t in trades_primary if t.entry_epoch < EPOCH_2024]
    oos_tr = [t for t in trades_primary if t.entry_epoch >= EPOCH_2024]
    oos_long = [t for t in oos_tr if t.side == "LONG"]
    oos_short = [t for t in oos_tr if t.side == "SHORT"]

    stats_all = _trade_array_stats(trades_primary, span_weeks=span_all_weeks)
    stats_is = _trade_array_stats(is_tr, span_weeks=span_is_weeks)
    stats_oos = _trade_array_stats(oos_tr, span_weeks=span_oos_weeks)
    by_year = _breakdown_by_year(trades_primary)
    close_reasons = _breakdown_close_reasons(trades_primary)
    close_reasons_oos = _breakdown_close_reasons(oos_tr)

    # Gate 1: OOS & IS positive expectancy
    g1_n_oos_ok = stats_oos["n"] >= 50
    g1_is_ok = stats_is["mean_net_r"] > 0.0
    g1_oos_ok = (stats_oos["mean_net_r"] > 0.0) and ((stats_oos["pf"] or 0.0) > 1.0)
    gate1_pass = g1_n_oos_ok and g1_is_ok and g1_oos_ok

    # Gate 2: Parameter plateau
    if plateau_cells:
        pos_frac = sum(
            1 for cell in plateau_cells if cell["oos_mean_net_r"] > 0.0
        ) / len(plateau_cells)
        pfs = [
            float(cell["oos_pf"])
            for cell in plateau_cells
            if cell["oos_pf"] is not None
        ]
        med_pf = float(np.median(pfs)) if pfs else 0.0
        med_mean_r = float(
            np.median([float(cell["oos_mean_net_r"]) for cell in plateau_cells])
        )
    else:
        pos_frac, med_pf, med_mean_r = 0.0, 0.0, 0.0
    gate2_pass = (pos_frac >= 0.60) and (med_pf > 1.10)

    # Gate 3: Fixed-set cost stress (primary conservative cost basis)
    stress_primary = compute_fixed_set_cost_stress(trades_primary)
    c15_oos = stress_primary["combined_1_5x"]["oos"]
    c20_oos = stress_primary["combined_2_0x"]["oos"]
    gate3_pass = (c15_oos["mean_net_r"] > 0.0) and ((c15_oos["pf"] or 0.0) > 1.0)

    alt_cost_block: dict[str, Any] | None = None
    if alt_cost_label and alt_cost_trades is not None:
        a_is = [t for t in alt_cost_trades if t.entry_epoch < EPOCH_2024]
        a_oos = [t for t in alt_cost_trades if t.entry_epoch >= EPOCH_2024]
        a_stress = compute_fixed_set_cost_stress(alt_cost_trades)
        alt_cost_block = {
            "label": alt_cost_label,
            "all": _trade_array_stats(alt_cost_trades, span_weeks=span_all_weeks),
            "is": _trade_array_stats(a_is, span_weeks=span_is_weeks),
            "oos": _trade_array_stats(a_oos, span_weeks=span_oos_weeks),
            "by_year": _breakdown_by_year(alt_cost_trades),
            "stress": a_stress,
        }

    # Gate 4: Symmetry & Correlation (anchor-losing conditional avoids collider bias)
    long_oos_stats = _trade_array_stats(oos_long)
    short_oos_stats = _trade_array_stats(oos_short)
    corr_all = _corr_pair(xau_daily_all, cand_daily_all)
    down_all = _downside_stats_when_anchor_neg(xau_daily_all, cand_daily_all)
    corr_oos = _corr_pair(xau_daily_oos, cand_daily_oos)
    down_oos = _downside_stats_when_anchor_neg(xau_daily_oos, cand_daily_oos)
    down_corr_all = down_all["corr_when_anchor_neg"]
    down_corr_oos = down_oos["corr_when_anchor_neg"]
    corr_ok = (corr_all is None or abs(corr_all) < 0.30) and (
        corr_oos is None or abs(corr_oos) < 0.30
    )
    two_sided_oos = (
        long_oos_stats["n"] >= 10
        and short_oos_stats["n"] >= 10
        and long_oos_stats["mean_net_r"] > 0.0
        and short_oos_stats["mean_net_r"] > 0.0
    )
    severe_asymmetry = (
        long_oos_stats["mean_net_r"] > 0.0 and short_oos_stats["mean_net_r"] < 0.0
    ) or (short_oos_stats["mean_net_r"] > 0.0 and long_oos_stats["mean_net_r"] < 0.0)
    yr_2025 = by_year.get("2025", {})
    choppy_2025_ok = float(yr_2025.get("mean_net_r", 0.0)) > 0.0

    # Gate 5: Strict honest verdict (no rationalization)
    reasons_fail: list[str] = []
    caveats: list[str] = []
    if not g1_n_oos_ok:
        reasons_fail.append(f"n_oos={stats_oos['n']}<50")
    if not g1_is_ok:
        reasons_fail.append(f"IS_mean_net_r={stats_is['mean_net_r']}<=0")
    if not g1_oos_ok:
        reasons_fail.append(
            f"OOS_mean_net_r={stats_oos['mean_net_r']}_PF={stats_oos['pf']}"
        )
    if not gate2_pass:
        reasons_fail.append(f"plateau_pos={pos_frac * 100:.1f}%_medPF={med_pf:.3f}")
    if not gate3_pass:
        reasons_fail.append(
            f"stress_1_5x_oos_meanR={c15_oos['mean_net_r']}_PF={c15_oos['pf']}"
        )
    if not corr_ok:
        reasons_fail.append(f"corr_xau_all={corr_all}_oos={corr_oos}>=0.30")

    if severe_asymmetry:
        caveats.append(
            f"SEVERE_ASYMMETRY_OOS(L={long_oos_stats['mean_net_r']:+.4f}R/n={long_oos_stats['n']}, "
            f"S={short_oos_stats['mean_net_r']:+.4f}R/n={short_oos_stats['n']})"
        )
    if not choppy_2025_ok:
        caveats.append(f"NEGATIVE_2025(meanR={yr_2025.get('mean_net_r', 0.0):+.4f})")
    if c20_oos["mean_net_r"] <= 0.0:
        caveats.append(f"NEGATIVE_2_0X_STRESS(meanR={c20_oos['mean_net_r']:+.4f})")
    if stats_oos["pf"] is not None and stats_oos["pf"] < 1.15:
        caveats.append(f"THIN_OOS_PF({stats_oos['pf']:.3f})")
    if stats_oos["n"] < 100:
        caveats.append(f"SMALL_N_OOS({stats_oos['n']})")

    if reasons_fail:
        verdict = "NO_GO"
    elif severe_asymmetry:
        verdict = "CONDITIONAL"
    else:
        verdict = "GO"

    # Variant summaries (e.g., no-TP EOD, intraday-flat vs hold 8b)
    variants_summary: dict[str, Any] = {}
    for vk, vtr in trades_alt_variants.items():
        v_is = [t for t in vtr if t.entry_epoch < EPOCH_2024]
        v_oos = [t for t in vtr if t.entry_epoch >= EPOCH_2024]
        v_st = compute_fixed_set_cost_stress(vtr)
        variants_summary[vk] = {
            "all": _trade_array_stats(vtr, span_weeks=span_all_weeks),
            "is": _trade_array_stats(v_is, span_weeks=span_is_weeks),
            "oos": _trade_array_stats(v_oos, span_weeks=span_oos_weeks),
            "combined_1_5x_oos": v_st["combined_1_5x"]["oos"],
            "combined_2_0x_oos": v_st["combined_2_0x"]["oos"],
            "oos_long": _trade_array_stats([t for t in v_oos if t.side == "LONG"]),
            "oos_short": _trade_array_stats([t for t in v_oos if t.side == "SHORT"]),
            "year_2025": _breakdown_by_year(vtr).get("2025", {}),
        }

    return {
        "candidate": name,
        "primary_cost_label": primary_cost_label,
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
            "cells": plateau_cells,
        },
        "gate3_cost_stress": {
            "pass": gate3_pass,
            "primary_basis": primary_cost_label,
            "primary": stress_primary,
            "alt_cost_comparison": alt_cost_block,
        },
        "gate4_symmetry_corr": {
            "corr_pass": corr_ok,
            "two_sided_oos": two_sided_oos,
            "severe_asymmetry_oos": severe_asymmetry,
            "oos_long": long_oos_stats,
            "oos_short": short_oos_stats,
            "corr_xau_daily_all": corr_all,
            "downside_corr_xau_all": down_corr_all,
            "downside_stats_xau_neg_all": down_all,
            "corr_xau_daily_oos": corr_oos,
            "downside_corr_xau_oos": down_corr_oos,
            "downside_stats_xau_neg_oos": down_oos,
        },
        "gate5_verdict": {
            "verdict": verdict,
            "reasons_fail": reasons_fail,
            "caveats": caveats,
        },
        "variants_comparison": variants_summary,
    }


def _block_bootstrap_mc_portfolio(
    daily_r_weighted: np.ndarray,
    *,
    n_paths: int = MC_PATHS,
    block_days: int = MC_BLOCK_DAYS,
    seed: int = MC_SEED,
    chunk_paths: int = MC_CHUNK_PATHS,
) -> dict[str, Any]:
    """Chunked vectorized Block Bootstrap MC (trade-close-only) + FundingPips 2-Step P1+P2.

    RAM-friendly: processes ``chunk_paths`` paths at a time.
    """
    n_days = int(daily_r_weighted.shape[0])
    if n_days == 0:
        return {}
    rng = np.random.default_rng(seed)
    n_blocks = math.ceil(n_days / block_days)
    max_start = max(1, n_days - block_days + 1)
    offsets = np.arange(block_days, dtype=np.int32)[None, None, :]

    max_dds = np.empty(n_paths, dtype=np.float64)
    final_ret_pct = np.empty(n_paths, dtype=np.float64)
    monthly_ret_pct = np.empty(n_paths, dtype=np.float64)
    breach_fp_full = np.zeros(n_paths, dtype=bool)
    pass_6m = np.zeros(n_paths, dtype=bool)
    pass_12m = np.zeros(n_paths, dtype=bool)
    breach_6m = np.zeros(n_paths, dtype=bool)
    breach_12m = np.zeros(n_paths, dtype=bool)
    days_to_pass = np.full(n_paths, -1, dtype=np.int32)

    months_in_window = max(n_days / 30.4375, 1.0)
    horizon_6m = min(n_days, 183)
    horizon_12m = min(n_days, 365)

    done = 0
    while done < n_paths:
        bs = min(chunk_paths, n_paths - done)
        starts = rng.integers(0, max_start, size=(bs, n_blocks, 1), dtype=np.int32)
        idx = (starts + offsets).reshape(bs, -1)[:, :n_days]
        sampled = daily_r_weighted[idx]  # (bs, n_days), daily fractional returns

        # Compounding curve for full-horizon DD & return
        eq = np.cumprod(np.maximum(1.0 + sampled, 1e-6), axis=1)
        eq_full = np.concatenate([np.ones((bs, 1)), eq], axis=1)
        peaks = np.maximum.accumulate(eq_full, axis=1)
        dd_pct = ((peaks - eq_full) / np.maximum(peaks, 1e-9)) * 100.0
        max_dds[done : done + bs] = np.max(dd_pct, axis=1)
        end_mult = eq[:, -1]
        final_ret_pct[done : done + bs] = (end_mult - 1.0) * 100.0
        monthly_ret_pct[done : done + bs] = (
            np.power(np.maximum(end_mult, 1e-6), 1.0 / months_in_window) - 1.0
        ) * 100.0

        # Static 10% loss from initial OR daily loss >= 5% (trade-close only)
        static_breach = np.min(eq, axis=1) <= (1.0 - FP_MAX_TOTAL_LOSS_PCT)
        daily_breach = np.min(sampled, axis=1) <= -FP_DAILY_LOSS_PCT
        breach_fp_full[done : done + bs] = static_breach | daily_breach

        # Phase 1 -> Phase 2 sequential simulation (FundingPips 2-Step, $50k flat sizing per phase)
        # Note: daily_r_weighted[t] is fractional PnL on $50k balance; use flat-risk within phase
        # for exact prop rules ($4k P1 target, $2.5k P2 target, dynamic -5% * bal daily, $5k static floor).
        for p_local in range(bs):
            row = sampled[p_local]
            p_global = done + p_local
            bal = INITIAL_EQUITY_USD
            phase = 1
            active_days_phase = 0
            breached = False
            passed_day = -1
            limit = min(n_days, max(horizon_12m, 365))
            for d_i in range(limit):
                ret_d = float(row[d_i])
                if ret_d != 0.0:
                    active_days_phase += 1
                pnl_d = INITIAL_EQUITY_USD * ret_d
                # Daily loss limit vs max(open_bal, open_eq=open_bal) -> trade-close-only
                if pnl_d <= -FP_DAILY_LOSS_PCT * bal:
                    breached = True
                    if d_i < horizon_6m:
                        breach_6m[p_global] = True
                    breach_12m[p_global] = True
                    break
                bal += pnl_d
                if bal <= INITIAL_EQUITY_USD * (1.0 - FP_MAX_TOTAL_LOSS_PCT):
                    breached = True
                    if d_i < horizon_6m:
                        breach_6m[p_global] = True
                    breach_12m[p_global] = True
                    break
                if phase == 1:
                    if (
                        bal >= INITIAL_EQUITY_USD * (1.0 + FP_P1_TARGET_PCT)
                        and active_days_phase >= FP_MIN_TRADING_DAYS
                    ):
                        phase = 2
                        bal = INITIAL_EQUITY_USD
                        active_days_phase = 0
                else:
                    if (
                        bal >= INITIAL_EQUITY_USD * (1.0 + FP_P2_TARGET_PCT)
                        and active_days_phase >= FP_MIN_TRADING_DAYS
                    ):
                        passed_day = d_i + 1
                        break
            if not breached and passed_day > 0:
                days_to_pass[p_global] = passed_day
                if passed_day <= horizon_6m:
                    pass_6m[p_global] = True
                if passed_day <= horizon_12m:
                    pass_12m[p_global] = True

        done += bs

    neg_daily_all = np.maximum(-daily_r_weighted * 100.0, 0.0)
    active_mask = daily_r_weighted != 0.0
    neg_daily_active = (
        np.maximum(-daily_r_weighted[active_mask] * 100.0, 0.0)
        if np.any(active_mask)
        else np.array([0.0])
    )
    pass_days_valid = days_to_pass[days_to_pass > 0]

    # Empirical flat & compounding metrics
    emp_eq = np.cumprod(np.maximum(1.0 + daily_r_weighted, 1e-6))
    emp_eq_full = np.concatenate([[1.0], emp_eq])
    emp_peaks = np.maximum.accumulate(emp_eq_full)
    emp_max_dd = float(
        np.max(((emp_peaks - emp_eq_full) / np.maximum(emp_peaks, 1e-9)) * 100.0)
    )
    emp_total_ret_pct = float((emp_eq[-1] - 1.0) * 100.0)
    emp_mean_monthly_flat_pct = float(np.mean(daily_r_weighted) * 30.4375 * 100.0)
    emp_cagr_monthly_pct = float(
        (math.pow(max(emp_eq[-1], 1e-6), 1.0 / months_in_window) - 1.0) * 100.0
    )

    p50_dd = float(np.percentile(max_dds, 50))
    p95_dd = float(np.percentile(max_dds, 95))
    p99_dd = float(np.percentile(max_dds, 99))
    med_monthly_pct = float(np.median(monthly_ret_pct))
    mean_monthly_pct = float(np.mean(monthly_ret_pct))

    return {
        "mc_paths": n_paths,
        "mc_block_days": block_days,
        "mc_seed": seed,
        "intraday_floating_caveat": "MC_INTRADAY_FLOATING:UNAVAILABLE_TRADE_CLOSE_ONLY",
        "window_days": n_days,
        "window_months": round(months_in_window, 2),
        "emp_total_ret_pct": round(emp_total_ret_pct, 2),
        "emp_max_dd_pct": round(emp_max_dd, 2),
        "emp_mean_monthly_flat_pct": round(emp_mean_monthly_flat_pct, 3),
        "emp_mean_monthly_flat_usd": round(
            INITIAL_EQUITY_USD * emp_mean_monthly_flat_pct / 100.0, 2
        ),
        "emp_cagr_monthly_pct": round(emp_cagr_monthly_pct, 3),
        "mc_median_monthly_pct": round(med_monthly_pct, 3),
        "mc_median_monthly_usd": round(INITIAL_EQUITY_USD * med_monthly_pct / 100.0, 2),
        "mc_mean_monthly_pct": round(mean_monthly_pct, 3),
        "mc_mean_monthly_usd": round(INITIAL_EQUITY_USD * mean_monthly_pct / 100.0, 2),
        "mc_median_total_ret_pct": round(float(np.median(final_ret_pct)), 2),
        "mc_p50_max_dd_pct": round(p50_dd, 2),
        "mc_p95_max_dd_pct": round(p95_dd, 2),
        "mc_p99_max_dd_pct": round(p99_dd, 2),
        "p99_daily_loss_all_days_pct": round(
            float(np.percentile(neg_daily_all, 99)), 3
        ),
        "p99_daily_loss_active_days_pct": round(
            float(np.percentile(neg_daily_active, 99)), 3
        ),
        "worst_day_loss_pct": round(float(np.max(neg_daily_all)), 3),
        "p_breach_fp_full_pct": round(float(np.mean(breach_fp_full) * 100.0), 2),
        "p_breach_fp_6m_pct": round(float(np.mean(breach_6m) * 100.0), 2),
        "p_breach_fp_12m_pct": round(float(np.mean(breach_12m) * 100.0), 2),
        "p_pass_p1_p2_6m_pct": round(float(np.mean(pass_6m) * 100.0), 2),
        "p_pass_p1_p2_12m_pct": round(float(np.mean(pass_12m) * 100.0), 2),
        "median_days_to_pass_p1_p2": (
            int(np.median(pass_days_valid)) if len(pass_days_valid) else None
        ),
        "pass_internal_p95_dd_lt_6": p95_dd < INTERNAL_P95_DD_GUARDRAIL_PCT,
    }


def _run_portfolio_scenario(
    *,
    label: str,
    sleeves: dict[str, list[SimpleTrade] | list[AnchorTrade]],
    start_dt: datetime,
    end_dt: datetime,
    risk_levels: tuple[float, ...] = (0.0020, 0.0030, 0.0040, 0.0050),
) -> dict[str, Any]:
    """Run portfolio correlation + multi-risk Monte Carlo on full & OOS windows."""
    dates_all, _ = _daily_r_series([], start_dt, end_dt)
    sleeve_names = list(sleeves.keys())
    daily_map: dict[str, np.ndarray] = {}
    for sname, trs in sleeves.items():
        _, arr = _daily_r_series(trs, start_dt, end_dt)
        daily_map[sname] = arr

    oos_start_str = "2024-01-01"
    oos_mask = np.array([d >= oos_start_str for d in dates_all], dtype=bool)
    span_all_weeks = len(dates_all) / 7.0
    span_oos_weeks = int(np.sum(oos_mask)) / 7.0
    total_trades_all = sum(len(trs) for trs in sleeves.values())
    total_trades_oos = sum(
        sum(1 for t in trs if t.entry_epoch >= EPOCH_2024) for trs in sleeves.values()
    )

    # Correlation & downside correlation matrices (daily R, full & OOS)
    corr_all: dict[str, dict[str, float | None]] = {}
    dcorr_all: dict[str, dict[str, float | None]] = {}
    corr_oos: dict[str, dict[str, float | None]] = {}
    dcorr_oos: dict[str, dict[str, float | None]] = {}
    for a in sleeve_names:
        corr_all[a] = {}
        dcorr_all[a] = {}
        corr_oos[a] = {}
        dcorr_oos[a] = {}
        for b in sleeve_names:
            corr_all[a][b] = _corr_pair(daily_map[a], daily_map[b])
            dcorr_all[a][b] = _downside_corr_pair(daily_map[a], daily_map[b])
            corr_oos[a][b] = _corr_pair(daily_map[a][oos_mask], daily_map[b][oos_mask])
            dcorr_oos[a][b] = _downside_corr_pair(
                daily_map[a][oos_mask], daily_map[b][oos_mask]
            )

    by_risk: dict[str, Any] = {}
    for r_pct in risk_levels:
        rk_key = f"{r_pct * 100:.2f}%"
        port_daily_all = np.zeros(len(dates_all), dtype=float)
        for s in sleeve_names:
            port_daily_all += daily_map[s] * r_pct
        port_daily_oos = port_daily_all[oos_mask]
        by_risk[rk_key] = {
            "risk_per_trade_pct": round(r_pct * 100.0, 2),
            "full_2020_2026": _block_bootstrap_mc_portfolio(port_daily_all),
            "oos_2024_2026": _block_bootstrap_mc_portfolio(port_daily_oos),
        }

    # Find highest risk level keeping MC p95 DD < 6.0% on BOTH full and OOS (conservative)
    safe_full = [
        k
        for k, v in by_risk.items()
        if v["full_2020_2026"]["pass_internal_p95_dd_lt_6"]
    ]
    best_safe_key = safe_full[-1] if safe_full else None
    gap_to_target: dict[str, Any] | None = None
    if best_safe_key is not None:
        bf = by_risk[best_safe_key]["full_2020_2026"]
        bo = by_risk[best_safe_key]["oos_2024_2026"]
        gap_to_target = {
            "max_safe_risk_level_full_p95_lt_6": best_safe_key,
            "full_median_monthly_pct": bf["mc_median_monthly_pct"],
            "full_median_monthly_usd": bf["mc_median_monthly_usd"],
            "full_gap_to_2_0_pct": round(
                TARGET_MONTHLY_LOW_PCT - bf["mc_median_monthly_pct"], 3
            ),
            "full_gap_to_3_0_pct": round(
                TARGET_MONTHLY_HIGH_PCT - bf["mc_median_monthly_pct"], 3
            ),
            "oos_median_monthly_pct": bo["mc_median_monthly_pct"],
            "oos_median_monthly_usd": bo["mc_median_monthly_usd"],
            "oos_gap_to_2_0_pct": round(
                TARGET_MONTHLY_LOW_PCT - bo["mc_median_monthly_pct"], 3
            ),
            "oos_gap_to_3_0_pct": round(
                TARGET_MONTHLY_HIGH_PCT - bo["mc_median_monthly_pct"], 3
            ),
            "oos_p95_max_dd_pct": bo["mc_p95_max_dd_pct"],
            "full_p95_max_dd_pct": bf["mc_p95_max_dd_pct"],
        }

    return {
        "scenario": label,
        "sleeves": sleeve_names,
        "n_days_full": len(dates_all),
        "n_days_oos": int(np.sum(oos_mask)),
        "total_trades_full": total_trades_all,
        "trades_per_week_full": round(total_trades_all / max(span_all_weeks, 1.0), 2),
        "trades_per_month_full": round(
            total_trades_all / max(len(dates_all) / 30.4375, 1.0), 2
        ),
        "total_trades_oos": total_trades_oos,
        "trades_per_week_oos": round(total_trades_oos / max(span_oos_weeks, 1.0), 2),
        "trades_per_month_oos": round(
            total_trades_oos / max(int(np.sum(oos_mask)) / 30.4375, 1.0), 2
        ),
        "corr_matrix_all": corr_all,
        "downside_corr_matrix_all": dcorr_all,
        "corr_matrix_oos": corr_oos,
        "downside_corr_matrix_oos": dcorr_oos,
        "risk_sweep": by_risk,
        "gap_vs_target_2_to_3_pct": gap_to_target,
    }


def _print_and_save_summary(report: dict[str, Any], out_dir: Path) -> None:
    lines: list[str] = []
    t1 = report["tahap1_xauusd_anchor"]
    b = t1["before_no_gap_all"]
    a = t1["after_gap_adjusted_all"]
    d = t1["delta_all"]
    ge = t1["gap_events_summary"]
    lines.append(
        "=== TAHAP 1: XAUUSD H4 ANCHOR GAP-FILL AUDIT (SWING $10/lot + SWAP) ==="
    )
    lines.append(
        f"Parity vs 57b75e7 (no-gap): exact_match={t1['parity_check_vs_57b75e7']['exact_match']} "
        f"(n={t1['parity_check_vs_57b75e7']['anchor_nogap_n']}, sumR={t1['parity_check_vs_57b75e7']['anchor_nogap_sum_r']})"
    )
    lines.append(
        f"BEFORE (no gap) : n={b['n']} WR={b['win_rate_pct']}% meanR={b['mean_net_r']:+.4f} "
        f"sumR={b['sum_net_r']:+.3f} PF={b['pf']} maxDD={b['max_dd_r']:.3f}R rec={b['recovery_factor']}"
    )
    lines.append(
        f"AFTER  (gap SL) : n={a['n']} WR={a['win_rate_pct']}% meanR={a['mean_net_r']:+.4f} "
        f"sumR={a['sum_net_r']:+.3f} PF={a['pf']} maxDD={a['max_dd_r']:.3f}R rec={a['recovery_factor']}"
    )
    lines.append(
        f"DELTA           : dn={d['delta_n']} dWR={d['delta_wr_pct']:+.2f}% dMeanR={d['delta_mean_net_r']:+.4f} "
        f"dSumR={d['delta_sum_net_r']:+.3f} dPF={d['delta_pf']:+.3f} dMaxDD={d['delta_max_dd_r']:+.3f}R"
    )
    lines.append(
        f"Gap events: count={ge['count']} total_gap_slip_r={ge['total_gap_slip_r']:.3f} "
        f"worst={ge['worst_event']}"
    )
    lines.append("Yearly delta (sum_net_r):")
    for yr, yb in t1["by_year_comparison"].items():
        bs = yb["before"].get("sum_net_r", 0.0)
        as_ = yb["after"].get("sum_net_r", 0.0)
        lines.append(
            f"  {yr}: before={bs:+6.3f}R -> after={as_:+6.3f}R (delta={yb['delta_sum_r']:+.3f}R)"
        )

    lines.append("\n=== TAHAP 2: FALSIFICATION SUMMARY (5 GATES) ===")
    for c_key, c_rep in report["tahap2_candidates"].items():
        g1 = c_rep["gate1_oos_wfa"]
        g2 = c_rep["gate2_plateau"]
        g3 = c_rep["gate3_cost_stress"]
        g4 = c_rep["gate4_symmetry_corr"]
        g5 = c_rep["gate5_verdict"]
        s_is = g1["is_2020_2023"]
        s_oos = g1["oos_2024_2026"]
        y25 = g1["by_year"].get("2025", {})
        c15 = g3["primary"]["combined_1_5x"]["oos"]
        c20 = g3["primary"]["combined_2_0x"]["oos"]
        lines.append(
            f"\n[{c_key}] VERDICT={g5['verdict']} | primary={c_rep['primary_cost_label']}"
        )
        lines.append(
            f"  IS  2020-23: n={s_is['n']} ({s_is['trades_per_week']}/w) WR={s_is['win_rate_pct']}% "
            f"meanR={s_is['mean_net_r']:+.4f} sumR={s_is['sum_net_r']:+.2f} PF={s_is['pf']} DD={s_is['max_dd_r']:.2f}R"
        )
        lines.append(
            f"  OOS 2024-26: n={s_oos['n']} ({s_oos['trades_per_week']}/w) WR={s_oos['win_rate_pct']}% "
            f"avgW={s_oos['avg_win_r']:+.3f} avgL={s_oos['avg_loss_r']:+.3f} payoff={s_oos['realized_payoff_ratio']} "
            f"meanR={s_oos['mean_net_r']:+.4f} sumR={s_oos['sum_net_r']:+.2f} PF={s_oos['pf']} "
            f"DD={s_oos['max_dd_r']:.2f}R Rec={s_oos['recovery_factor']} swapR={s_oos['total_swap_r']:+.2f} gapR={s_oos['total_gap_slip_r']:.2f}"
        )
        lines.append(
            f"  2025 choppy: n={y25.get('n', 0)} WR={y25.get('win_rate_pct', 0)}% "
            f"meanR={y25.get('mean_net_r', 0):+.4f} sumR={y25.get('sum_net_r', 0):+.2f} PF={y25.get('pf')}"
        )
        lines.append(
            f"  G2 Plateau : pass={g2['pass']} cells={g2['n_cells']} pos={g2['positive_oos_frac'] * 100:.1f}% "
            f"medPF={g2['median_oos_pf']} medMeanR={g2['median_oos_mean_net_r']:+.4f}"
        )
        lines.append(
            f"  G3 Stress  : pass={g3['pass']} | 1.5x OOS meanR={c15['mean_net_r']:+.4f} PF={c15['pf']} "
            f"| 2.0x OOS meanR={c20['mean_net_r']:+.4f} PF={c20['pf']}"
        )
        if g3["alt_cost_comparison"] is not None:
            ac = g3["alt_cost_comparison"]
            ao = ac["oos"]
            ac15 = ac["stress"]["combined_1_5x"]["oos"]
            ac20 = ac["stress"]["combined_2_0x"]["oos"]
            lines.append(
                f"  Alt Cost   : {ac['label']} | OOS n={ao['n']} meanR={ao['mean_net_r']:+.4f} PF={ao['pf']} "
                f"| 1.5x={ac15['mean_net_r']:+.4f}/PF={ac15['pf']} | 2.0x={ac20['mean_net_r']:+.4f}/PF={ac20['pf']}"
            )
        ds_all = g4["downside_stats_xau_neg_all"]
        ds_oos = g4["downside_stats_xau_neg_oos"]
        lines.append(
            f"  G4 Sym/Corr: L_OOS={g4['oos_long']['mean_net_r']:+.4f}(n={g4['oos_long']['n']},PF={g4['oos_long']['pf']}) "
            f"S_OOS={g4['oos_short']['mean_net_r']:+.4f}(n={g4['oos_short']['n']},PF={g4['oos_short']['pf']}) "
            f"| corrXAU_all={g4['corr_xau_daily_all']} down_xau_neg={ds_all['corr_when_anchor_neg']} "
            f"(meanR|xau<0={ds_all['mean_cand_r_when_anchor_neg']:+.4f}) "
            f"| corrXAU_oos={g4['corr_xau_daily_oos']} down_xau_neg_oos={ds_oos['corr_when_anchor_neg']} "
            f"(jointNeg={ds_oos['joint_neg_days']}/{ds_oos['n_anchor_neg_days']}={ds_oos['pct_cand_neg_when_anchor_neg']:.1f}%)"
        )
        lines.append(f"  G5 Fails   : {g5['reasons_fail']} | Caveats: {g5['caveats']}")
        for vk, vv in c_rep["variants_comparison"].items():
            vo = vv["oos"]
            lines.append(
                f"    Variant {vk}: OOS n={vo['n']} meanR={vo['mean_net_r']:+.4f} PF={vo['pf']} "
                f"DD={vo['max_dd_r']:.2f}R swapR={vo['total_swap_r']:+.2f} "
                f"1.5x={vv['combined_1_5x_oos']['mean_net_r']:+.4f} "
                f"L={vv['oos_long']['mean_net_r']:+.3f} S={vv['oos_short']['mean_net_r']:+.3f}"
            )

    lines.append(
        "\n=== TAHAP 2B: NO-TP OPTIONS FULL 5-GATE AUDIT (EXPLICIT PROMPT OPTION) ==="
    )
    for n_key, n_rep in report.get("tahap2_no_tp_options_5gate_audit", {}).items():
        g1 = n_rep["gate1_oos_wfa"]
        g2 = n_rep["gate2_plateau"]
        g3 = n_rep["gate3_cost_stress"]
        g4 = n_rep["gate4_symmetry_corr"]
        g5 = n_rep["gate5_verdict"]
        s_is, s_oos = g1["is_2020_2023"], g1["oos_2024_2026"]
        y25 = g1["by_year"].get("2025", {})
        c15 = g3["primary"]["combined_1_5x"]["oos"]
        c20 = g3["primary"]["combined_2_0x"]["oos"]
        lines.append(
            f"\n[{n_key}] VERDICT={g5['verdict']} | primary={n_rep['primary_cost_label']}"
        )
        lines.append(
            f"  IS  2020-23: n={s_is['n']} WR={s_is['win_rate_pct']}% meanR={s_is['mean_net_r']:+.4f} "
            f"PF={s_is['pf']} DD={s_is['max_dd_r']:.2f}R"
        )
        lines.append(
            f"  OOS 2024-26: n={s_oos['n']} WR={s_oos['win_rate_pct']}% avgW={s_oos['avg_win_r']:+.3f} "
            f"avgL={s_oos['avg_loss_r']:+.3f} payoff={s_oos['realized_payoff_ratio']} "
            f"meanR={s_oos['mean_net_r']:+.4f} PF={s_oos['pf']} DD={s_oos['max_dd_r']:.2f}R "
            f"Rec={s_oos['recovery_factor']} 2025={y25.get('mean_net_r', 0):+.4f}(PF={y25.get('pf')})"
        )
        lines.append(
            f"  G2 Plateau : pass={g2['pass']} cells={g2['n_cells']} pos={g2['positive_oos_frac'] * 100:.1f}% "
            f"medPF={g2['median_oos_pf']} medMeanR={g2['median_oos_mean_net_r']:+.4f}"
        )
        lines.append(
            f"  G3 Stress  : pass={g3['pass']} | 1.5x={c15['mean_net_r']:+.4f}/PF={c15['pf']} | 2.0x={c20['mean_net_r']:+.4f}/PF={c20['pf']}"
        )
        if g3["alt_cost_comparison"] is not None:
            ac = g3["alt_cost_comparison"]
            ao = ac["oos"]
            ac15 = ac["stress"]["combined_1_5x"]["oos"]
            ac20 = ac["stress"]["combined_2_0x"]["oos"]
            lines.append(
                f"  Alt Cost   : {ac['label']} | OOS meanR={ao['mean_net_r']:+.4f} PF={ao['pf']} "
                f"| 1.5x={ac15['mean_net_r']:+.4f}/PF={ac15['pf']} | 2.0x={ac20['mean_net_r']:+.4f}/PF={ac20['pf']}"
            )
        lines.append(
            f"  G4 Sym/Corr: L_OOS={g4['oos_long']['mean_net_r']:+.4f}(n={g4['oos_long']['n']},PF={g4['oos_long']['pf']}) "
            f"S_OOS={g4['oos_short']['mean_net_r']:+.4f}(n={g4['oos_short']['n']},PF={g4['oos_short']['pf']}) "
            f"| corrXAU_all={g4['corr_xau_daily_all']} corrXAU_oos={g4['corr_xau_daily_oos']}"
        )
        lines.append(f"  G5 Fails   : {g5['reasons_fail']} | Caveats: {g5['caveats']}")

    lines.append(
        "\n=== TAHAP 3: PORTFOLIO BLOCK BOOTSTRAP MC (5,000 PATHS, SEED 42, $50K FP 2-STEP) ==="
    )
    for sk, sr in report["tahap3_portfolios"].items():
        lines.append(
            f"\nScenario [{sk}] sleeves={sr['sleeves']} | "
            f"full={sr['trades_per_week_full']}/wk ({sr['trades_per_month_full']}/mo) | "
            f"oos={sr['trades_per_week_oos']}/wk ({sr['trades_per_month_oos']}/mo)"
        )
        for rk, rv in sr["risk_sweep"].items():
            f_ = rv["full_2020_2026"]
            o_ = rv["oos_2024_2026"]
            lines.append(
                f"  Risk {rk} FULL: med={f_['mc_median_monthly_pct']:+.2f}%/mo (${f_['mc_median_monthly_usd']:+.0f}) "
                f"p50/95/99DD={f_['mc_p50_max_dd_pct']:.2f}/{f_['mc_p95_max_dd_pct']:.2f}/{f_['mc_p99_max_dd_pct']:.2f}% "
                f"p99Day={f_['p99_daily_loss_active_days_pct']:.2f}% "
                f"breach={f_['p_breach_fp_full_pct']:.2f}% "
                f"pass6m/12m={f_['p_pass_p1_p2_6m_pct']:.1f}/{f_['p_pass_p1_p2_12m_pct']:.1f}% "
                f"medDays={f_['median_days_to_pass_p1_p2']} [<6%={f_['pass_internal_p95_dd_lt_6']}]"
            )
            lines.append(
                f"  Risk {rk} OOS : med={o_['mc_median_monthly_pct']:+.2f}%/mo (${o_['mc_median_monthly_usd']:+.0f}) "
                f"p50/95/99DD={o_['mc_p50_max_dd_pct']:.2f}/{o_['mc_p95_max_dd_pct']:.2f}/{o_['mc_p99_max_dd_pct']:.2f}% "
                f"p99Day={o_['p99_daily_loss_active_days_pct']:.2f}% "
                f"breach={o_['p_breach_fp_full_pct']:.2f}% "
                f"pass6m/12m={o_['p_pass_p1_p2_6m_pct']:.1f}/{o_['p_pass_p1_p2_12m_pct']:.1f}% "
                f"medDays={o_['median_days_to_pass_p1_p2']} [<6%={o_['pass_internal_p95_dd_lt_6']}]"
            )
        if sr["gap_vs_target_2_to_3_pct"] is not None:
            gt = sr["gap_vs_target_2_to_3_pct"]
            lines.append(
                f"  Gap vs 2-3%/mo (@ max safe {gt['max_safe_risk_level_full_p95_lt_6']}): "
                f"FULL={gt['full_median_monthly_pct']:+.2f}%/mo (gap {gt['full_gap_to_2_0_pct']:+.2f}..{gt['full_gap_to_3_0_pct']:+.2f}%) | "
                f"OOS={gt['oos_median_monthly_pct']:+.2f}%/mo (gap {gt['oos_gap_to_2_0_pct']:+.2f}..{gt['oos_gap_to_3_0_pct']:+.2f}%)"
            )

    summary = "\n".join(lines) + "\n"
    (out_dir / "summary.txt").write_text(summary, encoding="utf-8")
    print(summary)


def run_all(out_dir: Path = DEFAULT_OUT_DIR) -> dict[str, Any]:
    """Execute Stages 1, 2, and 3 sequentially and write artifacts to ``out_dir``."""
    out_dir.mkdir(parents=True, exist_ok=True)

    # ── Stage 1: XAUUSD H4 Anchor Gap-Fill Audit ──────────────────────────────
    t1_report, xau_anchor_trades = run_tahap1_xauusd_anchor(out_dir)

    # Shared portfolio date window (2020-01-01 .. min end across datasets)
    start_dt = datetime(2020, 1, 1, tzinfo=UTC)
    jpy_h1_df = load_ohlc_df(
        ROOT / "data" / "historical" / "usdjpym_2016_2026_h1.parquet",
        min_epoch=EPOCH_2020 - 60 * 86400,  # warmup buffer for ATR/rolling median
    )
    jpy_h4_df = load_ohlc_df(
        ROOT / "data" / "historical" / "usdjpym_2016_2026_h4.parquet",
        min_epoch=EPOCH_2020 - 120 * 86400,
    )
    ndx_h1_df = load_ohlc_df(
        ROOT / "data" / "historical" / "ustecm_2016_2026_h1.parquet",
        min_epoch=EPOCH_2020 - 60 * 86400,
    )

    shared_end_ep = min(
        xau_anchor_trades[-1].exit_epoch,
        int(jpy_h1_df["epoch"].iloc[-1]),
        int(jpy_h4_df["epoch"].iloc[-1]),
        int(ndx_h1_df["epoch"].iloc[-1]),
    )
    end_dt = datetime.fromtimestamp(shared_end_ep, tz=UTC)

    dates_all, xau_daily_all = _daily_r_series(xau_anchor_trades, start_dt, end_dt)
    oos_mask = np.array([d >= "2024-01-01" for d in dates_all], dtype=bool)
    xau_daily_oos = xau_daily_all[oos_mask]

    span_is_weeks = (EPOCH_2024 - EPOCH_2020) / (7.0 * 86400.0)

    # ── Stage 2, Candidate 1: USDJPY H1 SESSION_MOMENTUM (intraday-flat, 0 swap) ──
    jh1_o = jpy_h1_df["open"].to_numpy(dtype=float)
    jh1_h = jpy_h1_df["high"].to_numpy(dtype=float)
    jh1_l = jpy_h1_df["low"].to_numpy(dtype=float)
    jh1_c = jpy_h1_df["close"].to_numpy(dtype=float)
    jh1_ep = jpy_h1_df["epoch"].to_numpy(dtype=np.int64)
    jh1_atr = calculate_atr(
        jpy_h1_df["high"], jpy_h1_df["low"], jpy_h1_df["close"], 14
    ).to_numpy(dtype=float)
    jh1_span_all = (int(jh1_ep[-1]) - EPOCH_2020) / (7.0 * 86400.0)
    jh1_span_oos = (int(jh1_ep[-1]) - EPOCH_2024) / (7.0 * 86400.0)

    jpy_spec_swing = load_fp_simple_cost_spec("USDJPY", commission_usd_per_lot_rt=10.0)
    jpy_spec_std = load_fp_simple_cost_spec("USDJPY", commission_usd_per_lot_rt=5.0)

    c1_sig_base = build_london_session_momentum_signals(
        jpy_h1_df, jh1_atr, mom_threshold=0.75
    )
    c1_tr_swing = simulate_simple_trades(
        candidate_name="USDJPY_H1_SESSION_MOMENTUM_SWING10",
        o=jh1_o,
        h=jh1_h,
        l=jh1_l,
        c=jh1_c,
        atr=jh1_atr,
        epochs=jh1_ep,
        signals=c1_sig_base,
        spec=jpy_spec_swing,
        sl_atr=1.5,
        tp_atr=2.5,
        max_hold_bars=None,
        bar_seconds=3600,
        hard_intraday_flat=True,
        flat_schedule=FP_MASTER_FLAT_SCHEDULE,
        force_zero_swap=True,
        min_entry_epoch=EPOCH_2020,
    )
    c1_tr_std = simulate_simple_trades(
        candidate_name="USDJPY_H1_SESSION_MOMENTUM_STD5",
        o=jh1_o,
        h=jh1_h,
        l=jh1_l,
        c=jh1_c,
        atr=jh1_atr,
        epochs=jh1_ep,
        signals=c1_sig_base,
        spec=jpy_spec_std,
        sl_atr=1.5,
        tp_atr=2.5,
        max_hold_bars=None,
        bar_seconds=3600,
        hard_intraday_flat=True,
        flat_schedule=FP_MASTER_FLAT_SCHEDULE,
        force_zero_swap=True,
        min_entry_epoch=EPOCH_2020,
    )
    c1_tr_notp_swing = simulate_simple_trades(
        candidate_name="USDJPY_H1_SESSION_MOMENTUM_NOTP_SWING10",
        o=jh1_o,
        h=jh1_h,
        l=jh1_l,
        c=jh1_c,
        atr=jh1_atr,
        epochs=jh1_ep,
        signals=c1_sig_base,
        spec=jpy_spec_swing,
        sl_atr=1.5,
        tp_atr=None,
        max_hold_bars=None,
        bar_seconds=3600,
        hard_intraday_flat=True,
        flat_schedule=FP_MASTER_FLAT_SCHEDULE,
        force_zero_swap=True,
        min_entry_epoch=EPOCH_2020,
    )
    c1_tr_notp_std = simulate_simple_trades(
        candidate_name="USDJPY_H1_SESSION_MOMENTUM_NOTP_STD5",
        o=jh1_o,
        h=jh1_h,
        l=jh1_l,
        c=jh1_c,
        atr=jh1_atr,
        epochs=jh1_ep,
        signals=c1_sig_base,
        spec=jpy_spec_std,
        sl_atr=1.5,
        tp_atr=None,
        max_hold_bars=None,
        bar_seconds=3600,
        hard_intraday_flat=True,
        flat_schedule=FP_MASTER_FLAT_SCHEDULE,
        force_zero_swap=True,
        min_entry_epoch=EPOCH_2020,
    )
    # Plateau grid (±15-25% around mom=0.75, sl=1.5, tp=2.5 plus SL 1.25-2.0 and no-TP EOD)
    c1_plateau: list[dict[str, Any]] = []
    for mom_t in (0.60, 0.75, 0.90):
        sig_m = build_london_session_momentum_signals(
            jpy_h1_df, jh1_atr, mom_threshold=mom_t
        )
        for sl_a in (1.25, 1.50, 1.75, 2.00):
            for tp_a in (2.0, 2.5, 3.0, None):
                trs = simulate_simple_trades(
                    candidate_name="C1_GRID",
                    o=jh1_o,
                    h=jh1_h,
                    l=jh1_l,
                    c=jh1_c,
                    atr=jh1_atr,
                    epochs=jh1_ep,
                    signals=sig_m,
                    spec=jpy_spec_swing,
                    sl_atr=sl_a,
                    tp_atr=tp_a,
                    max_hold_bars=None,
                    bar_seconds=3600,
                    hard_intraday_flat=True,
                    flat_schedule=FP_MASTER_FLAT_SCHEDULE,
                    force_zero_swap=True,
                    min_entry_epoch=EPOCH_2024,
                )
                st = _trade_array_stats(trs, span_weeks=jh1_span_oos)
                c1_plateau.append(
                    {
                        "mom_thr": mom_t,
                        "sl_atr": sl_a,
                        "tp_atr": tp_a if tp_a is not None else "NONE_EOD",
                        "oos_n": st["n"],
                        "oos_mean_net_r": st["mean_net_r"],
                        "oos_pf": st["pf"],
                        "oos_max_dd_r": st["max_dd_r"],
                    }
                )
    _, c1_daily_all = _daily_r_series(c1_tr_swing, start_dt, end_dt)
    _, c1_notp_daily_all = _daily_r_series(c1_tr_notp_swing, start_dt, end_dt)
    c1_rep = _evaluate_candidate_full(
        name="USDJPY_H1_SESSION_MOMENTUM",
        trades_primary=c1_tr_swing,
        trades_alt_variants={
            "no_tp_eod_swing10": c1_tr_notp_swing,
            "no_tp_eod_std5": c1_tr_notp_std,
        },
        plateau_cells=c1_plateau,
        span_all_weeks=jh1_span_all,
        span_is_weeks=span_is_weeks,
        span_oos_weeks=jh1_span_oos,
        xau_daily_all=xau_daily_all,
        cand_daily_all=c1_daily_all,
        xau_daily_oos=xau_daily_oos,
        cand_daily_oos=c1_daily_all[oos_mask],
        primary_cost_label="Swing $10/lot (1.0bps) + probe 0.0619bps + slip 0.2bps + 0 swap",
        alt_cost_label="Standard $5/lot (0.5bps) + probe 0.0619bps + slip 0.2bps + 0 swap",
        alt_cost_trades=c1_tr_std,
    )
    c1_notp_plateau = [cell for cell in c1_plateau if cell["tp_atr"] == "NONE_EOD"]
    c1_notp_rep = _evaluate_candidate_full(
        name="USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD",
        trades_primary=c1_tr_notp_swing,
        trades_alt_variants={},
        plateau_cells=c1_notp_plateau,
        span_all_weeks=jh1_span_all,
        span_is_weeks=span_is_weeks,
        span_oos_weeks=jh1_span_oos,
        xau_daily_all=xau_daily_all,
        cand_daily_all=c1_notp_daily_all,
        xau_daily_oos=xau_daily_oos,
        cand_daily_oos=c1_notp_daily_all[oos_mask],
        primary_cost_label="Swing $10/lot (1.0bps) + probe 0.0619bps + slip 0.2bps + 0 swap (NO TP, EOD)",
        alt_cost_label="Standard $5/lot (0.5bps) + probe 0.0619bps + slip 0.2bps + 0 swap (NO TP, EOD)",
        alt_cost_trades=c1_tr_notp_std,
    )
    _write_trades_csv(
        out_dir / "c1_usdjpy_h1_session_momentum_swing10_trades.csv", c1_tr_swing
    )
    _write_trades_csv(
        out_dir / "c1_usdjpy_h1_session_momentum_notp_swing10_trades.csv",
        c1_tr_notp_swing,
    )

    # Free H1 array memory before next candidate
    del jpy_h1_df, jh1_o, jh1_h, jh1_l, jh1_c, jh1_ep, jh1_atr, c1_sig_base

    # ── Stage 2, Candidate 2: USDJPY H4 VOL_COMP_EXP (time-stop 4b, swap 3x Wed) ──
    jh4_o = jpy_h4_df["open"].to_numpy(dtype=float)
    jh4_h = jpy_h4_df["high"].to_numpy(dtype=float)
    jh4_l = jpy_h4_df["low"].to_numpy(dtype=float)
    jh4_c = jpy_h4_df["close"].to_numpy(dtype=float)
    jh4_ep = jpy_h4_df["epoch"].to_numpy(dtype=np.int64)
    jh4_atr = calculate_atr(
        jpy_h4_df["high"], jpy_h4_df["low"], jpy_h4_df["close"], 14
    ).to_numpy(dtype=float)
    jh4_span_all = (int(jh4_ep[-1]) - EPOCH_2020) / (7.0 * 86400.0)
    jh4_span_oos = (int(jh4_ep[-1]) - EPOCH_2024) / (7.0 * 86400.0)

    c2_sig_base = build_vol_comp_exp_signals(
        jh4_h, jh4_l, jh4_c, jh4_atr, pct_q=0.25, breakout_lb=10
    )
    c2_tr_swing = simulate_simple_trades(
        candidate_name="USDJPY_H4_VOL_COMP_EXP_SWING10",
        o=jh4_o,
        h=jh4_h,
        l=jh4_l,
        c=jh4_c,
        atr=jh4_atr,
        epochs=jh4_ep,
        signals=c2_sig_base,
        spec=jpy_spec_swing,
        sl_atr=1.5,
        tp_atr=3.0,
        max_hold_bars=4,
        bar_seconds=BAR_SECONDS_H4,
        hard_intraday_flat=False,
        force_zero_swap=False,
        min_entry_epoch=EPOCH_2020,
    )
    c2_tr_std = simulate_simple_trades(
        candidate_name="USDJPY_H4_VOL_COMP_EXP_STD5",
        o=jh4_o,
        h=jh4_h,
        l=jh4_l,
        c=jh4_c,
        atr=jh4_atr,
        epochs=jh4_ep,
        signals=c2_sig_base,
        spec=jpy_spec_std,
        sl_atr=1.5,
        tp_atr=3.0,
        max_hold_bars=4,
        bar_seconds=BAR_SECONDS_H4,
        hard_intraday_flat=False,
        force_zero_swap=False,
        min_entry_epoch=EPOCH_2020,
    )
    c2_tr_notp_swing = simulate_simple_trades(
        candidate_name="USDJPY_H4_VOL_COMP_EXP_NOTP_SWING10",
        o=jh4_o,
        h=jh4_h,
        l=jh4_l,
        c=jh4_c,
        atr=jh4_atr,
        epochs=jh4_ep,
        signals=c2_sig_base,
        spec=jpy_spec_swing,
        sl_atr=1.5,
        tp_atr=None,
        max_hold_bars=4,
        bar_seconds=BAR_SECONDS_H4,
        hard_intraday_flat=False,
        force_zero_swap=False,
        min_entry_epoch=EPOCH_2020,
    )
    c2_tr_mh6_swing = simulate_simple_trades(
        candidate_name="USDJPY_H4_VOL_COMP_EXP_MH6_SWING10",
        o=jh4_o,
        h=jh4_h,
        l=jh4_l,
        c=jh4_c,
        atr=jh4_atr,
        epochs=jh4_ep,
        signals=c2_sig_base,
        spec=jpy_spec_swing,
        sl_atr=1.5,
        tp_atr=3.0,
        max_hold_bars=6,
        bar_seconds=BAR_SECONDS_H4,
        hard_intraday_flat=False,
        force_zero_swap=False,
        min_entry_epoch=EPOCH_2020,
    )
    c2_plateau: list[dict[str, Any]] = []
    for pq in (0.20, 0.25, 0.30):
        sig_p = build_vol_comp_exp_signals(
            jh4_h, jh4_l, jh4_c, jh4_atr, pct_q=pq, breakout_lb=10
        )
        for sl_a in (1.25, 1.50, 1.75):
            for mh in (4, 5, 6):
                trs = simulate_simple_trades(
                    candidate_name="C2_GRID",
                    o=jh4_o,
                    h=jh4_h,
                    l=jh4_l,
                    c=jh4_c,
                    atr=jh4_atr,
                    epochs=jh4_ep,
                    signals=sig_p,
                    spec=jpy_spec_swing,
                    sl_atr=sl_a,
                    tp_atr=3.0,
                    max_hold_bars=mh,
                    bar_seconds=BAR_SECONDS_H4,
                    hard_intraday_flat=False,
                    force_zero_swap=False,
                    min_entry_epoch=EPOCH_2024,
                )
                st = _trade_array_stats(trs, span_weeks=jh4_span_oos)
                c2_plateau.append(
                    {
                        "pct_q": pq,
                        "sl_atr": sl_a,
                        "max_hold": mh,
                        "tp_atr": 3.0,
                        "oos_n": st["n"],
                        "oos_mean_net_r": st["mean_net_r"],
                        "oos_pf": st["pf"],
                        "oos_max_dd_r": st["max_dd_r"],
                    }
                )
    _, c2_daily_all = _daily_r_series(c2_tr_swing, start_dt, end_dt)
    c2_rep = _evaluate_candidate_full(
        name="USDJPY_H4_VOL_COMP_EXP",
        trades_primary=c2_tr_swing,
        trades_alt_variants={
            "no_tp_mh4_swing10": c2_tr_notp_swing,
            "tp3_mh6_swing10": c2_tr_mh6_swing,
        },
        plateau_cells=c2_plateau,
        span_all_weeks=jh4_span_all,
        span_is_weeks=span_is_weeks,
        span_oos_weeks=jh4_span_oos,
        xau_daily_all=xau_daily_all,
        cand_daily_all=c2_daily_all,
        xau_daily_oos=xau_daily_oos,
        cand_daily_oos=c2_daily_all[oos_mask],
        primary_cost_label="Swing $10/lot (1.0bps) + probe 0.0619bps + slip 0.2bps + swap(3x Wed)",
        alt_cost_label="Standard $5/lot (0.5bps) + probe 0.0619bps + slip 0.2bps + swap(3x Wed)",
        alt_cost_trades=c2_tr_std,
    )
    _write_trades_csv(
        out_dir / "c2_usdjpy_h4_vol_comp_exp_swing10_trades.csv", c2_tr_swing
    )

    del jpy_h4_df, jh4_o, jh4_h, jh4_l, jh4_c, jh4_ep, jh4_atr, c2_sig_base

    # ── Stage 2, Candidate 3: NDX100 H1 VOL_COMP_EXP (time-stop 8b, $0 comm) ──
    nh1_o = ndx_h1_df["open"].to_numpy(dtype=float)
    nh1_h = ndx_h1_df["high"].to_numpy(dtype=float)
    nh1_l = ndx_h1_df["low"].to_numpy(dtype=float)
    nh1_c = ndx_h1_df["close"].to_numpy(dtype=float)
    nh1_ep = ndx_h1_df["epoch"].to_numpy(dtype=np.int64)
    nh1_atr = calculate_atr(
        ndx_h1_df["high"], ndx_h1_df["low"], ndx_h1_df["close"], 14
    ).to_numpy(dtype=float)
    nh1_span_all = (int(nh1_ep[-1]) - EPOCH_2020) / (7.0 * 86400.0)
    nh1_span_oos = (int(nh1_ep[-1]) - EPOCH_2024) / (7.0 * 86400.0)

    ndx_spec_100 = load_fp_simple_cost_spec(
        "NAS100",
        commission_usd_per_lot_rt=0.0,
        spread_pts_override=100.0,
        use_fixed_spread_px=True,
    )
    ndx_spec_160 = load_fp_simple_cost_spec(
        "NAS100",
        commission_usd_per_lot_rt=0.0,
        spread_pts_override=160.0,
        use_fixed_spread_px=True,
    )

    c3_sig_base = build_vol_comp_exp_signals(
        nh1_h, nh1_l, nh1_c, nh1_atr, pct_q=0.25, breakout_lb=10
    )
    c3_tr_160 = simulate_simple_trades(
        candidate_name="NDX100_H1_VOL_COMP_EXP_160PTS",
        o=nh1_o,
        h=nh1_h,
        l=nh1_l,
        c=nh1_c,
        atr=nh1_atr,
        epochs=nh1_ep,
        signals=c3_sig_base,
        spec=ndx_spec_160,
        sl_atr=1.5,
        tp_atr=3.0,
        max_hold_bars=8,
        bar_seconds=3600,
        hard_intraday_flat=False,
        force_zero_swap=False,
        min_entry_epoch=EPOCH_2020,
    )
    c3_tr_100 = simulate_simple_trades(
        candidate_name="NDX100_H1_VOL_COMP_EXP_100PTS",
        o=nh1_o,
        h=nh1_h,
        l=nh1_l,
        c=nh1_c,
        atr=nh1_atr,
        epochs=nh1_ep,
        signals=c3_sig_base,
        spec=ndx_spec_100,
        sl_atr=1.5,
        tp_atr=3.0,
        max_hold_bars=8,
        bar_seconds=3600,
        hard_intraday_flat=False,
        force_zero_swap=False,
        min_entry_epoch=EPOCH_2020,
    )
    c3_tr_notp_160 = simulate_simple_trades(
        candidate_name="NDX100_H1_VOL_COMP_EXP_NOTP_160PTS",
        o=nh1_o,
        h=nh1_h,
        l=nh1_l,
        c=nh1_c,
        atr=nh1_atr,
        epochs=nh1_ep,
        signals=c3_sig_base,
        spec=ndx_spec_160,
        sl_atr=1.5,
        tp_atr=None,
        max_hold_bars=8,
        bar_seconds=3600,
        hard_intraday_flat=False,
        force_zero_swap=False,
        min_entry_epoch=EPOCH_2020,
    )
    c3_tr_flat_160 = simulate_simple_trades(
        candidate_name="NDX100_H1_VOL_COMP_EXP_FLAT_160PTS",
        o=nh1_o,
        h=nh1_h,
        l=nh1_l,
        c=nh1_c,
        atr=nh1_atr,
        epochs=nh1_ep,
        signals=c3_sig_base,
        spec=ndx_spec_160,
        sl_atr=1.5,
        tp_atr=3.0,
        max_hold_bars=8,
        bar_seconds=3600,
        hard_intraday_flat=True,
        flat_schedule=FP_MASTER_FLAT_SCHEDULE,
        force_zero_swap=True,
        min_entry_epoch=EPOCH_2020,
    )
    c3_tr_notp_100 = simulate_simple_trades(
        candidate_name="NDX100_H1_VOL_COMP_EXP_NOTP_100PTS",
        o=nh1_o,
        h=nh1_h,
        l=nh1_l,
        c=nh1_c,
        atr=nh1_atr,
        epochs=nh1_ep,
        signals=c3_sig_base,
        spec=ndx_spec_100,
        sl_atr=1.5,
        tp_atr=None,
        max_hold_bars=8,
        bar_seconds=3600,
        hard_intraday_flat=False,
        force_zero_swap=False,
        min_entry_epoch=EPOCH_2020,
    )
    c3_plateau: list[dict[str, Any]] = []
    c3_notp_plateau: list[dict[str, Any]] = []
    for pq in (0.20, 0.25, 0.30):
        sig_p = build_vol_comp_exp_signals(
            nh1_h, nh1_l, nh1_c, nh1_atr, pct_q=pq, breakout_lb=10
        )
        for sl_a in (1.25, 1.50, 1.75):
            for mh in (6, 8, 10):
                trs = simulate_simple_trades(
                    candidate_name="C3_GRID",
                    o=nh1_o,
                    h=nh1_h,
                    l=nh1_l,
                    c=nh1_c,
                    atr=nh1_atr,
                    epochs=nh1_ep,
                    signals=sig_p,
                    spec=ndx_spec_160,
                    sl_atr=sl_a,
                    tp_atr=3.0,
                    max_hold_bars=mh,
                    bar_seconds=3600,
                    hard_intraday_flat=False,
                    force_zero_swap=False,
                    min_entry_epoch=EPOCH_2024,
                )
                st = _trade_array_stats(trs, span_weeks=nh1_span_oos)
                c3_plateau.append(
                    {
                        "pct_q": pq,
                        "sl_atr": sl_a,
                        "max_hold": mh,
                        "tp_atr": 3.0,
                        "oos_n": st["n"],
                        "oos_mean_net_r": st["mean_net_r"],
                        "oos_pf": st["pf"],
                        "oos_max_dd_r": st["max_dd_r"],
                    }
                )
                trs_nt = simulate_simple_trades(
                    candidate_name="C3_NOTP_GRID",
                    o=nh1_o,
                    h=nh1_h,
                    l=nh1_l,
                    c=nh1_c,
                    atr=nh1_atr,
                    epochs=nh1_ep,
                    signals=sig_p,
                    spec=ndx_spec_160,
                    sl_atr=sl_a,
                    tp_atr=None,
                    max_hold_bars=mh,
                    bar_seconds=3600,
                    hard_intraday_flat=False,
                    force_zero_swap=False,
                    min_entry_epoch=EPOCH_2024,
                )
                st_nt = _trade_array_stats(trs_nt, span_weeks=nh1_span_oos)
                c3_notp_plateau.append(
                    {
                        "pct_q": pq,
                        "sl_atr": sl_a,
                        "max_hold": mh,
                        "tp_atr": "NONE_TS",
                        "oos_n": st_nt["n"],
                        "oos_mean_net_r": st_nt["mean_net_r"],
                        "oos_pf": st_nt["pf"],
                        "oos_max_dd_r": st_nt["max_dd_r"],
                    }
                )
    _, c3_daily_all = _daily_r_series(c3_tr_160, start_dt, end_dt)
    _, c3_notp_daily_all = _daily_r_series(c3_tr_notp_160, start_dt, end_dt)
    c3_rep = _evaluate_candidate_full(
        name="NDX100_H1_VOL_COMP_EXP",
        trades_primary=c3_tr_160,
        trades_alt_variants={
            "no_tp_mh8_160pts": c3_tr_notp_160,
            "intraday_flat_ny_160pts": c3_tr_flat_160,
        },
        plateau_cells=c3_plateau,
        span_all_weeks=nh1_span_all,
        span_is_weeks=span_is_weeks,
        span_oos_weeks=nh1_span_oos,
        xau_daily_all=xau_daily_all,
        cand_daily_all=c3_daily_all,
        xau_daily_oos=xau_daily_oos,
        cand_daily_oos=c3_daily_all[oos_mask],
        primary_cost_label="M15 median 160pts (1.60 idx pt fixed) + $0 comm + slip 0.18bps + swap(3x Fri)",
        alt_cost_label="Probe 100pts (1.00 idx pt fixed) + $0 comm + slip 0.18bps + swap(3x Fri)",
        alt_cost_trades=c3_tr_100,
    )
    c3_notp_rep = _evaluate_candidate_full(
        name="NDX100_H1_VOL_COMP_EXP_NO_TP_MH8",
        trades_primary=c3_tr_notp_160,
        trades_alt_variants={},
        plateau_cells=c3_notp_plateau,
        span_all_weeks=nh1_span_all,
        span_is_weeks=span_is_weeks,
        span_oos_weeks=nh1_span_oos,
        xau_daily_all=xau_daily_all,
        cand_daily_all=c3_notp_daily_all,
        xau_daily_oos=xau_daily_oos,
        cand_daily_oos=c3_notp_daily_all[oos_mask],
        primary_cost_label="M15 median 160pts (1.60 idx pt fixed) + $0 comm + slip 0.18bps + swap(3x Fri) (NO TP, MH8)",
        alt_cost_label="Probe 100pts (1.00 idx pt fixed) + $0 comm + slip 0.18bps + swap(3x Fri) (NO TP, MH8)",
        alt_cost_trades=c3_tr_notp_100,
    )
    _write_trades_csv(
        out_dir / "c3_ndx100_h1_vol_comp_exp_160pts_trades.csv", c3_tr_160
    )
    _write_trades_csv(
        out_dir / "c3_ndx100_h1_vol_comp_exp_notp_160pts_trades.csv", c3_tr_notp_160
    )

    del ndx_h1_df, nh1_o, nh1_h, nh1_l, nh1_c, nh1_ep, nh1_atr, c3_sig_base

    # Cross-candidate correlation matrix (daily R)
    cand_map: dict[str, list[SimpleTrade]] = {
        "USDJPY_H1_SESSION_MOMENTUM": c1_tr_swing,
        "USDJPY_H4_VOL_COMP_EXP": c2_tr_swing,
        "NDX100_H1_VOL_COMP_EXP": c3_tr_160,
    }
    candidates_rep: dict[str, Any] = {
        "USDJPY_H1_SESSION_MOMENTUM": c1_rep,
        "USDJPY_H4_VOL_COMP_EXP": c2_rep,
        "NDX100_H1_VOL_COMP_EXP": c3_rep,
    }

    # ── Stage 3: Portfolio Combinations & 5,000-Path Block Bootstrap MC ──────
    go_names = [
        k for k, v in candidates_rep.items() if v["gate5_verdict"]["verdict"] == "GO"
    ]
    cond_names = [
        k
        for k, v in candidates_rep.items()
        if v["gate5_verdict"]["verdict"] == "CONDITIONAL"
    ]

    portfolios: dict[str, Any] = {}
    portfolios["ANCHOR_ONLY_XAUUSD_H4"] = _run_portfolio_scenario(
        label="ANCHOR_ONLY_XAUUSD_H4",
        sleeves={"XAUUSD_H4": xau_anchor_trades},
        start_dt=start_dt,
        end_dt=end_dt,
    )
    if go_names:
        sl_go: dict[str, list[SimpleTrade] | list[AnchorTrade]] = {
            "XAUUSD_H4": xau_anchor_trades
        }
        for gn in go_names:
            sl_go[gn] = cand_map[gn]
        portfolios["XAUUSD_PLUS_GO"] = _run_portfolio_scenario(
            label="XAUUSD_PLUS_GO",
            sleeves=sl_go,
            start_dt=start_dt,
            end_dt=end_dt,
        )
    if cond_names:
        sl_gc: dict[str, list[SimpleTrade] | list[AnchorTrade]] = {
            "XAUUSD_H4": xau_anchor_trades
        }
        for gn in go_names + cond_names:
            sl_gc[gn] = cand_map[gn]
        portfolios["XAUUSD_PLUS_GO_AND_CONDITIONAL"] = _run_portfolio_scenario(
            label="XAUUSD_PLUS_GO_AND_CONDITIONAL",
            sleeves=sl_gc,
            start_dt=start_dt,
            end_dt=end_dt,
        )
    notp_audit_rep: dict[str, Any] = {
        "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD": c1_notp_rep,
        "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8": c3_notp_rep,
    }
    notp_go_map: dict[str, list[SimpleTrade]] = {}
    if c1_notp_rep["gate5_verdict"]["verdict"] == "GO":
        notp_go_map["USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD"] = c1_tr_notp_swing
    if c3_notp_rep["gate5_verdict"]["verdict"] == "GO":
        notp_go_map["NDX100_H1_VOL_COMP_EXP_NO_TP_MH8"] = c3_tr_notp_160

    if notp_go_map:
        sl_nt: dict[str, list[SimpleTrade] | list[AnchorTrade]] = {
            "XAUUSD_H4": xau_anchor_trades
        }
        for gn in go_names:
            sl_nt[gn] = cand_map[gn]
        for nk, ntr in notp_go_map.items():
            sl_nt[nk] = ntr
        portfolios["XAUUSD_PLUS_GO_PLUS_NOTP_OPTIONS"] = _run_portfolio_scenario(
            label="XAUUSD_PLUS_GO_PLUS_NOTP_OPTIONS",
            sleeves=sl_nt,
            start_dt=start_dt,
            end_dt=end_dt,
        )
    # Diagnostic all-4 reference (strictly labeled diagnostic, NOT production recommendation)
    all_sleeves: dict[str, list[SimpleTrade] | list[AnchorTrade]] = {
        "XAUUSD_H4": xau_anchor_trades,
        **cand_map,
    }
    portfolios["DIAGNOSTIC_ALL_4_REFERENCE"] = _run_portfolio_scenario(
        label="DIAGNOSTIC_ALL_4_REFERENCE",
        sleeves=all_sleeves,
        start_dt=start_dt,
        end_dt=end_dt,
    )

    report: dict[str, Any] = {
        "meta": {
            "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "script": "scripts/research_falsify_eda_top3.py",
            "account_usd": INITIAL_EQUITY_USD,
            "is_window": "2020-01-01..2023-12-31",
            "oos_window": f"2024-01-01..{end_dt.date().isoformat()}",
            "shared_portfolio_window": f"2020-01-01..{end_dt.date().isoformat()}",
            "mc_params": {
                "paths": MC_PATHS,
                "block_days": MC_BLOCK_DAYS,
                "seed": MC_SEED,
                "intraday_floating_caveat": "MC_INTRADAY_FLOATING:UNAVAILABLE_TRADE_CLOSE_ONLY",
            },
            "slippage_assumption": "ASSUMPTION_EXNESS_BASELINE (not live FundingPips fill verified)",
            "cost_specs_loaded": {
                "USDJPY_SWING10": asdict(jpy_spec_swing),
                "USDJPY_STD5": asdict(jpy_spec_std),
                "NDX100_160PTS": asdict(ndx_spec_160),
                "NDX100_100PTS": asdict(ndx_spec_100),
            },
            "go_candidates": go_names,
            "conditional_candidates": cond_names,
        },
        "tahap1_xauusd_anchor": t1_report,
        "tahap2_candidates": candidates_rep,
        "tahap2_no_tp_options_5gate_audit": notp_audit_rep,
        "tahap3_portfolios": portfolios,
    }

    (out_dir / "report.json").write_text(
        json.dumps(report, indent=2, allow_nan=False), encoding="utf-8"
    )
    _print_and_save_summary(report, out_dir)
    return report


if __name__ == "__main__":
    run_all()
