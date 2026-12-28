# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false
"""Read-only Exness Swap & Spread Audit for active XAUUSDm H4 and USTECm H1 profiles.

Reads verified MT5 broker specs directly from adapter contracts:
  * instruments/xauusd/adapter.yaml: swap_long=-477.8 pts, swap_short=0.0, 3x Wed (day=3),
    tick_size=0.001, spread median=200 pts ($0.20/oz)
  * instruments/nas100/adapter.yaml: swap_long_points=-583.2 pts, swap_short_points=0.0,
    3x Fri (day=5), tick_size=0.01, spread tick=90 pts (0.90 pt), m15 p50=112 pts (1.12 pt)

Never modifies strategy code, runtime configs, or databases. Writes data/swap_audit_xau_nas.json.
"""

from __future__ import annotations

import argparse
import json
import math
import random
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from scripts.calibrate_eur_nas import precompute_asset_bars
from scripts.calibrate_xau_btc import EPOCH_2020, EPOCH_2024, precompute_bars
from scripts.walkforward_long_horizon import RATES_CSV, _load_rate_regime_series

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "data" / "swap_audit_xau_nas.json"

MC_PATHS = 1000
MC_BLOCK = 5
MC_SEED = 42
INITIAL_EQUITY = 50_000.0


@dataclass(frozen=True)
class SwapSpec:
    """Verified Exness swap specification pinned from adapter.yaml."""

    symbol: str
    swap_long_points: float
    swap_short_points: float
    swap_rollover3days: int  # MT5 convention: 3=Wed, 5=Fri
    point_size: float
    source: str

    @property
    def triple_python_weekday(self) -> int:
        # MT5: 1=Mon..3=Wed..5=Fri -> Python weekday(): 0=Mon..2=Wed..4=Fri
        return self.swap_rollover3days - 1

    @property
    def long_px_per_night(self) -> float:
        return self.swap_long_points * self.point_size

    @property
    def short_px_per_night(self) -> float:
        return self.swap_short_points * self.point_size


XAU_SWAP = SwapSpec(
    symbol="XAUUSDm",
    swap_long_points=-477.8,
    swap_short_points=0.0,
    swap_rollover3days=3,  # Wednesday 3x
    point_size=0.001,
    source="instruments/xauusd/adapter.yaml (MT5 symbol_info 2026-12-11)",
)

NAS_SWAP = SwapSpec(
    symbol="USTECm",
    swap_long_points=-583.2,
    swap_short_points=0.0,
    swap_rollover3days=5,  # Friday 3x
    point_size=0.01,
    source="instruments/nas100/adapter.yaml (MT5 symbol_info 2026-12-10)",
)


def _r4(val: float | None) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return round(float(val), 4)


def _era(epoch_s: int) -> str:
    if epoch_s < EPOCH_2020:
        return "PRE_2020"
    if epoch_s < EPOCH_2024:
        return "DEV_2020_2023"
    return "RECENCY_2024_2026"


def _utc_session(hour: int) -> str:
    if 0 <= hour < 7:
        return "ASIA_00_06"
    if 7 <= hour < 13:
        return "LONDON_07_12"
    if 13 <= hour < 21:
        return "NY_13_20"
    return "LATE_21_23"


def count_rollovers(
    entry_epoch: int,
    exit_epoch: int,
    triple_python_weekday: int,
) -> tuple[int, int, int]:
    """Count (calendar_nights, triple_days, effective_swap_units) crossed between UTC dates.

    Each UTC midnight boundary crossed from d0 to d1 charges 1 rollover unit,
    or 3 units when the midnight corresponds to ``triple_python_weekday`` (Exness 3x day).
    """
    if exit_epoch <= entry_epoch:
        return 0, 0, 0
    d0: date = datetime.fromtimestamp(entry_epoch, tz=UTC).date()
    d1: date = datetime.fromtimestamp(exit_epoch, tz=UTC).date()
    nights = (d1 - d0).days
    if nights <= 0:
        return 0, 0, 0
    triple_hits = 0
    units = 0
    for offset in range(nights):
        wd = (d0 + timedelta(days=offset)).weekday()
        if wd == triple_python_weekday:
            triple_hits += 1
            units += 3
        else:
            units += 1
    return nights, triple_hits, units


def compute_swap_px(
    entry_epoch: int,
    exit_epoch: int,
    sig: int,
    spec: SwapSpec,
) -> tuple[float, int, int, int]:
    """Return (swap_px_signed, nights, triple_hits, swap_units). Negative = cost."""
    nights, triple_hits, units = count_rollovers(entry_epoch, exit_epoch, spec.triple_python_weekday)
    per_unit = spec.long_px_per_night if sig == 1 else spec.short_px_per_night
    return per_unit * units, nights, triple_hits, units


def block_mc_dd_50k(
    net_r_series: list[float],
    *,
    risk_pct: float,
    n_paths: int = MC_PATHS,
    block: int = MC_BLOCK,
    seed: int = MC_SEED,
) -> dict[str, Any]:
    """Circular block bootstrap Monte Carlo at $50k equity and given risk_pct (e.g. 0.0025)."""
    n = len(net_r_series)
    if n < 30:
        return {"status": "NO_DATA", "n_trades": n}
    rng = random.Random(seed)
    max_dds: list[float] = []
    final_nets: list[float] = []
    for _ in range(n_paths):
        seq: list[float] = []
        while len(seq) < n:
            start = rng.randrange(n)
            seq.extend(net_r_series[(start + k) % n] for k in range(block))
        eq = INITIAL_EQUITY
        peak = INITIAL_EQUITY
        worst_dd = 0.0
        for r in seq[:n]:
            eq *= 1.0 + risk_pct * r
            peak = max(peak, eq)
            if peak > 0:
                worst_dd = max(worst_dd, (peak - eq) / peak * 100.0)
        max_dds.append(worst_dd)
        final_nets.append((eq / INITIAL_EQUITY - 1.0) * 100.0)
    max_dds.sort()
    final_nets.sort()

    def _pct(arr: list[float], p: float) -> float:
        pos = (len(arr) - 1) * p / 100.0
        lo = math.floor(pos)
        hi = math.ceil(pos)
        if lo == hi:
            return arr[lo]
        return arr[lo] + (arr[hi] - arr[lo]) * (pos - lo)

    return {
        "status": "OK",
        "risk_pct": round(risk_pct * 100.0, 3),
        "n_trades": n,
        "paths": n_paths,
        "block": block,
        "seed": seed,
        "p50_max_dd_pct": round(_pct(max_dds, 50), 2),
        "p95_max_dd_pct": round(_pct(max_dds, 95), 2),
        "p95_dd_under_6pct": _pct(max_dds, 95) < 6.0,
        "median_net_pct": round(_pct(final_nets, 50), 2),
    }


def _simulate_trade_set(
    *,
    o: np.ndarray,
    h: np.ndarray,
    l: np.ndarray,
    c: np.ndarray,
    atr: np.ndarray,
    atr_med: np.ndarray,
    adx: np.ndarray,
    epochs: np.ndarray,
    hours: np.ndarray | None,
    up_arr: np.ndarray,
    lo_arr: np.ndarray,
    lookback: int,
    sl_mult: float,
    rr_target: float,
    max_hold: int,
    ny_filter: bool,
    cost_1x_px: float,
    swap_spec: SwapSpec,
    use_prop_nas_cost: bool = False,
) -> list[dict[str, Any]]:
    n_bars = len(c)
    start_i = max(lookback + 10, 140)
    next_free = 0
    trail_mult = 1.5
    trades: list[dict[str, Any]] = []
    for i in range(start_i, n_bars - max_hold - 1):
        if i < next_free:
            continue
        atr_v = float(atr[i])
        adx_v = float(adx[i])
        atr_m = float(atr_med[i])
        if not math.isfinite(atr_v) or atr_v <= 0 or not math.isfinite(adx_v) or not math.isfinite(atr_m):
            continue
        if ny_filter:
            hr = int(hours[i]) if hours is not None else 0
            if not (13 <= hr <= 20 and adx_v >= 18.0):
                continue
        sig = 0
        if np.isfinite(up_arr[i]) and c[i] > up_arr[i]:
            sig = 1
        elif np.isfinite(lo_arr[i]) and c[i] < lo_arr[i]:
            sig = -1
        if sig == 0:
            continue

        entry = float(o[i + 1])
        sl_d = sl_mult * atr_v
        tp_d = rr_target * sl_d
        stop_px = entry - sig * sl_d
        tp_px = entry + sig * tp_d
        peak_px = entry
        raw_r = 0.0
        exit_k = min(n_bars - 1, i + max_hold)
        hit = False
        for k in range(i + 1, min(n_bars, i + 1 + max_hold)):
            hk, lk = float(h[k]), float(l[k])
            if sig == 1:
                if lk <= stop_px:
                    raw_r = (stop_px - entry) / sl_d
                    exit_k, hit = k, True
                    break
                if hk >= tp_px:
                    raw_r = rr_target
                    exit_k, hit = k, True
                    break
                peak_px = max(peak_px, hk)
                if (peak_px - entry) >= sl_d and math.isfinite(atr[k]):
                    stop_px = max(stop_px, max(entry, peak_px - trail_mult * float(atr[k])))
            else:
                if hk >= stop_px:
                    raw_r = (entry - stop_px) / sl_d
                    exit_k, hit = k, True
                    break
                if lk <= tp_px:
                    raw_r = rr_target
                    exit_k, hit = k, True
                    break
                peak_px = min(peak_px, lk)
                if (entry - peak_px) >= sl_d and math.isfinite(atr[k]):
                    stop_px = min(stop_px, min(entry, peak_px + trail_mult * float(atr[k])))
        if not hit:
            raw_r = (sig * (float(c[exit_k]) - entry)) / sl_d

        entry_ep = int(epochs[i + 1])
        exit_ep = int(epochs[exit_k])
        swap_px, nights, triple_hits, swap_units = compute_swap_px(entry_ep, exit_ep, sig, swap_spec)
        c1_px = max(cost_1x_px, 0.00006 * entry) if use_prop_nas_cost else cost_1x_px
        c1_r = c1_px / sl_d
        c3_r = (3.0 * c1_px) / sl_d
        swap_r = swap_px / sl_d  # negative = cost
        dt_entry = datetime.fromtimestamp(entry_ep, tz=UTC)
        trades.append({
            "entry_utc": dt_entry.strftime("%Y-%m-%d %H:%M"),
            "year": dt_entry.year,
            "era": _era(entry_ep),
            "session": _utc_session(dt_entry.hour),
            "side": "LONG" if sig == 1 else "SHORT",
            "vol_regime": "HIGH_VOL" if atr_v >= atr_m else "LOW_VOL",
            "trend_regime": "TRENDING" if adx_v >= 20.0 else "SIDEWAYS",
            "nights": nights,
            "triple_hits": triple_hits,
            "swap_units": swap_units,
            "raw_r": raw_r,
            "cost_1x_r": c1_r,
            "cost_3x_r": c3_r,
            "swap_r": swap_r,
            "net_1x_noswap": raw_r - c1_r,
            "net_3x_noswap": raw_r - c3_r,
            "net_1x_swap": raw_r - c1_r + swap_r,
            "net_3x_swap": raw_r - c3_r + swap_r,
        })
        next_free = exit_k + 1
    return trades


def _stats(vals: list[float]) -> dict[str, Any]:
    if not vals:
        return {"n": 0, "mean_r": None, "sum_r": 0.0, "pf": None, "win_rate_pct": None}
    wins = sum(v for v in vals if v > 0)
    losses = abs(sum(v for v in vals if v < 0))
    return {
        "n": len(vals),
        "mean_r": _r4(float(np.mean(vals))),
        "sum_r": round(float(sum(vals)), 3),
        "pf": round(wins / losses, 3) if losses > 0 else None,
        "win_rate_pct": round(sum(1 for v in vals if v > 0) / len(vals) * 100.0, 2),
    }


def _summarize_scenario(trades: list[dict[str, Any]], *, risk_pct: float) -> dict[str, Any]:
    def _group(key: str) -> dict[str, Any]:
        buckets: dict[str, list[dict[str, Any]]] = {}
        for t in trades:
            buckets.setdefault(str(t[key]), []).append(t)
        return {
            name: {
                "noswap_1x": _stats([r["net_1x_noswap"] for r in rows]),
                "swap_1x": _stats([r["net_1x_swap"] for r in rows]),
                "swap_3x": _stats([r["net_3x_swap"] for r in rows]),
                "mean_swap_r": _r4(float(np.mean([r["swap_r"] for r in rows]))),
                "mean_nights": round(float(np.mean([r["nights"] for r in rows])), 2),
                "overnight_pct": round(sum(1 for r in rows if r["nights"] > 0) / len(rows) * 100.0, 2),
            }
            for name, rows in sorted(buckets.items())
        }

    nights_all = [t["nights"] for t in trades]
    triple_all = [t["triple_hits"] for t in trades]
    return {
        "n_trades": len(trades),
        "overnight_trades": sum(1 for n in nights_all if n > 0),
        "overnight_pct": round(sum(1 for n in nights_all if n > 0) / max(len(trades), 1) * 100.0, 2),
        "intraday_pct": round(sum(1 for n in nights_all if n == 0) / max(len(trades), 1) * 100.0, 2),
        "mean_nights": round(float(np.mean(nights_all)), 2) if nights_all else 0.0,
        "total_nights": int(sum(nights_all)),
        "total_triple_days": int(sum(triple_all)),
        "mean_swap_r": _r4(float(np.mean([t["swap_r"] for t in trades]))) if trades else None,
        "sum_swap_r": round(float(sum(t["swap_r"] for t in trades)), 3),
        "before_swap_1x": _stats([t["net_1x_noswap"] for t in trades]),
        "before_swap_3x": _stats([t["net_3x_noswap"] for t in trades]),
        "after_swap_1x": _stats([t["net_1x_swap"] for t in trades]),
        "after_swap_3x": _stats([t["net_3x_swap"] for t in trades]),
        "mc_50k_before_swap_1x": block_mc_dd_50k([t["net_1x_noswap"] for t in trades], risk_pct=risk_pct),
        "mc_50k_after_swap_1x": block_mc_dd_50k([t["net_1x_swap"] for t in trades], risk_pct=risk_pct),
        "by_era": _group("era"),
        "by_side": _group("side"),
        "by_session": _group("session"),
    }


def _diagnose_nas_2025(trades: list[dict[str, Any]]) -> dict[str, Any]:
    rows_2025 = [t for t in trades if t["year"] == 2025]
    if not rows_2025:
        return {"status": "NO_DATA"}

    def _split(key: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for val in sorted({str(t[key]) for t in rows_2025}):
            sub = [t for t in rows_2025 if str(t[key]) == val]
            out[val] = {
                "n": len(sub),
                "raw": _stats([t["raw_r"] for t in sub]),
                "noswap_1x": _stats([t["net_1x_noswap"] for t in sub]),
                "swap_1x": _stats([t["net_1x_swap"] for t in sub]),
                "mean_swap_r": _r4(float(np.mean([t["swap_r"] for t in sub]))),
            }
        return out

    return {
        "status": "OK",
        "overall": {
            "raw": _stats([t["raw_r"] for t in rows_2025]),
            "noswap_1x": _stats([t["net_1x_noswap"] for t in rows_2025]),
            "swap_1x": _stats([t["net_1x_swap"] for t in rows_2025]),
            "mean_cost_1x_r": _r4(float(np.mean([t["cost_1x_r"] for t in rows_2025]))),
            "mean_swap_r": _r4(float(np.mean([t["swap_r"] for t in rows_2025]))),
        },
        "by_side": _split("side"),
        "by_vol_regime": _split("vol_regime"),
        "by_trend_regime": _split("trend_regime"),
    }


def run_swap_audit(root: Path) -> dict[str, Any]:
    """Execute full read-only Exness swap audit for XAUUSDm H4 and USTECm H1."""
    rate_events = _load_rate_regime_series() if (root / RATES_CSV).exists() or RATES_CSV.exists() else []

    # 1. XAUUSDm H4 (dc=16, sl=2.25, rr=3.0, BE_TRAIL_1_5, mh=48)
    df_xau = pd.read_parquet(root / "data/historical/xauusdm_2015_2026_h4.parquet")
    xbars = precompute_bars(df_xau, lookbacks=(16,), is_24_7=False, rate_events=rate_events)
    x_up, x_lo = xbars.donchian[16]
    xau_034 = _simulate_trade_set(
        o=xbars.o, h=xbars.h, l=xbars.l, c=xbars.c, atr=xbars.atr, atr_med=xbars.atr_med,
        adx=xbars.adx, epochs=xbars.epochs, hours=None, up_arr=x_up, lo_arr=x_lo,
        lookback=16, sl_mult=2.25, rr_target=3.0, max_hold=48, ny_filter=False,
        cost_1x_px=0.34, swap_spec=XAU_SWAP,
    )
    xau_020 = _simulate_trade_set(
        o=xbars.o, h=xbars.h, l=xbars.l, c=xbars.c, atr=xbars.atr, atr_med=xbars.atr_med,
        adx=xbars.adx, epochs=xbars.epochs, hours=None, up_arr=x_up, lo_arr=x_lo,
        lookback=16, sl_mult=2.25, rr_target=3.0, max_hold=48, ny_filter=False,
        cost_1x_px=0.20, swap_spec=XAU_SWAP,
    )
    xau_060 = _simulate_trade_set(
        o=xbars.o, h=xbars.h, l=xbars.l, c=xbars.c, atr=xbars.atr, atr_med=xbars.atr_med,
        adx=xbars.adx, epochs=xbars.epochs, hours=None, up_arr=x_up, lo_arr=x_lo,
        lookback=16, sl_mult=2.25, rr_target=3.0, max_hold=48, ny_filter=False,
        cost_1x_px=0.60, swap_spec=XAU_SWAP,
    )

    # 2. USTECm H1 (lb=20, sl=2.25, rr=2.5, BE_TRAIL_1_5, mh=36, 13-20 UTC, ADX>=18)
    df_nas = pd.read_parquet(root / "data/historical/ustecm_2016_2026_h1.parquet")
    nbars = precompute_asset_bars(df_nas, dc_periods=(20,), ema_periods=(20,), rate_events=rate_events)
    n_up, n_lo = nbars.donchian[20]
    nas_085 = _simulate_trade_set(
        o=nbars.o, h=nbars.h, l=nbars.l, c=nbars.c, atr=nbars.atr, atr_med=nbars.atr_med,
        adx=nbars.adx, epochs=nbars.epochs, hours=nbars.hours, up_arr=n_up, lo_arr=n_lo,
        lookback=20, sl_mult=2.25, rr_target=2.5, max_hold=36, ny_filter=True,
        cost_1x_px=0.85, swap_spec=NAS_SWAP, use_prop_nas_cost=True,
    )
    nas_112 = _simulate_trade_set(
        o=nbars.o, h=nbars.h, l=nbars.l, c=nbars.c, atr=nbars.atr, atr_med=nbars.atr_med,
        adx=nbars.adx, epochs=nbars.epochs, hours=nbars.hours, up_arr=n_up, lo_arr=n_lo,
        lookback=20, sl_mult=2.25, rr_target=2.5, max_hold=36, ny_filter=True,
        cost_1x_px=1.12, swap_spec=NAS_SWAP, use_prop_nas_cost=False,
    )

    xau_sum = _summarize_scenario(xau_034, risk_pct=0.0025)
    nas_sum = _summarize_scenario(nas_085, risk_pct=0.0015)

    def _verdict(s: dict[str, Any]) -> str:
        after1 = float(s["after_swap_1x"]["mean_r"] or 0.0)
        after3 = float(s["after_swap_3x"]["mean_r"] or 0.0)
        dd_ok = bool(s["mc_50k_after_swap_1x"].get("p95_dd_under_6pct", False))
        if after1 >= 0.05 and after3 > 0.0 and dd_ok:
            return "SURVIVES_SWAP_CALIBRATED_PASS"
        if after1 > 0.0:
            return "MARGINAL_SWAP_DEGRADED"
        return "FAIL_AFTER_SWAP"

    return {
        "meta": {
            "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generator": "scripts/audit_swap_xau_nas.py",
            "read_only": True,
        },
        "swap_specs": {
            "XAUUSDm": {
                "swap_long_points": XAU_SWAP.swap_long_points,
                "swap_short_points": XAU_SWAP.swap_short_points,
                "swap_rollover3days": XAU_SWAP.swap_rollover3days,
                "point_size": XAU_SWAP.point_size,
                "long_px_per_night": XAU_SWAP.long_px_per_night,
                "short_px_per_night": XAU_SWAP.short_px_per_night,
                "verified": True,
                "source": XAU_SWAP.source,
            },
            "USTECm": {
                "swap_long_points": NAS_SWAP.swap_long_points,
                "swap_short_points": NAS_SWAP.swap_short_points,
                "swap_rollover3days": NAS_SWAP.swap_rollover3days,
                "point_size": NAS_SWAP.point_size,
                "long_px_per_night": NAS_SWAP.long_px_per_night,
                "short_px_per_night": NAS_SWAP.short_px_per_night,
                "verified": True,
                "source": NAS_SWAP.source,
            },
        },
        "XAUUSDm": {
            "verdict_after_swap": _verdict(xau_sum),
            "cost_0_34_the5ers_proxy": xau_sum,
            "cost_0_20_exness_median_spread": {
                "after_swap_1x": _stats([t["net_1x_swap"] for t in xau_020]),
                "after_swap_3x": _stats([t["net_3x_swap"] for t in xau_020]),
            },
            "cost_0_60_stress": {
                "after_swap_1x": _stats([t["net_1x_swap"] for t in xau_060]),
                "after_swap_3x": _stats([t["net_3x_swap"] for t in xau_060]),
            },
        },
        "USTECm": {
            "verdict_after_swap": _verdict(nas_sum),
            "cost_0_85_prop_proxy": nas_sum,
            "cost_1_12_exness_m15_p50": {
                "after_swap_1x": _stats([t["net_1x_swap"] for t in nas_112]),
                "after_swap_3x": _stats([t["net_3x_swap"] for t in nas_112]),
            },
            "diagnosis_2025": _diagnose_nas_2025(nas_085),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Exness swap audit for XAUUSDm H4 & USTECm H1.")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    report = run_swap_audit(args.root.resolve())
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")

    for sym, key in (("XAUUSDm", "cost_0_34_the5ers_proxy"), ("USTECm", "cost_0_85_prop_proxy")):
        s = report[sym][key]
        print(
            f"{sym}: {report[sym]['verdict_after_swap']} | n={s['n_trades']} | "
            f"overnight={s['overnight_pct']}% | before1x={s['before_swap_1x']['mean_r']}R | "
            f"after1x={s['after_swap_1x']['mean_r']}R | after3x={s['after_swap_3x']['mean_r']}R | "
            f"mean_swap={s['mean_swap_r']}R | p95DD={s['mc_50k_after_swap_1x']['p95_max_dd_pct']}%"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
