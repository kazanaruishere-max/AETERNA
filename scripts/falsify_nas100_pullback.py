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
"""Tier B falsifier: NAS100 session pullback continuation (frozen definition).

The signal definition is instruments/nas100/strategies/pullback_continuation.py
evaluate_day, reproduced vectorized here (evaluate_day itself re-sorts and
recomputes ATR on the full frame per day; semantics verified identical by an
equivalence self-check against evaluate_day on sampled days):
  - H4 direction: last H4 bar before day-open, close vs EMA50 -> LONG/SHORT
  - window: VERIFIED_SESSION days only, entry >= open+30m, <= open+22h-45m
  - trigger bar i: close breaks min(low[i-2..i-1]) (SHORT) / max(high[...]) (LONG)
    with close in trend direction; setup range bar i-1 in [0.5, 3.0]xATR14(i)
  - entry open[i+1]; SL = extreme[i] + 1.5xATR14(i); TP = 2.0R from entry;
    invalidation level = max(high[i-2..i-1]) (SHORT) / min(low[...]) (LONG)
Preflight is fail-closed: median Cost_R@1x spread > 0.15 or raw candidate
count < 100 -> REJECT_DESIGN, no tuning. Entries inside +/-2 min of any
scheduled USD event are blocked (strict proxy; impact labels UNKNOWN).
Exits are pathwise M15 (SL/TP/invalidation/32-bar time cap), no L3, no live
quotas, 1 open position in the sample. Gate: scripts/falsifier_gate.py at
1x/3x/5x spread stress.

See .handoff/tasks/TASK-NAS100-PULLBACK-FALSIFY-01.md.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from engine.analysis_engine.python.indicators import calculate_atr, calculate_ema
from instruments.nas100.strategies.pullback_continuation import evaluate_day
from scripts.falsifier_gate import bootstrap_uplift_ci95, evaluate_falsifier_gate

M15_PATH = Path("data/historical/ustecm_m15.parquet")
H4_PATH = Path("data/historical/ustecm_h4.parquet")
CALENDAR = Path("data/calendar_archive/ustecm_empirical_session_calendar_2022_2026.json")
NEWS_CSV = Path("data/calendar_archive/usd_official_schedule_2022_2026.csv")
POINT = 0.01
MAX_HOLD_BARS = 32
GATE_N, COST_FLOOR = 100, 0.15
COST_MULTS = (1.0, 3.0, 5.0)


@dataclass(frozen=True)
class Cand:
    ts_entry: pd.Timestamp
    entry: float
    sl: float
    tp: float
    direction: int  # +1 LONG, -1 SHORT
    atr: float
    spread_pts: float
    invalidation: float
    exit_bar: int  # global index of exit bar (for non-overlap bookkeeping)


def load_inputs() -> tuple[pd.DataFrame, pd.DataFrame, np.ndarray, dict[str, str]]:
    m15 = pd.read_parquet(M15_PATH)
    h4 = pd.read_parquet(H4_PATH)
    ts = pd.to_datetime(m15["timestamp_utc"], utc=True)
    gap = int((ts.diff().dt.total_seconds() > 900).sum())
    dup = int(ts.duplicated().sum())
    cal = json.loads(CALENDAR.read_text(encoding="utf-8"))
    days = {
        str(r["date"]): str(r.get("expected_break_utc", ""))
        for r in cal["rows"]
        if r.get("classification") == "VERIFIED_SESSION"
    }
    news = pd.read_csv(NEWS_CSV)
    col = "scheduled_at_utc" if "scheduled_at_utc" in news.columns else str(news.columns[1])
    ntimes = pd.to_datetime(news[col], utc=True, errors="coerce").dropna()
    news_minutes = np.sort(
        ntimes.map(lambda x: int(pd.Timestamp(x).timestamp()) // 60).to_numpy(dtype="int64")
    )
    print(
        f"M15 rows={len(m15)} dup={dup} gap>15m={gap} verified_days={len(days)} "
        f"news_events={len(news_minutes)} spread0={int((m15['spread'] == 0).sum())}"
    )
    return m15, h4, news_minutes, days


def h4_direction_series(h4: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    """Return (h4_close_ts_seconds, direction_code) with code +1 LONG / -1 SHORT / 0 none."""
    h = h4.copy()
    h["ts"] = pd.to_datetime(h["timestamp_utc"], utc=True)
    h = h.sort_values("ts").reset_index(drop=True)
    ema50 = calculate_ema(h["close"], 50).to_numpy(dtype="float64")
    close = h["close"].to_numpy(dtype="float64")
    code = np.where(np.isnan(close) | np.isnan(ema50), 0, np.where(close < ema50, -1, 1))
    secs = h["ts"].map(lambda x: int(pd.Timestamp(x).timestamp())).to_numpy(dtype="int64")
    return secs, code.astype(int)


def collect_candidates(
    m15: pd.DataFrame,
    h4_secs: np.ndarray,
    h4_code: np.ndarray,
    days: dict[str, str],
) -> list[Cand]:
    """Vectorized equivalent of evaluate_day (verified by self-check)."""
    df = m15.copy()
    df["ts"] = pd.to_datetime(df["timestamp_utc"], utc=True)
    df = df.sort_values("ts").reset_index(drop=True)
    atr = calculate_atr(df["high"], df["low"], df["close"], 14).to_numpy(dtype="float64")
    o = df["open"].to_numpy(dtype="float64")
    hi = df["high"].to_numpy(dtype="float64")
    lo = df["low"].to_numpy(dtype="float64")
    cl = df["close"].to_numpy(dtype="float64")
    spr = df["spread"].to_numpy(dtype="float64")
    ts = df["ts"]
    ts_sec = ts.map(lambda x: int(pd.Timestamp(x).timestamp())).to_numpy(dtype="int64")
    day_open_secs = (ts_sec // 86400) * 86400

    cands: list[Cand] = []
    for day_str in sorted(days):
        day0 = pd.Timestamp(day_str, tz="UTC")
        day0_s = int(day0.timestamp())
        # H4 direction: last H4 bar strictly before day-open (same as _h4_direction)
        j = int(np.searchsorted(h4_secs, day0_s, side="left")) - 1
        if j < 0 or h4_code[j] == 0:
            continue
        direction = int(h4_code[j])
        # Day window indices (bars of this UTC date)
        left = int(np.searchsorted(day_open_secs, day0_s))
        right = int(np.searchsorted(day_open_secs, day0_s + 86400))
        # Window filter from evaluate_day: ts in [open+30m, open+22h-45m] (15m bars)
        win_lo = day0_s + 1800
        win_hi = day0_s + 22 * 3600 - 45 * 60
        w_idx = [i for i in range(left, right) if win_lo <= ts_sec[i] <= win_hi]
        if len(w_idx) < 4:
            continue
        w = np.array(w_idx, dtype=int)
        # Local arrays within window (evaluate_day resets index after filtering)
        wo, wh, wl, wc, wa = o[w], hi[w], lo[w], cl[w], atr[w]
        for li in range(2, len(w) - 1):
            a = float(wa[li])
            if not np.isfinite(a) or a <= 0:
                continue
            prev2_low = min(float(wl[li - 2]), float(wl[li - 1]))
            prev2_high = max(float(wh[li - 2]), float(wh[li - 1]))
            setup_rng = float(wh[li - 1] - wl[li - 1])
            if setup_rng < 0.5 * a or setup_rng > 3.0 * a:
                continue
            entry_i = int(w[li + 1])
            if direction == -1:  # SHORT
                if not (wc[li] < prev2_low and wc[li] < wo[li]):
                    continue
                entry = float(o[entry_i])
                sl = float(wh[li]) + 1.5 * a
                risk = sl - entry
                if risk <= 0 or not (prev2_high < sl):
                    continue
                cands.append(Cand(
                    ts_entry=ts.iloc[entry_i], entry=entry, sl=sl, tp=entry - 2.0 * risk,
                    direction=-1, atr=round(a, 2), spread_pts=float(spr[entry_i]),
                    invalidation=prev2_high, exit_bar=entry_i))
            else:  # LONG
                if not (wc[li] > prev2_high and wc[li] > wo[li]):
                    continue
                entry = float(o[entry_i])
                sl = float(wl[li]) - 1.5 * a
                risk = entry - sl
                if risk <= 0 or not (prev2_low > sl):
                    continue
                cands.append(Cand(
                    ts_entry=ts.iloc[entry_i], entry=entry, sl=sl, tp=entry + 2.0 * risk,
                    direction=1, atr=round(a, 2), spread_pts=float(spr[entry_i]),
                    invalidation=prev2_low, exit_bar=entry_i))
    finite = [c for c in cands if np.isfinite(c.spread_pts)]
    print(f"candidates finite-spread={len(finite)} (dropped {len(cands) - len(finite)} non-finite)")
    return finite


def preflight(cands: list[Cand]) -> bool:
    if not cands:
        print("preflight: n=0 -> REJECT_DESIGN")
        return False
    cost_r = np.array([c.spread_pts * POINT / (1.5 * c.atr) for c in cands])
    med = float(np.median(cost_r))
    p90 = float(np.percentile(cost_r, 90))
    print(
        f"preflight: max_n_possible={len(cands)} median_cost_r@1x={med:.4f} p90={p90:.4f} "
        f"gate_n={GATE_N} floor={COST_FLOOR}"
    )
    ok = len(cands) >= GATE_N and med <= COST_FLOOR
    print("preflight:", "PASS" if ok else "REJECT_DESIGN (stop; no tuning)")
    return ok


def simulate_exit(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    entry_idx: int,
    cand: Cand,
) -> tuple[float, int]:
    """Pathwise exit. Returns (gross_r, exit_global_index). Invalidation is close-based."""
    r_dist = abs(cand.entry - cand.sl)
    if r_dist <= 0:
        return float("nan"), entry_idx
    end = min(entry_idx + MAX_HOLD_BARS, len(close) - 1)
    for j in range(entry_idx + 1, end + 1):
        if cand.direction == 1:  # LONG
            if low[j] <= cand.sl:
                return -1.0, j
            if high[j] >= cand.tp:
                return 2.0, j
            if close[j] >= cand.invalidation:
                return float((close[j] - cand.entry) / r_dist), j
        else:  # SHORT
            if high[j] >= cand.sl:
                return -1.0, j
            if low[j] <= cand.tp:
                return 2.0, j
            if close[j] <= cand.invalidation:
                return float((cand.entry - close[j]) / r_dist), j
    last = float(close[end])
    r = (last - cand.entry) / r_dist if cand.direction == 1 else (cand.entry - last) / r_dist
    return float(r), end


def news_blocked(ts: pd.Timestamp, news_minutes: np.ndarray) -> bool:
    minute = int(pd.Timestamp(ts).timestamp()) // 60
    left = int(np.searchsorted(news_minutes, minute - 2))
    return left < len(news_minutes) and int(news_minutes[left]) <= minute + 2


def self_check() -> None:
    # 1) Exit simulation sanity on synthetic bars.
    high = np.full(60, 101.0); low = np.full(60, 99.0); close = np.full(60, 100.5)
    cand = Cand(ts_entry=pd.Timestamp("2025-01-06 09:00", tz="UTC"), entry=100.5, sl=99.0,
                tp=103.5, direction=1, atr=1.0, spread_pts=100.0, invalidation=99.5, exit_bar=5)
    r, _ = simulate_exit(high, low, close, 5, cand)
    assert np.isfinite(r)
    # 2) Vectorized collector must match evaluate_day on sampled real days.
    m15, h4, _news, days = load_inputs()
    secs, code = h4_direction_series(h4)
    mine = collect_candidates(m15, secs, code, days)
    sample_days = sorted(days)[:: max(1, len(days) // 6)][:6]
    m15_sorted = m15.sort_values("timestamp_utc").reset_index(drop=True)
    for d in sample_days:
        ref = evaluate_day(m15_sorted, h4, d)
        got = [c for c in mine if str(c.ts_entry.floor("D").date()) == d]
        assert len(ref) == len(got), (d, len(ref), len(got))
        for a, b in zip(ref, got):
            assert a.signal_type.value == ("BUY" if b.direction == 1 else "SELL"), (d, a, b)
            assert abs(a.entry_price - b.entry) < 1e-9, (d, a, b)
            assert abs(a.stop_loss - b.sl) < 0.011, (d, a, b)
    print("self-check PASS (exit sim + evaluate_day equivalence on sampled days)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-check", action="store_true")
    args = parser.parse_args()
    if args.self_check:
        self_check()
        return

    m15, h4, news_minutes, days = load_inputs()
    secs, code = h4_direction_series(h4)
    cands = collect_candidates(m15, secs, code, days)
    print(f"raw candidates={len(cands)}")
    if not preflight(cands):
        print("VERDICT: REJECT_DESIGN")
        return

    df = m15.copy()
    df["ts"] = pd.to_datetime(df["timestamp_utc"], utc=True)
    df = df.sort_values("ts").reset_index(drop=True)
    pos_of_ts = {t: i for i, t in enumerate(df["ts"])}
    high = df["high"].to_numpy(dtype="float64")
    low = df["low"].to_numpy(dtype="float64")
    close = df["close"].to_numpy(dtype="float64")

    kept: list[Cand] = []
    blocked = 0
    for c in cands:
        if news_blocked(c.ts_entry, news_minutes):
            blocked += 1
            continue
        kept.append(c)
    print(f"news_blocked={blocked} kept={len(kept)}")

    # Non-overlap: 1 open position in the sample (skip while previous open).
    sampled: list[Cand] = []
    gross_list: list[float] = []
    open_until = -1
    skipped_overlap = 0
    for c in kept:
        i0 = pos_of_ts.get(c.ts_entry)
        if i0 is None:
            continue
        if i0 <= open_until:
            skipped_overlap += 1
            continue
        g, exit_i = simulate_exit(high, low, close, i0, c)
        if not np.isfinite(g):
            continue
        sampled.append(c)
        gross_list.append(g)
        open_until = exit_i
    print(f"skipped_overlap={skipped_overlap} sampled={len(sampled)}")
    gross = np.array(gross_list, dtype=float)
    yrs = np.array([c.ts_entry.year for c in sampled], dtype=int)
    hours = np.array([c.ts_entry.hour for c in sampled], dtype=int)
    cost1 = np.array([c.spread_pts * POINT / (1.5 * c.atr) for c in sampled], dtype=float)

    # Same-hour control: resample other sampled trades' geometry at same hour.
    rng = np.random.default_rng(42)
    ctrl_gross = np.empty(len(sampled), dtype=float)
    by_hour: dict[int, list[int]] = {}
    for k, h in enumerate(hours):
        by_hour.setdefault(int(h), []).append(k)
    for k in range(len(sampled)):
        pool = by_hour[int(hours[k])]
        j = int(pool[int(rng.integers(0, len(pool)))])
        ctrl_gross[k] = gross[j]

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
            f"cost={mult:.0f}x n={len(net)} PF={pf:.3f} net_mean={net.mean():+.4f} "
            f"wr={(net > 0).mean():.4f} ctrl={ctrl.mean():+.4f} "
            f"ci95=[{lo:+.4f},{hi:+.4f}] ann={gate['annual_pos_frac']:.2f} verdict={gate['verdict']}"
        )
        for y in sorted(set(yrs.tolist())):
            seg = net[yrs == y]
            print(f"  year {y}: n={len(seg)} mean={seg.mean():+.4f}")
    print("VERDICT:", "SMOKE_PASS_PROXY_ONLY" if all_pass else "REJECT_HYPOTHESIS")


if __name__ == "__main__":
    main()
