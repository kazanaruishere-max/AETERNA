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
"""BTCUSDT CVD-dislocation falsifier (offline, tradable, anti-lookahead).

Entry hanya di open bar sesudah sinyal CVD30 ekstrem. Falsifier saja,
bukan modul strategi dan tidak wired ke runtime.
"""
# ponytail: falsifier CVD satu-layar; cost proxy dinyatakan, BTC S1 belum pinned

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
WINDOW = 30
THRESH = 0.20
ATR_PERIOD = 14
SL_ATR_MULT = 1.5
MIN_RR = 2.0
MAX_HOLD = 32
FEE_BPS_ROUNDTRIP = 10.0  # 5 bps/sisi proxy
SLIP_BPS_ROUNDTRIP = 10.0  # 5 bps/sisi proxy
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


def load_bars(db_path: Path = DB_PATH) -> dict[str, object]:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT ts_minute_utc, open, high, low, close, volume,
                   trade_count, taker_buy_qty, taker_sell_qty, cvd_qty
            FROM binance_aggtrades_m1
            ORDER BY ts_minute_utc
            """
        ).fetchall()
    ts = pd.to_datetime([r[0] for r in rows], utc=True)
    arr = np.array([[float(r[i]) for i in range(1, 10)] for r in rows], dtype=float)
    o, h, l, c, vol, _cnt, buy, sell, cvd = [arr[:, i] for i in range(9)]
    prev = np.roll(c, 1)
    prev[0] = np.nan
    tr = np.maximum(np.maximum(h - l, np.abs(h - prev)), np.abs(l - prev))
    atr = pd.Series(tr).rolling(ATR_PERIOD).mean().to_numpy(dtype=float)
    return {
        "ts": ts,
        "open": o, "high": h, "low": l, "close": c,
        "volume": vol, "buy": buy, "sell": sell, "cvd": cvd,
        "atr": atr,
        "minute": (ts.hour * 60 + ts.minute).to_numpy(dtype=int),
        "date": np.array([str(d) for d in ts.date]),
        "hour": ts.hour.to_numpy(dtype=int),
        "n": len(rows),
    }


def signal_index(a: dict[str, object]) -> tuple[np.ndarray, np.ndarray]:
    cvd30 = pd.Series(a["cvd"]).rolling(WINDOW).sum().to_numpy(dtype=float)  # type: ignore[arg-type]
    vol30 = pd.Series(a["volume"]).rolling(WINDOW).sum().to_numpy(dtype=float)  # type: ignore[arg-type]
    with np.errstate(divide="ignore", invalid="ignore"):
        imb = np.where(vol30 > 0, cvd30 / np.where(vol30 == 0, np.nan, vol30), np.nan)
    return cvd30, imb


def simulate(a: dict[str, object], signal_i: int, direction: str) -> Outcome | None:
    entry_i = signal_i + 1
    n = int(a["n"])  # type: ignore[arg-type]
    if entry_i >= n:
        return None
    atr = float(a["atr"][signal_i])  # type: ignore[index]
    if not np.isfinite(atr) or atr <= 0:
        return None
    entry = float(a["open"][entry_i])  # type: ignore[index]
    if direction == "LONG":
        sl = float(a["low"][signal_i]) - SL_ATR_MULT * atr  # type: ignore[index]
    else:
        sl = float(a["high"][signal_i]) + SL_ATR_MULT * atr  # type: ignore[index]
    risk = abs(entry - sl)
    if risk <= 0 or not np.isfinite(risk):
        return None
    if (direction == "LONG" and entry <= sl) or (direction == "SHORT" and entry >= sl):
        return None
    tp = entry + MIN_RR * risk if direction == "LONG" else entry - MIN_RR * risk
    reason, price = "MAX_HOLD", float(a["close"][min(entry_i + MAX_HOLD - 1, n - 1)])  # type: ignore[index]
    for i in range(entry_i, min(entry_i + MAX_HOLD, n)):
        hi, lo_i = float(a["high"][i]), float(a["low"][i])  # type: ignore[index]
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
    cost_bps = FEE_BPS_ROUNDTRIP + SLIP_BPS_ROUNDTRIP
    cost = (cost_bps / 10000.0 * entry) / risk
    return Outcome(direction, float(gross), float(cost), float(gross - cost), reason)


def first_event(a: dict[str, object], imb: np.ndarray) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    used_hours: set[tuple[str, int]] = set()
    dates = a["date"]
    for i in range(WINDOW, int(a["n"]) - 1):  # type: ignore[arg-type]
        v = float(imb[i])
        if not np.isfinite(v):
            continue
        key = (str(dates[i]), int(a["hour"][i]))  # type: ignore[index]
        if key in used_hours:
            continue
        if v <= -THRESH:
            out.append((i, "LONG"))
            used_hours.add(key)
        elif v >= THRESH:
            out.append((i, "SHORT"))
            used_hours.add(key)
    return out


def summary(rows: list[Outcome]) -> dict[str, object]:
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


def run(a: dict[str, object]) -> dict[str, object]:
    _, imb = signal_index(a)
    events = first_event(a, imb)
    treated: list[Outcome] = []
    treated_years: list[int] = []
    gap = 0
    open_until = -1
    by_day: dict[str, int] = {}
    dates = a["date"]
    feasible_events: list[tuple[int, str]] = []
    for sig_i, direction in events:
        if sig_i <= open_until:
            continue
        day = str(dates[sig_i])  # type: ignore[index]
        if by_day.get(day, 0) >= 5:
            continue
        o = simulate(a, sig_i, direction)
        if o is None:
            gap += 1
            continue
        treated.append(o)
        treated_years.append(int(day[:4]))
        feasible_events.append((sig_i, direction))
        by_day[day] = by_day.get(day, 0) + 1
        open_until = sig_i + 1 + MAX_HOLD
    rng = np.random.default_rng(SEED)
    hour = a["hour"]
    atr = a["atr"]
    control: list[Outcome] = []
    n = int(a["n"])  # type: ignore[arg-type]
    for sig_i, direction in feasible_events:
        target_hour = int(hour[sig_i])  # type: ignore[index]
        pool = [j for j in range(WINDOW, n - 1) if int(hour[j]) == target_hour and np.isfinite(float(atr[j]))]  # type: ignore[index]
        if not pool:
            continue
        tries = 0
        made = 0
        while made < CONTROL_PER_EVENT and tries < 40:
            tries += 1
            j = int(pool[int(rng.integers(0, len(pool)))])
            o = simulate(a, j, direction)
            if o is not None:
                control.append(o)
                made += 1
    t = summary(treated)
    c = summary(control)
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
        "generated": len(events),
        "gap_infeasible": int(gap),
        "treatment": t,
        "control_same_hour": c,
        "verdict": verdict,
        "cost_model": "proxy: fee 10bps RT + slip 10bps RT; BTC S1 UNKNOWN",
    }


def main() -> int:
    sha = sha256_file(DB_PATH) if DB_PATH.exists() else ""
    a = load_bars(DB_PATH)
    result = {"db": str(DB_PATH), "db_sha256": sha, "bars": int(a["n"]), "result": run(a)}  # type: ignore[arg-type]
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
