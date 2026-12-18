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
"""Falsifier BTC post-open failed continuation (tradable version, offline)."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from instruments.btcusd.strategies.post_open_failed_continuation_v1 import (
    MAX_HOLD_BARS,
    MIN_RR,
    SL_ATR_MULT,
    generate_candidates,
    prepare_m15,
)
from scripts.falsifier_gate import evaluate_falsifier_gate

POINT = 0.01
S1_ADVERSE_SLIP_PTS = (47.0 + 206.0) / 6.0  # referensi XAUUSD; BTC S1 belum ada (proxy dinyatakan)
SPREAD_GATE_PTS = 1800.0
DEFAULT_PARQUET = Path("data/historical/btcusdm_m15_probe.parquet")
EXPECTED_SHA256 = "f09125150edf00324d4b6034f8147f65f4e3da14ef2d9b7fe13a6fba94cab53a"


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
    dates = ts.dt.date.astype(str).to_numpy()[order]
    a["date"] = dates
    if "spread" in full.columns:
        a["spread"] = pd.to_numeric(full["spread"], errors="coerce").fillna(1400).to_numpy(dtype=float)[order]
    else:
        a["spread"] = np.full(len(full), 1400.0)
    return a


def simulate(a: dict[str, object], cand, *, entry: float, sl: float) -> EventResult | None:  # type: ignore[no-untyped-def]
    risk = abs(entry - sl)
    if risk <= 0 or not np.isfinite(risk):
        return None
    direction = cand.direction
    tp = entry + MIN_RR * risk if direction == "LONG" else entry - MIN_RR * risk
    reason, price = "MAX_HOLD", float(a["close"][min(cand.entry_index + MAX_HOLD_BARS - 1, int(a["n"]) - 1)])  # type: ignore[index]
    # exit hanya SETELAH entry_index (versi tradable)
    for i in range(cand.entry_index, min(cand.entry_index + MAX_HOLD_BARS, int(a["n"]))):  # type: ignore[arg-type]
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
    spread = float(a["spread"][cand.signal_index])  # type: ignore[index]
    cost = (spread + S1_ADVERSE_SLIP_PTS) * POINT / risk
    return EventResult(direction, entry, float(sl), float(tp), reason, float(gross), float(cost), float(gross - cost))


def run_falsifier(a: dict[str, object]) -> dict[str, object]:
    cand_all = generate_candidates(a)
    stats: dict[str, object] = {"generated": 0, "opened": 0, "overlap_skipped": 0, "spread_gated": 0, "infeasible": 0, "quota_skipped": 0}
    events: list[EventResult] = []
    years: list[int] = []
    open_until = -1
    by_day: dict[str, int] = {}
    n = int(a["n"])  # type: ignore[arg-type]
    dates = a["date"]
    for c in cand_all:
        i, direction = c.signal_index, c.direction
        d = str(dates[i])  # type: ignore[index]
        stats["generated"] = int(stats["generated"]) + 1  # type: ignore[arg-type]
        if float(a["spread"][i]) > SPREAD_GATE_PTS:  # type: ignore[index]
            stats["spread_gated"] = int(stats["spread_gated"]) + 1  # type: ignore[arg-type]
            continue
        if i <= open_until:
            stats["overlap_skipped"] = int(stats["overlap_skipped"]) + 1  # type: ignore[arg-type]
            continue
        if by_day.get(d, 0) >= 5:
            stats["quota_skipped"] = int(stats["quota_skipped"]) + 1  # type: ignore[arg-type]
            continue
        atr = float(a["atr"][i])  # type: ignore[index]
        if not np.isfinite(atr) or atr <= 0 or c.entry_index >= n:
            stats["infeasible"] = int(stats["infeasible"]) + 1  # type: ignore[arg-type]
            continue
        if str(dates[c.entry_index]) != d:  # type: ignore[index]
            stats["infeasible"] = int(stats["infeasible"]) + 1  # type: ignore[arg-type]
            continue
        entry = float(a["open"][c.entry_index])  # type: ignore[index]
        if direction == "LONG":
            sl = float(a["low"][i]) - SL_ATR_MULT * atr  # type: ignore[index]
        else:
            sl = float(a["high"][i]) + SL_ATR_MULT * atr  # type: ignore[index]
        res = simulate(a, c, entry=entry, sl=sl)
        if res is None:
            stats["infeasible"] = int(stats["infeasible"]) + 1  # type: ignore[arg-type]
            continue
        stats["opened"] = int(stats["opened"]) + 1  # type: ignore[arg-type]
        by_day[d] = by_day.get(d, 0) + 1
        # exit index untuk overlap: hitung ulang first-touch sederhana
        ex_i = min(c.entry_index + MAX_HOLD_BARS - 1, n - 1)
        for j in range(c.entry_index, min(c.entry_index + MAX_HOLD_BARS, n)):
            hi, lo_i = float(a["high"][j]), float(a["low"][j])  # type: ignore[index]
            if (direction == "LONG" and (lo_i <= sl or hi >= res.tp)) or (direction == "SHORT" and (hi >= sl or lo_i <= res.tp)):
                ex_i = j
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
        out["gross_mean_r"] = float(gross_arr.mean()); out["gross_median_r"] = float(np.median(gross_arr))
        out["net_mean_r"] = float(net_arr.mean()); out["net_median_r"] = float(np.median(net_arr))
        out["cost_r_median"] = float(np.median(cost_arr)); out["cost_r_p90"] = float(np.percentile(cost_arr, 90))
        out["win_rate_net"] = float((net_arr > 0).mean())
        out["sl_first"] = int(sum(e.exit_reason == "SL_HIT" for e in events))
        out["tp_first"] = int(sum(e.exit_reason == "TP_HIT" for e in events))
        out["max_hold"] = int(sum(e.exit_reason == "MAX_HOLD" for e in events))
        out["long_n"] = int(sum(e.direction == "LONG" for e in events)); out["short_n"] = int(sum(e.direction == "SHORT" for e in events))
    else:
        out.update({"gross_mean_r": 0.0, "gross_median_r": 0.0, "net_mean_r": 0.0, "net_median_r": 0.0, "cost_r_median": 0.0, "cost_r_p90": 0.0, "win_rate_net": 0.0, "sl_first": 0, "tp_first": 0, "max_hold": 0, "long_n": 0, "short_n": 0})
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
    r = run_falsifier(a)
    keys = ["generated", "opened", "n_opened", "overlap_skipped", "spread_gated", "infeasible", "quota_skipped", "infeasible_ratio", "gross_mean_r", "gross_median_r", "net_mean_r", "net_median_r", "cost_r_median", "cost_r_p90", "win_rate_net", "sl_first", "tp_first", "max_hold", "long_n", "short_n", "verdict"]
    print("BTC post-open failed continuation (entry SETELAH konfirmasi 3 bar, SL 1.5ATR TP 2R):")
    for k in keys:
        print(f"  {k}={r.get(k)}")
    print("CATATAN: biaya memakai spread ekspor + adverse slippage referensi XAUUSD 42.17 poin; BTC S1 belum ter-pin.")


if __name__ == "__main__":
    main()
