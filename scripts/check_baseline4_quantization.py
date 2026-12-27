# pyright: reportMissingTypeStubs=false, reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""Dry-run `min_lot = 0.01` quantization check for BASELINE_4 on FundingPips $50,000.

Reads real local historical parquets (median Wilder ATR(14) over 2020-2026) and
FundingPips SSOT specs from `config/cost_models_fundingpips_50k.yaml`.
Zero live/demo orders, zero DB writes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from engine.analysis_engine.python.indicators import calculate_atr
from engine.shared.cost_model import (
    QuantizationCheckRow,
    compute_min_lot_quantization_row,
    load_all_baseline4_sleeves,
    load_cost_model,
    load_risk_profile,
    load_sizing_policy,
)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FP_CONFIG = ROOT / "config" / "cost_models_fundingpips_50k.yaml"
DEFAULT_PROBE_JSON = ROOT / "data" / "fundingpips_specs_probe_report.json"

PARQUET_BY_SLEEVE: dict[str, str] = {
    "XAUUSD_H4": "data/historical/xauusdm_2015_2026_h4.parquet",
    "USDJPY_H4_VOL_COMP_EXP": "data/historical/usdjpym_2016_2026_h4.parquet",
    "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD": "data/historical/usdjpym_2016_2026_h1.parquet",
    "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8": "data/historical/ustecm_2016_2026_h1.parquet",
}


def _median_atr_and_close(
    parquet_path: Path, *, lookback_days: int | None = None
) -> tuple[float, float]:
    df = pd.read_parquet(parquet_path)
    ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "time"
    ts = pd.to_datetime(df[ts_col], utc=True)
    if lookback_days is not None:
        cutoff = ts.max() - pd.Timedelta(days=lookback_days)
        sub = df.loc[ts >= cutoff].copy()
    else:
        sub = df.loc[ts >= pd.Timestamp("2020-01-01", tz="UTC")].copy()
    atr = calculate_atr(
        sub["high"].astype(float),
        sub["low"].astype(float),
        sub["close"].astype(float),
        14,
    )
    atr_valid = atr.dropna().to_numpy(dtype=float)
    close_valid = sub["close"].astype(float).to_numpy(dtype=float)
    return float(np.median(atr_valid)), float(np.median(close_valid))


def _loss_per_lot_usd(
    *,
    instrument_id: str,
    sl_dist_price: float,
    contract_size: float,
    ref_close: float,
) -> float:
    # Exact economic loss per 1.0 lot in USD (parity with mt5.order_calc_profit):
    # USD-quoted (XAUUSD, NDX100): sl_dist * contract_size
    # JPY-quoted (USDJPY): sl_dist * contract_size / USDJPY_rate
    if instrument_id == "USDJPY":
        return (sl_dist_price * contract_size) / ref_close
    return sl_dist_price * contract_size


def run_quantization_check(
    profiles: tuple[str, ...] = ("eval_2step_040", "master_015"),
    *,
    config_path: Path = DEFAULT_FP_CONFIG,
    probe_json: Path = DEFAULT_PROBE_JSON,
    lookback_days: int | None = None,
) -> list[QuantizationCheckRow]:
    """Compute quantization diagnostics for every active BASELINE_4 sleeve and profile."""
    sizing = load_sizing_policy(config_path=config_path)
    sleeves = load_all_baseline4_sleeves(config_path=config_path)
    probe = (
        json.loads(probe_json.read_text(encoding="utf-8"))
        if probe_json.is_file()
        else {}
    )
    symbols_meta: dict[str, Any] = probe.get("symbols", {})

    rows: list[QuantizationCheckRow] = []
    medians: dict[str, tuple[float, float]] = {}
    for sid in sleeves:
        pq = ROOT / PARQUET_BY_SLEEVE[sid]
        medians[sid] = _median_atr_and_close(pq, lookback_days=lookback_days)

    for pname in profiles:
        prof = load_risk_profile(pname, config_path=config_path)
        for sid, spec in sleeves.items():
            cm = load_cost_model(spec.instrument_id, config_path=config_path)
            med_atr, med_close = medians[sid]
            sl_dist = float(spec.sl_atr_mult) * med_atr
            sym_p = symbols_meta.get(spec.instrument_id, {})
            ref_bid = float(sym_p.get("ref_bid") or med_close)
            min_lot = float(sym_p.get("volume_min") or 0.01)
            lot_step = float(sym_p.get("volume_step") or 0.01)
            loss_per_lot = _loss_per_lot_usd(
                instrument_id=spec.instrument_id,
                sl_dist_price=sl_dist,
                contract_size=cm.contract_size,
                ref_close=ref_bid,
            )
            rows.append(
                compute_min_lot_quantization_row(
                    risk_profile=prof.name,
                    sleeve_id=sid,
                    symbol=spec.broker_symbol,
                    equity_usd=sizing.static_equity_usd,
                    target_risk_pct=prof.allocations[sid],
                    sl_dist_price=sl_dist,
                    loss_per_lot_usd=loss_per_lot,
                    min_lot=min_lot,
                    lot_step=lot_step,
                )
            )
    return rows


def _print_table(title: str, rows: list[QuantizationCheckRow]) -> None:
    print(f"\n=== {title} ===")
    print(
        "PROFILE          | SLEEVE                               | SYM    | SL_DIST  | LOSS/LOT  | TARGET% | LOT_RAW | LOT_FIN | ACTUAL% | SKIP"
    )
    print("-" * 130)
    for r in rows:
        print(
            f"{r.risk_profile:16s} | {r.sleeve_id:36s} | {r.symbol:6s} | "
            f"{r.sl_dist_price:8.4f} | ${r.loss_per_lot_usd:8.2f} | "
            f"{r.target_risk_pct * 100:6.4f}% | {r.lot_raw:7.4f} | {r.lot_final:7.2f} | "
            f"{r.actual_risk_pct * 100:6.4f}% | {r.quantization_skip!s}"
        )


def main() -> int:
    rows_full = run_quantization_check()
    rows_12m = run_quantization_check(lookback_days=365)
    _print_table("MEDIAN 1.5*ATR (2020-2026)", rows_full)
    _print_table("MEDIAN 1.5*ATR (LAST 12 MONTHS)", rows_12m)
    print(
        "\nWARNING: NDX100 contract_size=20.0 (FundingPips-Trial probe 2026-12-23) "
        "MUST be re-verified against live MT5 symbol_info('NDX100').trade_contract_size "
        "before enabling execution."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
