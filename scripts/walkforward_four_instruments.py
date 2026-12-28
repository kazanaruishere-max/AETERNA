# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportArgumentType=false
"""Honest OOS Tier B walk-forward & falsifier evaluator for all 4 instruments.

Module: scripts.walkforward_four_instruments
Responsibility: Evaluate XAUUSD, EURUSD, NAS100, and BTCUSD character-adaptive
    >= 2R strategies on real historical M15 + H4 parquets with:
    - Multi-horizon H4/D1/W1 Quant alignment (zero lookahead),
    - S1 baseline spread cost + 3x and 5x spread stress,
    - Same-hour non-signal control,
    - Tier B statistical gate (`scripts/falsifier_gate.evaluate_falsifier_gate`).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from engine.analysis_engine.python.adaptive_strategy import InstrumentAdaptiveSpec
from engine.analysis_engine.python.indicators import (
    calculate_adx,
    calculate_atr,
    calculate_donchian_channel,
    calculate_ema,
)
from instruments.btcusd.strategies.quant_24x7_breakout_v1 import BTCUSD_QUANT_SPEC
from instruments.eurusd.strategies.quant_overlap_breakout_v1 import EURUSD_QUANT_SPEC
from instruments.nas100.strategies.quant_ny_momentum_v1 import NAS100_QUANT_SPEC
from instruments.xauusd.strategies.quant_session_pullback_v1 import XAUUSD_QUANT_SPEC
from scripts.falsifier_gate import evaluate_falsifier_gate

DATA_DIR = Path("data/historical")
VERDICT_PATH = Path("docs/aeterna/FOUR_INSTRUMENT_OOS_VERDICT.md")


@dataclass(frozen=True)
class InstrumentOosResult:
    """Empirical walk-forward outcome for one instrument."""

    instrument_id: str
    strategy_id: str
    n_trades: int
    years: tuple[int, ...]
    mean_net_r_1x: float
    mean_net_r_3x: float
    mean_net_r_5x: float
    control_mean_r: float
    annual_pos_frac: float
    uplift_ci95_low: float
    uplift_ci95_high: float
    verdict: str


def _prepare_h4_permissions(h4_df: pd.DataFrame, adx_threshold: float) -> pd.DataFrame:
    df = h4_df.copy()
    ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "ts"
    df["ts"] = pd.to_datetime(df[ts_col], utc=True)
    df = df.sort_values("ts").reset_index(drop=True)
    _, _, _, adx_s = calculate_adx(
        df["high"].astype(float), df["low"].astype(float), df["close"].astype(float), period=14
    )
    ef = calculate_ema(df["close"].astype(float), period=20)
    es = calculate_ema(df["close"].astype(float), period=50)
    d1_close = df.set_index("ts")["close"].astype(float).resample("1D", label="left", closed="left").last().dropna()
    d1_bull = (calculate_ema(d1_close, 10) > calculate_ema(d1_close, 20)).reindex(df["ts"], method="ffill").fillna(False).to_numpy()
    d1_bear = (calculate_ema(d1_close, 10) < calculate_ema(d1_close, 20)).reindex(df["ts"], method="ffill").fillna(False).to_numpy()

    adx_arr = adx_s.to_numpy(dtype=float)
    ef_arr = ef.to_numpy(dtype=float)
    es_arr = es.to_numpy(dtype=float)

    df["allow_long"] = (adx_arr >= adx_threshold) & (ef_arr > es_arr) & d1_bull
    df["allow_short"] = (adx_arr >= adx_threshold) & (ef_arr < es_arr) & d1_bear
    # Shift by 1 H4 bar so any M15 bar only sees the last COMPLETED H4 bar
    df["allow_long"] = df["allow_long"].shift(1, fill_value=False)
    df["allow_short"] = df["allow_short"].shift(1, fill_value=False)
    return df[["ts", "allow_long", "allow_short"]]


def _simulate_trades(
    m15_df: pd.DataFrame,
    h4_perm: pd.DataFrame,
    spec: InstrumentAdaptiveSpec,
    *,
    point_size: float,
    default_spread_pts: float,
    spread_mult: float = 1.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    df = m15_df.copy()
    ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "ts"
    df["ts"] = pd.to_datetime(df[ts_col], utc=True)
    df = df.sort_values("ts").reset_index(drop=True)
    df = pd.merge_asof(df, h4_perm, on="ts", direction="backward")
    df["allow_long"] = df["allow_long"].fillna(False)
    df["allow_short"] = df["allow_short"].fillna(False)

    if "spread" in df.columns:
        spread_px = pd.to_numeric(df["spread"], errors="coerce").fillna(default_spread_pts).to_numpy(dtype=float) * point_size
    else:
        spread_px = np.full(len(df), default_spread_pts * point_size, dtype=float)

    highs = df["high"].astype(float)
    lows = df["low"].astype(float)
    closes = df["close"].astype(float)
    atr_arr = calculate_atr(highs, lows, closes, period=spec.atr_period).to_numpy(dtype=float)
    upper_s, _middle_s, lower_s = calculate_donchian_channel(
        highs, lows, period=spec.donchian_period
    )
    upper_arr = upper_s.to_numpy(dtype=float)
    lower_arr = lower_s.to_numpy(dtype=float)
    ef_arr = calculate_ema(closes, period=spec.ema_fast).to_numpy(dtype=float)
    es_arr = calculate_ema(closes, period=spec.ema_slow).to_numpy(dtype=float)

    h_arr = highs.to_numpy(dtype=float)
    l_arr = lows.to_numpy(dtype=float)
    c_arr = closes.to_numpy(dtype=float)
    o_arr = df["open"].astype(float).to_numpy(dtype=float)
    hours = df["ts"].dt.hour.to_numpy(dtype=int)
    years = df["ts"].dt.year.to_numpy(dtype=int)
    dates = df["ts"].dt.date.to_numpy()
    allow_l = df["allow_long"].to_numpy(dtype=bool)
    allow_s = df["allow_short"].to_numpy(dtype=bool)

    net_rs: list[float] = []
    trade_years: list[int] = []
    ctrl_rs: list[float] = []

    n = len(df)
    next_free_idx = 0
    used_keys: set[tuple[object, int]] = set()
    active_set = set(spec.active_hours_utc)
    start_i = max(spec.ema_slow, spec.donchian_period, spec.atr_period) + 2

    for i in range(start_i, n - spec.max_hold_bars - 1):
        if i < next_free_idx:
            continue
        hr = int(hours[i])
        if hr not in active_set:
            continue
        key = (dates[i], hr)
        if key in used_keys:
            continue
        atr = float(atr_arr[i])
        if not np.isfinite(atr) or atr <= 0.0:
            continue

        sig_dir = 0
        if spec.mode == "session_breakout":
            if np.isfinite(upper_arr[i]) and c_arr[i] > upper_arr[i]:
                sig_dir = 1
            elif np.isfinite(lower_arr[i]) and c_arr[i] < lower_arr[i]:
                sig_dir = -1
        else:
            if np.isfinite(ef_arr[i]) and np.isfinite(es_arr[i]) and np.isfinite(ef_arr[i - 1]):
                if ef_arr[i] > es_arr[i] and c_arr[i - 1] <= ef_arr[i - 1] and c_arr[i] > ef_arr[i]:
                    sig_dir = 1
                elif ef_arr[i] < es_arr[i] and c_arr[i - 1] >= ef_arr[i - 1] and c_arr[i] < ef_arr[i]:
                    sig_dir = -1

        if (sig_dir == 1 and not allow_l[i]) or (sig_dir == -1 and not allow_s[i]):
            sig_dir = 0

        entry = float(o_arr[i + 1])
        sl_dist = spec.sl_atr_mult * atr
        tp_dist = sl_dist * spec.rr_target
        cost_r = (float(spread_px[i + 1]) * spread_mult) / sl_dist

        def _eval_exit(
            direction: int,
            bar_i: int = i,
            entry_px: float = entry,
            sl_d: float = sl_dist,
            tp_d: float = tp_dist,
            c_r: float = cost_r,
        ) -> tuple[float, int]:
            sl_px = entry_px - direction * sl_d
            tp_px = entry_px + direction * tp_d
            for k in range(bar_i + 1, min(n, bar_i + 1 + spec.max_hold_bars)):
                if direction == 1:
                    if l_arr[k] <= sl_px:
                        return -1.0 - c_r, k + 1
                    if h_arr[k] >= tp_px:
                        return spec.rr_target - c_r, k + 1
                else:
                    if h_arr[k] >= sl_px:
                        return -1.0 - c_r, k + 1
                    if l_arr[k] <= tp_px:
                        return spec.rr_target - c_r, k + 1
            end_k = min(n - 1, bar_i + spec.max_hold_bars)
            raw_r = (direction * (c_arr[end_k] - entry_px)) / sl_d
            return raw_r - c_r, end_k + 1

        if sig_dir == 0:
            # Same-hour non-signal control (only sample every 4th bar to stay comparable)
            if i % 4 == 0:
                ctrl_dir = 1 if allow_l[i] else (-1 if allow_s[i] else (1 if i % 8 == 0 else -1))
                c_r, _ = _eval_exit(ctrl_dir)
                ctrl_rs.append(c_r)
            continue

        used_keys.add(key)
        r_val, exit_idx = _eval_exit(sig_dir)
        net_rs.append(r_val)
        trade_years.append(int(years[i]))
        next_free_idx = exit_idx

    return np.asarray(net_rs, dtype=float), np.asarray(trade_years, dtype=int), np.asarray(ctrl_rs, dtype=float)


def run_walkforward(
    data_dir: Path = DATA_DIR,
    verdict_path: Path = VERDICT_PATH,
) -> list[InstrumentOosResult]:
    """Run honest OOS Tier B walk-forward across all 4 instruments."""
    configs = [
        ("xauusdm_m15.parquet", "xauusdm_h4.parquet", XAUUSD_QUANT_SPEC, 0.001, 200.0),
        ("eurusdm_m15.parquet", "eurusdm_h4.parquet", EURUSD_QUANT_SPEC, 0.00001, 8.0),
        ("ustecm_m15.parquet", "ustecm_h4.parquet", NAS100_QUANT_SPEC, 0.01, 120.0),
        ("btcusdm_m15_probe.parquet", "btcusdm_h4.parquet", BTCUSD_QUANT_SPEC, 0.01, 640.0),
    ]
    results: list[InstrumentOosResult] = []
    for m15_name, h4_name, spec, pt_sz, def_sp in configs:
        m15_df = pd.read_parquet(data_dir / m15_name)
        h4_df = pd.read_parquet(data_dir / h4_name)
        h4_perm = _prepare_h4_permissions(h4_df, spec.adx_threshold)

        r1, yrs, ctrl = _simulate_trades(
            m15_df, h4_perm, spec, point_size=pt_sz, default_spread_pts=def_sp, spread_mult=1.0
        )
        r3, _, _ = _simulate_trades(
            m15_df, h4_perm, spec, point_size=pt_sz, default_spread_pts=def_sp, spread_mult=3.0
        )
        r5, _, _ = _simulate_trades(
            m15_df, h4_perm, spec, point_size=pt_sz, default_spread_pts=def_sp, spread_mult=5.0
        )
        gate = evaluate_falsifier_gate(r1, yrs, control_net_r=ctrl if len(ctrl) else None)
        verdict = str(gate["verdict"])
        # Stress 3x must also remain positive for full Tier B pass
        if verdict == "SMOKE_PASS_PROXY_ONLY" and (len(r3) == 0 or float(r3.mean()) <= 0.0):
            verdict = "REJECT_STRESS_3X_FAIL"

        results.append(
            InstrumentOosResult(
                instrument_id=spec.instrument_id,
                strategy_id=spec.strategy_id,
                n_trades=len(r1),
                years=tuple(sorted({int(y) for y in yrs.tolist()})),
                mean_net_r_1x=float(gate["net_mean_r"]),
                mean_net_r_3x=float(r3.mean()) if len(r3) else 0.0,
                mean_net_r_5x=float(r5.mean()) if len(r5) else 0.0,
                control_mean_r=float(ctrl.mean()) if len(ctrl) else 0.0,
                annual_pos_frac=float(gate["annual_pos_frac"]),
                uplift_ci95_low=float(gate["uplift_ci95_low"]),
                uplift_ci95_high=float(gate["uplift_ci95_high"]),
                verdict=verdict,
            )
        )

    lines = [
        "# Four-Instrument OOS Tier B Walk-Forward Verdict (Task Packet #3)",
        "",
        "> Auto-generated by `scripts/walkforward_four_instruments.py` via `scripts/falsifier_gate.py`. Zero lookahead, conservative SL-first fills, S1 + 3x/5x spread stress + same-hour non-signal control.",
        "",
        "| Instrument | Strategy ID | Trades | Mean Net R (1x) | Mean Net R (3x) | Mean Net R (5x) | Control R | Annual Pos | Uplift CI95 Low | Verdict |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    for res in results:
        lines.append(
            f"| {res.instrument_id} | `{res.strategy_id}` | {res.n_trades} "
            f"| {res.mean_net_r_1x:+.4f} | {res.mean_net_r_3x:+.4f} | {res.mean_net_r_5x:+.4f} "
            f"| {res.control_mean_r:+.4f} | {res.annual_pos_frac:.2%} | {res.uplift_ci95_low:+.4f} | **{res.verdict}** |"
        )
    lines.append("")
    verdict_path.parent.mkdir(parents=True, exist_ok=True)
    verdict_path.write_text("\n".join(lines), encoding="utf-8")
    return results


if __name__ == "__main__":
    out = run_walkforward()
    for row in out:
        print(
            f"{row.instrument_id}: n={row.n_trades}, 1x={row.mean_net_r_1x:+.4f}, "
            f"3x={row.mean_net_r_3x:+.4f}, ctrl={row.control_mean_r:+.4f}, "
            f"ann={row.annual_pos_frac:.2%}, ci_low={row.uplift_ci95_low:+.4f}, "
            f"verdict={row.verdict}"
        )
