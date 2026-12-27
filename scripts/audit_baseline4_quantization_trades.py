# pyright: reportMissingTypeStubs=false, reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false, reportArgumentType=false
"""Trade-by-trade `min_lot = 0.01` quantization audit for BASELINE_4 on $50,000 static.

Reads real trade CSVs from `data/research_falsify_eda_top3/` (read-only, zero DB writes,
zero modifications to `scripts/research_*.py`). Compares:
  - FULL 2020-2026 vs LAST 12 MONTHS (365 days from latest trade timestamp)
  - `is_inverse_vol` profiles (`eval_2step_040`, `eval_2step_035`, `master_015`, `master_018_throttle`)
  - `equal_risk` baselines @ avg 0.40% and 0.15%
  - `NDX100` `contract_size` sensitivity: 20.0 (probe 2026-12-23), 10.0, 1.0

Uses exact per-trade `entry_px` as the USDJPY loss-per-lot denominator (USDJPY FX rate).
"""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from engine.shared.cost_model import (
    load_all_baseline4_sleeves,
    load_cost_model,
    load_risk_profile,
    load_sizing_policy,
)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FP_CONFIG = ROOT / "config" / "cost_models_fundingpips_50k.yaml"
DEFAULT_TRADES_DIR = ROOT / "data" / "research_falsify_eda_top3"

TRADE_CSV_BY_SLEEVE: dict[str, str] = {
    "XAUUSD_H4": "xauusd_h4_anchor_gap_adjusted_trades.csv",
    "USDJPY_H4_VOL_COMP_EXP": "c2_usdjpy_h4_vol_comp_exp_swing10_trades.csv",
    "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD": "c1_usdjpy_h1_session_momentum_notp_swing10_trades.csv",
    "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8": "c3_ndx100_h1_vol_comp_exp_notp_160pts_trades.csv",
}


@dataclass(frozen=True)
class HistTrade:
    sleeve_id: str
    instrument_id: str
    entry_epoch: int
    exit_epoch: int
    entry_px: float
    sl_dist: float
    net_r: float


def _load_trades(trades_dir: Path, config_path: Path) -> list[HistTrade]:
    sleeves = load_all_baseline4_sleeves(config_path=config_path)
    out: list[HistTrade] = []
    for sid, fname in TRADE_CSV_BY_SLEEVE.items():
        path = trades_dir / fname
        if not path.is_file():
            continue
        inst_id = sleeves[sid].instrument_id
        with path.open("r", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                if sid == "XAUUSD_H4":
                    # XAUUSD anchor CSV omits entry_px/sl_dist; recover sl_dist lazily via parity parquet cache if needed.
                    sl_dist = float(row["sl_dist"]) if "sl_dist" in row else 0.0
                    entry_px = float(row["entry_px"]) if "entry_px" in row else 0.0
                else:
                    sl_dist = float(row["sl_dist"])
                    entry_px = float(row["entry_px"])
                out.append(
                    HistTrade(
                        sleeve_id=sid,
                        instrument_id=inst_id,
                        entry_epoch=int(row["entry_epoch"]),
                        exit_epoch=int(row["exit_epoch"]),
                        entry_px=entry_px,
                        sl_dist=sl_dist,
                        net_r=float(row["net_r"]),
                    )
                )
    return out


def _enrich_xauusd_sl_dists(trades: list[HistTrade]) -> list[HistTrade]:
    """Fill XAUUSD anchor exact `sl_dist = 2.25 * ATR14[t]` from local parquet (read-only)."""
    if not any(t.sleeve_id == "XAUUSD_H4" and t.sl_dist <= 0.0 for t in trades):
        return trades
    import pandas as pd

    from engine.analysis_engine.python.indicators import calculate_atr

    pq = ROOT / "data" / "historical" / "xauusdm_2015_2026_h4.parquet"
    if not pq.is_file():
        return trades
    df = pd.read_parquet(pq)
    ts = pd.to_datetime(df["timestamp_utc"], utc=True)
    ep_arr = (
        (ts - pd.Timestamp("1970-01-01", tz="UTC")) // pd.Timedelta("1s")
    ).to_numpy(dtype=np.int64)
    atr_arr = calculate_atr(
        df["high"].astype(float),
        df["low"].astype(float),
        df["close"].astype(float),
        14,
    ).to_numpy(dtype=float)
    open_arr = df["open"].to_numpy(dtype=float)
    idx_map = {int(ep): i for i, ep in enumerate(ep_arr)}

    enriched: list[HistTrade] = []
    for t in trades:
        if t.sleeve_id == "XAUUSD_H4" and t.sl_dist <= 0.0:
            i = idx_map.get(t.entry_epoch)
            if i is not None and i > 0 and math.isfinite(atr_arr[i - 1]):
                t = HistTrade(
                    sleeve_id=t.sleeve_id,
                    instrument_id=t.instrument_id,
                    entry_epoch=t.entry_epoch,
                    exit_epoch=t.exit_epoch,
                    entry_px=float(open_arr[i]),
                    sl_dist=float(2.25 * atr_arr[i - 1]),
                    net_r=t.net_r,
                )
        enriched.append(t)
    return enriched


def _loss_per_lot(
    t: HistTrade, *, contract_sizes: dict[str, float], ndx_cs: float
) -> float:
    if t.instrument_id == "NAS100":
        return t.sl_dist * ndx_cs
    cs = contract_sizes[t.instrument_id]
    if t.instrument_id == "USDJPY":
        return (t.sl_dist * cs) / max(t.entry_px, 1e-9)
    return t.sl_dist * cs


def evaluate_quantization_scenario(
    trades: list[HistTrade],
    *,
    label: str,
    allocations: dict[str, float],
    equity_usd: float,
    contract_sizes: dict[str, float],
    ndx_cs: float,
    min_lot: float = 0.01,
    lot_step: float = 0.01,
) -> dict[str, Any]:
    """Compute ideal vs floored/skipped lot metrics per sleeve and portfolio."""
    by_sleeve: dict[str, dict[str, Any]] = {}
    tot_target_usd = 0.0
    tot_actual_usd = 0.0
    tot_ideal_pnl = 0.0
    tot_actual_pnl = 0.0
    tot_n = 0
    tot_skip = 0

    for sid in TRADE_CSV_BY_SLEEVE:
        sl_tr = [t for t in trades if t.sleeve_id == sid and t.sl_dist > 0.0]
        if not sl_tr:
            continue
        target_pct = allocations[sid]
        target_usd = equity_usd * target_pct
        skips = 0
        haircuts: list[float] = []
        s_target = 0.0
        s_actual = 0.0
        s_ideal_pnl = 0.0
        s_actual_pnl = 0.0
        for t in sl_tr:
            lpl = _loss_per_lot(t, contract_sizes=contract_sizes, ndx_cs=ndx_cs)
            lot_raw = target_usd / lpl
            lot_fin = math.floor((lot_raw + 1e-12) / lot_step) * lot_step
            if lot_fin < min_lot:
                lot_fin = 0.0
                skips += 1
            actual_usd = lot_fin * lpl
            haircuts.append(1.0 - (actual_usd / target_usd) if target_usd > 0 else 0.0)
            s_target += target_usd
            s_actual += actual_usd
            s_ideal_pnl += target_usd * t.net_r
            s_actual_pnl += actual_usd * t.net_r
        by_sleeve[sid] = {
            "n": len(sl_tr),
            "skips": skips,
            "skip_pct": round(skips / len(sl_tr) * 100.0, 2),
            "avg_haircut_pct": round(float(np.mean(haircuts)) * 100.0, 2),
            "actual_risk_usd_sum": s_actual,
            "target_risk_usd_sum": s_target,
            "ideal_pnl_usd": round(s_ideal_pnl, 2),
            "actual_pnl_usd": round(s_actual_pnl, 2),
        }
        tot_target_usd += s_target
        tot_actual_usd += s_actual
        tot_ideal_pnl += s_ideal_pnl
        tot_actual_pnl += s_actual_pnl
        tot_n += len(sl_tr)
        tot_skip += skips

    for st in by_sleeve.values():
        st["actual_risk_share_pct"] = (
            round(st["actual_risk_usd_sum"] / tot_actual_usd * 100.0, 2)
            if tot_actual_usd > 0
            else 0.0
        )

    return {
        "label": label,
        "ndx_cs": ndx_cs,
        "n_trades": tot_n,
        "skips": tot_skip,
        "skip_pct": round(tot_skip / tot_n * 100.0, 2) if tot_n else 0.0,
        "avg_haircut_pct": round((1.0 - tot_actual_usd / tot_target_usd) * 100.0, 2)
        if tot_target_usd > 0
        else 0.0,
        "ideal_ret_pct": round(tot_ideal_pnl / equity_usd * 100.0, 2),
        "actual_ret_pct": round(tot_actual_pnl / equity_usd * 100.0, 2),
        "sleeves": by_sleeve,
    }


def _print_result(res: dict[str, Any]) -> None:
    jpy_h4_share = (
        res["sleeves"]
        .get("USDJPY_H4_VOL_COMP_EXP", {})
        .get("actual_risk_share_pct", 0.0)
    )
    print(
        f"{res['label']:28s} | cs={res['ndx_cs']:4.1f} | n={res['n_trades']:4d} | "
        f"skip={res['skip_pct']:5.2f}% ({res['skips']:3d}) | "
        f"hc={res['avg_haircut_pct']:5.2f}% | "
        f"JPY_H4_sh={jpy_h4_share:5.2f}% | "
        f"ret={res['ideal_ret_pct']:6.2f}%->{res['actual_ret_pct']:6.2f}%"
    )


def main() -> int:
    sizing = load_sizing_policy(config_path=DEFAULT_FP_CONFIG)
    eq = sizing.static_equity_usd
    contract_sizes = {
        inst: float(load_cost_model(inst, config_path=DEFAULT_FP_CONFIG).contract_size)
        for inst in ("XAUUSD", "USDJPY", "NAS100")
    }
    all_trades = _enrich_xauusd_sl_dists(
        _load_trades(DEFAULT_TRADES_DIR, DEFAULT_FP_CONFIG)
    )
    if not all_trades:
        print("NO_TRADES_FOUND")
        return 1
    max_ep = max(t.exit_epoch for t in all_trades)
    cutoff_12m = max_ep - 365 * 86400
    tr_12m = [t for t in all_trades if t.entry_epoch >= cutoff_12m]

    profiles: dict[str, dict[str, float]] = {
        name: load_risk_profile(name, config_path=DEFAULT_FP_CONFIG).allocations
        for name in (
            "eval_2step_040",
            "eval_2step_035",
            "master_015",
            "master_018_throttle",
        )
    }
    profiles["equal_risk_040"] = {sid: 0.0040 for sid in TRADE_CSV_BY_SLEEVE}
    profiles["equal_risk_015"] = {sid: 0.0015 for sid in TRADE_CSV_BY_SLEEVE}

    for win_name, w_trades in (
        ("FULL_2020_2026", all_trades),
        ("LAST_12_MONTHS", tr_12m),
    ):
        print(
            f"\n=== {win_name} (USDJPY denom=entry_px actual, eq=${eq:,.0f}, min_lot=0.01) ==="
        )
        for ndx_cs in (20.0, 10.0, 1.0):
            for pname, alloc in profiles.items():
                if ndx_cs != 20.0 and pname not in (
                    "eval_2step_040",
                    "master_015",
                    "equal_risk_015",
                ):
                    continue
                res = evaluate_quantization_scenario(
                    w_trades,
                    label=pname,
                    allocations=alloc,
                    equity_usd=eq,
                    contract_sizes=contract_sizes,
                    ndx_cs=ndx_cs,
                )
                _print_result(res)
        # Detail breakdown for eval_2step_040 & master_015 @ cs=20.0
        for pname in ("eval_2step_040", "master_015"):
            res = evaluate_quantization_scenario(
                w_trades,
                label=pname,
                allocations=profiles[pname],
                equity_usd=eq,
                contract_sizes=contract_sizes,
                ndx_cs=20.0,
            )
            print(f"  [Detail {pname} @ NDX100 cs=20.0]")
            for sid, st in res["sleeves"].items():
                print(
                    f"    {sid:36s} n={st['n']:4d} skip={st['skip_pct']:5.2f}% "
                    f"hc={st['avg_haircut_pct']:5.2f}% share={st['actual_risk_share_pct']:5.2f}% "
                    f"pnl=${st['ideal_pnl_usd']:9.2f}->${st['actual_pnl_usd']:9.2f}"
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
