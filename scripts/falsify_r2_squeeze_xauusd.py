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
"""R0 kontrol + R2 squeeze-breakout falsifier (offline, research-only).

Definisi beku operator 2026-12-13: kompresi 12 bar, range < 2.0*ATR14 (ATR dari
bar tertutup sebelum bar sinyal), trigger close-break, SL 1.5*ATR14, TP 2.0R.
Basis posisi bersih identik dengan R1 (scripts/falsify_r0_r1_xauusd.py):
entry next M15 open, overlap skip, kuota 5/hari, spread-gate >260 poin,
SL-first konservatif, session-flat sebelum 19:45 UTC, Cost_R spread-proxy saja.

Tidak ada impor runtime/engine; hanya pandas/numpy dari parquet lokal.
"""
# ponytail: falsifier offline satu-file; upgrade ke modul candidates bila R2 lolos

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.falsifier_gate import evaluate_falsifier_gate

POINT = 0.001
CONTRACT_SIZE = 100.0
LAST_BAR_START_MIN = 19 * 60 + 30  # bar M15 terakhir mulai 19:30 (tutup 19:45)
ATR_PERIOD = 14
SL_ATR_MULT = 1.5
MIN_RR = 2.0
LOOKBACK = 12
SQUEEZE_RATIO = 2.0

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
    ts = pd.to_datetime(full["timestamp_utc"], utc=True)
    order = np.argsort(ts.to_numpy())
    o = full["open"].to_numpy(dtype=float)[order]
    h = full["high"].to_numpy(dtype=float)[order]
    lo = full["low"].to_numpy(dtype=float)[order]
    c = full["close"].to_numpy(dtype=float)[order]
    if "spread" in full.columns:
        spr = pd.to_numeric(full["spread"], errors="coerce").fillna(200).to_numpy(dtype=float)[order]
    else:
        spr = np.full(len(full), 200.0)
    prev = np.empty_like(c)
    prev[0] = np.nan
    prev[1:] = c[:-1]
    tr = np.maximum(np.maximum(h - lo, np.abs(h - prev)), np.abs(lo - prev))
    atr_series = pd.Series(tr).rolling(ATR_PERIOD).mean()
    atr = atr_series.to_numpy(dtype=float)
    ts_sorted = ts.iloc[order].reset_index(drop=True)
    dates = ts_sorted.dt.date.astype(str).to_numpy()
    minute = (ts_sorted.dt.hour * 60 + ts_sorted.dt.minute).to_numpy(dtype=int)
    uniq, inv = np.unique(dates, return_inverse=True)
    flat: dict[str, int] = {}
    for k, d in enumerate(uniq):
        rows = np.where(inv == k)[0]
        inside = rows[minute[rows] <= LAST_BAR_START_MIN]
        flat[str(d)] = int(inside.max()) if len(inside) else int(rows.min())
    return {
        "open": o, "high": h, "low": lo, "close": c, "spread": spr, "atr": atr,
        "minute": minute, "date": dates, "flat": flat, "n": len(o), "ts": ts_sorted,
    }


def squeeze_mask(a: dict[str, object]):
    """True per bar bila 12 bar sebelum bar ini terkompresi (range < 2.0*ATR_prev)."""
    h = a["high"]; lo = a["low"]; atr = a["atr"]
    n = int(a["n"])  # type: ignore[arg-type]
    mask = np.zeros(n, dtype=bool)
    for i in range(LOOKBACK, n):
        ap = float(atr[i - 1])  # type: ignore[index]
        if not np.isfinite(ap) or ap <= 0:
            continue
        wh = float(np.max(h[i - LOOKBACK : i]))  # type: ignore[index]
        wl = float(np.min(lo[i - LOOKBACK : i]))  # type: ignore[index]
        mask[i] = (wh - wl) < SQUEEZE_RATIO * ap
    return mask


def generate_candidates(a: dict[str, object]) -> list[tuple[int, str, float, float]]:
    """Kandidat squeeze: (idx, arah, extreme_range12, atr_prev). Episode dedupe di run."""
    h = a["high"]; lo = a["low"]; c = a["close"]; o = a["open"]; atr = a["atr"]; minute = a["minute"]
    mask = squeeze_mask(a)
    out: list[tuple[int, str, float, float]] = []
    for i in np.where(mask)[0]:
        i = int(i)
        if int(minute[i]) > LAST_BAR_START_MIN:  # type: ignore[index]
            continue
        atr_prev = float(atr[i - 1])  # type: ignore[index]
        window_h = float(np.max(h[i - LOOKBACK : i]))  # type: ignore[index]
        window_l = float(np.min(lo[i - LOOKBACK : i]))  # type: ignore[index]
        ci, oi = float(c[i]), float(o[i])  # type: ignore[index]
        if ci > window_h and ci > oi:
            out.append((i, "LONG", window_h, atr_prev))
        elif ci < window_l and ci < oi:
            out.append((i, "SHORT", window_l, atr_prev))
    return out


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
    cost = float(a["spread"][trig_i]) * POINT / risk  # type: ignore[index]
    return EventResult(direction, entry, float(sl), float(tp), reason, float(gross), float(cost), float(gross - cost))


def run_r2(a: dict[str, object]) -> dict[str, object]:
    cand = generate_candidates(a)
    stats: dict[str, object] = {
        "generated": 0, "opened": 0, "overlap_skipped": 0, "spread_gated": 0,
        "infeasible": 0, "quota_skipped": 0, "episode_skipped": 0,
    }
    events: list[EventResult] = []
    years: list[int] = []
    open_until = -1
    by_day: dict[str, int] = {}
    mask = squeeze_mask(a)
    in_episode = False
    n = int(a["n"])  # type: ignore[arg-type]
    dates = a["date"]
    h = a["high"]; lo = a["low"]
    for idx, direction, extreme, atr_prev in cand:
        d = str(dates[idx])  # type: ignore[index]
        stats["generated"] = int(stats["generated"]) + 1  # type: ignore[arg-type]
        # episode berakhir bila bar sebelumnya tidak lagi squeeze
        if idx > 0 and not bool(mask[idx - 1]):
            in_episode = False
        if in_episode:
            stats["episode_skipped"] = int(stats["episode_skipped"]) + 1  # type: ignore[arg-type]
            continue
        in_episode = True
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
        if direction == "LONG" and eo <= extreme:
            stats["infeasible"] = int(stats["infeasible"]) + 1  # type: ignore[arg-type]
            continue
        if direction == "SHORT" and eo >= extreme:
            stats["infeasible"] += 1  # type: ignore[operator]
            continue
        sig_extreme = float(h[idx]) if direction == "LONG" else float(lo[idx])  # type: ignore[index]
        # SL: LONG di balik signal low - 1.5*ATR (ATR beku bar sinyal); SHORT cermin di balik signal high + 1.5*ATR
        # ponytail: SL dari extreme bar sinyal (bukan range12) agar geometri konsisten dengan invariant 1.5*ATR
        if direction == "LONG":
            sl = float(lo[idx]) - SL_ATR_MULT * atr_prev  # type: ignore[index]
        else:
            sl = float(h[idx]) + SL_ATR_MULT * atr_prev  # type: ignore[index]
        res = simulate(a, idx, direction, ei, sl)
        if res is None:
            stats["infeasible"] = int(stats["infeasible"]) + 1  # type: ignore[arg-type]
            continue
        stats["opened"] = int(stats["opened"]) + 1  # type: ignore[arg-type]
        by_day[d] = by_day.get(d, 0) + 1
        # exit idx untuk overlap
        flat_i = int(a["flat"][d])  # type: ignore[index]
        ex_i = flat_i
        for i in range(ei, flat_i + 1):
            hi, lo_i = float(h[i]), float(lo[i])  # type: ignore[index]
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
        _ = sig_extreme
    nets = np.array([e.net_r for e in events], dtype=float)
    gross = np.array([e.gross_r for e in events], dtype=float)
    costs = np.array([e.cost_r for e in events], dtype=float)
    out: dict[str, object] = dict(stats)
    out["n_opened"] = int(out["opened"])  # type: ignore[arg-type]
    if len(events):
        out["gross_mean_r"] = float(gross.mean())
        out["gross_median_r"] = float(np.median(gross))
        out["net_mean_r"] = float(nets.mean())
        out["net_median_r"] = float(np.median(nets))
        out["cost_r_median"] = float(np.median(costs))
        out["cost_r_p90"] = float(np.percentile(costs, 90))
        out["win_rate_net"] = float((nets > 0).mean())
        out["sl_first"] = int(sum(e.exit_reason == "SL_HIT" for e in events))
        out["tp_first"] = int(sum(e.exit_reason == "TP_HIT" for e in events))
        out["session_flat"] = int(sum(e.exit_reason == "SESSION_FLAT" for e in events))
    else:
        out["gross_mean_r"] = out["gross_median_r"] = out["net_mean_r"] = out["net_median_r"] = 0.0
        out["cost_r_median"] = out["cost_r_p90"] = out["win_rate_net"] = 0.0
        out["sl_first"] = out["tp_first"] = out["session_flat"] = 0
    gen = int(out["generated"])  # type: ignore[arg-type]
    out["infeasible_ratio"] = float(int(out["infeasible"]) / gen) if gen else 0.0  # type: ignore[arg-type]
    gate = evaluate_falsifier_gate(nets, years)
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
    print(f"rows={a['n']} range={a['ts'].min()}..{a['ts'].max()}", flush=True)  # type: ignore[attr-defined]
    # kontrol harness R0 (definisi R1 tidak diubah)
    try:
        from scripts.falsify_r0_r1_xauusd import load_arrays as load_r1_arrays
        from scripts.falsify_r0_r1_xauusd import run_r0_smoke
        a1 = load_r1_arrays(path)
        print(f"R0 kontrol: {run_r0_smoke(a1)}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"R0 kontrol ERROR: {exc}", flush=True)
    r2 = run_r2(a)
    keys = ["generated", "opened", "n_opened", "overlap_skipped", "spread_gated", "infeasible",
            "quota_skipped", "episode_skipped", "infeasible_ratio", "gross_mean_r", "gross_median_r",
            "net_mean_r", "net_median_r", "cost_r_median", "cost_r_p90", "win_rate_net", "sl_first",
            "tp_first", "session_flat", "verdict"]
    print("R2 squeeze-breakout (L=12, range<2.0*ATR14, jendela 07:00-19:45 UTC, spread-proxy):")
    for k in keys:
        print(f"  {k}={r2.get(k)}")
    print("CATATAN: verdict tertinggi SMOKE_PASS_PROXY_ONLY; S1 PARTIAL; bukan PASS promosi.")


if __name__ == "__main__":
    main()
