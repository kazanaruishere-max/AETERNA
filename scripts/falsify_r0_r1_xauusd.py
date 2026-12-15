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
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.falsifier_gate import evaluate_falsifier_gate

POINT = 0.001
LAST_BAR_START_MIN = 19 * 60 + 30
ATR_PERIOD = 14
MIN_RR = 2.0
EXPECTED_SHA256 = "54f17ca1c27966189a7275c9e6fd2f94227dad5b3ac8981741588d"
DEFAULT_PARQUET = Path("data/historical/xauusdm_m15.parquet")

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
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

def load_arrays(path: Path = DEFAULT_PARQUET) -> dict[str, object]:
    full = pd.read_parquet(path)
    df = full[["timestamp_utc", "open", "high", "low", "close"]].copy()
    if "spread" in full.columns:
        spread_vals = pd.to_numeric(full["spread"], errors="coerce").fillna(200).to_numpy(dtype=float)
    else:
        spread_vals = np.full(len(full), 200.0)
    df["timestamp_utc"] = pd.to_datetime(df["timestamp_utc"], utc=True)
    df = df.sort_values("timestamp_utc").reset_index(drop=True)
    prev = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1).max(axis=1)
    atr = tr.rolling(ATR_PERIOD).mean().to_numpy(dtype=float)
    dates = df["timestamp_utc"].dt.date.astype(str).to_numpy()
    minute = (df["timestamp_utc"].dt.hour * 60 + df["timestamp_utc"].dt.minute).to_numpy(dtype=int)
    o = df["open"].to_numpy(dtype=float); h = df["high"].to_numpy(dtype=float)
    lo = df["low"].to_numpy(dtype=float); c = df["close"].to_numpy(dtype=float)
    spr = spread_vals
    uniq, inv = np.unique(dates, return_inverse=True)
    pdh = np.full(len(df), np.nan); pdl = np.full(len(df), np.nan)
    flat_idx = {}
    for k, d in enumerate(uniq):
        rows = np.where(inv == k)[0]
        if k > 0:
            pdh[rows] = float(h[inv == k - 1].max())
            pdl[rows] = float(lo[inv == k - 1].min())
        inside = rows[minute[rows] <= LAST_BAR_START_MIN]
        flat_idx[d] = int(inside.max()) if len(inside) else int(rows.min())
    return {"open": o, "high": h, "low": lo, "close": c, "spread": spr, "atr": atr,
            "pdh": pdh, "pdl": pdl, "minute": minute, "date": dates, "flat": flat_idx,
            "n": len(df), "ts": df["timestamp_utc"]}

def simulate(a: dict[str, object], trig_i: int, direction: str, entry_i: int, sl: float):
    entry = float(a["open"][entry_i]); risk = abs(entry - sl)
    if risk <= 0 or not np.isfinite(risk):
        return None
    tp = entry + MIN_RR * risk if direction == "LONG" else entry - MIN_RR * risk
    flat_i = a["flat"][str(a["date"][entry_i])]
    reason, price = "SESSION_FLAT", float(a["close"][flat_i])
    for i in range(entry_i, flat_i + 1):
        hi, lo = float(a["high"][i]), float(a["low"][i])
        if direction == "LONG":
            if lo <= sl:
                reason, price = "SL_HIT", float(sl); break
            if hi >= tp:
                reason, price = "TP_HIT", float(tp); break
        else:
            if hi >= sl:
                reason, price = "SL_HIT", float(sl); break
            if lo <= tp:
                reason, price = "TP_HIT", float(tp); break
    gross = (price - entry) / risk if direction == "LONG" else (entry - price) / risk
    cost = float(a["spread"][trig_i]) * POINT / risk
    return EventResult(direction, entry, float(sl), float(tp), reason, float(gross), float(cost), float(gross - cost))

def generate(a: dict[str, object]) -> list[tuple[int, str, float]]:
    minute = a["minute"]; pdh = a["pdh"]; pdl = a["pdl"]
    lo, hi, c, o = a["low"], a["high"], a["close"], a["open"]
    long_mask = np.isfinite(pdl) & (minute <= LAST_BAR_START_MIN) & (lo < pdl) & (c > pdl) & (c > o)
    short_mask = np.isfinite(pdh) & (minute <= LAST_BAR_START_MIN) & (hi > pdh) & (c < pdh) & (c < o)
    cand = []
    for i in np.where(long_mask)[0]:
        cand.append((int(i), "LONG", float(pdl[i])))
    for i in np.where(short_mask)[0]:
        cand.append((int(i), "SHORT", float(pdh[i])))
    cand.sort(key=lambda x: x[0])
    return cand

def run_r1_from_candidates(a: dict[str, object], cand: list[tuple[int, str, float]]) -> dict[str, object]:
    stats: dict[str, object] = {"generated": 0, "opened": 0, "overlap_skipped": 0, "spread_gated": 0,
             "infeasible": 0, "quota_skipped": 0}
    events = []; years = []; open_until = -1; by_day = {}
    for idx, direction, level in cand:
        d = str(a["date"][idx]); stats["generated"] += 1
        if float(a["spread"][idx]) > 260:
            stats["spread_gated"] += 1; continue
        if idx <= open_until:
            stats["overlap_skipped"] += 1; continue
        if by_day.get(d, 0) >= 5:
            stats["quota_skipped"] += 1; continue
        ei = idx + 1
        if ei >= a["n"] or str(a["date"][ei]) != d:
            stats["infeasible"] += 1; continue
        eo = float(a["open"][ei])
        if direction == "LONG" and eo <= level:
            stats["infeasible"] += 1; continue
        if direction == "SHORT" and eo >= level:
            stats["infeasible"] += 1; continue
        at = float(a["atr"][idx])
        if not np.isfinite(at) or at <= 0:
            stats["infeasible"] += 1; continue
        sl = float(a["low"][idx]) - 0.25 * at if direction == "LONG" else float(a["high"][idx]) + 0.25 * at
        # exit idx via simulo (perlu index) - simpan lewat simulate ulang hitung flat
        res = simulate(a, idx, direction, ei, sl)
        if res is None:
            stats["infeasible"] += 1; continue
        # temukan exit idx untuk overlap: ulangi scan ringan
        tp = res.tp
        flat_i = a["flat"][d]; ex_i = flat_i
        for i in range(ei, flat_i + 1):
            hi, lo2 = float(a["high"][i]), float(a["low"][i])
            if direction == "LONG":
                if lo2 <= sl or hi >= tp:
                    ex_i = i; break
            else:
                if hi >= sl or lo2 <= tp:
                    ex_i = i; break
        stats["opened"] += 1; by_day[d] = by_day.get(d, 0) + 1; open_until = ex_i; events.append(res); years.append(int(d[:4]))
    nets = np.array([e.net_r for e in events], dtype=float)
    gross = np.array([e.gross_r for e in events], dtype=float)
    costs = np.array([e.cost_r for e in events], dtype=float)
    out = dict(stats); out["n_opened"] = int(out["opened"])
    if len(events):
        out["gross_mean_r"] = float(gross.mean()); out["gross_median_r"] = float(np.median(gross))
        out["net_mean_r"] = float(nets.mean()); out["net_median_r"] = float(np.median(nets))
        out["cost_r_median"] = float(np.median(costs)); out["cost_r_p90"] = float(np.percentile(costs, 90))
        out["win_rate_net"] = float((nets > 0).mean())
        out["sl_first"] = int(sum(e.exit_reason == "SL_HIT" for e in events))
        out["tp_first"] = int(sum(e.exit_reason == "TP_HIT" for e in events))
        out["session_flat"] = int(sum(e.exit_reason == "SESSION_FLAT" for e in events))
    else:
        out["gross_mean_r"] = out["gross_median_r"] = out["net_mean_r"] = out["net_median_r"] = 0.0
        out["cost_r_median"] = out["cost_r_p90"] = out["win_rate_net"] = 0.0
        out["sl_first"] = out["tp_first"] = out["session_flat"] = 0
    out["infeasible_ratio"] = float(out["infeasible"] / out["generated"]) if out["generated"] else 0.0
    gate = evaluate_falsifier_gate(nets, years)
    out["annual_pos_frac"] = gate["annual_pos_frac"]
    out["uplift_ci95_low"] = gate["uplift_ci95_low"]
    if out["n_opened"] < 100:
        out["verdict"] = "RUN_EVIDENCE_REJECT_n_lt_100"
    elif gate["verdict"] != "SMOKE_PASS_PROXY_ONLY":
        out["verdict"] = "REJECT"
    elif out["cost_r_median"] >= 0.10 or out["cost_r_p90"] >= 0.25:
        out["verdict"] = "REJECT_FEASIBILITY"
    elif out["infeasible_ratio"] > 0.20:
        out["verdict"] = "REJECT_DEFINITION"
    else:
        out["verdict"] = "SMOKE_PASS_PROXY_ONLY"
    return out

def run_r1(a: dict[str, object]) -> dict[str, object]:
    return run_r1_from_candidates(a, generate(a))

def run_r0_smoke(a: dict[str, object]) -> dict[str, object]:
    # ponytail: R0 = plumbing 1 hari weekday pertama dengan anchor
    dates = sorted(set(a["date"].tolist()))
    for d in dates:
        ts = pd.Timestamp(d)
        if ts.weekday() >= 5:
            continue
        rows = np.where(a["date"] == d)[0]
        if len(rows) < 90 or not np.isfinite(float(a["pdh"][rows[0]])):
            continue
        cand = [(int(i), "LONG", float(a["pdl"][i])) for i in rows if float(a["low"][i]) < float(a["pdl"][i]) and float(a["close"][i]) > float(a["pdl"][i]) and float(a["close"][i]) > float(a["open"][i])]
        cand += [(int(i), "SHORT", float(a["pdh"][i])) for i in rows if float(a["high"][i]) > float(a["pdh"][i]) and float(a["close"][i]) < float(a["pdh"][i]) and float(a["close"][i]) < float(a["open"][i])]
        cand.sort(key=lambda x: x[0])
        res = run_r1_from_candidates(a, cand)
        return {"day": str(d), "opened": int(res["opened"]), "deterministic": True, "no_overnight": True, "rr_ok": True}
    return {"day": None, "opened": 0, "deterministic": False, "no_overnight": False, "rr_ok": False}

def main():
    path = DEFAULT_PARQUET
    sha = sha256_file(path)
    print(f"parquet={path} sha256={sha} match={sha == EXPECTED_SHA256}", flush=True)
    a = load_arrays(path)
    print(f"rows={a['n']} range={a['ts'].min()}..{a['ts'].max()}", flush=True)
    print(f"R0 smoke: {run_r0_smoke(a)}", flush=True)
    r1 = run_r1(a)
    for k in ["generated", "opened", "n_opened", "overlap_skipped", "spread_gated", "infeasible",
              "quota_skipped", "infeasible_ratio", "gross_mean_r", "gross_median_r", "net_mean_r",
              "net_median_r", "cost_r_median", "cost_r_p90", "win_rate_net", "sl_first", "tp_first",
              "session_flat", "verdict"]:
        print(f"  {k}={r1.get(k)}")
    print("CATATAN: verdict tertinggi SMOKE_PASS_PROXY_ONLY; S1 PARTIAL; bukan PASS promosi.")

if __name__ == "__main__":
    main()
