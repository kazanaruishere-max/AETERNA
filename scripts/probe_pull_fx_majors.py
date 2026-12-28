# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportArgumentType=false, reportPrivateUsage=false
"""Read-only MT5 Exness probe & historical pull for FX Majors (ZERO-HARDCODE, no orders).

Scope:
  - USDJPYm: probe actual MT5 symbol_info, tick spread (median/p90), and swap profile;
    write ``instruments/usdjpy/adapter.yaml`` and update ``config/cost_models.yaml``.
  - GBPUSDm, USDCHFm, AUDUSDm, USDCADm, NZDUSDm: probe specs, write
    ``instruments/<pair>/adapter.yaml``, update ``config/cost_models.yaml``, and pull
    chunked H1/H4 UTC OHLCV history (2016..now, max available) into ``data/historical/``.

Strictly read-only MT5 calls: initialize, shutdown, symbol_info, symbol_select,
symbol_info_tick, copy_ticks_from, copy_rates_range, last_error.
NEVER calls order_send, order_check, or PositionModify.
"""

from __future__ import annotations

import argparse
import importlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd
import yaml

from engine.shared.cost_model import load_cost_model

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HIST_DIR = ROOT / "data" / "historical"
DEFAULT_COST_YAML = ROOT / "config" / "cost_models.yaml"
DEFAULT_REPORT = ROOT / "data" / "fx_majors_mt5_probe_report.json"

SPEC_ONLY_SYMBOLS: tuple[str, ...] = ("USDJPYm",)
PULL_SYMBOLS: tuple[str, ...] = ("GBPUSDm", "USDCHFm", "AUDUSDm", "USDCADm", "NZDUSDm")
ALL_TARGET_SYMBOLS: tuple[str, ...] = SPEC_ONLY_SYMBOLS + PULL_SYMBOLS

DEFAULT_START_YEAR = 2016
TICK_LOOKBACK_HOURS = 72
MAX_TICKS_SAMPLE = 10_000
MT5_SWAP_MODE_DISABLED = 0
MT5_SWAP_MODE_POINTS = 1
MT5_SWAP_MODE_INTEREST_CURRENT = 5
MT5_SWAP_MODE_INTEREST_OPEN = 6


def _symbol_stem(symbol: str) -> str:
    return symbol.strip().lower()


def _base_id(symbol: str) -> str:
    s = symbol.strip().upper()
    return s[:-1] if s.endswith("M") and len(s) == 7 else s


def _compute_proportional_swap_bps(
    *,
    swap_raw: float,
    swap_mode: int,
    point: float,
    ref_price: float,
) -> tuple[float | None, str]:
    """Convert MT5 swap specification to dimensionless bps/night at ``ref_price``.

    Avoids any hardcoded USD/pip shortcut for non-USD quote pairs (JPY, CHF, CAD).
    """
    if ref_price <= 0.0:
        return None, "INVALID_REF_PRICE"
    if swap_mode == MT5_SWAP_MODE_DISABLED:
        return 0.0, "MT5_SWAP_DISABLED"
    if swap_mode == MT5_SWAP_MODE_POINTS:
        if point <= 0.0:
            return None, "INVALID_POINT"
        px_per_night = swap_raw * point
        return round((px_per_night / ref_price) * 10_000.0, 4), "MT5_POINTS_PROPORTIONAL_BPS"
    if swap_mode in (MT5_SWAP_MODE_INTEREST_CURRENT, MT5_SWAP_MODE_INTEREST_OPEN):
        # Annualized percentage rate -> daily bps (360-day broker convention)
        return round((swap_raw / 360.0) * 100.0, 4), f"MT5_INTEREST_MODE_{swap_mode}_360D"
    return None, f"UNVERIFIED_SWAP_MODE_{swap_mode}"


def _probe_tick_spreads(
    mt5: Any,
    symbol: str,
    point: float,
    *,
    now_utc: datetime,
    lookback_hours: int = TICK_LOOKBACK_HOURS,
    max_ticks: int = MAX_TICKS_SAMPLE,
) -> dict[str, Any]:
    """Sample actual bid/ask spread from read-only MT5 ticks (fallback: latest quote)."""
    start_dt = now_utc - timedelta(hours=lookback_hours)
    ticks: Any = mt5.copy_ticks_from(symbol, start_dt, max_ticks, getattr(mt5, "COPY_TICKS_INFO", 1))
    spreads_pts: list[float] = []
    source = "MT5_COPY_TICKS_FROM"
    if ticks is not None and len(ticks) > 0:
        for row in ticks:
            bid = float(row["bid"]) if isinstance(row, dict) or hasattr(row, "dtype") else float(row[1])
            ask = float(row["ask"]) if isinstance(row, dict) or hasattr(row, "dtype") else float(row[2])
            if bid > 0.0 and ask >= bid and point > 0.0:
                spreads_pts.append((ask - bid) / point)
    if not spreads_pts:
        tick = mt5.symbol_info_tick(symbol)
        if tick is not None and float(tick.bid) > 0.0 and float(tick.ask) >= float(tick.bid) and point > 0.0:
            spreads_pts.append((float(tick.ask) - float(tick.bid)) / point)
            source = "MT5_SYMBOL_INFO_TICK_SNAPSHOT"
    if not spreads_pts:
        return {
            "source": "NO_TICKS_AVAILABLE",
            "n_samples": 0,
            "median_pts": None,
            "p90_pts": None,
            "max_pts": None,
        }
    arr = np.asarray(spreads_pts, dtype=float)
    return {
        "source": source,
        "n_samples": int(arr.size),
        "median_pts": round(float(np.median(arr)), 2),
        "p90_pts": round(float(np.percentile(arr, 90)), 2),
        "max_pts": round(float(np.max(arr)), 2),
    }


def _probe_symbol_spec(mt5: Any, symbol: str, *, now_utc: datetime) -> dict[str, Any]:
    """Read exact MT5 contract, spread, and swap specifications (read-only)."""
    info = mt5.symbol_info(symbol)
    if info is None:
        return {"symbol": symbol, "available": False, "error": f"symbol_info returned None: {mt5.last_error()}"}
    if not mt5.symbol_select(symbol, True):
        return {"symbol": symbol, "available": False, "error": f"symbol_select failed: {mt5.last_error()}"}
    # Re-fetch after select so tick/spread/swap fields are populated
    info = mt5.symbol_info(symbol)
    if info is None:
        return {"symbol": symbol, "available": False, "error": "symbol_info None after select"}

    tick = mt5.symbol_info_tick(symbol)
    ref_bid = float(tick.bid) if tick is not None and float(tick.bid) > 0.0 else float(getattr(info, "bid", 0.0))
    ref_ask = float(tick.ask) if tick is not None and float(tick.ask) > 0.0 else float(getattr(info, "ask", 0.0))
    point = float(info.point)
    spread_info = _probe_tick_spreads(mt5, symbol, point, now_utc=now_utc)
    if spread_info["median_pts"] is None and getattr(info, "spread", None) is not None:
        sp_int = float(info.spread)
        if sp_int > 0.0:
            spread_info = {
                "source": "MT5_SYMBOL_INFO_SPREAD",
                "n_samples": 1,
                "median_pts": round(sp_int, 2),
                "p90_pts": round(sp_int, 2),
                "max_pts": round(sp_int, 2),
            }

    swap_mode = int(getattr(info, "swap_mode", -1))
    swap_long = float(info.swap_long)
    swap_short = float(info.swap_short)
    swap_long_bps, swap_long_src = _compute_proportional_swap_bps(
        swap_raw=swap_long, swap_mode=swap_mode, point=point, ref_price=ref_bid
    )
    swap_short_bps, _ = _compute_proportional_swap_bps(
        swap_raw=swap_short, swap_mode=swap_mode, point=point, ref_price=ref_bid
    )

    med_pts = spread_info["median_pts"]
    spread_bps = (
        round(((float(med_pts) * point) / ref_bid) * 10_000.0, 4)
        if (med_pts is not None and ref_bid > 0.0 and point > 0.0)
        else None
    )

    return {
        "symbol": symbol,
        "instrument_id": _base_id(symbol),
        "available": True,
        "visible": bool(getattr(info, "visible", True)),
        "trade_mode": int(getattr(info, "trade_mode", -1)),
        "digits": int(info.digits),
        "point": point,
        "tick_size": float(info.trade_tick_size),
        "tick_value": float(info.trade_tick_value),
        "contract_size": float(info.trade_contract_size),
        "volume_min": float(info.volume_min),
        "volume_step": float(info.volume_step),
        "volume_max": float(info.volume_max),
        "trade_stops_level": int(getattr(info, "trade_stops_level", 0)),
        "currency_base": str(getattr(info, "currency_base", "")),
        "currency_profit": str(getattr(info, "currency_profit", "")),
        "currency_margin": str(getattr(info, "currency_margin", "")),
        "spread_float": bool(getattr(info, "spread_float", True)),
        "ref_bid": ref_bid,
        "ref_ask": ref_ask,
        "spread": spread_info,
        "spread_bps": spread_bps,
        "swap_mode": swap_mode,
        "swap_long": swap_long,
        "swap_short": swap_short,
        "swap_rollover3days": int(info.swap_rollover3days),
        "swap_long_bps_per_night": swap_long_bps,
        "swap_short_bps_per_night": swap_short_bps,
        "swap_bps_method": swap_long_src,
        "probed_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _rates_to_dataframe(rates: Any) -> pd.DataFrame:
    df = pd.DataFrame(rates)
    required = {"time", "open", "high", "low", "close", "tick_volume"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"MT5 rates missing required columns: {sorted(missing)}")
    df["timestamp_utc"] = pd.to_datetime(df["time"], unit="s", utc=True).dt.strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    cols = ["timestamp_utc", "open", "high", "low", "close", "tick_volume"]
    for opt in ("spread", "real_volume"):
        if opt in df.columns:
            cols.append(opt)
    return cast(pd.DataFrame, df[cols])


def _pull_chunked_history(
    mt5: Any,
    symbol: str,
    timeframe: str,
    *,
    start_year: int,
    now_utc: datetime,
    out_path: Path,
) -> dict[str, Any]:
    """Pull H1/H4 rates year-by-year from ``start_year`` to ``now_utc`` and save parquet."""
    mt5_tf = getattr(mt5, f"TIMEFRAME_{timeframe}", None)
    if mt5_tf is None:
        raise ValueError(f"Unsupported MT5 timeframe: {timeframe}")

    frames: list[pd.DataFrame] = []
    chunks_ok = 0
    chunks_empty: list[int] = []
    for yr in range(start_year, now_utc.year + 1):
        c_start = datetime(yr, 1, 1, 0, 0, 0, tzinfo=UTC)
        c_end = min(datetime(yr + 1, 1, 1, 0, 0, 0, tzinfo=UTC), now_utc)
        if c_start >= c_end:
            continue
        rates = mt5.copy_rates_range(symbol, mt5_tf, c_start, c_end)
        if rates is None or len(rates) == 0:
            chunks_empty.append(yr)
            continue
        frames.append(_rates_to_dataframe(rates))
        chunks_ok += 1

    if not frames:
        return {
            "timeframe": timeframe,
            "status": "NO_DATA",
            "bars": 0,
            "output": None,
            "chunks_ok": 0,
            "chunks_empty": chunks_empty,
        }

    merged = (
        pd.concat(frames, ignore_index=True)
        .drop_duplicates(subset=["timestamp_utc"])
        .sort_values("timestamp_utc")
        .reset_index(drop=True)
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    merged.to_parquet(out_path, index=False, compression="snappy")

    ts = pd.to_datetime(merged["timestamp_utc"], utc=True)
    span_years = round((ts.iloc[-1] - ts.iloc[0]).total_seconds() / (365.25 * 86400.0), 2)
    short_flag = span_years < 5.0
    return {
        "timeframe": timeframe,
        "status": "SHORT_HISTORY" if short_flag else "OK",
        "bars": len(merged),
        "start_utc": str(merged["timestamp_utc"].iloc[0]),
        "end_utc": str(merged["timestamp_utc"].iloc[-1]),
        "span_years": span_years,
        "has_spread_col": "spread" in merged.columns,
        "output": str(out_path),
        "chunks_ok": chunks_ok,
        "chunks_empty": chunks_empty,
    }


def _build_adapter_yaml(spec: dict[str, Any]) -> dict[str, Any]:
    """Build adapter contract YAML matching instruments/eurusd/adapter.yaml schema."""
    inst_id = str(spec["instrument_id"])
    sym = str(spec["symbol"])
    point = float(spec["point"])
    pip_size = round(point * (10.0 if int(spec["digits"]) in (3, 5) else 1.0), 8)
    med_pts = spec["spread"]["median_pts"]
    p90_pts = spec["spread"]["p90_pts"]
    pip_mult = pip_size / point if point > 0 else 10.0
    med_pips = round(float(med_pts) / pip_mult, 2) if med_pts is not None else "UNKNOWN"
    p90_pips = round(float(p90_pts) / pip_mult, 2) if p90_pts is not None else "UNKNOWN"
    max_pts = spec["spread"]["max_pts"]
    max_pips = round(float(max_pts) / pip_mult, 2) if max_pts is not None else "UNKNOWN"

    return {
        "metadata": {
            "instrument_id": inst_id,
            "venue_id": "exness_standard_mt5_local",
            "venue_symbol": sym,
            "evidence_label": "FACT",
            "status": "DRAFT_NOT_RUNTIME_WIRED",
            "canary_blocked": True,
            "source_task": "FX-MAJORS-MT5-PROBE",
            "date_utc": str(spec["probed_utc"])[:10],
        },
        "binding": {
            "exact_symbol_match_required": True,
            "alias_allowed": False,
            "prefix_match_allowed": False,
            "description_match_allowed": False,
            "fallback_symbol_allowed": False,
            "on_symbol_missing_or_mismatch": "FAIL_CLOSED_NO_ENTRY_PAUSED",
        },
        "contract_spec": {
            "venue_symbol_expected": sym,
            "venue_symbol_verified": True,
            "contract_size": float(spec["contract_size"]),
            "contract_size_units_per_lot": float(spec["contract_size"]),
            "point": point,
            "tick_size": float(spec["tick_size"]),
            "tick_value": float(spec["tick_value"]),
            "tick_value_usd_per_lot_per_tick": float(spec["tick_value"]),
            "min_lot": float(spec["volume_min"]),
            "lot_step": float(spec["volume_step"]),
            "max_lot": float(spec["volume_max"]),
            "trade_stops_level": int(spec["trade_stops_level"]),
            "pip_size": pip_size,
            "base_currency": str(spec["currency_base"]),
            "quote_currency": str(spec["currency_profit"]),
            "margin_currency": str(spec["currency_margin"]),
            "pricing_decimals": int(spec["digits"]),
        },
        "cost_model_ref": {
            "spread_float": bool(spec["spread_float"]),
            "spread_sample_source": str(spec["spread"]["source"]),
            "spread_sample_count": int(spec["spread"]["n_samples"]),
            "observed_spread_pts_median": med_pts if med_pts is not None else "UNKNOWN",
            "observed_spread_pts_p90": p90_pts if p90_pts is not None else "UNKNOWN",
            "observed_spread_pips_median": med_pips,
            "observed_spread_pips_p90": p90_pips,
            "observed_spread_pips_max": max_pips,
            "ref_bid_price": float(spec["ref_bid"]),
            "swap_mode": int(spec["swap_mode"]),
            "swap_long_points": float(spec["swap_long"]),
            "swap_short_points": float(spec["swap_short"]),
            "swap_rollover3days": int(spec["swap_rollover3days"]),
            "swap_long_bps_per_night": spec["swap_long_bps_per_night"],
            "swap_short_bps_per_night": spec["swap_short_bps_per_night"],
            "swap_bps_method": str(spec["swap_bps_method"]),
            "commission_usd_per_lot": "UNKNOWN",
            "slippage_pips": "UNKNOWN",
        },
        "notes": [
            "Probed read-only via scripts/probe_pull_fx_majors.py (0 orders sent).",
            "Non-USD quote pairs MUST use live MT5 tick_value/tick_size/contract_size — no hardcoded $10/pip.",
            "canary_blocked: true until strategy walk-forward, commission/slippage, and news mapping pass gates.",
        ],
    }


def _write_adapter_yaml(root: Path, spec: dict[str, Any]) -> Path:
    base_dir = root / "instruments" / str(spec["instrument_id"]).lower()
    base_dir.mkdir(parents=True, exist_ok=True)
    path = base_dir / "adapter.yaml"
    doc = _build_adapter_yaml(spec)
    header = (
        f"# {spec['instrument_id']} Adapter Contract (Read-Only MT5 Exness Probe — no runtime wiring)\n"
        f"# Generated: {spec['probed_utc']}\n\n"
    )
    path.write_text(
        header + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return path


def _update_cost_models_yaml(cost_yaml: Path, specs: list[dict[str, Any]]) -> list[str]:
    """Update/insert FX Major proportional bps entries in config/cost_models.yaml safely."""
    raw: Any = yaml.safe_load(cost_yaml.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError(f"Invalid cost_models.yaml: {cost_yaml}")
    doc = cast(dict[str, Any], raw)
    instruments_raw: Any = doc.get("instruments")
    if not isinstance(instruments_raw, dict):
        raise TypeError(f"Missing instruments mapping in {cost_yaml}")
    instruments = cast(dict[str, Any], instruments_raw)

    updated: list[str] = []
    for spec in specs:
        if not spec.get("available"):
            continue
        sym = str(spec["symbol"])
        swap_long_bps = spec.get("swap_long_bps_per_night")
        swap_short_bps = spec.get("swap_short_bps_per_night")
        spread_bps = spec.get("spread_bps")
        if spread_bps is None or swap_long_bps is None or swap_short_bps is None:
            continue
        triple_day = int(spec["swap_rollover3days"])
        if not (1 <= triple_day <= 7):
            continue
        inst_id = str(spec["instrument_id"])
        existing = instruments.get(sym)
        if isinstance(existing, dict) and isinstance(existing.get("execution_profile"), dict):
            exec_prof = dict(cast(dict[str, Any], existing["execution_profile"]))
        else:
            exec_prof = {
                "exit_policy": "FIXED",
                "trail_atr_mult": 0.0,
                "min_rr": 1.5,
                "max_hold_bars": 42,
                "time_invalidation_bars": 168,
                "atr_trailing_timeframe": "TIMEFRAME_H4",
                "max_positions_per_instrument": 1,
                "risk_per_trade_pct": 0.0015,
            }
        # Conservative small slippage proxy (0.20 bps) matching EURUSDm/USDJPYm convention
        slip_bps = 0.20
        if isinstance(existing, dict) and existing.get("slippage_bps") is not None:
            slip_bps = float(existing["slippage_bps"])
        method = str(spec["swap_bps_method"])
        src_prefix = "UNVERIFIED_" if method.startswith("UNVERIFIED") else ""
        swap_source = (
            f"{src_prefix}instruments/{inst_id.lower()}/adapter.yaml "
            f"(MT5 probe {str(spec['probed_utc'])[:10]}, ref_bid={spec['ref_bid']}, {method})"
        )
        instruments[sym] = {
            "instrument_id": inst_id,
            "venue_id": "exness_standard_mt5_local",
            "asset_class": "fx_major",
            "tick_size": float(spec["tick_size"]),
            "contract_size": float(spec["contract_size"]),
            "is_24_7": False,
            "spread_bps": round(float(spread_bps), 4),
            "slippage_bps": round(slip_bps, 4),
            "swap_long_bps_per_night": float(swap_long_bps),
            "swap_short_bps_per_night": float(swap_short_bps),
            "swap_triple_day": triple_day,
            "swap_source": swap_source,
            "execution_profile": exec_prof,
        }
        updated.append(sym)

    header = (
        "# Single Source of Truth: Symmetrical Cost, Proportional Swap & Execution Profile per Instrument.\n"
        "# Zero hardcode in engine/scripts; missing required fields fail-fast via engine.shared.cost_model.\n"
        "# Global safety ceilings (immutable): risk_per_trade_pct <= 0.005, max_daily_loss_pct <= 0.02, max_drawdown_pct <= 0.10.\n\n"
    )
    cost_yaml.write_text(
        header + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    # Fail-fast validation round-trip via SSOT loader
    for sym in updated:
        load_cost_model(sym, config_path=cost_yaml)
    return updated


def run_probe_and_pull(
    *,
    root: Path = ROOT,
    start_year: int = DEFAULT_START_YEAR,
    mt5_module: Any | None = None,
    now_utc: datetime | None = None,
    dry_run: bool = False,
    skip_pull: bool = False,
) -> dict[str, Any]:
    """Execute read-only probe for USDJPYm and probe+pull for 5 remaining FX Majors."""
    ts_now = now_utc if now_utc is not None else datetime.now(UTC)
    mt5 = mt5_module if mt5_module is not None else importlib.import_module("MetaTrader5")
    if not mt5.initialize():
        raise RuntimeError(f"MT5 initialize() failed: {mt5.last_error()}")

    hist_dir = root / "data" / "historical"
    cost_yaml = root / "config" / "cost_models.yaml"
    results: dict[str, Any] = {}
    probed_specs: list[dict[str, Any]] = []
    adapters_written: list[str] = []

    try:
        for sym in ALL_TARGET_SYMBOLS:
            spec = _probe_symbol_spec(mt5, sym, now_utc=ts_now)
            entry: dict[str, Any] = {"spec": spec, "history": {}}
            if spec.get("available"):
                probed_specs.append(spec)
                if not dry_run:
                    ad_path = _write_adapter_yaml(root, spec)
                    adapters_written.append(str(ad_path.relative_to(root)).replace("\\", "/"))
                if sym in PULL_SYMBOLS and not dry_run and not skip_pull:
                    stem = _symbol_stem(sym)
                    for tf in ("H1", "H4"):
                        out_pq = hist_dir / f"{stem}_{tf.lower()}.parquet"
                        entry["history"][tf] = _pull_chunked_history(
                            mt5, sym, tf, start_year=start_year, now_utc=ts_now, out_path=out_pq
                        )
            results[sym] = entry
    finally:
        mt5.shutdown()

    cost_updated: list[str] = []
    if not dry_run and probed_specs:
        cost_updated = _update_cost_models_yaml(cost_yaml, probed_specs)

    summary = {
        "meta": {
            "generated_utc": ts_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generator": "scripts/probe_pull_fx_majors.py",
            "read_only_mt5": True,
            "start_year": start_year,
            "dry_run": dry_run,
        },
        "adapters_written": adapters_written,
        "cost_models_updated": cost_updated,
        "symbols": results,
    }
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only MT5 probe & pull for FX Majors.")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--start-year", type=int, default=DEFAULT_START_YEAR)
    parser.add_argument("--out", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-pull", action="store_true", help="Refresh specs/adapters/cost_models only without re-pulling parquets.")
    args = parser.parse_args(argv)

    if args.start_year < 2000 or args.start_year > datetime.now(UTC).year:
        raise SystemExit(f"[ERROR] Invalid --start-year: {args.start_year}")

    report = run_probe_and_pull(
        root=args.root.resolve(),
        start_year=args.start_year,
        dry_run=bool(args.dry_run),
        skip_pull=bool(args.skip_pull),
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")

    for sym, entry in report["symbols"].items():
        sp = entry["spec"]
        if not sp.get("available"):
            print(f"{sym:8s} | UNAVAILABLE | {sp.get('error')}")
            continue
        hist_str = ", ".join(
            f"{tf}:{h['status']}({h['bars']}b,{h.get('start_utc','-')[:10]}..{h.get('end_utc','-')[:10]})"
            for tf, h in entry["history"].items()
        )
        print(
            f"{sym:8s} | OK | ref={sp['ref_bid']} pt={sp['point']} tv={sp['tick_value']} "
            f"sp_med={sp['spread']['median_pts']}pts ({sp['spread_bps']}bps) "
            f"swap=({sp['swap_long']}/{sp['swap_short']}, 3x={sp['swap_rollover3days']}, "
            f"bps={sp['swap_long_bps_per_night']}/{sp['swap_short_bps_per_night']}) "
            f"{'| ' + hist_str if hist_str else '| SPEC_ONLY'}"
        )
    print(f"ADAPTERS_WRITTEN={report['adapters_written']}")
    print(f"COST_MODELS_UPDATED={report['cost_models_updated']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
