# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false, reportAttributeAccessIssue=false, reportCallIssue=false, reportReturnType=false
"""Tahap 2 — Read-Only Probe of Energy Symbols & JP225 History (+ Frozen H4 Rules).

100% READ-ONLY MT5 (`FundingPips-Trial` strictly; fail-closed on any other server).
Zero orders, zero production edits, zero parameter tuning, RAM-friendly (sequential).

Steps:
  1. Scan local `data/historical/` for energy (`USOIL`, `WTI`, `UKOIL`, `BRENT`,
     `XTIUSD`, `XBRUSD`, `XNGUSD`, `NATGAS`, `GASUSD`) and `JP225`/`NIKKEI`/`JPN225`.
  2. If MT5 `FundingPips-Trial` is online:
     - Enumerate energy & JP225 symbols via `symbols_get()`.
     - Probe full contract specs + `order_calc_profit(1.0 lot)` parity check.
     - Pull H1 & H4 history as far back as available through `2026-12-23`,
       save locally to `data/historical/fundingpips_<sym>_<tf>.parquet` (uncommitted).
     - Audit UTC clock & `Cost / 1.5 ATR %` using historical bar `spread > 0`
       (never holiday 2026-12-24 live spread).
  3. For any energy symbol with clean history >= 5.0 years AND `Cost/1.5ATR <= 4.0%`,
     run frozen `37b002d` H4 rules: `Rule E` (`DONCHIAN16_BE_TRAIL_H4`),
     `Rule A` (`VOL_COMP_EXP_H4_TP3`), `Rule B` (`VOL_COMP_EXP_H4_NOTP`).

Outputs: `data/research_floating_and_new_edges/energy_jp225_probe_report.json`
and `energy_jp225_summary.txt` (uncommitted).
"""

from __future__ import annotations

import gc
import importlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from engine.analysis_engine.python.indicators import calculate_atr
from scripts.probe_pull_fx_majors import _compute_proportional_swap_bps
from scripts.research_audit_xauusd_h4 import BAR_SECONDS_H4
from scripts.research_breadth_frozen_sweep import (
    COST_TO_ATR_SCREEN_MAX_PCT,
    HIST_DIR,
    _anchor_fixed_set_cost_stress,
    _audit_utc_clock,
    _build_simple_spec_from_probe,
    _check_order_calc_parity,
    _cost_model_from_spec,
    _daily_r_from_dicts,
    _evaluate_rule_gates,
    _load_existing_4_sleeves,
    _load_fp_parquet,
    _pull_rates_chunked,
    _save_normalized_parquet,
    _verify_fundingpips_server_strict,
    build_donchian_signals,
    compute_bar_spread_stats,
)
from scripts.research_eda_h1_h4_sweep import EPOCH_2024
from scripts.research_falsify_eda_top3 import (
    EPOCH_2020,
    _daily_r_series,
    _trade_array_stats,
    _write_trades_csv,
    build_vol_comp_exp_signals,
    simulate_simple_trades,
    simulate_xauusd_anchor,
)

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "data" / "research_floating_and_new_edges"

ENERGY_KEYWORDS = (
    "USOIL",
    "WTI",
    "UKOIL",
    "BRENT",
    "XTI",
    "XBR",
    "XNG",
    "NATGAS",
    "GASUSD",
    "OIL",
    "CLK",
    "NGK",
)
JP_KEYWORDS = ("JP225", "JPN225", "NIKKEI", "N225", "JAP")
PULL_START_DEEP = datetime(2015, 1, 1, 0, 0)
PULL_END_DT = datetime(2026, 12, 23, 23, 59)
MIN_YEARS_FOR_BACKTEST = 5.0
ENERGY_SLIPPAGE_BPS_ASSUMP = 0.38  # ASSUMPTION_EXNESS_BASELINE (commodity metal proxy)


def _scan_local_files() -> dict[str, list[dict[str, Any]]]:
    energy_local: list[dict[str, Any]] = []
    jp_local: list[dict[str, Any]] = []
    if not HIST_DIR.exists():
        return {"energy": energy_local, "jp225": jp_local}
    for f in sorted(HIST_DIR.glob("*.parquet")):
        up = f.name.upper()
        is_en = any(k in up for k in ENERGY_KEYWORDS)
        is_jp = any(k in up for k in JP_KEYWORDS)
        if not (is_en or is_jp):
            continue
        df = pd.read_parquet(f)
        tcol = "timestamp_utc" if "timestamp_utc" in df.columns else None
        info = {
            "file": f.name,
            "rows": len(df),
            "start": str(df[tcol].min()) if tcol and len(df) else None,
            "end": str(df[tcol].max()) if tcol and len(df) else None,
        }
        del df
        if is_en:
            energy_local.append(info)
        if is_jp:
            jp_local.append(info)
    gc.collect()
    return {"energy": energy_local, "jp225": jp_local}


def _run_energy_frozen_h4(
    cid: str,
    sym_meta: dict[str, Any],
    existing_daily_all: dict[str, np.ndarray],
    existing_daily_oos: dict[str, np.ndarray],
    start_dt: datetime,
    end_dt: datetime,
    oos_mask: np.ndarray,
    trades_dir: Path,
) -> tuple[dict[str, Any], int]:
    """Run frozen `37b002d` Rules A, B, E on an eligible energy H4 symbol."""
    h4_info = sym_meta["timeframes"]["h4"]
    df4 = _load_fp_parquet(h4_info["parquet"])
    o4 = df4["open"].to_numpy(dtype=float)
    h4 = df4["high"].to_numpy(dtype=float)
    l4 = df4["low"].to_numpy(dtype=float)
    c4 = df4["close"].to_numpy(dtype=float)
    ep4 = df4["epoch"].to_numpy(dtype=np.int64)
    atr4 = calculate_atr(df4["high"], df4["low"], df4["close"], 14).to_numpy(
        dtype=float
    )
    sp4_pts = float(h4_info["spread_bars"]["median_pts"] or 0.0)

    spec_primary = _build_simple_spec_from_probe(
        sym_meta, spread_pts=sp4_pts, use_std_comm=False
    )
    # Conservative $10/lot stress alt-cost comparison
    spec_alt10 = _build_simple_spec_from_probe(
        sym_meta, spread_pts=sp4_pts, use_std_comm=True
    )

    min_ep4 = max(EPOCH_2020, int(ep4[0]))
    span_all_w4 = (int(ep4[-1]) - min_ep4) / (7.0 * 86400.0)
    span_is_w4 = max(0.01, (min(EPOCH_2024, int(ep4[-1])) - min_ep4) / (7.0 * 86400.0))
    span_oos_w4 = max(0.01, (int(ep4[-1]) - EPOCH_2024) / (7.0 * 86400.0))
    span_yrs4 = float(h4_info["span_years"])
    short_hist = span_yrs4 < 6.0
    cost_lbl = (
        f"FP Swing ${spec_primary.commission_usd_per_lot_rt:.0f}/lot + "
        f"barSpread={sp4_pts:.1f}pts + slip={spec_primary.slippage_bps:.2f}bps(ASSUMPTION_EXNESS_BASELINE) + swap"
    )
    results: dict[str, Any] = {}
    tested = 0

    # Rules A & B (VOL_COMP_EXP_H4)
    sig_vce = build_vol_comp_exp_signals(
        h4, l4, c4, atr4, med_win=100, pct_win=252, pct_q=0.25, breakout_lb=10
    )
    pq_sigs = {
        pq: build_vol_comp_exp_signals(
            h4, l4, c4, atr4, med_win=100, pct_win=252, pct_q=pq, breakout_lb=10
        )
        for pq in (0.20, 0.25, 0.30)
    }
    for rule_id, tp_val in (
        ("RULE_A_VOL_COMP_EXP_H4_TP3", 3.0),
        ("RULE_B_VOL_COMP_EXP_H4_NOTP", None),
    ):
        tested += 1
        key = f"{cid}__{rule_id}"
        trs = simulate_simple_trades(
            candidate_name=key,
            o=o4,
            h=h4,
            l=l4,
            c=c4,
            atr=atr4,
            epochs=ep4,
            signals=sig_vce,
            spec=spec_primary,
            sl_atr=1.5,
            tp_atr=tp_val,
            max_hold_bars=4,
            bar_seconds=BAR_SECONDS_H4,
            hard_intraday_flat=False,
            force_zero_swap=False,
            min_entry_epoch=EPOCH_2020,
        )
        alt_trs = simulate_simple_trades(
            candidate_name=f"{key}_COMM10",
            o=o4,
            h=h4,
            l=l4,
            c=c4,
            atr=atr4,
            epochs=ep4,
            signals=sig_vce,
            spec=spec_alt10,
            sl_atr=1.5,
            tp_atr=tp_val,
            max_hold_bars=4,
            bar_seconds=BAR_SECONDS_H4,
            hard_intraday_flat=False,
            force_zero_swap=False,
            min_entry_epoch=EPOCH_2020,
        )
        plateau: list[dict[str, Any]] = []
        for spq in pq_sigs.values():
            for sl_a in (1.25, 1.50, 1.75):
                for mh in (4, 5, 6):
                    ptrs = simulate_simple_trades(
                        candidate_name="P",
                        o=o4,
                        h=h4,
                        l=l4,
                        c=c4,
                        atr=atr4,
                        epochs=ep4,
                        signals=spq,
                        spec=spec_primary,
                        sl_atr=sl_a,
                        tp_atr=tp_val,
                        max_hold_bars=mh,
                        bar_seconds=BAR_SECONDS_H4,
                        hard_intraday_flat=False,
                        force_zero_swap=False,
                        min_entry_epoch=EPOCH_2024,
                    )
                    st = _trade_array_stats(ptrs, span_weeks=span_oos_w4)
                    plateau.append(
                        {"oos_mean_net_r": st["mean_net_r"], "oos_pf": st["pf"]}
                    )
        _, cd_all = _daily_r_series(trs, start_dt, end_dt)
        rep = _evaluate_rule_gates(
            symbol=cid,
            rule_id=rule_id,
            timeframe="H4",
            trades=trs,
            plateau_cells=plateau,
            span_all_weeks=span_all_w4,
            span_is_weeks=span_is_w4,
            span_oos_weeks=span_oos_w4,
            span_years_actual=span_yrs4,
            short_history=short_hist,
            existing_daily_all=existing_daily_all,
            existing_daily_oos=existing_daily_oos,
            cand_daily_all=cd_all,
            cand_daily_oos=cd_all[oos_mask],
            alt_cost_label="Conservative $10/lot RT comm + swap",
            alt_cost_trades=alt_trs,
            primary_cost_label=cost_lbl,
            extra_notes=["ENERGY_COMM_NEEDS_MANUAL_VERIFY"],
        )
        results[key] = rep
        _write_trades_csv(trades_dir / f"{key.lower()}_trades.csv", trs)

    # Rule E (DONCHIAN16_BE_TRAIL_H4)
    tested += 1
    rule_e = "RULE_E_DONCHIAN16_BE_TRAIL_H4"
    key_e = f"{cid}__{rule_e}"
    sig_dc = build_donchian_signals(h4, l4, c4, lookback_dc=16, warmup_bar=140)
    model_e = _cost_model_from_spec(
        spec_primary,
        asset_class="commodity_energy",
        tick_size=float(sym_meta["tick_size"]),
    )
    trs_e = simulate_xauusd_anchor(
        o=o4,
        h=h4,
        l=l4,
        c=c4,
        atr=atr4,
        epochs=ep4,
        signals=sig_dc,
        model=model_e,
        sl_mult=2.25,
        rr_target=3.0,
        trail_mult=1.5,
        max_hold=48,
        min_entry_epoch=EPOCH_2020,
        gap_adjusted_sl=True,
    )
    dc_sigs = {
        dc: build_donchian_signals(h4, l4, c4, lookback_dc=dc, warmup_bar=140)
        for dc in (12, 16, 20)
    }
    plateau_e: list[dict[str, Any]] = []
    for sdc in dc_sigs.values():
        for sl_m in (1.75, 2.25, 2.75):
            for tr_m in (1.25, 1.50, 1.75):
                ptrs_e = simulate_xauusd_anchor(
                    o=o4,
                    h=h4,
                    l=l4,
                    c=c4,
                    atr=atr4,
                    epochs=ep4,
                    signals=sdc,
                    model=model_e,
                    sl_mult=sl_m,
                    rr_target=3.0,
                    trail_mult=tr_m,
                    max_hold=48,
                    min_entry_epoch=EPOCH_2024,
                    gap_adjusted_sl=True,
                )
                st = _trade_array_stats(ptrs_e, span_weeks=span_oos_w4)
                plateau_e.append(
                    {"oos_mean_net_r": st["mean_net_r"], "oos_pf": st["pf"]}
                )
    _, cd_e_all = _daily_r_series(trs_e, start_dt, end_dt)
    stress_e = _anchor_fixed_set_cost_stress(trs_e, spec_primary)
    rep_e = _evaluate_rule_gates(
        symbol=cid,
        rule_id=rule_e,
        timeframe="H4",
        trades=trs_e,
        plateau_cells=plateau_e,
        span_all_weeks=span_all_w4,
        span_is_weeks=span_is_w4,
        span_oos_weeks=span_oos_w4,
        span_years_actual=span_yrs4,
        short_history=short_hist,
        existing_daily_all=existing_daily_all,
        existing_daily_oos=existing_daily_oos,
        cand_daily_all=cd_e_all,
        cand_daily_oos=cd_e_all[oos_mask],
        stress_override=stress_e,
        primary_cost_label=cost_lbl,
        extra_notes=["ENERGY_COMM_NEEDS_MANUAL_VERIFY"],
    )
    results[key_e] = rep_e
    _write_trades_csv(trades_dir / f"{key_e.lower()}_trades.csv", trs_e)

    del df4, o4, h4, l4, c4, ep4, atr4, sig_vce, pq_sigs, sig_dc, dc_sigs
    gc.collect()
    return results, tested


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    trades_dir = OUT_DIR / "trades"
    trades_dir.mkdir(parents=True, exist_ok=True)

    local_scan = _scan_local_files()
    mt5: Any = None
    mt5_online = False
    account_info: dict[str, Any] = {}
    energy_discovered: list[str] = []
    jp_discovered: list[str] = []
    symbols_report: dict[str, Any] = {}
    jp225_audit: dict[str, Any] = {}

    try:
        mt5 = importlib.import_module("MetaTrader5")
        if mt5.initialize():
            account_info = _verify_fundingpips_server_strict(mt5)
            mt5_online = True
        else:
            account_info = {"status": "OFFLINE", "error": str(mt5.last_error())}
    except RuntimeError:
        if mt5 is not None:
            mt5.shutdown()
        raise
    except (ImportError, OSError) as exc:
        account_info = {"status": "OFFLINE", "error": str(exc)}

    try:
        if mt5_online:
            all_syms = mt5.symbols_get() or []
            names = sorted(s.name for s in all_syms)
            energy_discovered = [
                n for n in names if any(k in n.upper() for k in ENERGY_KEYWORDS)
            ]
            jp_discovered = [
                n for n in names if any(k in n.upper() for k in JP_KEYWORDS)
            ]
            print(f"[Tahap 2] Energy discovered: {energy_discovered}", flush=True)
            print(f"[Tahap 2] JP225 discovered : {jp_discovered}", flush=True)

            # Audit JP225 earliest available bar (H1 & H4)
            for jsym in jp_discovered:
                mt5.symbol_select(jsym, True)
                d_h4 = _pull_rates_chunked(
                    mt5, jsym, mt5.TIMEFRAME_H4, PULL_START_DEEP, PULL_END_DT
                )
                d_h1 = _pull_rates_chunked(
                    mt5, jsym, mt5.TIMEFRAME_H1, PULL_START_DEEP, PULL_END_DT
                )
                jp225_audit[jsym] = {
                    "h4_rows": len(d_h4),
                    "h4_first_raw": str(
                        pd.to_datetime(int(d_h4["time"].min()), unit="s")
                    )
                    if len(d_h4)
                    else None,
                    "h4_last_raw": str(
                        pd.to_datetime(int(d_h4["time"].max()), unit="s")
                    )
                    if len(d_h4)
                    else None,
                    "h1_rows": len(d_h1),
                    "h1_first_raw": str(
                        pd.to_datetime(int(d_h1["time"].min()), unit="s")
                    )
                    if len(d_h1)
                    else None,
                    "h1_last_raw": str(
                        pd.to_datetime(int(d_h1["time"].max()), unit="s")
                    )
                    if len(d_h1)
                    else None,
                }
                del d_h4, d_h1
                gc.collect()

            # Probe every discovered energy symbol
            for esym in energy_discovered:
                print(f"[Tahap 2] Probing energy {esym}...", flush=True)
                if not mt5.symbol_select(esym, True):
                    symbols_report[esym] = {
                        "available": False,
                        "reason": f"SYMBOL_SELECT_FAILED: {mt5.last_error()}",
                    }
                    continue
                info = mt5.symbol_info(esym)
                if info is None:
                    symbols_report[esym] = {
                        "available": False,
                        "reason": "SYMBOL_INFO_NONE",
                    }
                    continue
                point = float(info.point)
                digits = int(info.digits)
                tick = mt5.symbol_info_tick(esym)
                ref_bid = (
                    float(tick.bid)
                    if tick and float(tick.bid) > 0
                    else float(getattr(info, "bid", 0.0))
                )
                ref_ask = (
                    float(tick.ask)
                    if tick and float(tick.ask) > 0
                    else float(getattr(info, "ask", 0.0))
                )
                ref_price_source = "LIVE_TICK"

                tf_data: dict[str, Any] = {}
                for tf_lbl, tf_const in (
                    ("h1", mt5.TIMEFRAME_H1),
                    ("h4", mt5.TIMEFRAME_H4),
                ):
                    raw = _pull_rates_chunked(
                        mt5, esym, tf_const, PULL_START_DEEP, PULL_END_DT
                    )
                    if len(raw) == 0:
                        tf_data[tf_lbl] = {"available": False, "n_bars": 0}
                        continue
                    pq_path = HIST_DIR / f"fundingpips_{esym.lower()}_{tf_lbl}.parquet"
                    # Energy CFDs use NY+7h server clock (same as indices); audit verifies UTC
                    norm_df, clk_meta = _save_normalized_parquet(
                        raw, asset_class="index_us", out_path=pq_path
                    )
                    del raw
                    if len(norm_df) == 0:
                        tf_data[tf_lbl] = {"available": False, "n_bars": 0}
                        continue
                    sp_stats = compute_bar_spread_stats(norm_df["spread"])
                    clk_audit = (
                        _audit_utc_clock(
                            norm_df,
                            asset_class="commodity_energy",
                            exness_overlap_file=None,
                        )
                        if tf_lbl == "h1"
                        else {"status": "SAME_CONVERSION_AS_H1"}
                    )
                    atr_s = calculate_atr(
                        norm_df["high"], norm_df["low"], norm_df["close"], 14
                    )
                    atr_med = (
                        float(atr_s.dropna().median()) if atr_s.dropna().size else 0.0
                    )
                    rc_med = float(norm_df["close"].median())
                    t0 = pd.Timestamp(norm_df["timestamp_utc"].iloc[0])
                    t1 = pd.Timestamp(norm_df["timestamp_utc"].iloc[-1])
                    span_yrs = max(0.0, (t1 - t0).total_seconds() / (365.25 * 86_400.0))
                    if ref_bid <= 0.0:
                        ref_bid = float(norm_df["close"].iloc[-1])
                        ref_ask = ref_bid + (
                            float(sp_stats["median_pts"] or 0.0) * point
                        )
                        ref_price_source = "LAST_BAR_CLOSE_2026_12_23"
                    tf_data[tf_lbl] = {
                        "available": True,
                        "parquet": str(pq_path.relative_to(ROOT)).replace("\\", "/"),
                        "n_bars": len(norm_df),
                        "start_utc": str(norm_df["timestamp_utc"].iloc[0]),
                        "end_utc": str(norm_df["timestamp_utc"].iloc[-1]),
                        "span_years": round(span_yrs, 2),
                        "spread_bars": sp_stats,
                        "clock_conversion": clk_meta,
                        "clock_audit": clk_audit,
                        "_ref_close_median": rc_med,
                        "_atr14_median_px": atr_med,
                    }
                    del norm_df
                    gc.collect()

                parity = (
                    _check_order_calc_parity(mt5, esym, info, ref_bid, ref_ask)
                    if ref_bid > 0.0
                    else {"status": "NO_REF_PRICE"}
                )
                notional = float(parity.get("notional_usd_1lot") or 0.0)
                # Stress alt-cost: $10/lot RT in bps
                comm_10_bps = (10.0 / notional) * 10_000.0 if notional > 0.0 else 0.0
                swap_mode = int(getattr(info, "swap_mode", -1))
                swap_l_raw = float(info.swap_long)
                swap_s_raw = float(info.swap_short)
                swap_l_bps, swap_method = _compute_proportional_swap_bps(
                    swap_raw=swap_l_raw,
                    swap_mode=swap_mode,
                    point=point,
                    ref_price=ref_bid,
                )
                swap_s_bps, _ = _compute_proportional_swap_bps(
                    swap_raw=swap_s_raw,
                    swap_mode=swap_mode,
                    point=point,
                    ref_price=ref_bid,
                )

                for tf_lbl in ("h1", "h4"):
                    tinfo = tf_data.get(tf_lbl, {})
                    if not tinfo.get("available"):
                        continue
                    rc_med = float(tinfo.pop("_ref_close_median"))
                    atr_med = float(tinfo.pop("_atr14_median_px"))
                    med_sp_pts = float(tinfo["spread_bars"]["median_pts"] or 0.0)
                    sl_15_bps = (
                        ((1.5 * atr_med) / rc_med) * 10_000.0
                        if rc_med > 0 and atr_med > 0
                        else 0.0
                    )
                    sp_bps = (
                        ((med_sp_pts * point) / rc_med) * 10_000.0
                        if rc_med > 0
                        else 0.0
                    )
                    c0_bps = sp_bps + ENERGY_SLIPPAGE_BPS_ASSUMP
                    c10_bps = sp_bps + comm_10_bps + ENERGY_SLIPPAGE_BPS_ASSUMP
                    tinfo["cost_to_atr"] = {
                        "ref_close_median": round(rc_med, 5),
                        "atr14_median_px": round(atr_med, 6),
                        "sl_1_5_atr_bps": round(sl_15_bps, 2),
                        "spread_bps_at_med_px": round(sp_bps, 3),
                        "cost_comm0_bps": round(c0_bps, 3),
                        "cost_comm10_bps": round(c10_bps, 3),
                        "cost_to_1_5atr_comm0_pct": round(
                            (c0_bps / sl_15_bps) * 100.0, 2
                        )
                        if sl_15_bps > 0
                        else None,
                        "cost_to_1_5atr_comm10_pct": round(
                            (c10_bps / sl_15_bps) * 100.0, 2
                        )
                        if sl_15_bps > 0
                        else None,
                    }

                h4_info = tf_data.get("h4", {})
                h4_span = float(h4_info.get("span_years") or 0.0)
                h4_cost = h4_info.get("cost_to_atr", {}).get("cost_to_1_5atr_comm0_pct")
                eligible_h4_bt = bool(
                    h4_info.get("available")
                    and h4_span >= MIN_YEARS_FOR_BACKTEST
                    and h4_cost is not None
                    and h4_cost <= COST_TO_ATR_SCREEN_MAX_PCT
                )

                symbols_report[esym] = {
                    "available": True,
                    "broker_symbol": esym,
                    "asset_class": "commodity_energy",
                    "digits": digits,
                    "point": point,
                    "contract_size": float(info.trade_contract_size),
                    "tick_size": float(info.trade_tick_size),
                    "tick_value": float(info.trade_tick_value),
                    "trade_tick_value_loss": float(
                        getattr(info, "trade_tick_value_loss", 0.0) or 0.0
                    ),
                    "trade_calc_mode": int(getattr(info, "trade_calc_mode", -1)),
                    "currency_profit": str(getattr(info, "currency_profit", "")),
                    "ref_bid": round(ref_bid, digits),
                    "ref_ask": round(ref_ask, digits),
                    "ref_price_source": ref_price_source,
                    "swap_mode": swap_mode,
                    "swap_long": swap_l_raw,
                    "swap_short": swap_s_raw,
                    "swap_rollover3days": int(getattr(info, "swap_rollover3days", 3)),
                    "swap_long_bps_per_night": swap_l_bps,
                    "swap_short_bps_per_night": swap_s_bps,
                    "swap_bps_method": swap_method,
                    "order_calc_profit_parity": parity,
                    # Primary $0/lot (spread-only), alt stress $10/lot RT — BOTH NEEDS_MANUAL_VERIFY
                    "commission_swing_usd_per_lot_rt": 0.0,
                    "commission_swing_bps_rt": 0.0,
                    "commission_std_usd_per_lot_rt": 10.0,
                    "commission_std_bps_rt": round(comm_10_bps, 4),
                    "slippage_bps_assumption": ENERGY_SLIPPAGE_BPS_ASSUMP,
                    "slippage_source": "ASSUMPTION_EXNESS_BASELINE",
                    "ssot_verify_flag": "NEEDS_MANUAL_VERIFY",
                    "eligible_h4_backtest": eligible_h4_bt,
                    "timeframes": tf_data,
                }
                print(
                    f"  -> {esym} spanH4={h4_span:.2f}y dev={parity.get('deviation_pct')}% "
                    f"H4_c0={h4_cost}% eligible_bt={eligible_h4_bt} "
                    f"swapL/S={swap_l_bps}/{swap_s_bps}({swap_method})",
                    flush=True,
                )
    finally:
        if mt5_online and mt5 is not None:
            mt5.shutdown()

    # Run frozen H4 rules (Rules A, B, E) on eligible energy symbols
    backtest_results: dict[str, Any] = {}
    tested_M = 0
    existing_trades = _load_existing_4_sleeves()
    start_dt = datetime(2020, 1, 1, tzinfo=UTC)
    end_ep = min(max(t["exit_epoch"] for t in trs) for trs in existing_trades.values())
    end_dt = datetime.fromtimestamp(end_ep, tz=UTC)
    dates_all, _ = _daily_r_series([], start_dt, end_dt)
    oos_mask = np.array([d >= "2024-01-01" for d in dates_all], dtype=bool)
    existing_daily_all = {
        k: _daily_r_from_dicts(v, start_dt, end_dt) for k, v in existing_trades.items()
    }
    existing_daily_oos = {k: v[oos_mask] for k, v in existing_daily_all.items()}

    for esym, smeta in symbols_report.items():
        if smeta.get("eligible_h4_backtest"):
            print(f"[Tahap 2] Running frozen H4 Rules A/B/E on {esym}...", flush=True)
            res, m_add = _run_energy_frozen_h4(
                esym,
                smeta,
                existing_daily_all,
                existing_daily_oos,
                start_dt,
                end_dt,
                oos_mask,
                trades_dir,
            )
            backtest_results.update(res)
            tested_M += m_add

    counts = {
        v: sum(
            1 for r in backtest_results.values() if r["gate5_verdict"]["verdict"] == v
        )
        for v in ("GO_STRONG", "GO", "CONDITIONAL", "NO_GO")
    }
    n_pass = counts["GO_STRONG"] + counts["GO"]

    report = {
        "meta": {
            "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mt5_online": mt5_online,
            "account": account_info,
            "holiday_note": "2026-12-24 holiday: spread stats use historical bar spread > 0 through 2026-12-23, not live tick spread.",
            "ssot_note": "All energy commission/swap/slippage carry NEEDS_MANUAL_VERIFY / ASSUMPTION_EXNESS_BASELINE.",
            "multiple_testing": {
                "total_tests_M": tested_M,
                "pass_GO_STRONG_plus_GO_k": n_pass,
                "pass_rate_k_over_M_pct": round((n_pass / tested_M * 100.0), 2)
                if tested_M
                else 0.0,
                "counts_by_verdict": counts,
            },
        },
        "local_scan": local_scan,
        "energy_discovered": energy_discovered,
        "jp225_discovered": jp_discovered,
        "jp225_history_audit": jp225_audit,
        "energy_symbols": symbols_report,
        "frozen_h4_backtests": backtest_results,
    }
    (OUT_DIR / "energy_jp225_probe_report.json").write_text(
        json.dumps(report, indent=2, allow_nan=False), encoding="utf-8"
    )

    lines = [
        "=== TAHAP 2: ENERGY PROBE & JP225 HISTORY AUDIT ===",
        f"MT5 online={mt5_online} server={account_info.get('server')}",
        f"Local energy files: {len(local_scan['energy'])} | Local JP225 files: {len(local_scan['jp225'])}",
        f"Discovered energy: {energy_discovered}",
        f"Discovered JP225 : {jp_discovered}",
        "",
        "JP225 Earliest Bars:",
    ]
    for k, v in jp225_audit.items():
        lines.append(
            f"  {k}: H4={v['h4_rows']} ({v['h4_first_raw']}..{v['h4_last_raw']}) | H1={v['h1_rows']} ({v['h1_first_raw']}..{v['h1_last_raw']})"
        )
    lines.append("")
    lines.append("Energy Specs & Screen:")
    for k, s in symbols_report.items():
        if not s.get("available"):
            lines.append(f"  {k}: UNAVAILABLE ({s.get('reason')})")
            continue
        h1 = s["timeframes"].get("h1", {})
        h4 = s["timeframes"].get("h4", {})
        h4c = h4.get("cost_to_atr", {})
        h1c = h1.get("cost_to_atr", {})
        lines.append(
            f"  {k:8s} cs={s['contract_size']} ts={s['tick_size']} tv={s['tick_value']} "
            f"mode={s['trade_calc_mode']} cur={s['currency_profit']} dev={s['order_calc_profit_parity'].get('deviation_pct')}% "
            f"swapL/S={s['swap_long']}/{s['swap_short']}(m={s['swap_mode']},3d={s['swap_rollover3days']}) "
            f"H1={h1.get('span_years', 0)}y(c0={h1c.get('cost_to_1_5atr_comm0_pct')}%) "
            f"H4={h4.get('span_years', 0)}y(c0={h4c.get('cost_to_1_5atr_comm0_pct')}%,c10={h4c.get('cost_to_1_5atr_comm10_pct')}%) "
            f"eligBT={s['eligible_h4_backtest']}"
        )
    lines.append("")
    lines.append(f"Frozen H4 Backtests (M={tested_M}, k={n_pass}, counts={counts}):")
    for k, r in backtest_results.items():
        g1 = r["gate1_oos_wfa"]
        is_s = g1["is_2020_2023"]
        oo_s = g1["oos_2024_2026"]
        g2 = r["gate2_plateau"]
        g3 = r["gate3_cost_stress"]["primary"]["combined_1_5x"]["oos"]
        g3_2 = r["gate3_cost_stress"]["primary"]["combined_2_0x"]["oos"]
        y25 = g1["by_year"].get("2025", {})
        lines.append(
            f"  [{r['gate5_verdict']['verdict']:11s}] {k:38s} | "
            f"IS n={is_s['n']:3d} mR={is_s['mean_net_r']:+.4f} PF={is_s['pf']} | "
            f"OOS n={oo_s['n']:3d} mR={oo_s['mean_net_r']:+.4f} PF={oo_s['pf']} DD={oo_s['max_dd_r']}R sw={oo_s['total_swap_r']:+.2f} | "
            f"2025={y25.get('mean_net_r', 0):+.3f} | pl={g2['positive_oos_frac'] * 100:.0f}%/mPF={g2['median_oos_pf']} | "
            f"1.5x={g3['mean_net_r']:+.4f} 2.0x={g3_2['mean_net_r']:+.4f} | "
            f"fails={r['gate5_verdict']['reasons_fail']} cav={r['gate5_verdict']['caveats']}"
        )
    txt = "\n".join(lines) + "\n"
    (OUT_DIR / "energy_jp225_summary.txt").write_text(txt, encoding="utf-8")
    print(txt, flush=True)


if __name__ == "__main__":
    main()
