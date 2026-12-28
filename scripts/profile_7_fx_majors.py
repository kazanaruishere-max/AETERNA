# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false, reportAttributeAccessIssue=false, reportCallIssue=false, reportOperatorIssue=false
"""Profiler & Deterministic Archetype Classifier for the 7 FX Majors (read-only).

Inspects data availability in ``data/historical/`` and Exness broker specs in
``instruments/*/adapter.yaml`` and ``config/cost_models.yaml`` for:
    EURUSDm, GBPUSDm, USDJPYm, USDCHFm, AUDUSDm, USDCADm, NZDUSDm

For every pair with available H1/H4 parquet data, computes:
  1. Cost Friction: median spread / ATR(14) on H1 and H4 (flags < 5% ATR).
  2. Swap / Carry Profile: strictly from repo specs (or ``NEEDS_MT5_PROBE``).
  3. Market Character: Hurst exponent, Variance Ratio (lag 2, 4, 8), OU half-life,
     and deterministic archetype classification.
  4. Portfolio Diversifier Score: daily return correlation vs XAUUSDm, USTECm, BTCUSDm.

For missing pairs/specs, emits exact MT5 probe/pull checklist. Writes
``data/fx_majors_profile.json``. ZERO hardcoded spread/swap guesses, nol dummy data.
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd
import yaml

from engine.analysis_engine.python.character_profiler import (
    _compute_hurst,
    _compute_ou_half_life,
    _compute_variance_ratio,
)
from engine.analysis_engine.python.indicators import calculate_atr

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "data" / "fx_majors_profile.json"
HIST_DIR = ROOT / "data" / "historical"

FX_MAJORS: tuple[str, ...] = (
    "EURUSDm",
    "GBPUSDm",
    "USDJPYm",
    "USDCHFm",
    "AUDUSDm",
    "USDCADm",
    "NZDUSDm",
)

# Preferred deep-history parquet candidates per symbol and timeframe (checked in order).
H1_CANDIDATES: dict[str, tuple[str, ...]] = {
    "EURUSDm": ("eurusdm_2016_2026_h1.parquet", "eurusdm_h1.parquet"),
    "GBPUSDm": ("gbpusdm_2016_2026_h1.parquet", "gbpusdm_h1.parquet"),
    "USDJPYm": ("usdjpym_2016_2026_h1.parquet", "usdjpym_h1.parquet"),
    "USDCHFm": ("usdchfm_2016_2026_h1.parquet", "usdchfm_h1.parquet"),
    "AUDUSDm": ("audusdm_2016_2026_h1.parquet", "audusdm_h1.parquet"),
    "USDCADm": ("usdcadm_2016_2026_h1.parquet", "usdcadm_h1.parquet"),
    "NZDUSDm": ("nzdusdm_2016_2026_h1.parquet", "nzdusdm_h1.parquet"),
}
H4_CANDIDATES: dict[str, tuple[str, ...]] = {
    "EURUSDm": ("eurusdm_2016_2026_h4.parquet", "eurusdm_h4.parquet"),
    "GBPUSDm": ("gbpusdm_2016_2026_h4.parquet", "gbpusdm_h4.parquet"),
    "USDJPYm": ("usdjpym_2016_2026_h4.parquet", "usdjpym_h4.parquet"),
    "USDCHFm": ("usdchfm_2016_2026_h4.parquet", "usdchfm_h4.parquet"),
    "AUDUSDm": ("audusdm_2016_2026_h4.parquet", "audusdm_h4.parquet"),
    "USDCADm": ("usdcadm_2016_2026_h4.parquet", "usdcadm_h4.parquet"),
    "NZDUSDm": ("nzdusdm_2016_2026_h4.parquet", "nzdusdm_h4.parquet"),
}
M15_SPREAD_FALLBACKS: dict[str, tuple[str, ...]] = {
    "EURUSDm": ("eurusdm_m15.parquet", "eurusdm_h1.parquet", "eurusdm_h4.parquet"),
    "USDJPYm": ("usdjpym_m15.parquet",),
}

ANCHOR_H4_PARQUETS: dict[str, str] = {
    "XAUUSDm": "xauusdm_2015_2026_h4.parquet",
    "USTECm": "ustecm_h4.parquet",
    "BTCUSDm": "btcusdt_binance_2017_2026_h4.parquet",
}

COST_FRICTION_THRESHOLD_PCT = 5.0


def _r4(val: float | None) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return round(float(val), 4)


def _find_first_file(base_dir: Path, names: tuple[str, ...]) -> Path | None:
    for name in names:
        p = base_dir / name
        if p.is_file():
            return p
    return None


def _load_yaml_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        return cast(dict[str, Any], raw)
    return None


def _daily_returns_from_h4(path: Path) -> pd.Series:
    df = pd.read_parquet(path)
    ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "ts"
    ts = pd.to_datetime(df[ts_col], utc=True)
    s = pd.Series(pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float), index=ts)
    s = s.sort_index().dropna()
    daily_close = s.groupby(s.index.date).last()
    return daily_close.pct_change().dropna()


def _extract_spec(
    symbol: str,
    root: Path,
    cost_doc: dict[str, Any] | None,
) -> dict[str, Any]:
    base_id = symbol[:-1].lower() if symbol.endswith("m") else symbol.lower()
    adapter_path = root / "instruments" / base_id / "adapter.yaml"
    adapter_doc = _load_yaml_dict(adapter_path)

    instruments_raw = cost_doc.get("instruments") if cost_doc else None
    ssot_entry: dict[str, Any] | None = None
    if isinstance(instruments_raw, dict) and symbol in instruments_raw:
        maybe = instruments_raw[symbol]
        if isinstance(maybe, dict):
            ssot_entry = cast(dict[str, Any], maybe)

    tick_size: float | None = None
    if adapter_doc and isinstance(adapter_doc.get("contract_spec"), dict):
        cs = cast(dict[str, Any], adapter_doc["contract_spec"])
        if cs.get("tick_size") is not None:
            tick_size = float(cs["tick_size"])
    if tick_size is None and ssot_entry and ssot_entry.get("tick_size") is not None:
        tick_size = float(ssot_entry["tick_size"])

    swap_status = "NEEDS_MT5_PROBE"
    swap_source: str | None = None
    swap_long_points: float | None = None
    swap_short_points: float | None = None
    swap_long_bps: float | None = None
    swap_short_bps: float | None = None
    swap_triple_day: int | None = None
    spread_bps_ssot: float | None = None

    if ssot_entry is not None:
        swap_source = str(ssot_entry.get("swap_source") or "")
        spread_bps_ssot = (
            float(ssot_entry["spread_bps"]) if ssot_entry.get("spread_bps") is not None else None
        )
        if swap_source and not swap_source.upper().startswith("UNVERIFIED"):
            swap_status = "VERIFIED_REPO_SSOT"
            swap_long_bps = float(ssot_entry["swap_long_bps_per_night"])
            swap_short_bps = float(ssot_entry["swap_short_bps_per_night"])
            swap_triple_day = int(ssot_entry["swap_triple_day"])
        else:
            swap_status = "NEEDS_MT5_PROBE"
            swap_long_bps = (
                float(ssot_entry["swap_long_bps_per_night"])
                if ssot_entry.get("swap_long_bps_per_night") is not None
                else None
            )
            swap_short_bps = (
                float(ssot_entry["swap_short_bps_per_night"])
                if ssot_entry.get("swap_short_bps_per_night") is not None
                else None
            )
            swap_triple_day = (
                int(ssot_entry["swap_triple_day"])
                if ssot_entry.get("swap_triple_day") is not None
                else None
            )

    if adapter_doc and isinstance(adapter_doc.get("cost_model_ref"), dict):
        cm = cast(dict[str, Any], adapter_doc["cost_model_ref"])
        if cm.get("swap_long_points") is not None:
            swap_long_points = float(cm["swap_long_points"])
        if cm.get("swap_short_points") is not None:
            swap_short_points = float(cm["swap_short_points"])
        if swap_status != "VERIFIED_REPO_SSOT" and swap_long_points is not None:
            swap_status = "VERIFIED_ADAPTER_YAML"
            swap_source = str(adapter_path.relative_to(root)).replace("\\", "/")

    return {
        "has_adapter_yaml": adapter_doc is not None,
        "adapter_path": str(adapter_path.relative_to(root)).replace("\\", "/") if adapter_doc else None,
        "has_cost_model_ssot": ssot_entry is not None,
        "tick_size": tick_size,
        "spread_bps_ssot": spread_bps_ssot,
        "swap_profile": {
            "status": swap_status,
            "source": swap_source,
            "swap_long_points": swap_long_points,
            "swap_short_points": swap_short_points,
            "swap_long_bps_per_night": swap_long_bps,
            "swap_short_bps_per_night": swap_short_bps,
            "swap_triple_day": swap_triple_day,
        },
    }


def _median_positive_spread_pts(path: Path) -> tuple[float | None, int]:
    df = pd.read_parquet(path)
    if "spread" not in df.columns:
        return None, 0
    sp = pd.to_numeric(df["spread"], errors="coerce").dropna()
    pos = sp[sp > 0.0]
    if len(pos) == 0:
        return None, 0
    return float(pos.median()), len(pos)


def _classify_archetype(
    *,
    hurst_h1: float,
    hurst_h4: float,
    vr2_h4: float,
    vr4_h1: float,
    vr4_h4: float,
    ou_hl_h1: float | None,
    ou_hl_h4: float | None,
    swap_profile: dict[str, Any],
) -> tuple[str, list[str]]:
    """Deterministic rule-based archetype classifier (no ML, no guesswork)."""
    reasons: list[str] = []
    avg_h = (hurst_h1 + hurst_h4) / 2.0
    swap_verified = str(swap_profile.get("status", "")).startswith("VERIFIED")
    swap_long = swap_profile.get("swap_long_bps_per_night")
    swap_short = swap_profile.get("swap_short_bps_per_night")
    has_asym_carry = (
        swap_verified
        and swap_long is not None
        and swap_short is not None
        and max(float(swap_long), float(swap_short)) > 0.0
        and abs(float(swap_long) - float(swap_short)) >= 0.5
    )

    if has_asym_carry and avg_h >= 0.50:
        reasons.append(f"verified_asym_carry_and_avg_hurst={avg_h:.3f}>=0.50")
        return "CARRY_SWING", reasons

    if (hurst_h4 >= 0.53 or avg_h >= 0.53) and (vr4_h4 >= 1.02 or vr2_h4 >= 1.02):
        reasons.append(f"avg_hurst={avg_h:.3f}>=0.53_with_vr_persist(vr2_h4={vr2_h4:.3f},vr4_h4={vr4_h4:.3f})")
        return "TREND_BREAKOUT", reasons

    if avg_h <= 0.47 and (vr4_h1 <= 0.98 or vr4_h4 <= 0.98) and (ou_hl_h1 is not None or ou_hl_h4 is not None):
        reasons.append(f"avg_hurst={avg_h:.3f}<=0.47_with_vr_rev(vr4_h1={vr4_h1:.3f},vr4_h4={vr4_h4:.3f})")
        return "MEAN_REVERSION", reasons

    if hurst_h4 >= 0.53 and vr4_h4 < 1.02:
        reasons.append(
            f"high_hurst_h4={hurst_h4:.3f}_but_flat_vr4={vr4_h4:.3f}_favors_session_or_selective_breakout"
        )
        return "SESSION_MOMENTUM", reasons

    reasons.append(f"mixed_character(avg_hurst={avg_h:.3f},vr4_h1={vr4_h1:.3f},vr4_h4={vr4_h4:.3f})")
    return "SESSION_MOMENTUM", reasons


def _profile_timeframe(
    path: Path,
    *,
    tick_size: float | None,
    spread_bps_ssot: float | None,
    fallback_spread_pts: float | None,
    fallback_spread_source: str | None,
) -> dict[str, Any]:
    df = pd.read_parquet(path)
    ts_col = "timestamp_utc" if "timestamp_utc" in df.columns else "ts"
    ts = pd.to_datetime(df[ts_col], utc=True)
    df = df.assign(_ts=ts).sort_values("_ts").drop_duplicates(subset=["_ts"]).reset_index(drop=True)

    closes = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
    highs = pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype=float)
    lows = pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype=float)
    atr14 = calculate_atr(pd.Series(highs), pd.Series(lows), pd.Series(closes), period=14)
    med_atr = float(atr14.dropna().median()) if atr14.notna().any() else 0.0
    med_close = float(np.nanmedian(closes))

    # Cost friction (prefer real positive spread in same parquet -> fallback real MT5 parquet -> SSOT bps)
    spread_px: float | None = None
    spread_source = "MISSING"
    spread_pts: float | None = None
    if "spread" in df.columns:
        sp = pd.to_numeric(df["spread"], errors="coerce").dropna()
        pos = sp[sp > 0.0]
        if len(pos) >= 100 and tick_size is not None:
            spread_pts = float(pos.median())
            spread_px = spread_pts * tick_size
            spread_source = f"PARQUET_POSITIVE_MEDIAN(n={len(pos)})"
    if spread_px is None and fallback_spread_pts is not None and tick_size is not None:
        spread_pts = fallback_spread_pts
        spread_px = fallback_spread_pts * tick_size
        spread_source = fallback_spread_source or "MT5_PARQUET_SPREAD"
    if spread_px is None and spread_bps_ssot is not None:
        spread_px = med_close * (spread_bps_ssot / 10_000.0)
        spread_source = "SSOT_COST_MODELS_BPS"

    cost_to_atr_pct = (spread_px / med_atr) * 100.0 if (spread_px is not None and med_atr > 0.0) else None
    cost_ssot_to_atr_pct = (
        ((med_close * (spread_bps_ssot / 10_000.0)) / med_atr) * 100.0
        if (spread_bps_ssot is not None and med_atr > 0.0)
        else None
    )

    log_ret = np.diff(np.log(np.maximum(closes, 1e-12)))
    log_ret = log_ret[np.isfinite(log_ret)]
    hurst = _compute_hurst(log_ret)
    vr2 = _compute_variance_ratio(log_ret, q=2)
    vr4 = _compute_variance_ratio(log_ret, q=4)
    vr8 = _compute_variance_ratio(log_ret, q=8)
    ou_hl = _compute_ou_half_life(closes)

    # Session median range (UTC)
    df_rng = pd.DataFrame({"hour": df["_ts"].dt.hour, "range": highs - lows})
    sess_rng = {
        "asia_00_06": _r4(float(df_rng[(df_rng["hour"] >= 0) & (df_rng["hour"] < 7)]["range"].median())),
        "london_07_12": _r4(float(df_rng[(df_rng["hour"] >= 7) & (df_rng["hour"] < 13)]["range"].median())),
        "ny_13_20": _r4(float(df_rng[(df_rng["hour"] >= 13) & (df_rng["hour"] < 21)]["range"].median())),
    }

    return {
        "parquet": path.name,
        "bars": len(df),
        "start_utc": df["_ts"].iloc[0].strftime("%Y-%m-%d"),
        "end_utc": df["_ts"].iloc[-1].strftime("%Y-%m-%d"),
        "median_close": _r4(med_close),
        "median_atr14_px": round(med_atr, 6),
        "cost_friction": {
            "median_spread_pts": round(spread_pts, 2) if spread_pts is not None else None,
            "median_spread_px": round(spread_px, 6) if spread_px is not None else None,
            "spread_source": spread_source,
            "cost_to_atr_pct": round(cost_to_atr_pct, 2) if cost_to_atr_pct is not None else None,
            "ssot_bps_cost_to_atr_pct": round(cost_ssot_to_atr_pct, 2) if cost_ssot_to_atr_pct is not None else None,
            "under_5pct_atr": (cost_to_atr_pct < COST_FRICTION_THRESHOLD_PCT) if cost_to_atr_pct is not None else None,
        },
        "market_character": {
            "hurst_exponent": round(hurst, 4),
            "variance_ratio_lag2": round(vr2, 4),
            "variance_ratio_lag4": round(vr4, 4),
            "variance_ratio_lag8": round(vr8, 4),
            "ou_half_life_bars": round(ou_hl, 2) if math.isfinite(ou_hl) else None,
            "ou_detrend_window_bars": 96,
        },
        "session_median_range_px": sess_rng,
    }


def _diversifier_score(
    fx_h4_path: Path,
    anchors: dict[str, pd.Series],
) -> dict[str, Any]:
    fx_ret = _daily_returns_from_h4(fx_h4_path)
    corrs: dict[str, Any] = {}
    abs_vals: list[float] = []
    for name, a_ret in anchors.items():
        aligned = pd.concat([fx_ret.rename("fx"), a_ret.rename("anchor")], axis=1).dropna()
        if len(aligned) >= 60:
            r = float(aligned["fx"].corr(aligned["anchor"]))
            corrs[name] = {
                "corr": round(r, 4),
                "n_days": len(aligned),
                "window": f"{aligned.index.min()}..{aligned.index.max()}",
            }
            abs_vals.append(abs(r))
        else:
            corrs[name] = {"corr": None, "n_days": len(aligned), "window": None}
    mean_abs_corr = float(np.mean(abs_vals)) if abs_vals else None
    max_abs_corr = float(np.max(abs_vals)) if abs_vals else None
    # Higher score = better diversifier (1.0 = zero correlation across anchors)
    div_score = round(max(0.0, 1.0 - mean_abs_corr), 4) if mean_abs_corr is not None else None
    return {
        "correlations_vs_anchors": corrs,
        "mean_abs_corr": round(mean_abs_corr, 4) if mean_abs_corr is not None else None,
        "max_abs_corr": round(max_abs_corr, 4) if max_abs_corr is not None else None,
        "diversifier_score_0_to_1": div_score,
        "all_below_0_35": (max_abs_corr < 0.35) if max_abs_corr is not None else None,
    }


def run_fx_profiler(root: Path) -> dict[str, Any]:
    hist_dir = root / "data" / "historical"
    cost_doc = _load_yaml_dict(root / "config" / "cost_models.yaml")

    anchors: dict[str, pd.Series] = {}
    for aname, fname in ANCHOR_H4_PARQUETS.items():
        p = hist_dir / fname
        if p.is_file():
            anchors[aname] = _daily_returns_from_h4(p)

    pairs_out: dict[str, Any] = {}
    mt5_pull_checklist: list[dict[str, Any]] = []

    for sym in FX_MAJORS:
        h1_path = _find_first_file(hist_dir, H1_CANDIDATES[sym])
        h4_path = _find_first_file(hist_dir, H4_CANDIDATES[sym])
        spec = _extract_spec(sym, root, cost_doc)

        missing_items: list[str] = []
        if h1_path is None:
            missing_items.append("H1_PARQUET")
        if h4_path is None:
            missing_items.append("H4_PARQUET")
        if not spec["has_adapter_yaml"]:
            missing_items.append("ADAPTER_YAML")
        if not spec["has_cost_model_ssot"]:
            missing_items.append("COST_MODEL_SSOT")
        if spec["swap_profile"]["status"] == "NEEDS_MT5_PROBE":
            missing_items.append("SWAP_MT5_PROBE")

        if h1_path is None or h4_path is None:
            pairs_out[sym] = {
                "status": "DATA_MISSING_NEEDS_MT5_PULL",
                "spec": spec,
                "missing": missing_items,
                "h1": None,
                "h4": None,
                "archetype": "UNCLASSIFIED_NO_DATA",
                "archetype_reasons": ["missing_h1_or_h4_parquet"],
                "diversifier": None,
            }
            mt5_pull_checklist.append({"symbol": sym, "missing": missing_items})
            continue

        # Optional real spread fallback from MT5 parquet (for HistData-sourced H1/H4 without spread)
        fb_pts: float | None = None
        fb_src: str | None = None
        for fb_name in M15_SPREAD_FALLBACKS.get(sym, ()):
            fb_p = hist_dir / fb_name
            if fb_p.is_file():
                pts, n_pos = _median_positive_spread_pts(fb_p)
                if pts is not None and n_pos >= 100:
                    fb_pts = pts
                    fb_src = f"FALLBACK_MT5_{fb_name}(n={n_pos})"
                    break

        h1_prof = _profile_timeframe(
            h1_path,
            tick_size=spec["tick_size"],
            spread_bps_ssot=spec["spread_bps_ssot"],
            fallback_spread_pts=fb_pts,
            fallback_spread_source=fb_src,
        )
        h4_prof = _profile_timeframe(
            h4_path,
            tick_size=spec["tick_size"],
            spread_bps_ssot=spec["spread_bps_ssot"],
            fallback_spread_pts=fb_pts,
            fallback_spread_source=fb_src,
        )
        archetype, arch_reasons = _classify_archetype(
            hurst_h1=h1_prof["market_character"]["hurst_exponent"],
            hurst_h4=h4_prof["market_character"]["hurst_exponent"],
            vr2_h4=h4_prof["market_character"]["variance_ratio_lag2"],
            vr4_h1=h1_prof["market_character"]["variance_ratio_lag4"],
            vr4_h4=h4_prof["market_character"]["variance_ratio_lag4"],
            ou_hl_h1=h1_prof["market_character"]["ou_half_life_bars"],
            ou_hl_h4=h4_prof["market_character"]["ou_half_life_bars"],
            swap_profile=spec["swap_profile"],
        )
        div = _diversifier_score(h4_path, anchors)

        if missing_items:
            mt5_pull_checklist.append({"symbol": sym, "missing": missing_items})

        pairs_out[sym] = {
            "status": "PROFILED" if not missing_items else "PROFILED_PARTIAL_SPEC",
            "spec": spec,
            "missing": missing_items,
            "h1": h1_prof,
            "h4": h4_prof,
            "archetype": archetype,
            "archetype_reasons": arch_reasons,
            "diversifier": div,
        }

    return {
        "meta": {
            "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generator": "scripts/profile_7_fx_majors.py",
            "cost_friction_threshold_pct": COST_FRICTION_THRESHOLD_PCT,
            "anchors_loaded": {k: ANCHOR_H4_PARQUETS[k] for k in anchors},
            "classification_rules": {
                "CARRY_SWING": "verified asymmetric swap carry + avg Hurst(H1,H4) >= 0.50",
                "TREND_BREAKOUT": "avg Hurst or H4 Hurst >= 0.53 with VR(2) or VR(4) >= 1.02",
                "MEAN_REVERSION": "avg Hurst <= 0.47 with VR(4) <= 0.98 and finite OU half-life",
                "SESSION_MOMENTUM": "otherwise (mixed persistence / high Hurst with flat VR)",
            },
        },
        "pairs": pairs_out,
        "mt5_probe_and_pull_checklist": mt5_pull_checklist,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Profile and classify 7 FX Majors.")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)

    report = run_fx_profiler(args.root.resolve())
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")

    for sym, pdata in report["pairs"].items():
        st = pdata["status"]
        if pdata["h4"] is None:
            print(f"{sym:8s} | {st:28s} | missing={pdata['missing']}")
            continue
        c1 = pdata["h1"]["cost_friction"]["cost_to_atr_pct"]
        c4 = pdata["h4"]["cost_friction"]["cost_to_atr_pct"]
        mc1 = pdata["h1"]["market_character"]
        mc4 = pdata["h4"]["market_character"]
        sw = pdata["spec"]["swap_profile"]["status"]
        dv = pdata["diversifier"]
        corr_str = ", ".join(
            f"{k}={v['corr']}" for k, v in dv["correlations_vs_anchors"].items()
        )
        print(
            f"{sym:8s} | {pdata['archetype']:16s} | H1 cost/ATR={c1}% H={mc1['hurst_exponent']} VR(2/4/8)={mc1['variance_ratio_lag2']}/{mc1['variance_ratio_lag4']}/{mc1['variance_ratio_lag8']} OU={mc1['ou_half_life_bars']} | "
            f"H4 cost/ATR={c4}% H={mc4['hurst_exponent']} VR(2/4/8)={mc4['variance_ratio_lag2']}/{mc4['variance_ratio_lag4']}/{mc4['variance_ratio_lag8']} OU={mc4['ou_half_life_bars']} | "
            f"swap={sw} | div={dv['diversifier_score_0_to_1']} ({corr_str}) | missing={pdata['missing']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
