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
"""BTCUSDT H1 compression-release continuation falsifier (offline, tradable).

Trigger memakai rolling quantile historis sebelum bar keputusan; tidak ada
threshold statis. Entry hanya di open bar sesudah trigger. Cost memakai fee
taker lower bound 10 bps roundtrip; spread/slippage BTC masih UNKNOWN.
"""
# ponytail: falsifier satu-hipotesis; modul hanya bila gate lolos dengan margin

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.falsifier_gate import evaluate_falsifier_gate

DB_PATH = Path("data/market_data.db")
TRAIL_WINDOW = 168  # 7 hari H1
MIN_TRAIN = 100
ATR_PERIOD = 14
SL_ATR_MULT = 1.5
MIN_RR = 2.0
MAX_HOLD_BARS = 4
FEE_RT_FRAC = 0.0010  # taker 5 bps/side
CONTROL_PER_EVENT = 5
SEED = 42


@dataclass(frozen=True)
class Outcome:
    direction: str
    gross_r: float
    cost_r: float
    net_r: float
    exit_reason: str


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_h1(db_path: Path = DB_PATH) -> pd.DataFrame:
    with sqlite3.connect(db_path) as conn:
        df = pd.read_sql_query(
            """
            SELECT ts_minute_utc, open, high, low, close
            FROM binance_aggtrades_m1 ORDER BY ts_minute_utc
            """,
            conn,
            parse_dates=["ts_minute_utc"],
        )
    df = df.rename(columns={"ts_minute_utc": "ts"})
    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    out = (
        df.set_index("ts")
        .resample("60min", label="left", closed="left")
        .agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"))
        .dropna(subset=["open"])
        .reset_index()
    )
    prev = out["close"].shift(1)
    tr = pd.concat([out["high"] - out["low"], (out["high"] - prev).abs(), (out["low"] - prev).abs()], axis=1).max(axis=1)
    out["atr14"] = tr.rolling(ATR_PERIOD).mean()
    out["date"] = out["ts"].dt.date.astype(str)
    out["hour"] = out["ts"].dt.hour
    return out


def trailing_quantile(values: np.ndarray, q: float) -> np.ndarray:
    s = pd.Series(values, dtype=float)
    return s.shift(1).rolling(TRAIL_WINDOW, min_periods=MIN_TRAIN).quantile(q).to_numpy(dtype=float)


def candidates(df: pd.DataFrame) -> list[tuple[int, str]]:
    atr = df["atr14"].to_numpy(dtype=float)
    body = (df["close"] - df["open"]).to_numpy(dtype=float)
    atr_q30 = trailing_quantile(atr, 0.30)
    body_q75 = trailing_quantile(np.abs(body), 0.75)
    out: list[tuple[int, str]] = []
    used_days: set[tuple[str, int]] = set()
    dates = df["date"].astype(str).to_numpy()
    hours = df["hour"].to_numpy(dtype=int)
    for i in range(len(df) - 1):
        if not np.isfinite(atr_q30[i]) or not np.isfinite(body_q75[i]):
            continue
        key = (str(dates[i]), int(hours[i]))
        if key in used_days:
            continue
        if atr[i] > atr_q30[i]:
            continue
        if body[i] == 0 or abs(body[i]) < body_q75[i]:
            continue
        out.append((i, "LONG" if body[i] > 0 else "SHORT"))
        used_days.add(key)
    return out


def simulate(df: pd.DataFrame, signal_i: int, direction: str) -> Outcome | None:
    entry_i = signal_i + 1
    if entry_i >= len(df):
        return None
    atr = float(df.at[signal_i, "atr14"])
    if not np.isfinite(atr) or atr <= 0:
        return None
    entry = float(df.at[entry_i, "open"])
    if direction == "LONG":
        sl = float(df.at[signal_i, "low"]) - SL_ATR_MULT * atr
    else:
        sl = float(df.at[signal_i, "high"]) + SL_ATR_MULT * atr
    risk = abs(entry - sl)
    if risk <= 0 or not np.isfinite(risk):
        return None
    if (direction == "LONG" and entry <= sl) or (direction == "SHORT" and entry >= sl):
        return None
    tp = entry + MIN_RR * risk if direction == "LONG" else entry - MIN_RR * risk
    reason, price = "MAX_HOLD", float(df.at[min(entry_i + MAX_HOLD_BARS - 1, len(df) - 1), "close"])
    for j in range(entry_i, min(entry_i + MAX_HOLD_BARS, len(df))):
        hi, lo_i = float(df.at[j, "high"]), float(df.at[j, "low"])
        if direction == "LONG":
            if lo_i <= sl:
                reason, price = "SL_HIT", float(sl)
                break
            if hi >= tp:
                reason, price = "TP_HIT", float(tp)
                break
        else:
            if hi >= sl:
                reason, price = "SL_HIT", float(sl)
                break
            if lo_i <= tp:
                reason, price = "TP_HIT", float(tp)
                break
    gross = (price - entry) / risk if direction == "LONG" else (entry - price) / risk
    cost = (FEE_RT_FRAC * entry) / risk
    return Outcome(direction, float(gross), float(cost), float(gross - cost), reason)


def simulate_control(df: pd.DataFrame, signal_i: int, direction: str) -> Outcome | None:
    # Kontrol memakai geometri yang sama dari bar acak, hanya signal bar diganti.
    return simulate(df, signal_i, direction)


def summarize(rows: list[Outcome]) -> dict[str, object]:
    if not rows:
        return {"n": 0}
    g = np.array([r.gross_r for r in rows], dtype=float)
    c = np.array([r.cost_r for r in rows], dtype=float)
    net = np.array([r.net_r for r in rows], dtype=float)
    return {
        "n": len(rows),
        "gross_mean": float(g.mean()), "gross_median": float(np.median(g)),
        "net_mean": float(net.mean()), "net_median": float(np.median(net)),
        "cost_median": float(np.median(c)), "cost_p90": float(np.percentile(c, 90)),
        "win_net": float((net > 0).mean()),
        "sl": int(sum(r.exit_reason == "SL_HIT" for r in rows)),
        "tp": int(sum(r.exit_reason == "TP_HIT" for r in rows)),
        "max_hold": int(sum(r.exit_reason == "MAX_HOLD" for r in rows)),
    }


def run(df: pd.DataFrame) -> dict[str, object]:
    cand = candidates(df)
    treated: list[Outcome] = []
    treated_years: list[int] = []
    gap = 0
    open_until = -1
    by_day: dict[str, int] = {}
    feasible: list[tuple[int, str]] = []
    for sig_i, direction in cand:
        day = str(df.at[sig_i, "date"])
        if sig_i <= open_until:
            continue
        if by_day.get(day, 0) >= 5:
            continue
        o = simulate(df, sig_i, direction)
        if o is None:
            gap += 1
            continue
        treated.append(o)
        treated_years.append(int(day[:4]))
        feasible.append((sig_i, direction))
        by_day[day] = by_day.get(day, 0) + 1
        open_until = sig_i + 1 + MAX_HOLD_BARS
    rng = np.random.default_rng(SEED)
    hours = df["hour"].to_numpy(dtype=int)
    atr = df["atr14"].to_numpy(dtype=float)
    control: list[Outcome] = []
    for sig_i, direction in feasible:
        target_hour = int(hours[sig_i])
        pool = [j for j in range(MIN_TRAIN, len(df) - 1) if int(hours[j]) == target_hour and np.isfinite(float(atr[j]))]
        if not pool:
            continue
        made = 0
        tries = 0
        while made < CONTROL_PER_EVENT and tries < 40:
            tries += 1
            j = int(pool[int(rng.integers(0, len(pool)))])
            o = simulate_control(df, j, direction)
            if o is not None:
                control.append(o)
                made += 1
    t = summarize(treated)
    c = summarize(control)
    t_arr = np.array([r.net_r for r in treated], dtype=float)
    c_arr = np.array([r.net_r for r in control], dtype=float)
    gate = evaluate_falsifier_gate(t_arr, treated_years, c_arr)
    verdict = "REJECT"
    if int(t.get("n", 0)) < 100:
        verdict = "RUN_EVIDENCE_REJECT_n_lt_100"
    elif gate["verdict"] != "SMOKE_PASS_PROXY_ONLY":
        verdict = "REJECT"
    elif float(t["cost_median"]) >= 0.10 or float(t["cost_p90"]) >= 0.25:  # type: ignore[arg-type]
        verdict = "REJECT_FEASIBILITY"
    else:
        verdict = "SMOKE_PASS_PROXY_ONLY"
    t["annual_pos_frac"] = gate["annual_pos_frac"]
    t["uplift_ci95_low"] = gate["uplift_ci95_low"]
    return {
        "generated": len(cand),
        "gap_infeasible": int(gap),
        "treatment": t,
        "control_same_hour": c,
        "cost_model": "fee-only taker 10bps RT; spread/slippage BTC UNKNOWN (lower bound)",
        "verdict": verdict,
    }


def main() -> int:
    df = load_h1(DB_PATH)
    out = {"symbol": "BTCUSDT", "bars_h1": len(df), "db_sha256": sha256_file(DB_PATH), "result": run(df)}
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
