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
"""Tier B descriptive census of scheduled forced-flow candidate events.

Measures P(|close(T+2h)-close(T)| >= 3*ATR_M15(14)) at scheduled timestamps
vs same-day offset-minute controls, split into unsigned tail and directional
continuation tail (same sign as the 2h pre-event drift). No entries, no PnL,
no strategy module. See .handoff/tasks/TASK-MECHANISM-CENSUS-01.md.

pre-event drift is causal (bars <= T only); control windows overlap the event
window by construction, so this is a descriptive baseline, not independent
samples. No p-values are claimed.
"""

from __future__ import annotations

import argparse
import sqlite3

import pandas as pd

HORIZON_BARS = 8  # 8 x M15 = 2h (invariant time-invalidation window)
ATR_PERIOD = 14
TAIL_MULT = 3.0  # TP 2R at SL 1.5*ATR -> 3.0*ATR from entry
GATE_N = 100
TAIL_THRESHOLD = 0.364  # (1+c)/3 with c=0.093R fee-only H1 floor [DERIVED]
CONTROL_OFFSETS_MIN = (15, 30, 45)

XAU_PARQUET = "data/historical/xauusdm_m1_probe.parquet"
BTC_DB = "data/market_data.db"


def add_atr(df: pd.DataFrame) -> pd.DataFrame:
    prev_close = df["close"].shift(1)
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    out = df.copy()
    out["atr"] = tr.ewm(alpha=1.0 / ATR_PERIOD, adjust=False, min_periods=ATR_PERIOD).mean()
    return out


def to_m15(df: pd.DataFrame) -> pd.DataFrame:
    bucket = df["ts"].dt.floor("15min")
    return (
        df.assign(bucket=bucket)
        .groupby("bucket", sort=True)
        .agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"))
        .reset_index()
        .rename(columns={"bucket": "ts"})
    )


def metric_at(df: pd.DataFrame, idx: int) -> tuple[bool, bool, bool, bool] | None:
    """(unsigned_tail, directional_tail, plain_continuation, has_drift) or None."""
    t = df["ts"].iloc[idx]
    if idx - HORIZON_BARS < 0 or idx + HORIZON_BARS >= len(df):
        return None
    want_pre = t - pd.Timedelta(hours=2); want_post = t + pd.Timedelta(hours=2)
    if df["ts"].iloc[idx - HORIZON_BARS] > want_pre:
        return None
    if df["ts"].iloc[idx + HORIZON_BARS] < want_post:
        return None
        return None
    atr = df["atr"].iloc[idx]
    if pd.isna(atr) or atr <= 0:
        return None
    drift = df["close"].iloc[idx] - df["close"].iloc[idx - HORIZON_BARS]
    move = df["close"].iloc[idx + HORIZON_BARS] - df["close"].iloc[idx]
    unsigned = abs(move) >= TAIL_MULT * atr
    has_drift = drift != 0
    plain = has_drift and move != 0 and (move > 0) == (drift > 0)
    return unsigned, bool(unsigned and plain), bool(plain), has_drift


def rates(df: pd.DataFrame, times: pd.DatetimeIndex) -> dict[str, float | int]:
    pos = {ts: i for i, ts in enumerate(df["ts"])}
    unsigned = directional = plain = n_dir = n_complete = skipped = 0
    for t in times:
        i = pos.get(t)
        m = metric_at(df, i) if i is not None else None
        if m is None:
            skipped += 1
            continue
        n_complete += 1
        unsigned += m[0]
        directional += m[1]
        plain += m[2]
        n_dir += m[3]
    return {
        "n_complete": n_complete,
        "n_skipped": skipped,
        "n_directional_base": n_dir,
        "unsigned_rate": unsigned / n_complete if n_complete else 0.0,
        "directional_tail_rate": directional / n_dir if n_dir else 0.0,
        "plain_continuation_rate": plain / n_dir if n_dir else 0.0,
    }


def clock_events(df: pd.DataFrame, clocks: list[tuple[int, int]]) -> pd.DatetimeIndex:
    mask = df["ts"].apply(lambda t: (t.hour, t.minute) in clocks)
    return pd.DatetimeIndex(df.loc[mask, "ts"])


def offset_controls(events: pd.DatetimeIndex) -> pd.DatetimeIndex:
    out: list[pd.Timestamp] = []
    for t in events:
        for off in CONTROL_OFFSETS_MIN:
            out.append(t + pd.Timedelta(minutes=off))
    return pd.DatetimeIndex(out)


def verdict(name: str, ev: dict[str, float | int], ct: dict[str, float | int]) -> str:
    passes = (
        int(ev["n_complete"]) >= GATE_N
        and float(ev["directional_tail_rate"]) >= TAIL_THRESHOLD
        and float(ev["directional_tail_rate"]) > float(ct["directional_tail_rate"])
    )
    return "CANDIDATE_PASSES_TAIL_TEST" if passes else "NO_CANDIDATE_PASSES"


def fmt_row(name: str, ev: dict[str, float | int], ct: dict[str, float | int]) -> str:
    return (
        f"{name:<32} n={int(ev['n_complete']):>4} skip={int(ev['n_skipped']):>3} "
        f"dirBase={int(ev['n_directional_base']):>4} | unsigned evt={float(ev['unsigned_rate']):.3f} "
        f"ctrl={float(ct['unsigned_rate']):.3f} | dirTail evt={float(ev['directional_tail_rate']):.3f} "
        f"ctrl={float(ct['directional_tail_rate']):.3f} | plainCont evt={float(ev['plain_continuation_rate']):.3f} "
        f"ctrl={float(ct['plain_continuation_rate']):.3f} | {verdict(name, ev, ct)}"
    )


def self_check() -> None:
    idx = pd.date_range("2025-01-01", periods=200, freq="15min", tz="UTC")
    close = 100.0 + pd.Series(range(200)) * 0.1
    close.iloc[40 + HORIZON_BARS] += 5.0  # forced +5 tail jump 2h after index 40
    df = pd.DataFrame(
        {"ts": idx, "open": close, "high": close + 0.5, "low": close - 0.5, "close": close}
    )
    df = add_atr(df)
    ev = rates(df, pd.DatetimeIndex([idx[40]]))
    assert ev["n_complete"] == 1 and ev["unsigned_rate"] == 1.0, ev
    assert ev["directional_tail_rate"] == 1.0 and ev["plain_continuation_rate"] == 1.0, ev
    flat = df.copy()
    flat["close"] = 100.0
    flat = add_atr(flat)
    flat_ev = rates(flat, pd.DatetimeIndex([idx[40]]))
    assert flat_ev["n_complete"] == 1 and flat_ev["unsigned_rate"] == 0.0, flat_ev
    assert flat_ev["n_directional_base"] == 0, flat_ev
    print("self-check PASS")


def load_xau() -> pd.DataFrame:
    df = pd.read_parquet(XAU_PARQUET)
    df = df.rename(columns={"timestamp_utc": "ts"})[["ts", "open", "high", "low", "close"]]
    return add_atr(to_m15(df.sort_values("ts").reset_index(drop=True)))


def load_btc() -> pd.DataFrame:
    con = sqlite3.connect(BTC_DB)
    df = pd.read_sql_query(
        "SELECT ts_minute_utc AS ts, open, high, low, close FROM binance_aggtrades_m1 "
        "ORDER BY ts_minute_utc",
        con,
    )
    con.close()
    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    return add_atr(to_m15(df))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-check", action="store_true")
    args = parser.parse_args()
    if args.self_check:
        self_check()
        return

    xau, btc = load_xau(), load_btc()
    print(f"XAU M15 bars={len(xau)} span={xau['ts'].min()}..{xau['ts'].max()}")
    print(f"BTC M15 bars={len(btc)} span={btc['ts'].min()}..{btc['ts'].max()}")
    print(f"threshold: GATE_N={GATE_N} directional-tail>={TAIL_THRESHOLD:.3f}\n")

    candidates: list[tuple[str, pd.DataFrame, list[tuple[int, int]]]] = [
        ("XAU_LONDON_PM_FIX_1500", xau, [(15, 0)]),
        ("XAU_NY_COMEX_SETTLEMENT_2000", xau, [(20, 0)]),
        ("BTC_FUNDING_0000", btc, [(0, 0)]),
        ("BTC_FUNDING_0800", btc, [(8, 0)]),
        ("BTC_FUNDING_1600", btc, [(16, 0)]),
        ("BTC_FUNDING_POOLED", btc, [(0, 0), (8, 0), (16, 0)]),
        ("BTC_US_CASH_OPEN_1330", btc, [(13, 30)]),
    ]
    any_pass = False
    for name, frame, clocks in candidates:
        events = clock_events(frame, clocks)
        ev = rates(frame, events)
        ct = rates(frame, offset_controls(events))
        any_pass = any_pass or verdict(name, ev, ct) == "CANDIDATE_PASSES_TAIL_TEST"
        print(fmt_row(name, ev, ct))
    print("\nOVERALL:", "CANDIDATE_PASSES_TAIL_TEST" if any_pass else "NO_CANDIDATE_PASSES")


if __name__ == "__main__":
    main()
