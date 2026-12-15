# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownLambdaType=false
# pyright: reportArgumentType=false
# pyright: reportAttributeAccessIssue=false
"""Anchored 4-fold OOS Walk-Forward: XAUUSDm H1 Volatility Breakout (Tier B).

Strategy: Donchian(20) breakout + causal H4 ADX(14)[3] >= 25 & EMA50/200 filter.
No Kronos, no 8-bar M15 cap, no 5/day research quota.
Exits: SL = 1.5*ATR14(H1), TP = 2.0R, max_hold = 4 H1 bars inside 07:00-16:00 UTC
(strict pre-rollover close <= 19:00 UTC). Tests L3 disabled vs L3 @ 1.5R + BE(+0.10R)
across 1x/2x/3x S1 cost stress, 4 OOS folds, annual breakdown, same-hour bootstrap CI,
and 0.01-lot minimum equity vs Exness Standard Cent feasibility.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from engine.analysis_engine.python.indicators import (
    calculate_adx,
    calculate_atr,
    calculate_ema,
)
from scripts.falsifier_gate import bootstrap_uplift_ci95, evaluate_falsifier_gate

M15_PATH = Path("data/historical/xauusdm_m15.parquet")
H4_PATH = Path("data/historical/xauusdm_h4.parquet")
POINT = 0.001
S1_SLIP_PTS_RT = (47.0 + 206.0) / 3.0  # 84.3333 pts RT (2 deals/RT * 42.1667 pts/deal)
DC_PERIOD = 20
ATR_PERIOD = 14
SL_MULT = 1.5
TP_RR = 2.0
MAX_HOLD_H1 = 4
ENTRY_HOURS_UTC = set(range(7, 16))  # 07:00..15:00 UTC bar start -> closes <= 19:00 UTC


@dataclass(frozen=True)
class TradeRec:
    ts_s: int
    year: int
    hour: int
    direction: int
    gross_r: float
    base_cost_r: float
    sl_usd_per_001: float


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_h1_and_causal_h4() -> tuple[pd.DataFrame, np.ndarray]:
    m15 = pd.read_parquet(M15_PATH)
    m15["dt"] = pd.to_datetime(m15["timestamp_utc"], utc=True)
    m15 = m15.sort_values("dt")
    h1 = (
        m15.set_index("dt")
        .resample("1h", label="left", closed="left")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "spread": "first"})
        .dropna()
        .reset_index()
    )
    h4 = pd.read_parquet(H4_PATH)
    h4["dt"] = pd.to_datetime(h4["timestamp_utc"], utc=True)
    h4 = h4.sort_values("dt").reset_index(drop=True)

    _, _, _, adx_s = calculate_adx(h4["high"], h4["low"], h4["close"], period=14)
    ema50 = calculate_ema(h4["close"], period=50).to_numpy()
    ema200 = calculate_ema(h4["close"], period=200).to_numpy()
    adx_v = adx_s.fillna(0.0).to_numpy()
    h4_reg = np.where(
        (adx_v >= 25.0) & (ema50 > ema200),
        1,
        np.where((adx_v >= 25.0) & (ema50 < ema200), -1, 0),
    )
    h4_close_ts = h4["dt"].map(lambda x: int(x.timestamp())).to_numpy() + 14400
    h1_close_ts = h1["dt"].map(lambda x: int(x.timestamp())).to_numpy() + 3600
    idx = np.searchsorted(h4_close_ts, h1_close_ts, side="right") - 1
    m_reg = np.where(idx >= 200, h4_reg[np.maximum(idx, 0)], 0)
    return h1, m_reg


def simulate_trade(
    idx: int,
    direction: int,
    h1_close: np.ndarray,
    h1_high: np.ndarray,
    h1_low: np.ndarray,
    h1_atr: np.ndarray,
    h1_spr: np.ndarray,
    h1_ts: np.ndarray,
    h1_year: np.ndarray,
    h1_hour: np.ndarray,
    partial_r: float | None,
) -> tuple[TradeRec, int]:
    entry = float(h1_close[idx])
    r_dist = SL_MULT * float(h1_atr[idx])
    sl = entry - r_dist if direction == 1 else entry + r_dist
    tp = entry + TP_RR * r_dist if direction == 1 else entry - TP_RR * r_dist
    end_j = min(idx + MAX_HOLD_H1, len(h1_close) - 1)
    ex_i = end_j
    rem = 1.0
    realized = 0.0
    cur_sl = sl
    partial_done = False

    for j in range(idx + 1, end_j + 1):
        if direction == 1:
            if h1_low[j] <= cur_sl:
                realized += rem * ((cur_sl - entry) / r_dist)
                ex_i, rem = j, 0.0
                break
            if partial_r is not None and not partial_done and h1_high[j] >= entry + partial_r * r_dist:
                realized += 0.5 * partial_r
                rem, partial_done, cur_sl = 0.5, True, entry + 0.10 * r_dist
            if h1_high[j] >= tp:
                realized += rem * TP_RR
                ex_i, rem = j, 0.0
                break
        else:
            if h1_high[j] >= cur_sl:
                realized += rem * ((entry - cur_sl) / r_dist)
                ex_i, rem = j, 0.0
                break
            if partial_r is not None and not partial_done and h1_low[j] <= entry - partial_r * r_dist:
                realized += 0.5 * partial_r
                rem, partial_done, cur_sl = 0.5, True, entry - 0.10 * r_dist
            if h1_low[j] <= tp:
                realized += rem * TP_RR
                ex_i, rem = j, 0.0
                break

    if rem > 0.0:
        tail = ((h1_close[end_j] - entry) / r_dist) if direction == 1 else ((entry - h1_close[end_j]) / r_dist)
        realized += rem * float(tail)

    base_cost_r = (float(h1_spr[idx]) + S1_SLIP_PTS_RT) * POINT / r_dist
    return (
        TradeRec(
            ts_s=int(h1_ts[idx]),
            year=int(h1_year[idx]),
            hour=int(h1_hour[idx]),
            direction=direction,
            gross_r=float(realized),
            base_cost_r=float(base_cost_r),
            sl_usd_per_001=float(r_dist),  # 0.01 lot * 100 oz = $1.00 per $1 move
        ),
        ex_i,
    )


def run_variant(h1: pd.DataFrame, h1_reg: np.ndarray, partial_r: float | None) -> tuple[list[TradeRec], list[TradeRec]]:
    atr = calculate_atr(h1["high"], h1["low"], h1["close"], ATR_PERIOD).to_numpy()
    dch = h1["high"].shift(1).rolling(DC_PERIOD).max().to_numpy()
    dcl = h1["low"].shift(1).rolling(DC_PERIOD).min().to_numpy()
    c, h, l = h1["close"].to_numpy(), h1["high"].to_numpy(), h1["low"].to_numpy()
    spr = h1["spread"].to_numpy(dtype=float)
    ts = h1["dt"].map(lambda x: int(x.timestamp())).to_numpy()
    yrs = h1["dt"].dt.year.to_numpy()
    hrs = h1["dt"].dt.hour.to_numpy()

    trades: list[TradeRec] = []
    open_until = -1
    hour_pools: dict[int, list[int]] = {hr: [] for hr in ENTRY_HOURS_UTC}
    for i in range(DC_PERIOD + 1, len(c) - 1):
        hr = int(hrs[i])
        if hr in ENTRY_HOURS_UTC and np.isfinite(atr[i]) and atr[i] > 0:
            hour_pools[hr].append(i)
        if i <= open_until or hr not in ENTRY_HOURS_UTC or np.isnan(dch[i]) or np.isnan(atr[i]) or atr[i] <= 0:
            continue
        d = 1 if (h1_reg[i] == 1 and c[i] > dch[i]) else (-1 if (h1_reg[i] == -1 and c[i] < dcl[i]) else 0)
        if d == 0:
            continue
        rec, ex_i = simulate_trade(i, d, c, h, l, atr, spr, ts, yrs, hrs, partial_r)
        open_until = ex_i
        trades.append(rec)

    rng = np.random.default_rng(42)
    controls: list[TradeRec] = []
    for t in trades:
        pool = hour_pools[t.hour]
        for _ in range(3):
            j = int(pool[int(rng.integers(0, len(pool)))])
            rec, _ = simulate_trade(j, t.direction, c, h, l, atr, spr, ts, yrs, hrs, partial_r)
            controls.append(rec)
    return trades, controls


def profit_factor(net_r: np.ndarray) -> float:
    gp = float(net_r[net_r > 0].sum())
    gl = float(-net_r[net_r < 0].sum())
    return gp / gl if gl > 0 else float("inf")


def summarize(name: str, trades: list[TradeRec], controls: list[TradeRec], cost_mult: float) -> None:
    net = np.array([t.gross_r - cost_mult * t.base_cost_r for t in trades], dtype=float)
    yrs = np.array([t.year for t in trades], dtype=int)
    ctrl_net = np.array([t.gross_r - cost_mult * t.base_cost_r for t in controls], dtype=float)
    gate = evaluate_falsifier_gate(net, yrs, ctrl_net)
    ci_l, ci_h = bootstrap_uplift_ci95(net, ctrl_net)
    pf = profit_factor(net)
    wr = float((net > 0).mean())
    print(f"\n=== {name} (cost={cost_mult:.0f}x S1) ===")
    print(
        f"n={len(net)} PF={pf:.3f} net_mean_r={net.mean():+.4f} wr={wr:.4f} "
        f"ctrl_mean={ctrl_net.mean():+.4f} uplift_ci95=[{ci_l:+.4f}, {ci_h:+.4f}] "
        f"ann_pos={gate['annual_pos_frac']:.2f} verdict={gate['verdict']}"
    )
    # 4 anchored chronological OOS folds (after initial 2022-09..2023-06 IS warmup)
    folds = [
        ("F1 2023-07..2024-06", pd.Timestamp("2023-07-01", tz="UTC"), pd.Timestamp("2024-07-01", tz="UTC")),
        ("F2 2024-07..2025-03", pd.Timestamp("2024-07-01", tz="UTC"), pd.Timestamp("2025-04-01", tz="UTC")),
        ("F3 2025-04..2025-12", pd.Timestamp("2025-04-01", tz="UTC"), pd.Timestamp("2026-01-01", tz="UTC")),
        ("F4 2026-01..2026-12", pd.Timestamp("2026-01-01", tz="UTC"), pd.Timestamp("2027-01-01", tz="UTC")),
    ]
    ts_arr = np.array([t.ts_s for t in trades], dtype=np.int64)
    for label, s_dt, e_dt in folds:
        m = (ts_arr >= int(s_dt.timestamp())) & (ts_arr < int(e_dt.timestamp()))
        fn = net[m]
        print(f"  {label}: n={len(fn):>3} PF={profit_factor(fn):.3f} net_mean_r={fn.mean():+.4f} sum_R={fn.sum():+.2f}R")
    yr_line = " | ".join(
        f"{y}:n={int((yrs==y).sum())},mean={net[yrs==y].mean():+.3f},PF={profit_factor(net[yrs==y]):.2f}"
        for y in sorted(set(yrs.tolist()))
    )
    print(f"  Annual: {yr_line}")
    sl_usd = np.array([t.sl_usd_per_001 for t in trades], dtype=float)
    eq_med, eq_p90 = float(np.median(sl_usd) * 200.0), float(np.percentile(sl_usd, 90) * 200.0)
    print(
        f"  Sizing(0.5% risk @ 0.01 lot): SL_med=${np.median(sl_usd):.2f}->min_eq=${eq_med:,.0f} | "
        f"SL_p90=${np.percentile(sl_usd,90):.2f}->min_eq=${eq_p90:,.0f} | "
        f"Standard_Cent(0.01c): min_eq_med=${eq_med/100:.2f}, p90=${eq_p90/100:.2f}"
    )


def main() -> None:
    print(f"m15_sha256={sha256_file(M15_PATH)}")
    h1, h1_reg = load_h1_and_causal_h4()
    print(f"H1 bars={len(h1)} range={h1['dt'].min()}..{h1['dt'].max()}")
    for label, pr in [("VB_H1_L3_DISABLED", None), ("VB_H1_L3_1.5R", 1.5)]:
        trades, controls = run_variant(h1, h1_reg, partial_r=pr)
        for mult in (1.0, 2.0, 3.0):
            summarize(label, trades, controls, mult)


if __name__ == "__main__":
    main()
