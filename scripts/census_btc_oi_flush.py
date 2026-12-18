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
"""Tier B descriptive census: intraday OI-flush events, both directions.

Zero-download: reuses the checksum-verified metrics/OI archive and the
2025-Q1 BTCUSDT M1 bars already on disk.

Event definition (frozen in the packet BEFORE results):
  - relative change of sum_open_interest over 15m (3 bars) or 1h (12 bars)
  - at or below the p05 / p01 quantile of that change over 2025-Q1
  - AND the M15 bar at the event minute has range >= p75 range of Q1
  - one event per >=2h (chronological greedy suppression)
OI rows with a zero denominator are never events.

Directions measured on T+1h / T+2h / T+4h:
  - CONTINUATION: follow the flush-window price direction
  - FADE/RECLAIM: opposite the flush-window direction
Control = same timestamp +/-24h. No entries, no strategy module.

See .handoff/tasks/TASK-BTC-OI-FLUSH-CENSUS-01.md.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from scripts.census_btc_funding_oi import load_bars_m15, load_oi

OI_STEP_MS = 300_000  # 5-minute metrics spacing (verified in probe)
SUPPRESS_MS = 2 * 3_600_000
WINDOWS = {"W15": 3, "W60": 12}
QUANTILES = (0.05, 0.01)
HORIZONS = (1, 2, 4)
GATE_N, COST_FLOOR, TAIL_THRESHOLD = 100, 0.20, 0.364
TAIL_MULT, ATR_PERIOD = 3.0, 14
FEE_RT_BPS = 10.0


@dataclass
class DirStats:
    n: int = 0
    tail: int = 0
    plain: int = 0
    costs: list[float] = field(default_factory=list)
    mfe: list[float] = field(default_factory=list)
    mae: list[float] = field(default_factory=list)


def rel_change(values: np.ndarray, steps: int) -> np.ndarray:
    out = np.full(len(values), np.nan)
    denom = values[:-steps]
    ok = denom > 0
    segment = np.full(len(denom), np.nan)
    segment[ok] = (values[steps:][ok] - denom[ok]) / denom[ok]
    out[steps:] = segment
    return out


def suppress(times_ms: np.ndarray, idx: np.ndarray) -> list[int]:
    kept: list[int] = []
    last = -10**18
    for i in idx:
        if times_ms[i] - last >= SUPPRESS_MS:
            kept.append(int(i))
            last = int(times_ms[i])
    return kept


def build_events(oi: pd.DataFrame, bars: pd.DataFrame) -> dict[str, list[pd.Timestamp]]:
    oi = oi.sort_values("ts_ms").reset_index(drop=True)
    times = oi["ts_ms"].to_numpy(dtype="int64")
    values = oi["oi"].to_numpy(dtype="float64")
    pos = {ts: i for i, ts in enumerate(bars["ts"])}
    ranges = (bars["high"] - bars["low"]).to_numpy(dtype="float64")
    range_p75 = float(np.quantile(ranges, 0.75))
    out: dict[str, list[pd.Timestamp]] = {}
    for wname, steps in WINDOWS.items():
        ch = rel_change(values, steps)
        for q in QUANTILES:
            thr = float(np.nanquantile(ch, q))
            cand = np.where(ch <= thr)[0]
            events: list[pd.Timestamp] = []
            for i in suppress(times, cand):
                t = pd.Timestamp(times[i], unit="ms", tz="UTC").floor("15min")
                j = pos.get(t)
                if j is None or ranges[j] < range_p75:
                    continue
                events.append(t)
            out[f"{wname}_P{int(q * 100):02d}"] = events
    return out


def measure_direction(
    bars: pd.DataFrame,
    events: list[pd.Timestamp],
    horizon_h: int,
    follow: bool,
) -> tuple[DirStats, int]:
    """follow=True -> CONTINUATION (flush direction); False -> FADE."""
    pos = {ts: i for i, ts in enumerate(bars["ts"])}
    steps = horizon_h * 4
    st = DirStats(costs=[], mfe=[], mae=[])
    skipped = 0
    for t in events:
        i = pos.get(t)
        if i is None or i + steps >= len(bars):
            skipped += 1
            continue
        flush_steps = 1  # direction base: close move over the preceding M15 bar
        if i - flush_steps < 0:
            skipped += 1
            continue
        atr = float(bars["atr"].iloc[i])
        if not np.isfinite(atr) or atr <= 0:
            skipped += 1
            continue
        flush_dir = float(bars["close"].iloc[i] - bars["close"].iloc[i - flush_steps])
        if flush_dir == 0:
            skipped += 1
            continue
        sign = 1.0 if flush_dir > 0 else -1.0
        if not follow:
            sign = -sign
        move = float(bars["close"].iloc[i + steps] - bars["close"].iloc[i])
        r_unit = 1.5 * atr
        tail = abs(move) >= TAIL_MULT * atr and (move > 0) == (sign > 0)
        plain = move != 0 and (move > 0) == (sign > 0)
        st.n += 1
        st.tail += bool(tail)
        st.plain += bool(plain)
        st.costs.append(FEE_RT_BPS / 10_000.0 * float(bars["close"].iloc[i]) / r_unit)
        window = bars["close"].iloc[i : i + steps + 1]
        signed = (window - float(bars["close"].iloc[i])) * sign / r_unit
        st.mfe.append(float(signed.max()))
        st.mae.append(float(signed.min()))
    return st, skipped


def median_or0(values: list[float]) -> float:
    return float(np.median(values)) if values else 0.0


def fmt(name: str, horizon_h: int, mode: str, st: DirStats, skipped: int, ctrl: DirStats) -> str:
    pre_ok = st.n >= GATE_N and median_or0(st.costs) <= COST_FLOOR
    tail_rate = st.tail / st.n if st.n else 0.0
    ctrl_rate = ctrl.tail / ctrl.n if ctrl.n else 0.0
    plain_rate = st.plain / st.n if st.n else 0.0
    verdict = (
        "CANDIDATE_PASSES_TAIL_TEST"
        if pre_ok and tail_rate >= TAIL_THRESHOLD and tail_rate > ctrl_rate and plain_rate > 0.5
        else ("REJECT_DESIGN_PREFLIGHT" if not pre_ok else "NO_CANDIDATE_PASSES")
    )
    return (
        f"{name:<18} {mode:<12} T+{horizon_h}h n={st.n:>4} skip={skipped:>3} "
        f"costR={median_or0(st.costs):.3f} | tail={tail_rate:.3f} ctrl={ctrl_rate:.3f} "
        f"| plain={plain_rate:.3f} | medMFE_R={median_or0(st.mfe):.2f} "
        f"medMAE_R={median_or0(st.mae):.2f} | {verdict}"
    )


def self_check() -> None:
    from scripts.census_btc_funding_oi import add_atr

    idx = pd.date_range("2025-01-01", periods=300, freq="15min", tz="UTC")
    close = 100.0 + np.arange(300) * 0.1
    close[52] += 4.0  # T+2h (8 bars after idx 44) tail-consistent jump
    bars = add_atr(
        pd.DataFrame(
            {"ts": idx, "open": close, "high": close + 0.5, "low": close - 0.5, "close": close}
        )
    )
    st, skipped = measure_direction(bars, [idx[44]], 2, follow=True)
    assert skipped == 0 and st.n == 1 and st.tail == 1, (st, skipped)
    st_fade, _ = measure_direction(bars, [idx[44]], 2, follow=False)
    assert st_fade.tail == 0, st_fade
    print("self-check PASS")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-check", action="store_true")
    args = parser.parse_args()
    if args.self_check:
        self_check()
        return

    bars = load_bars_m15()
    oi = load_oi()
    if oi is None:
        print("OI UNAVAILABLE: metrics probe found no OI column")
        return
    events_by_name = build_events(oi, bars)
    print(f"bars M15={len(bars)} oi_rows={len(oi)} thresholds: GATE_N={GATE_N} "
          f"cost<={COST_FLOOR} tail>={TAIL_THRESHOLD}\n")
    for name, events in events_by_name.items():
        controls = [t + pd.Timedelta(days=d) for t in events for d in (1, -1)]
        for horizon_h in HORIZONS:
            for mode, follow in (("CONTINUATION", True), ("FADE", False)):
                st, skipped = measure_direction(bars, events, horizon_h, follow)
                ctrl, _ = measure_direction(bars, controls, horizon_h, follow)
                print(fmt(name, horizon_h, mode, st, skipped, ctrl))


if __name__ == "__main__":
    main()
