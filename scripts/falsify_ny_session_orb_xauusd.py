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
"""Falsifier NY-Session ORB XAUUSDm (offline, research-only).

Definisi beku TASK-STRATEGY-FALSIFY-05. Basis posisi bersih sama seperti
falsifier sebelumnya. Cost = spread + S1 adverse slippage rata-rata 42.17 poin.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from instruments.xauusd.strategies.ny_session_orb_v1 import (
    MIN_RR,
    SL_ATR_MULT,
    generate_orb_candidates,
    prepare_m15,
)
from scripts.falsifier_gate import evaluate_falsifier_gate

POINT = 0.001
LAST_BAR_START_MIN = 19 * 60 + 30
S1_ADVERSE_SLIP_PTS_AVG = (47.0 + 206.0) / 6.0
DEFAULT_PARQUET = Path("data/historical/xauusdm_m15.parquet")
EXPECTED_SHA256 = "54f17ca1c27966189a7275c9e6fd2f94227dad5b3acd891a3ab9e3381741588d"


@dataclass(frozen=True)
class EventResult:
    direction: str
    entry: float
    sl: float
    tp: float
    exit_reason: str
    gross_r: float
    cost_r: float
    net_r: float


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_arrays(path: Path = DEFAULT_PARQUET) -> dict[str, object]:
    full = pd.read_parquet(path)
    a = prepare_m15(full)
    ts = pd.to_datetime(full["timestamp_utc"], utc=True)
    order = np.argsort(ts.to_numpy())
    dates = a["date"]
    assert isinstance(dates, np.ndarray)
    minute = a["minute"]
    assert isinstance(minute, np.ndarray)
    uniq, inv = np.unique(dates, return_inverse=True)
    flat: dict[str, int] = {}
    for k, d in enumerate(uniq):
        rows = np.where(inv == k)[0]
        inside = rows[minute[rows] <= LAST_BAR_START_MIN]
        flat[str(d)] = int(inside.max()) if len(inside) else int(rows.min())
    if "spread" in full.columns:
        spr = pd.to_numeric(full["spread"], errors="coerce").fillna(200).to_numpy(dtype=float)[order]
    else:
        spr = np.full(len(full), 200.0)
    a["flat"] = flat
    a["spread"] = spr
    a["ts"] = ts.iloc[order].reset_index(drop=True)
    return a


def simulate(a: dict[str, object], trig_i: int, direction: str, entry_i: int, sl: float) -> EventResult | None:
    entry = float(a["open"][entry_i])  # type: ignore[index]
    risk = abs(entry - sl)
    if risk <= 0 or not np.isfinite(risk):
        return None
    tp = entry + MIN_RR * risk if direction == "LONG" else entry - MIN_RR * risk
    flat_i = int(a["flat"][str(a["date"][entry_i])])  # type: ignore[index]
    reason, price = "SESSION_FLAT", float(a["close"][flat_i])  # type: ignore[index]
    for i in range(entry_i, flat_i + 1):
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
    cost = (float(a["spread"][trig_i]) + S1_ADVERSE_SLIP_PTS_AVG) * POINT / risk  # type: ignore[index]
    return EventResult(direction, entry, float(sl), float(tp), reason, float(gross), float(cost), float(gross - cost))


def run_orb(a: dict[str, object]) -> dict[str, object]:
    cand = generate_orb_candidates(a)
    stats: dict[str, object] = {
        "generated": 0, "opened": 0, "overlap_skipped": 0, "spread_gated": 0,
        "infeasible": 0, "quota_skipped": 0,
    }
    events: list[EventResult] = []
    years: list[int] = []
    open_until = -1
    by_day: dict[str, int] = {}
    n = int(a["n"])  # type: ignore[arg-type]
    dates = a["date"]
    for c in cand:
        idx, direction = c.index, c.direction
        d = str(dates[idx])  # type: ignore[index]
        stats["generated"] = int(stats["generated"]) + 1  # type: ignore[arg-type]
        if float(a["spread"][idx]) > 260:  # type: ignore[index]
            stats["spread_gated"] = int(stats["spread_gated"]) + 1  # type: ignore[arg-type]
            continue
        if idx <= open_until:
            stats["overlap_skipped"] = int(stats["overlap_skipped"]) + 1  # type: ignore[arg-type]
            continue
        if by_day.get(d, 0) >= 5:
            stats["quota_skipped"] = int(stats["quota_skipped"]) + 1  # type: ignore[arg-type]
            continue
        ei = idx + 1
        if ei >= n or str(dates[ei]) != d:
            stats["infeasible"] = int(stats["infeasible"]) + 1  # type: ignore[arg-type]
            continue
        eo = float(a["open"][ei])  # type: ignore[index]
        if direction == "LONG" and eo <= c.or_high:
            stats["infeasible"] = int(stats["infeasible"]) + 1  # type: ignore[arg-type]
            continue
        if direction == "SHORT" and eo >= c.or_low:
            stats["infeasible"] = int(stats["infeasible"]) + 1  # type: ignore[arg-type]
            continue
        atr = float(a["atr"][idx])  # type: ignore[index]
        if not np.isfinite(atr) or atr <= 0:
            stats["infeasible"] = int(stats["infeasible"]) + 1  # type: ignore[arg-type]
            continue
        if direction == "LONG":
            sl = float(a["low"][idx]) - SL_ATR_MULT * atr  # type: ignore[index]
        else:
            sl = float(a["high"][idx]) + SL_ATR_MULT * atr  # type: ignore[index]
        res = simulate(a, idx, direction, ei, sl)
        if res is None:
            stats["infeasible"] = int(stats["infeasible"]) + 1  # type: ignore[arg-type]
            continue
        stats["opened"] = int(stats["opened"]) + 1  # type: ignore[arg-type]
        by_day[d] = by_day.get(d, 0) + 1
        flat_i = int(a["flat"][d])  # type: ignore[index]
        ex_i = flat_i
        for i in range(ei, flat_i + 1):
            hi, lo_i = float(a["high"][i]), float(a["low"][i])  # type: ignore[index]
            if direction == "LONG":
                if lo_i <= sl or hi >= res.tp:
                    ex_i = i
                    break
            else:
                if hi >= sl or lo_i <= res.tp:
                    ex_i = i
                    break
        open_until = ex_i
        events.append(res)
        years.append(int(d[:4]))
    gross_arr = np.array([e.gross_r for e in events], dtype=float)
    cost_arr = np.array([e.cost_r for e in events], dtype=float)
    net_arr = gross_arr - cost_arr
    out: dict[str, object] = dict(stats)
    out["n_opened"] = int(out["opened"])  # type: ignore[arg-type]
    if events:
        out["gross_mean_r"] = float(gross_arr.mean())
        out["gross_median_r"] = float(np.median(gross_arr))
        out["net_mean_r"] = float(net_arr.mean())
        out["net_median_r"] = float(np.median(net_arr))
        out["cost_r_median"] = float(np.median(cost_arr))
        out["cost_r_p90"] = float(np.percentile(cost_arr, 90))
        out["win_rate_net"] = float((net_arr > 0).mean())
        out["sl_first"] = int(sum(e.exit_reason == "SL_HIT" for e in events))
        out["tp_first"] = int(sum(e.exit_reason == "TP_HIT" for e in events))
        out["session_flat"] = int(sum(e.exit_reason == "SESSION_FLAT" for e in events))
        out["long_n"] = int(sum(e.direction == "LONG" for e in events))
        out["short_n"] = int(sum(e.direction == "SHORT" for e in events))
    else:
        out.update({
            "gross_mean_r": 0.0, "gross_median_r": 0.0, "net_mean_r": 0.0, "net_median_r": 0.0,
            "cost_r_median": 0.0, "cost_r_p90": 0.0, "win_rate_net": 0.0,
            "sl_first": 0, "tp_first": 0, "session_flat": 0, "long_n": 0, "short_n": 0,
        })
    gen = int(out["generated"])  # type: ignore[arg-type]
    out["infeasible_ratio"] = float(int(out["infeasible"]) / gen) if gen else 0.0  # type: ignore[arg-type]
    gate = evaluate_falsifier_gate(net_arr, years)
    out["annual_pos_frac"] = gate["annual_pos_frac"]
    out["uplift_ci95_low"] = gate["uplift_ci95_low"]
    if int(out["n_opened"]) < 100:  # type: ignore[arg-type]
        out["verdict"] = "RUN_EVIDENCE_REJECT_n_lt_100"
    elif gate["verdict"] != "SMOKE_PASS_PROXY_ONLY":
        out["verdict"] = "REJECT"
    elif float(out["cost_r_median"]) >= 0.10 or float(out["cost_r_p90"]) >= 0.25:  # type: ignore[arg-type]
        out["verdict"] = "REJECT_FEASIBILITY"
    elif float(out["infeasible_ratio"]) > 0.20:  # type: ignore[arg-type]
        out["verdict"] = "REJECT_DEFINITION"
    else:
        out["verdict"] = "SMOKE_PASS_PROXY_ONLY"
    return out


def main() -> None:
    path = DEFAULT_PARQUET
    sha = sha256_file(path)
    print(f"parquet={path} sha256={sha} match={sha == EXPECTED_SHA256}", flush=True)
    a = load_arrays(path)
    print(f"rows={a['n']}", flush=True)
    r = run_orb(a)
    keys = ["generated", "opened", "n_opened", "overlap_skipped", "spread_gated", "infeasible",
            "quota_skipped", "infeasible_ratio", "gross_mean_r", "gross_median_r", "net_mean_r",
            "net_median_r", "cost_r_median", "cost_r_p90", "win_rate_net", "sl_first", "tp_first",
            "session_flat", "long_n", "short_n", "verdict"]
    print("NY-Session ORB (OR 13:00-13:30 UTC, SL 1.5ATR, TP 2R, cost S1):")
    for k in keys:
        print(f"  {k}={r.get(k)}")
    print("CATATAN: verdict tertinggi SMOKE_PASS_PROXY_ONLY; bukan PASS promosi.")


if __name__ == "__main__":
    main()
