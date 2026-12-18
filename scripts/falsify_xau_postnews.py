# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
# pyright: reportOperatorIssue=false
# pyright: reportAttributeAccessIssue=false
# pyright: reportArgumentType=false
# pyright: reportCallIssue=false
# pyright: reportUnknownLambdaType=false
# pyright: reportIndexIssue=false
# pyright: reportMissingTypeArgument=false
"""Tier B falsifier: XAUUSD post-scheduled-news repricing continuation.

Frozen definition: a scheduled USD release (impact labels UNKNOWN -> all USD
events, strict proxy) defines a pre-release M15 range (4 bars); the release
bar is skipped; the first M15 confirmation bar after it whose open is at
least T+2 minutes (The5ers HS news rule) and whose close breaks the
pre-range gives direction; entry is the next bar open. SL = 1.5xATR14 at
the confirmation bar (causal), TP = 2R, invalidation = close back inside
the pre-range, flat before 20:30 UTC (conservative pre-rollover cap).

Primary horizon 16 M15 bars (4h); secondary 8 bars (2h, reported only).
Preflight fail-closed; gate is mean-based at 1x/3x/5x spread cost with a
same-hour random-time control using the identical confirmation rule.

See .handoff/tasks/TASK-XAU-POSTNEWS-FALSIFY-01.md.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from engine.analysis_engine.python.indicators import calculate_atr
from scripts.falsifier_gate import bootstrap_uplift_ci95, evaluate_falsifier_gate

M15_PATH = Path("data/historical/xauusdm_m15.parquet")
CALENDAR = Path("data/calendar_archive/usd_official_schedule_2022_2026.csv")
POINT = 0.001  # XAUUSDm tick_size 0.001 (adapter contract)
PRE_BARS, MAX_CONFIRM_BARS = 4, 4
NEWS_MINUTES_BLOCK = 2
HORIZONS = (16, 8)  # primary 4h, secondary 2h (M15 bars)
FLAT_UTC_HOUR, FLAT_UTC_MIN = 20, 30
GATE_N, COST_FLOOR = 100, 0.15
COST_MULTS = (1.0, 3.0, 5.0)


@dataclass(frozen=True)
class Signal:
    ts_entry: pd.Timestamp
    entry: float
    sl: float
    tp: float
    direction: int  # +1 long, -1 short
    atr: float
    spread_pts: float
    pre_high: float
    pre_low: float
    is_event: bool


def load_inputs() -> tuple[pd.DataFrame, np.ndarray, np.ndarray]:
    m15 = pd.read_parquet(M15_PATH)
    ts = pd.to_datetime(m15["timestamp_utc"], utc=True)
    gap = int((ts.diff().dt.total_seconds() > 900).sum())
    dup = int(ts.duplicated().sum())
    cal = pd.read_csv(CALENDAR)
    evt = pd.to_datetime(cal["timestamp_utc"], utc=True, errors="coerce").dropna()
    evt = evt[(evt >= ts.min()) & (evt <= ts.max())]
    evt_sec = np.sort(evt.map(lambda x: int(pd.Timestamp(x).timestamp())).to_numpy(dtype="int64"))
    print(
        f"M15 rows={len(m15)} dup={dup} gap>15m={gap} events_in_span={len(evt)} "
        f"unique_minutes={len(np.unique(evt_sec // 60))} spread_p50={m15['spread'].median():.0f}"
    )
    df = m15.copy()
    df["ts"] = ts
    df = df.sort_values("ts").reset_index(drop=True)
    return df, evt_sec, np.array([], dtype="int64")


def build_signal(
    df: pd.DataFrame,
    atr: np.ndarray,
    anchor_idx: int,
    event_sec: int | None,
    *,
    is_event: bool,
) -> Signal | None:
    """anchor_idx = release bar (event) or arbitrary bar (control)."""
    o = df["open"].to_numpy(dtype="float64")
    hi = df["high"].to_numpy(dtype="float64")
    lo = df["low"].to_numpy(dtype="float64")
    cl = df["close"].to_numpy(dtype="float64")
    spr = df["spread"].to_numpy(dtype="float64")
    sec = df["ts"].map(lambda x: int(pd.Timestamp(x).timestamp())).to_numpy(dtype="int64")
    if anchor_idx < PRE_BARS or anchor_idx + MAX_CONFIRM_BARS + 1 >= len(df):
        return None
    pre_hi = float(hi[anchor_idx - PRE_BARS : anchor_idx].max())
    pre_lo = float(lo[anchor_idx - PRE_BARS : anchor_idx].min())
    if not np.isfinite(pre_hi) or not np.isfinite(pre_lo) or pre_hi <= pre_lo:
        return None
    min_open_sec = (event_sec + NEWS_MINUTES_BLOCK * 60) if event_sec is not None else sec[anchor_idx + 1]
    for k in range(1, MAX_CONFIRM_BARS + 1):
        j = anchor_idx + k
        if sec[j] < min_open_sec:
            continue
        a = float(atr[j])
        if not np.isfinite(a) or a <= 0:
            continue
        direction = 1 if cl[j] > pre_hi else (-1 if cl[j] < pre_lo else 0)
        if direction == 0:
            continue
        e_idx = j + 1
        entry = float(o[e_idx])
        r_dist = 1.5 * a
        if r_dist <= 0:
            continue
        sl = entry - r_dist if direction == 1 else entry + r_dist
        return Signal(
            ts_entry=df["ts"].iloc[e_idx],
            entry=entry,
            sl=sl,
            tp=entry + 2.0 * r_dist if direction == 1 else entry - 2.0 * r_dist,
            direction=direction,
            atr=a,
            spread_pts=float(spr[e_idx]),
            pre_high=pre_hi,
            pre_low=pre_lo,
            is_event=is_event,
        )
    return None


def simulate_exit(df: pd.DataFrame, sig: Signal, horizon: int) -> tuple[float, int, bool]:
    """Return (gross_r, exit_idx, truncated_by_rollover)."""
    sec = df["ts"].map(lambda x: int(pd.Timestamp(x).timestamp())).to_numpy(dtype="int64")
    hi = df["high"].to_numpy(dtype="float64")
    lo = df["low"].to_numpy(dtype="float64")
    cl = df["close"].to_numpy(dtype="float64")
    pos = df.index[df["ts"] == sig.ts_entry]
    if len(pos) == 0:
        return float("nan"), -1, False
    i0 = int(pos[0])
    flat_limit = int(pd.Timestamp(sig.ts_entry).floor("D").timestamp()) + FLAT_UTC_HOUR * 3600 + FLAT_UTC_MIN * 60
    limit_idx = int(np.searchsorted(sec, flat_limit, side="left")) - 1
    end = min(i0 + horizon, limit_idx, len(df) - 1)
    truncated = end < i0 + horizon
    if end <= i0:
        return float("nan"), i0, truncated
    r_dist = abs(sig.entry - sig.sl)
    for j in range(i0 + 1, end + 1):
        if sig.direction == 1:
            if lo[j] <= sig.sl:
                return -1.0, j, truncated
            if hi[j] >= sig.tp:
                return 2.0, j, truncated
            if cl[j] <= sig.pre_high:
                return float((cl[j] - sig.entry) / r_dist), j, truncated
        else:
            if hi[j] >= sig.sl:
                return -1.0, j, truncated
            if lo[j] <= sig.tp:
                return 2.0, j, truncated
            if cl[j] >= sig.pre_low:
                return float((sig.entry - cl[j]) / r_dist), j, truncated
    last = float(cl[end])
    r = (last - sig.entry) / r_dist if sig.direction == 1 else (sig.entry - last) / r_dist
    return float(r), end, truncated


def run_horizon(
    df: pd.DataFrame,
    atr: np.ndarray,
    signals: list[Signal],
    controls: list[Signal],
    horizon: int,
) -> None:
    n_sig = len(signals)
    gross = np.empty(n_sig, dtype=float)
    ctrl_gross = np.empty(n_sig, dtype=float)
    yrs = np.empty(n_sig, dtype=int)
    cost1 = np.empty(n_sig, dtype=float)
    trunc = 0
    for k, s in enumerate(signals):
        g, _, tr = simulate_exit(df, s, horizon)
        gross[k] = g; yrs[k] = s.ts_entry.year; trunc += int(tr)
        cost1[k] = s.spread_pts * POINT / (1.5 * s.atr)
        cg, _, _ = simulate_exit(df, controls[k], horizon)
        ctrl_gross[k] = cg
    ok_all = np.isfinite(gross) & np.isfinite(ctrl_gross)
    gross, ctrl_gross, yrs, cost1 = gross[ok_all], ctrl_gross[ok_all], yrs[ok_all], cost1[ok_all]
    print(f"\n--- horizon {horizon} bars ({horizon * 15 // 60}h) n={len(gross)} truncated_rollover={trunc} ---")
    all_pass = True
    for mult in COST_MULTS:
        net = gross - mult * cost1
        ctrl = ctrl_gross - mult * cost1
        gate = evaluate_falsifier_gate(net, yrs, ctrl)
        lo, hi = bootstrap_uplift_ci95(net, ctrl)
        gp = float(net[net > 0].sum()); gl = float(-net[net < 0].sum())
        pf = gp / gl if gl > 0 else float("inf")
        ok = gate["verdict"] == "SMOKE_PASS_PROXY_ONLY"
        all_pass = all_pass and ok
        print(
            f"cost={mult:.0f}x PF={pf:.3f} net_mean={net.mean():+.4f} wr={(net > 0).mean():.4f} "
            f"ctrl={ctrl.mean():+.4f} ci95=[{lo:+.4f},{hi:+.4f}] ann={gate['annual_pos_frac']:.2f} verdict={gate['verdict']}"
        )
    print(f"horizon {horizon} aggregate:", "SMOKE_PASS_PROXY_ONLY" if all_pass else "REJECT")


def self_check() -> None:
    idx = pd.date_range("2025-01-06 12:00", periods=80, freq="15min", tz="UTC")
    close = np.full(80, 100.0)
    close[12:16] += 5.0
    df = pd.DataFrame({
        "timestamp_utc": idx, "ts": idx, "open": close, "high": close + 0.5,
        "low": close - 0.5, "close": close, "spread": np.full(80, 200),
    })
    atr = calculate_atr(df["high"], df["low"], df["close"], 14).to_numpy(dtype="float64")
    s = build_signal(df, atr, 10, int(idx[10].timestamp()), is_event=True)
    assert s is not None and s.direction == 1, s
    g, _, _ = simulate_exit(df, s, 16)
    assert np.isfinite(g)
    print("self-check PASS")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-check", action="store_true")
    args = parser.parse_args()
    if args.self_check:
        self_check()
        return

    df, evt_sec, _ = load_inputs()
    atr = calculate_atr(df["high"], df["low"], df["close"], 14).to_numpy(dtype="float64")
    sec = df["ts"].map(lambda x: int(pd.Timestamp(x).timestamp())).to_numpy(dtype="int64")

    event_signals: list[Signal] = []
    event_bar_idx: list[int] = []
    for ev in np.unique(evt_sec):
        j = int(np.searchsorted(sec, ev, side="right")) - 1
        s = build_signal(df, atr, j, int(ev), is_event=True)
        if s is not None:
            event_signals.append(s)
            event_bar_idx.append(j)
    print(f"raw candidate signals={len(event_signals)}")
    if not event_signals:
        print("VERDICT: REJECT_DESIGN (n=0)")
        return
    cost_all = np.array([s.spread_pts * POINT / (1.5 * s.atr) for s in event_signals])
    print(
        f"preflight: max_n_possible={len(event_signals)} median_cost_r@1x={np.median(cost_all):.4f} "
        f"p90={np.percentile(cost_all, 90):.4f} gate_n={GATE_N} floor={COST_FLOOR}"
    )
    if len(event_signals) < GATE_N or float(np.median(cost_all)) > COST_FLOOR:
        print("preflight: REJECT_DESIGN (stop; no tuning)")
        print("VERDICT: REJECT_DESIGN")
        return
    print("preflight: PASS")

    # Same-hour control: identical confirmation rule on random non-event bars in same hour.
    event_minutes = {int(e // 60) for e in evt_sec}
    hours = sorted({s.ts_entry.hour for s in event_signals})
    pools: dict[int, list[int]] = {}
    for h in hours:
        idxs = [
            i for i in range(PRE_BARS + 1, len(df) - MAX_CONFIRM_BARS - 2)
            if df["ts"].iloc[i].hour == h
            and int(sec[i] // 60) not in event_minutes
            and np.isfinite(atr[i]) and atr[i] > 0
        ]
        pools[h] = idxs
    rng = np.random.default_rng(42)
    controls: list[Signal] = []
    fallback_self = 0
    for s in event_signals:
        pool = pools.get(s.ts_entry.hour, [])
        if not pool:
            fallback_self += 1
            controls.append(s)
            continue
        c: Signal | None = None
        for _try in range(20):  # retry until a non-event bar actually confirms
            j = int(pool[int(rng.integers(0, len(pool)))])
            c = build_signal(df, atr, j, None, is_event=False)
            if c is not None and c.ts_entry != s.ts_entry:
                break
            c = None
        if c is None:
            fallback_self += 1
            controls.append(s)
        else:
            controls.append(c)
    print(f"controls built n={len(controls)} fallback_self={fallback_self}")

    # Non-overlap (1 open position) applied to event signals while keeping paired controls.
    kept: list[Signal] = []
    kept_ctrl: list[Signal] = []
    open_until = -1
    skipped_overlap = 0
    pos = {t: i for i, t in enumerate(df["ts"])}
    for s, c in zip(event_signals, controls):
        i0 = pos.get(s.ts_entry)
        if i0 is None:
            continue
        if i0 <= open_until:
            skipped_overlap += 1
            continue
        _, ex, _ = simulate_exit(df, s, HORIZONS[0])
        kept.append(s); kept_ctrl.append(c); open_until = ex
    print(f"skipped_overlap={skipped_overlap} sampled={len(kept)}")

    for horizon in HORIZONS:
        run_horizon(df, atr, kept, kept_ctrl, horizon)
    print("\nNOTE: primary = 16-bar (4h) horizon; secondary 8-bar (2h) is reported, not cherry-pickable.")


if __name__ == "__main__":
    main()
