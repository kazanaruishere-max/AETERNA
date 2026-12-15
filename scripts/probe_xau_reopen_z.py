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
"""XAU-REOPEN-Z descriptive probe (spread-state recovery, anti-lookahead).

Entry hanya di open sesudah close recovery ke-12. Arah melawan move selama
PAUSED. BUKAN modul strategi dan tidak ada wiring runtime.
"""
# ponytail: probe satu-layar; modul hanya bila gate lolos

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from engine.state_machine.spread_filter import SpreadFilter

POINT = 0.001
ALPHA = 0.08
WINDOW = 60
WARMUP = 30
PAUSE_Z = 3.0
RESUME_Z = 1.5
K_STABLE = 12
MIN_MOVE_ATR = 0.5
SL_ATR_MULT = 1.5
MIN_RR = 2.0
MAX_HOLD = 8
SESSION_START_MIN = 7 * 60
SESSION_END_MIN = 19 * 60 + 45
COST_ROUNDTRIP_PTS = 520.0
DEFAULT_PARQUET = Path("data/historical/xauusdm_m15.parquet")
EXPECTED_SHA256 = "54f17ca1c27966189a7275c9e6fd2f94227dad5b3acd891a3ab9e3381741588d"


@dataclass(frozen=True)
class Outcome:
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


def compute_z(spread: np.ndarray) -> np.ndarray:
    f = SpreadFilter(alpha=ALPHA, window_size=WINDOW, warmup_reads=WARMUP)
    out = np.full(len(spread), np.nan)
    for i, s in enumerate(spread):
        _, _, z = f.update(float(s))
        if z is not None:
            out[i] = float(z)
    return out


def prepare(df: pd.DataFrame) -> dict[str, object]:
    d = df.copy()
    d["ts"] = pd.to_datetime(d["timestamp_utc"], utc=True)
    d = d.sort_values("ts").reset_index(drop=True)
    prev = d["close"].shift(1)
    tr = pd.concat([d["high"] - d["low"], (d["high"] - prev).abs(), (d["low"] - prev).abs()], axis=1).max(axis=1)
    d["atr14"] = tr.rolling(14).mean()
    d["minute"] = d["ts"].dt.hour * 60 + d["ts"].dt.minute
    d["hour"] = d["ts"].dt.hour
    return {
        "open": d["open"].to_numpy(dtype=float),
        "high": d["high"].to_numpy(dtype=float),
        "low": d["low"].to_numpy(dtype=float),
        "close": d["close"].to_numpy(dtype=float),
        "atr": d["atr14"].to_numpy(dtype=float),
        "minute": d["minute"].to_numpy(dtype=int),
        "hour": d["hour"].to_numpy(dtype=int),
        "z": compute_z(d["spread"].to_numpy(dtype=float)) if "spread" in d else np.full(len(d), np.nan),
        "n": len(d),
    }


def simulate(arrays: dict[str, object], signal_i: int, direction: str) -> Outcome | None:
    entry_i = signal_i + 1
    n = int(arrays["n"])  # type: ignore[arg-type]
    if entry_i >= n:
        return None
    atr = float(arrays["atr"][signal_i])  # type: ignore[index]
    if not np.isfinite(atr) or atr <= 0:
        return None
    entry = float(arrays["open"][entry_i])  # type: ignore[index]
    if direction == "LONG":
        sl = float(arrays["low"][signal_i]) - SL_ATR_MULT * atr  # type: ignore[index]
    else:
        sl = float(arrays["high"][signal_i]) + SL_ATR_MULT * atr  # type: ignore[index]
    risk = abs(entry - sl)
    if risk <= 0 or not np.isfinite(risk):
        return None
    if (direction == "LONG" and entry <= sl) or (direction == "SHORT" and entry >= sl):
        return None
    tp = entry + MIN_RR * risk if direction == "LONG" else entry - MIN_RR * risk
    reason, price = "MAX_HOLD", float(arrays["close"][min(entry_i + MAX_HOLD - 1, n - 1)])  # type: ignore[index]
    for i in range(entry_i, min(entry_i + MAX_HOLD, n)):
        hi, lo = float(arrays["high"][i]), float(arrays["low"][i])  # type: ignore[index]
        if direction == "LONG":
            if lo <= sl:
                reason, price = "SL_HIT", float(sl)
                break
            if hi >= tp:
                reason, price = "TP_HIT", float(tp)
                break
        else:
            if hi >= sl:
                reason, price = "SL_HIT", float(sl)
                break
            if lo <= tp:
                reason, price = "TP_HIT", float(tp)
                break
    gross = (price - entry) / risk if direction == "LONG" else (entry - price) / risk
    cost = COST_ROUNDTRIP_PTS * POINT / risk
    return Outcome(float(gross), float(cost), float(gross - cost), reason)


def detect_events(a: dict[str, object]) -> tuple[list[tuple[int, str]], dict[str, int]]:
    z = a["z"]
    close = a["close"]
    atr = a["atr"]
    minute = a["minute"]
    n = int(a["n"])  # type: ignore[arg-type]
    out: list[tuple[int, str]] = []
    stats = {"recovery_episodes": 0, "outside_session": 0, "weak_move": 0, "feasible": 0}
    paused = False
    calm = 0
    pause_start = -1
    used_until = -1
    for i in range(n):
        zi = float(z[i])  # type: ignore[index]
        if not np.isfinite(zi):
            continue
        if zi >= PAUSE_Z:
            if not paused:
                pause_start = i
            paused = True
            calm = 0
            continue
        if not paused:
            continue
        if zi < RESUME_Z:
            calm += 1
        else:
            calm = 0
            continue
        if calm < K_STABLE:
            continue
        paused = False
        stats["recovery_episodes"] += 1
        if i <= used_until:
            continue
        entry_i = i + 1
        if entry_i >= n or not (SESSION_START_MIN <= int(minute[entry_i]) < SESSION_END_MIN):  # type: ignore[index]
            stats["outside_session"] += 1
            continue
        base_i = max(0, pause_start - 1)
        move = float(close[i]) - float(close[base_i])  # type: ignore[index]
        a14 = float(atr[i])  # type: ignore[index]
        if not np.isfinite(a14) or a14 <= 0 or abs(move) < MIN_MOVE_ATR * a14:
            stats["weak_move"] += 1
            continue
        direction = "SHORT" if move > 0 else "LONG"
        out.append((i, direction))
        stats["feasible"] += 1
        calmed = simulate(a, i, direction)
        used_until = i + MAX_HOLD if calmed is not None else i
    return out, stats


def control_outcomes(a: dict[str, object], events: list[tuple[int, str]]) -> list[Outcome]:
    rng = np.random.default_rng(42)
    z = a["z"]
    hour = a["hour"]
    n = int(a["n"])  # type: ignore[arg-type]
    out: list[Outcome] = []
    by_hour: dict[int, list[int]] = {}
    for i in range(n):
        if np.isfinite(float(z[i])):  # type: ignore[index]
            by_hour.setdefault(int(hour[i]), []).append(i)  # type: ignore[index]
    for sig_i, direction in events:
        pool = by_hour.get(int(hour[sig_i]), [])  # type: ignore[index]
        if not pool:
            continue
        for _ in range(20):
            j = int(pool[int(rng.integers(0, len(pool)))])
            o = simulate(a, j, direction)
            if o is not None:
                out.append(o)
                break
    return out


def summarize(rows: list[Outcome]) -> dict[str, object]:
    if not rows:
        return {"n": 0, "gross_mean": 0.0, "gross_median": 0.0, "net_mean": 0.0, "net_median": 0.0, "cost_median": 0.0, "cost_p90": 0.0}
    g = np.array([r.gross_r for r in rows], dtype=float)
    c = np.array([r.cost_r for r in rows], dtype=float)
    net = np.array([r.net_r for r in rows], dtype=float)
    return {
        "n": len(rows),
        "gross_mean": float(g.mean()), "gross_median": float(np.median(g)),
        "net_mean": float(net.mean()), "net_median": float(np.median(net)),
        "cost_median": float(np.median(c)), "cost_p90": float(np.percentile(c, 90)),
    }


def main() -> int:
    path = DEFAULT_PARQUET
    if not path.exists():
        print(json.dumps({"ok": False, "error": "PARQUET_MISSING", "path": str(path)}, indent=2))
        return 2
    sha = sha256_file(path)
    raw = pd.read_parquet(path)
    spread_ok = "spread" in raw.columns and pd.to_numeric(raw["spread"], errors="coerce").notna().mean() > 0.99
    if not spread_ok:
        print(json.dumps({"ok": False, "error": "BLOCKED_SPREAD_COLUMN", "sha256": sha, "match": sha == EXPECTED_SHA256}, indent=2))
        return 2
    a = prepare(raw)
    events, funnel = detect_events(a)
    treated: list[Outcome] = []
    gap = 0
    for sig_i, direction in events:
        o = simulate(a, sig_i, direction)
        if o is None:
            gap += 1
            continue
        treated.append(o)
    ctrl = control_outcomes(a, events)
    t = summarize(treated)
    c = summarize(ctrl)
    verdict = "REJECT"
    if int(t["n"]) >= 100 and float(t["net_mean"]) > 0 and float(t["net_median"]) > 0 and float(t["cost_median"]) < 0.10 and float(t["cost_p90"]) < 0.25 and float(t["net_median"]) > float(c["net_median"]):
        verdict = "PASS_DESCRIPTIVE"
    elif int(t["n"]) < 100:
        verdict = "RUN_EVIDENCE_REJECT_n_lt_100"
    result = {
        "ok": True,
        "sha256_match": sha == EXPECTED_SHA256,
        "bars": int(a["n"]),  # type: ignore[arg-type]
        "funnel": {**funnel, "gap_infeasible": gap},
        "treatment": t,
        "control_same_hour": c,
        "sl_first": int(sum(r.exit_reason == "SL_HIT" for r in treated)),
        "tp_first": int(sum(r.exit_reason == "TP_HIT" for r in treated)),
        "max_hold": int(sum(r.exit_reason == "MAX_HOLD" for r in treated)),
        "verdict": verdict,
    }
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
