# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
"""Portfolio Combined Simulation: XAUUSD (0.25%) + NAS100 (0.15%) on 50k Funded Account.

Task Packet #9 (TASK-M7-PORTFOLIO-RUNTIME-WIRING-09):
- Aligns calibrated OOS trades (2020-2026) of XAUUSD H4 BE_TRAIL_1_5 and NAS100 H1 NY-session
  Donchian BE_TRAIL_1_5 on shared UTC calendar days.
- Computes daily correlation, empirical Max-DD, worst single-day loss, and 1,000x Monte Carlo
  bootstrap p95 Combined Max-DD (< 6.0%) & p99 Daily Loss (< 2.0%).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from scripts.calibrate_eur_nas import (
    EurNasSpec,
    precompute_asset_bars,
    simulate_asset_spec,
)
from scripts.calibrate_xau_btc import (
    EPOCH_2020,
    CalibConfig,
    precompute_bars,
    simulate_config,
)

ROOT = Path(__file__).resolve().parent.parent
HIST_DIR = ROOT / "data" / "historical"
OUT_JSON = ROOT / "data" / "portfolio_xau_nas_report.json"
OUT_REPORT = ROOT / "docs" / "aeterna" / "PORTFOLIO_XAU_NAS_REPORT.md"


def simulate_portfolio_mc(
    daily_xau_r: np.ndarray,
    daily_nas_r: np.ndarray,
    *,
    risk_xau_pct: float,
    risk_nas_pct: float,
    n_boot: int = 1000,
    seed: int = 42,
) -> dict[str, float]:
    """Run 1,000x paired daily bootstrap for combined Max-DD and p99 daily loss."""
    n_days = len(daily_xau_r)
    if n_days == 0:
        return {"p95_max_dd_pct": 99.0, "p99_daily_loss_pct": 99.0, "median_net_pct": 0.0}

    combined_daily = (daily_xau_r * (risk_xau_pct / 100.0)) + (daily_nas_r * (risk_nas_pct / 100.0))
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n_days, size=(n_boot, n_days))
    sampled = combined_daily[idx]  # (n_boot, n_days)

    eq = np.cumprod(np.maximum(1.0 + sampled, 1e-6), axis=1)
    eq = np.concatenate([np.ones((n_boot, 1)), eq], axis=1)
    peaks = np.maximum.accumulate(eq, axis=1)
    dd_pct = ((peaks - eq) / np.maximum(peaks, 1e-9)) * 100.0
    max_dds = np.max(dd_pct, axis=1)

    neg_daily_pct = np.maximum(-combined_daily * 100.0, 0.0)
    return {
        "p95_max_dd_pct": round(float(np.percentile(max_dds, 95)), 2),
        "p99_daily_loss_pct": round(float(np.percentile(neg_daily_pct, 99)), 2),
        "worst_day_loss_pct": round(float(np.max(neg_daily_pct)), 2),
        "median_net_pct": round(float((np.median(eq[:, -1]) - 1.0) * 100.0), 2),
    }


def run_portfolio_simulation() -> dict[str, Any]:
    """Simulate combined XAUUSD + NAS100 portfolio (2020-2026) and verify 50k DD guardrails."""
    xau_df = pd.read_parquet(HIST_DIR / "xauusdm_2015_2026_h4.parquet")
    nas_df = pd.read_parquet(HIST_DIR / "ustecm_2016_2026_h1.parquet")

    xau_bars = precompute_bars(xau_df, lookbacks=(16,), is_24_7=False, rate_events=[])
    xau_cfg = CalibConfig(16, 2.25, 3.0, "BE_TRAIL_1_5", 48, 0.0)
    xau_samps = [s for s in simulate_config(xau_bars, xau_cfg, cost_px=0.34) if s.epoch_s >= EPOCH_2020]

    nas_bars = precompute_asset_bars(nas_df, dc_periods=(20,), ema_periods=(20,), rate_events=[])
    nas_spec = EurNasSpec("NAS100", "NAS_H1_DONCHIAN_NY_V1", 20, 2.25, 2.5, "BE_TRAIL_1_5", 36)
    nas_samps = [s for s in simulate_asset_spec(nas_bars, nas_spec) if s.epoch_s >= EPOCH_2020]

    def _to_daily_map(samps: list[Any]) -> dict[str, float]:
        out: dict[str, float] = {}
        for s in samps:
            day = datetime.fromtimestamp(s.epoch_s, tz=UTC).strftime("%Y-%m-%d")
            out[day] = out.get(day, 0.0) + float(s.net_r_1x)
        return out

    xau_daily = _to_daily_map(xau_samps)
    nas_daily = _to_daily_map(nas_samps)
    all_days = sorted(set(xau_daily.keys()) | set(nas_daily.keys()))
    dx = np.asarray([xau_daily.get(d, 0.0) for d in all_days], dtype=float)
    dn = np.asarray([nas_daily.get(d, 0.0) for d in all_days], dtype=float)

    daily_corr = float(np.corrcoef(dx, dn)[0, 1]) if len(all_days) > 2 else 0.0

    base_xau = 0.25
    base_nas = 0.15
    chosen: dict[str, Any] | None = None
    candidates_table: dict[str, dict[str, float]] = {}

    for scale in (1.0, 0.85, 0.75, 0.65):
        rx = round(base_xau * scale, 4)
        rn = round(base_nas * scale, 4)
        mc = simulate_portfolio_mc(dx, dn, risk_xau_pct=rx, risk_nas_pct=rn)
        comb = (dx * (rx / 100.0)) + (dn * (rn / 100.0))
        eq = np.cumprod(1.0 + comb)
        pk = np.maximum.accumulate(np.concatenate([[1.0], eq]))
        emp_dd = float(np.max(((pk[1:] - eq) / pk[1:]) * 100.0)) if len(eq) else 0.0
        emp_net = float((eq[-1] - 1.0) * 100.0) if len(eq) else 0.0
        row = {
            "risk_xau_pct": rx,
            "risk_nas_pct": rn,
            "empirical_net_pct": round(emp_net, 2),
            "empirical_max_dd_pct": round(emp_dd, 2),
            **mc,
        }
        candidates_table[f"scale_{scale:.2f}"] = row
        if chosen is None and mc["p95_max_dd_pct"] < 6.0 and mc["p99_daily_loss_pct"] < 2.0:
            chosen = row

    passed = chosen is not None
    if chosen is None:
        chosen = candidates_table["scale_0.65"]

    report: dict[str, Any] = {
        "verdict": "PORTFOLIO_PASS" if passed else "REJECT",
        "era": "2020-2026",
        "active_days": len(all_days),
        "xauusd_trades": len(xau_samps),
        "nas100_trades": len(nas_samps),
        "daily_return_correlation": round(daily_corr, 4),
        "recommended": chosen,
        "scale_table": candidates_table,
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(report, indent=2), encoding="utf-8")

    lines = [
        "# Portfolio Combined Simulation: XAUUSD + NAS100 (2020–2026)",
        "",
        f"> Verdict: **{report['verdict']}** | Active Days: `{len(all_days)}` | Daily Return Correlation: `{daily_corr:+.4f}`",
        "",
        "## Recommended Risk Allocation (Funded 50k Guardrails: p95 DD < 6.0%, p99 Daily Loss < 2.0%)",
        f"- **XAUUSD Risk**: `{chosen['risk_xau_pct']:.4f}%` (`n={len(xau_samps)}` trades)",
        f"- **NAS100 Risk**: `{chosen['risk_nas_pct']:.4f}%` (`n={len(nas_samps)}` trades)",
        f"- **Empirical Net / Max-DD**: `{chosen['empirical_net_pct']:+.2f}%` / `{chosen['empirical_max_dd_pct']:.2f}%`",
        f"- **1,000x Monte Carlo p95 Max-DD**: `{chosen['p95_max_dd_pct']:.2f}%` | **p99 Daily Loss**: `{chosen['p99_daily_loss_pct']:.2f}%` | **Worst Day**: `{chosen['worst_day_loss_pct']:.2f}%`",
        "",
        "## Scale Sensitivity Table",
        "| Scale | XAU Risk | NAS Risk | Emp Net % | Emp DD % | MC p95 DD % | MC p99 Daily Loss % |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for k, r in candidates_table.items():
        lines.append(
            f"| `{k}` | `{r['risk_xau_pct']:.4f}%` | `{r['risk_nas_pct']:.4f}%` "
            f"| `{r['empirical_net_pct']:+.2f}%` | `{r['empirical_max_dd_pct']:.2f}%` "
            f"| `{r['p95_max_dd_pct']:.2f}%` | `{r['p99_daily_loss_pct']:.2f}%` |"
        )
    OUT_REPORT.write_text("\n".join(lines), encoding="utf-8")
    return report


if __name__ == "__main__":
    res = run_portfolio_simulation()
    rec = res["recommended"]
    print(
        f"PORTFOLIO: {res['verdict']} | corr={res['daily_return_correlation']:+.4f} "
        f"| XAU={rec['risk_xau_pct']}% NAS={rec['risk_nas_pct']}% "
        f"| EmpNet={rec['empirical_net_pct']:+.2f}% EmpDD={rec['empirical_max_dd_pct']:.2f}% "
        f"| MC_p95_DD={rec['p95_max_dd_pct']:.2f}% MC_p99_DayLoss={rec['p99_daily_loss_pct']:.2f}%"
    )
