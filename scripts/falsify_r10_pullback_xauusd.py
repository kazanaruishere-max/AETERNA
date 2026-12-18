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
"""Falsifier #10 Dynamic Value Pullback (offline, research-only).

Memanggil evaluate_day dari day_trade_pullback_v1 APA ADANYA (tanpa tuning,
tanpa edit strategi). Agregasi: gross_R dari outcome strategy,
Cost_R = spread(trigger bar)*0.001/RiskDist, net_proxy = gross - Cost_R.
Tanpa filter news historis (news_state historis UNVERIFIED) -> hasil adalah
falsifier proxy, bukan performa ter-gate-news.
"""
# ponytail: falsifier offline pemanggilan strategy existing; upgrade bila R4 disetujui

from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
import pandas as pd

from instruments.xauusd.strategies.day_trade_pullback_v1 import evaluate_day
from scripts.falsifier_gate import evaluate_falsifier_gate

POINT = 0.001
M15_PATH = Path("data/historical/xauusdm_m15.parquet")
H4_PATH = Path("data/historical/xauusdm_h4.parquet")
EXPECTED_M15_SHA256 = "54f17ca1c27966189a7275c9e6fd2f94227dad5b3acd891a3ab9e3381741588d"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _exit_price(sig) -> float:  # type: ignore[no-untyped-def]
    if sig.exit_reason == "TP":
        return float(sig.take_profit)
    if sig.exit_reason == "SL":
        return float(sig.stop_loss)
    return float(sig.invalidation_level)  # INVALIDATION/DAY_CLOSE: pakai level tercatat sbg aproksimasi konservatif terlabel


def run_falsifier(m15: pd.DataFrame, h4: pd.DataFrame, max_days: int | None = None) -> dict[str, object]:
    """Panggil evaluate_day APA ADANYA per hari; hanya optimasi pemotongan data.

    evaluate_day melakukan resample H1 + indikator pada seluruh frame setiap
    panggilan, sehingga full-history per-hari sangat lambat. Optimasi SAH:
    potong m15 ke [hari-60d, hari+1d] dan h4 ke [<hari+1d] sebelum panggilan.
    Nilai EMA50 H1/H4/ATR dengan jendela pemanasan 60 hari M15 (~1440 bar)
    praktis identik untuk hari target (EMA50 butuh ~150 bar). Ini bukan tuning
    strategi; definisi sinyal tidak berubah.
    """
    m = m15.copy()
    m["_ts"] = pd.to_datetime(m["timestamp_utc"], utc=True)
    m = m.sort_values("_ts").reset_index(drop=True)
    spread_by_ts: dict[str, float] = {}
    if "spread" in m.columns:
        for ts, sp in zip(m["_ts"].astype(str), pd.to_numeric(m["spread"], errors="coerce").fillna(200)):
            spread_by_ts[str(ts)] = float(sp)
    dates = sorted(m["_ts"].dt.date.astype(str).unique())
    gross_list: list[float] = []
    cost_list: list[float] = []
    years: list[int] = []
    reasons: dict[str, int] = {}
    warmup = pd.Timedelta(days=60)
    for n_day, d in enumerate(dates):
        if max_days is not None and n_day >= max_days:
            break
        day_open = pd.Timestamp(d, tz="UTC")
        lo_ts = day_open - warmup
        hi_ts = day_open + pd.Timedelta(days=1)
        sub_m = m[(m["_ts"] >= lo_ts) & (m["_ts"] < hi_ts)].drop(columns=["_ts"])
        h4_ts = pd.to_datetime(h4["timestamp_utc"], utc=True)
        sub_h = h4[h4_ts < hi_ts]
        signals = evaluate_day(
            sub_m, sub_h, d, session_verified=True, news_state="NORMAL",
        )
        for s in signals:
            entry = float(s.entry_price); sl = float(s.stop_loss)
            risk = abs(entry - sl)
            if risk <= 0 or not np.isfinite(risk):
                continue
            xp = _exit_price(s)
            gross = (xp - entry) / risk if s.signal_type.value == "BUY" else (entry - xp) / risk
            sp = spread_by_ts.get(str(pd.Timestamp(s.trigger_time_utc)), 200.0)
            cost = float(sp) * POINT / risk
            gross_list.append(float(gross)); cost_list.append(float(cost))
            years.append(int(d[:4]))
            reasons[s.exit_reason] = reasons.get(s.exit_reason, 0) + 1
    gross_arr = np.array(gross_list, dtype=float)
    cost_arr = np.array(cost_list, dtype=float)
    net_arr = gross_arr - cost_arr
    n = len(gross_arr)
    out: dict[str, object] = {"n_opened": n, "exit_reasons": reasons, "days_scanned": int(min(len(dates), max_days) if max_days else len(dates))}
    if n:
        out["gross_mean_r"] = float(gross_arr.mean())
        out["gross_median_r"] = float(np.median(gross_arr))
        out["net_mean_r"] = float(net_arr.mean())
        out["net_median_r"] = float(np.median(net_arr))
        out["cost_r_median"] = float(np.median(cost_arr))
        out["cost_r_p90"] = float(np.percentile(cost_arr, 90))
        out["win_rate_net"] = float((net_arr > 0).mean())
    else:
        out["gross_mean_r"] = out["gross_median_r"] = out["net_mean_r"] = out["net_median_r"] = 0.0
        out["cost_r_median"] = out["cost_r_p90"] = out["win_rate_net"] = 0.0
    gate = evaluate_falsifier_gate(net_arr, years)
    out["annual_pos_frac"] = gate["annual_pos_frac"]
    out["uplift_ci95_low"] = gate["uplift_ci95_low"]
    if n < 100:
        out["verdict"] = "RUN_EVIDENCE_REJECT_n_lt_100"
    elif gate["verdict"] != "SMOKE_PASS_PROXY_ONLY":
        out["verdict"] = "REJECT"
    elif float(out["cost_r_median"]) >= 0.10 or float(out["cost_r_p90"]) >= 0.25:  # type: ignore[arg-type]
        out["verdict"] = "REJECT_FEASIBILITY"
    else:
        out["verdict"] = "SMOKE_PASS_PROXY_ONLY"
    return out


def main() -> None:
    sha = sha256_file(M15_PATH)
    print(f"parquet={M15_PATH} sha256={sha} match={sha == EXPECTED_M15_SHA256}", flush=True)
    m15 = pd.read_parquet(M15_PATH)
    h4 = pd.read_parquet(H4_PATH)
    print(f"m15 rows={len(m15)} h4 rows={len(h4)}", flush=True)
    r = run_falsifier(m15, h4)
    print("#10 Dynamic Value Pullback (day_trade_pullback_v1 apa adanya, spread-proxy):")
    for k in ["n_opened", "days_scanned", "gross_mean_r", "gross_median_r", "net_mean_r", "net_median_r",
              "cost_r_median", "cost_r_p90", "win_rate_net", "exit_reasons", "verdict"]:
        print(f"  {k}={r.get(k)}")
    print("CATATAN: tanpa filter news historis; verdict tertinggi SMOKE_PASS_PROXY_ONLY; bukan PASS promosi.")


if __name__ == "__main__":
    main()
