# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false
"""Read-only diagnostic anatomy audit for XAUUSD H4 Donchian-16 + BE_TRAIL_1_5.

Zero parameter optimization. Zero live/MT5 calls. Zero dummy data.
Reuses canonical bar loader, Donchian-16 signals, and FundingPips 50K cost SSOT
(`config/cost_models_fundingpips_50k.yaml`).

Outputs JSON + text summary to `data/research_eda_h1_h4/`.
"""

from __future__ import annotations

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

from engine.shared.cost_model import (
    InstrumentCostModel,
    IntradayFlatSchedule,
    compute_symmetrical_cost_r,
    count_business_rollovers,
    is_at_or_after_intraday_flat_open,
    is_intraday_flat_bar_close,
    load_cost_model,
)
from scripts.calibrate_xau_btc import EPOCH_2020, precompute_bars
from scripts.walkforward_long_horizon import RATES_CSV, _load_rate_regime_series

ROOT = Path(__file__).resolve().parents[1]
NY_TZ = ZoneInfo("America/New_York")
DEFAULT_PARQUET = ROOT / "data" / "historical" / "xauusdm_2015_2026_h4.parquet"
DEFAULT_EXNESS_YAML = ROOT / "config" / "cost_models.yaml"
DEFAULT_FP_YAML = ROOT / "config" / "cost_models_fundingpips_50k.yaml"
DEFAULT_OUT_DIR = ROOT / "data" / "research_eda_h1_h4"

BAR_SECONDS_H4 = 14400


@dataclass(frozen=True)
class AuditTrade:
    """Detailed single-trade diagnostic record for XAUUSD H4."""

    entry_epoch: int
    exit_epoch: int
    entry_utc: str
    exit_utc: str
    year: int
    entry_hour_utc: int
    entry_hour_ny: int
    session_label: str
    side: str
    close_reason: str
    hold_hours: float
    hold_bucket: str
    swap_units: int
    raw_r: float
    spread_slip_comm_r: float
    swap_r: float
    net_r: float
    mae_r: float
    mfe_r: float
    giveback_r: float


def _load_fp_xauusd_model(
    *,
    commission_usd_per_lot_rt: float,
    zero_swap: bool = False,
    intraday_flat: IntradayFlatSchedule | None = None,
) -> InstrumentCostModel:
    """Load XAUUSD cost model from FundingPips 50K SSOT YAML with optional diagnostic overrides."""
    raw = yaml.safe_load(DEFAULT_FP_YAML.read_text(encoding="utf-8"))
    blk = raw["instruments"]["XAUUSD"]
    ex_m = load_cost_model("XAUUSDm", config_path=DEFAULT_EXNESS_YAML)

    base_comm_bps = float(blk["commission_bps_rt"])
    base_comm_usd = float(blk["commission_usd_per_lot_rt_master_swing"])
    eff_comm_bps = base_comm_bps * (commission_usd_per_lot_rt / base_comm_usd)
    eff_slip_bps = float(blk["slippage_bps"]) + eff_comm_bps

    swap_long = 0.0 if zero_swap else float(blk["swap_long_bps_per_night"])
    swap_short = 0.0 if zero_swap else float(blk["swap_short_bps_per_night"])

    from dataclasses import replace

    prof = replace(ex_m.execution_profile, intraday_flat=intraday_flat)
    return InstrumentCostModel(
        symbol="XAUUSD",
        instrument_id="XAUUSD",
        asset_class=str(blk["asset_class"]),
        tick_size=float(blk["tick_size"]),
        contract_size=float(blk["contract_size"]),
        is_24_7=bool(blk["is_24_7"]),
        spread_bps=float(blk["spread_bps"]),
        slippage_bps=eff_slip_bps,
        swap_long_bps_per_night=swap_long,
        swap_short_bps_per_night=swap_short,
        swap_triple_day=int(blk["swap_triple_day"]),
        execution_profile=prof,
    )


def _session_from_ny_hour(hr_ny: int) -> str:
    if 18 <= hr_ny or hr_ny < 3:
        return "ASIA"
    if 3 <= hr_ny < 8:
        return "LONDON"
    if 8 <= hr_ny < 12:
        return "LDN_NY_OVERLAP"
    if 12 <= hr_ny < 17:
        return "NY_PM"
    return "ROLLOVER"


def _hold_bucket(hours: float) -> str:
    if hours < 12.0:
        return "<12h"
    if hours < 24.0:
        return "12-24h"
    if hours < 72.0:
        return "24-72h"
    return ">72h"


def simulate_xauusd_h4_detailed(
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
    hard_intraday_flat: bool = False,
    min_entry_epoch: int = EPOCH_2020,
) -> list[AuditTrade]:
    """Deterministic causal bar-by-bar simulator with MAE/MFE & granular close_reason."""
    n_bars = len(c)
    next_free = 0
    flat_sched = model.execution_profile.intraday_flat
    trades: list[AuditTrade] = []

    for i in range(n_bars - 2):
        if i < next_free:
            continue
        sig = int(signals[i])
        if sig == 0:
            continue
        entry_ep = int(epochs[i + 1])
        if entry_ep < min_entry_epoch:
            continue
        if (
            hard_intraday_flat
            and flat_sched is not None
            and (
                is_at_or_after_intraday_flat_open(entry_ep, flat_sched)
                or is_intraday_flat_bar_close(entry_ep, BAR_SECONDS_H4, flat_sched)
            )
        ):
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
        raw_r = 0.0
        exit_k = min(n_bars - 1, i + max_hold)
        close_reason = "MAX_HOLD"
        entry_dt_utc = datetime.fromtimestamp(entry_ep, tz=UTC)
        entry_date = entry_dt_utc.date()

        for k in range(i + 1, exit_k + 1):
            hk, lk, ok = float(h[k]), float(l[k]), float(o[k])
            ep_k = int(epochs[k])
            dt_k = datetime.fromtimestamp(ep_k, tz=UTC)

            if hard_intraday_flat and dt_k.date() > entry_date:
                raw_r = (sig * (ok - entry)) / sl_d
                exit_k = k
                close_reason = "INTRADAY_FLAT_GAP"
                break

            # Update MAE/MFE conservatively for intrabar path
            if sig == 1:
                adv = max(0.0, entry - lk)
                fav = max(0.0, hk - entry)
                max_adv_dist = max(max_adv_dist, adv)
                if lk <= stop_px:
                    raw_r = (stop_px - entry) / sl_d
                    exit_k = k
                    if not be_armed:
                        close_reason = "SL"
                    elif trail_moved_past_be:
                        close_reason = "TRAIL"
                    else:
                        close_reason = "BE"
                    break
                max_fav_dist = max(max_fav_dist, fav)
                if hk >= tp_px:
                    raw_r = rr_target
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
                adv = max(0.0, hk - entry)
                fav = max(0.0, entry - lk)
                max_adv_dist = max(max_adv_dist, adv)
                if hk >= stop_px:
                    raw_r = (entry - stop_px) / sl_d
                    exit_k = k
                    if not be_armed:
                        close_reason = "SL"
                    elif trail_moved_past_be:
                        close_reason = "TRAIL"
                    else:
                        close_reason = "BE"
                    break
                max_fav_dist = max(max_fav_dist, fav)
                if lk <= tp_px:
                    raw_r = rr_target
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

            if (
                hard_intraday_flat
                and flat_sched is not None
                and is_intraday_flat_bar_close(ep_k, BAR_SECONDS_H4, flat_sched)
            ):
                raw_r = (sig * (float(c[k]) - entry)) / sl_d
                exit_k = k
                close_reason = "INTRADAY_FLAT"
                break

        if close_reason == "MAX_HOLD":
            raw_r = (sig * (float(c[exit_k]) - entry)) / sl_d

        exit_ep = int(epochs[exit_k])
        exit_dt_utc = datetime.fromtimestamp(exit_ep, tz=UTC)
        entry_ny = entry_dt_utc.astimezone(NY_TZ)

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
        net_r = float(raw_r - tot1_r)
        mae_r = float(max_adv_dist / sl_d)
        mfe_r = float(max_fav_dist / sl_d)
        hold_h = float((exit_ep - entry_ep) / 3600.0)

        trades.append(
            AuditTrade(
                entry_epoch=entry_ep,
                exit_epoch=exit_ep,
                entry_utc=entry_dt_utc.strftime("%Y-%m-%d %H:%M"),
                exit_utc=exit_dt_utc.strftime("%Y-%m-%d %H:%M"),
                year=exit_dt_utc.year,
                entry_hour_utc=entry_dt_utc.hour,
                entry_hour_ny=entry_ny.hour,
                session_label=_session_from_ny_hour(entry_ny.hour),
                side="LONG" if sig == 1 else "SHORT",
                close_reason=close_reason,
                hold_hours=round(hold_h, 2),
                hold_bucket=_hold_bucket(hold_h),
                swap_units=int(units),
                raw_r=round(float(raw_r), 6),
                spread_slip_comm_r=round(float(c1_r), 6),
                swap_r=round(float(swap_r), 6),
                net_r=round(net_r, 6),
                mae_r=round(mae_r, 6),
                mfe_r=round(mfe_r, 6),
                giveback_r=round(mfe_r - net_r, 6),
            )
        )
        next_free = exit_k + 1

    return trades


def _stats_block(trades: list[AuditTrade]) -> dict[str, Any]:
    if not trades:
        return {"n": 0}
    net = np.array([t.net_r for t in trades], dtype=float)
    wins = net[net > 0]
    losses = net[net < 0]
    gross_win = float(np.sum(wins)) if len(wins) else 0.0
    gross_loss = float(abs(np.sum(losses))) if len(losses) else 0.0
    avg_win = float(np.mean(wins)) if len(wins) else 0.0
    avg_loss = float(np.mean(np.abs(losses))) if len(losses) else 0.0
    return {
        "n": len(trades),
        "win_rate_pct": round(float(len(wins) / len(net) * 100.0), 2),
        "avg_win_r": round(avg_win, 4),
        "avg_loss_r": round(-avg_loss, 4),
        "realized_payoff_ratio": (
            round(avg_win / avg_loss, 3) if avg_loss > 0.0 else None
        ),
        "mean_net_r": round(float(np.mean(net)), 4),
        "sum_net_r": round(float(np.sum(net)), 3),
        "pf": round(gross_win / gross_loss, 3) if gross_loss > 0.0 else None,
        "total_cost_r": round(float(sum(t.spread_slip_comm_r for t in trades)), 3),
        "total_swap_r": round(float(sum(t.swap_r for t in trades)), 3),
    }


def _quantile_summary(arr: np.ndarray) -> dict[str, float]:
    if len(arr) == 0:
        return {}
    return {
        "mean": round(float(np.mean(arr)), 4),
        "p25": round(float(np.percentile(arr, 25)), 4),
        "p50": round(float(np.percentile(arr, 50)), 4),
        "p75": round(float(np.percentile(arr, 75)), 4),
        "p90": round(float(np.percentile(arr, 90)), 4),
    }


def _daily_returns_map(trades: list[AuditTrade]) -> dict[str, float]:
    if not trades:
        return {}
    d0 = datetime.fromtimestamp(trades[0].exit_epoch, tz=UTC).date()
    d1 = datetime.fromtimestamp(trades[-1].exit_epoch, tz=UTC).date()
    out: dict[str, float] = {}
    cur = d0
    while cur <= d1:
        out[cur.isoformat()] = 0.0
        cur += timedelta(days=1)
    for t in trades:
        dk = datetime.fromtimestamp(t.exit_epoch, tz=UTC).date().isoformat()
        out[dk] = out.get(dk, 0.0) + float(t.net_r)
    return {k: round(v, 6) for k, v in out.items()}


def run_audit(out_dir: Path = DEFAULT_OUT_DIR) -> dict[str, Any]:
    """Run full read-only XAUUSD H4 diagnostic audit."""
    out_dir.mkdir(parents=True, exist_ok=True)
    rate_events = _load_rate_regime_series() if RATES_CSV.exists() else []
    df = pd.read_parquet(DEFAULT_PARQUET)
    xb = precompute_bars(
        df,
        lookbacks=(16,),
        is_24_7=False,
        rate_events=rate_events,
    )
    x_up, x_lo = xb.donchian[16]
    xs = np.zeros(len(xb.c), dtype=int)
    for i in range(140, len(xb.c)):
        if np.isfinite(x_up[i]) and xb.c[i] > x_up[i]:
            xs[i] = 1
        elif np.isfinite(x_lo[i]) and xb.c[i] < x_lo[i]:
            xs[i] = -1

    model_swing = _load_fp_xauusd_model(commission_usd_per_lot_rt=10.0)
    model_std = _load_fp_xauusd_model(commission_usd_per_lot_rt=5.0)
    flat_sched = IntradayFlatSchedule(
        timezone="America/New_York",
        weekday_cutoff_edt_hour=20,
        weekday_cutoff_edt_minute=30,
        weekday_cutoff_est_hour=21,
        weekday_cutoff_est_minute=30,
        friday_early_close_minutes=60,
    )
    model_intraday = _load_fp_xauusd_model(
        commission_usd_per_lot_rt=5.0,
        zero_swap=True,
        intraday_flat=flat_sched,
    )

    trades_swing = simulate_xauusd_h4_detailed(
        o=xb.o,
        h=xb.h,
        l=xb.l,
        c=xb.c,
        atr=xb.atr,
        epochs=xb.epochs,
        signals=xs,
        model=model_swing,
    )
    trades_std = simulate_xauusd_h4_detailed(
        o=xb.o,
        h=xb.h,
        l=xb.l,
        c=xb.c,
        atr=xb.atr,
        epochs=xb.epochs,
        signals=xs,
        model=model_std,
    )
    trades_intraday = simulate_xauusd_h4_detailed(
        o=xb.o,
        h=xb.h,
        l=xb.l,
        c=xb.c,
        atr=xb.atr,
        epochs=xb.epochs,
        signals=xs,
        model=model_intraday,
        hard_intraday_flat=True,
    )

    # Breakdowns on primary FundingPips Master Swing ($10/lot + swap)
    by_year: dict[str, Any] = {}
    for yr in sorted({t.year for t in trades_swing}):
        by_year[str(yr)] = _stats_block([t for t in trades_swing if t.year == yr])

    by_side = {
        "LONG": _stats_block([t for t in trades_swing if t.side == "LONG"]),
        "SHORT": _stats_block([t for t in trades_swing if t.side == "SHORT"]),
    }

    by_hour_utc = {
        f"{h:02d}": _stats_block([t for t in trades_swing if t.entry_hour_utc == h])
        for h in sorted({t.entry_hour_utc for t in trades_swing})
    }
    by_session = {
        s: _stats_block([t for t in trades_swing if t.session_label == s])
        for s in sorted({t.session_label for t in trades_swing})
    }
    by_close_reason = {
        r: _stats_block([t for t in trades_swing if t.close_reason == r])
        for r in sorted({t.close_reason for t in trades_swing})
    }
    by_hold_bucket = {
        b: _stats_block([t for t in trades_swing if t.hold_bucket == b])
        for b in ("<12h", "12-24h", "24-72h", ">72h")
    }

    mae_arr = np.array([t.mae_r for t in trades_swing], dtype=float)
    mfe_arr = np.array([t.mfe_r for t in trades_swing], dtype=float)
    gb_arr = np.array([t.giveback_r for t in trades_swing], dtype=float)

    n_all = len(trades_swing)
    mfe_roundtrip: dict[str, Any] = {}
    for thr in (1.0, 1.5, 2.0, 3.0):
        reached = [t for t in trades_swing if t.mfe_r >= thr]
        lost = [t for t in reached if t.net_r < 0.0]
        be_or_loss = [t for t in reached if t.net_r <= 0.05]
        mfe_roundtrip[f">={thr:.1f}R"] = {
            "reached_n": len(reached),
            "reached_pct": round(len(reached) / n_all * 100.0, 2) if n_all else 0.0,
            "ended_loss_n": len(lost),
            "ended_loss_pct_of_reached": (
                round(len(lost) / len(reached) * 100.0, 2) if reached else 0.0
            ),
            "ended_be_or_loss_n": len(be_or_loss),
            "ended_be_or_loss_pct_of_reached": (
                round(len(be_or_loss) / len(reached) * 100.0, 2) if reached else 0.0
            ),
        }

    report: dict[str, Any] = {
        "meta": {
            "source_parquet": str(DEFAULT_PARQUET.relative_to(ROOT)),
            "strategy": "XAUUSD H4 Donchian(16) SL=2.25*ATR TP=3.0R BE_TRAIL_1_5 max_hold=48",
            "period_start_utc": trades_swing[0].entry_utc if trades_swing else "",
            "period_end_utc": trades_swing[-1].exit_utc if trades_swing else "",
            "cost_basis_primary": "FundingPips Master Swing ($10/lot RT, spread=0.9204bps, slip=0.38bps ASSUMPTION, swap=-1.8963/+0.6980bps 3x Wed)",
        },
        "summary_comparison": {
            "fundingpips_swing_10usd_swap": _stats_block(trades_swing),
            "fundingpips_standard_5usd_swap": _stats_block(trades_std),
            "fundingpips_intraday_flat_5usd_noswap": _stats_block(trades_intraday),
        },
        "by_year_swing": by_year,
        "by_side_swing": by_side,
        "by_session_ny_swing": by_session,
        "by_hour_utc_swing": by_hour_utc,
        "by_close_reason_swing": by_close_reason,
        "by_hold_bucket_swing": by_hold_bucket,
        "mae_mfe_giveback_swing": {
            "mae_r": _quantile_summary(mae_arr),
            "mfe_r": _quantile_summary(mfe_arr),
            "giveback_r": _quantile_summary(gb_arr),
            "mfe_roundtrip_to_be_or_loss": mfe_roundtrip,
        },
    }

    (out_dir / "xauusd_h4_audit.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    (out_dir / "xauusd_h4_daily_returns.json").write_text(
        json.dumps(_daily_returns_map(trades_swing)), encoding="utf-8"
    )
    # Optional trade log for manual spot-check
    (out_dir / "xauusd_h4_trades_sample.json").write_text(
        json.dumps([asdict(t) for t in trades_swing[-20:]], indent=2), encoding="utf-8"
    )

    lines = [
        "=== XAUUSD H4 READ-ONLY DIAGNOSTIC AUDIT ===",
        f"Period: {report['meta']['period_start_utc']} -> {report['meta']['period_end_utc']}",
        "",
        "--- Cost & Holding Mode Comparison ---",
    ]
    for k, v in report["summary_comparison"].items():
        lines.append(
            f"{k:38s} | n={v['n']:3d} | WR={v['win_rate_pct']:5.2f}% | "
            f"meanR={v['mean_net_r']:+.4f} | sumR={v['sum_net_r']:+7.3f} | "
            f"PF={v['pf']} | swapR={v['total_swap_r']:+6.3f} | costR={v['total_cost_r']:6.3f}"
        )
    lines.append("\n--- By Year (Swing $10/lot + Swap) ---")
    for yr, v in by_year.items():
        mark = " <-- 2025" if yr == "2025" else ""
        lines.append(
            f"{yr} | n={v['n']:3d} | WR={v['win_rate_pct']:5.2f}% | "
            f"meanR={v['mean_net_r']:+.4f} | sumR={v['sum_net_r']:+6.3f} | PF={v['pf']}{mark}"
        )
    lines.append("\n--- By Side (Swing $10/lot + Swap) ---")
    for side, v in by_side.items():
        lines.append(
            f"{side:5s} | n={v['n']:3d} | WR={v['win_rate_pct']:5.2f}% | "
            f"avgW={v['avg_win_r']:+.4f} | avgL={v['avg_loss_r']:+.4f} | "
            f"payoff={v['realized_payoff_ratio']} | meanR={v['mean_net_r']:+.4f} | "
            f"PF={v['pf']} | swapR={v['total_swap_r']:+6.3f}"
        )
    lines.append("\n--- By Close Reason ---")
    for r, v in by_close_reason.items():
        lines.append(
            f"{r:10s} | n={v['n']:3d} | WR={v['win_rate_pct']:5.2f}% | "
            f"meanR={v['mean_net_r']:+.4f} | sumR={v['sum_net_r']:+7.3f}"
        )
    lines.append("\n--- By Hold Bucket ---")
    for b, v in by_hold_bucket.items():
        lines.append(
            f"{b:8s} | n={v['n']:3d} | WR={v['win_rate_pct']:5.2f}% | "
            f"meanR={v['mean_net_r']:+.4f} | sumR={v['sum_net_r']:+7.3f}"
        )
    lines.append("\n--- MAE / MFE / Giveback ---")
    for k in ("mae_r", "mfe_r", "giveback_r"):
        q = report["mae_mfe_giveback_swing"][k]
        lines.append(
            f"{k:10s} | mean={q['mean']:.3f} | p25={q['p25']:.3f} | p50={q['p50']:.3f} | "
            f"p75={q['p75']:.3f} | p90={q['p90']:.3f}"
        )
    lines.append("\n--- MFE Round-Trip to BE/Loss ---")
    for thr, v in mfe_roundtrip.items():
        lines.append(
            f"{thr:6s} | reached={v['reached_n']:3d} ({v['reached_pct']:5.1f}%) | "
            f"loss={v['ended_loss_n']:3d} ({v['ended_loss_pct_of_reached']:5.1f}%) | "
            f"be_or_loss={v['ended_be_or_loss_n']:3d} ({v['ended_be_or_loss_pct_of_reached']:5.1f}%)"
        )
    summary_text = "\n".join(lines) + "\n"
    (out_dir / "xauusd_h4_audit.txt").write_text(summary_text, encoding="utf-8")
    print(summary_text)
    return report


if __name__ == "__main__":
    run_audit()
