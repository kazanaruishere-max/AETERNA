# pyright: reportMissingTypeStubs=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false
"""Read-only repository artifact loaders for the AETERNA Visual Diagnostic Lab.

Sources:
  * falsifier / backtest / portfolio JSON reports under ``data/``
  * MT5 Strategy Tester HTML reports (primary report per instrument, optional)
  * historical H4 Parquet closes under ``data/historical/`` (correlation matrix)
  * runtime SQLite ``data/trading.db`` opened strictly read-only (``?mode=ro``)

Every missing field stays ``None`` and is surfaced as ``NO_DATA``/``N/A`` in the
rendered dashboard. No synthetic numbers are produced anywhere in this module.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

import pyarrow.parquet as pq

from scripts.dashboard.mt5_report import (
    DD_THRESHOLD_PCT,
    MC_DEFAULT_BLOCK,
    MC_DEFAULT_PATHS,
    MC_DEFAULT_SEED,
    build_report,
)

INSTRUMENT_ORDER: list[str] = ["XAUUSDm", "USTECm", "BTCUSDm", "USDJPYm"]

INSTRUMENTS: dict[str, dict[str, Any]] = {
    "XAUUSDm": {
        "instrument_id": "XAUUSD",
        "display": "XAUUSDm (Gold)",
        "primary_report": None,
        "h4_parquet": "data/historical/xauusdm_h4.parquet",
        "profile_kind": "calibrated",
        "profile_file": "data/calibrated_profiles_xau_btc.json",
        "profile_key": "XAUUSD",
        "long_horizon_key": "XAUUSD",
        "arbitration": None,
        "swap_evidence": None,
    },
    "USTECm": {
        "instrument_id": "NAS100",
        "display": "USTECm (NAS100)",
        "primary_report": None,
        "h4_parquet": "data/historical/ustecm_h4.parquet",
        "profile_kind": "recal_intraday",
        "profile_file": "data/clean_recalibration_xau_nas_btc.json",
        "profile_key": "USTECm",
        "long_horizon_key": "NAS100",
        "arbitration": None,
        "swap_evidence": None,
    },
    "BTCUSDm": {
        "instrument_id": "BTCUSD",
        "display": "BTCUSDm",
        "primary_report": None,
        "h4_parquet": "data/historical/btcusdm_h4.parquet",
        "profile_kind": "calibrated",
        "profile_file": "data/calibrated_profiles_xau_btc.json",
        "profile_key": "BTCUSD",
        "long_horizon_key": "BTCUSD",
        "arbitration": {
            "file": "data/btcusd_3sleeve_report.json",
            "path": ["sleeve_counts_oos", "arbitration"],
        },
        "swap_evidence": "data/btcusd_sec104_falsifier_report.json",
    },
    "USDJPYm": {
        "instrument_id": "USDJPY",
        "display": "USDJPYm",
        "primary_report": None,
        "h4_parquet": "data/historical/usdjpym_2016_2026_h4.parquet",
        "profile_kind": "usdjpy_sec314",
        "profile_file": "data/usdjpy_sec314_report.json",
        "profile_key": None,
        "long_horizon_key": None,
        "arbitration": {
            "file": "data/usdjpy_multisleeve_report.json",
            "path": ["sleeve_counts_oos_2020_2026", "arbitration_events"],
        },
        "swap_evidence": None,
    },
}

PORTFOLIO_RISK_REPORT = "data/portfolio_xau_nas_report.json"
LONG_HORIZON_REPORT = "data/long_horizon_baselines.json"
STATE_MD = "docs/aeterna/agent-state.md"


def _dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return cast(dict[str, Any], value)
    return {}


def _dig(obj: Any, *keys: str) -> Any:
    current: Any = obj
    for key in keys:
        if not isinstance(current, dict):
            return None
        mapping = cast(dict[str, Any], current)
        if key not in mapping:
            return None
        current = mapping[key]
    return current


def _load_json(root: Path, rel: str) -> dict[str, Any] | None:
    path = root / rel
    if not path.exists():
        return None
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return _dict(data)


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        result = float(value)
        return result if math.isfinite(result) else None
    if isinstance(value, str):
        cleaned = value.replace("\u00a0", "").replace(" ", "").replace("%", "").strip()
        try:
            result = float(cleaned)
        except ValueError:
            return None
        return result if math.isfinite(result) else None
    return None


def _round(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(value, digits)


def _read_state_md(root: Path) -> dict[str, str | None]:
    path = root / STATE_MD
    result: dict[str, str | None] = {"phase": None, "mode": None}
    if not path.exists():
        return result
    text = path.read_text(encoding="utf-8", errors="ignore")
    for key in ("phase", "mode"):
        match = re.search(rf'^{key}:\s*"([^"]+)"', text, flags=re.MULTILINE)
        if match:
            result[key] = match.group(1)
    return result


def _sqlite_read_only(db_path: Path) -> sqlite3.Connection:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def _load_runtime_db(root: Path) -> dict[str, Any]:
    db_path = root / "data/trading.db"
    info: dict[str, Any] = {
        "path": "data/trading.db",
        "exists": db_path.exists(),
        "error": None,
        "tables": [],
        "trades": [],
        "system_state": [],
        "instrument_state": [],
        "bar_cursors": [],
        "counts": {},
    }
    if not db_path.exists():
        return info
    wanted_rows = ["trades", "system_state", "instrument_state", "bar_cursors"]
    count_tables = [
        "signal_observations",
        "blocked_signals",
        "replay_runs",
        "news_telemetry",
        "model_registry",
    ]
    try:
        conn = _sqlite_read_only(db_path)
    except sqlite3.Error as exc:
        info["error"] = str(exc)
        return info
    try:
        conn.row_factory = sqlite3.Row
        table_names = [
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
        ]
        info["tables"] = table_names
        for table in wanted_rows:
            if table not in table_names:
                continue
            rows = [
                dict(row) for row in conn.execute(f"SELECT * FROM {table}").fetchall()
            ]
            info[table] = rows
        for table in count_tables:
            if table in table_names:
                row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                info["counts"][table] = int(row[0]) if row is not None else 0
    except sqlite3.Error as exc:
        info["error"] = str(exc)
    finally:
        conn.close()
    return info


def _stamp_to_date(stamp: Any) -> date | None:
    if isinstance(stamp, datetime):
        return stamp.date()
    if isinstance(stamp, date):
        return stamp
    if isinstance(stamp, str):
        try:
            return datetime.fromisoformat(stamp).date()
        except ValueError:
            return None
    return None


def _daily_last_close(path: Path) -> dict[date, float]:
    if not path.exists():
        return {}
    table: Any = pq.read_table(path, columns=["timestamp_utc", "close"])
    cols: Any = table.column("timestamp_utc")
    close_col: Any = table.column("close")
    stamps = cast(list[Any], cols.to_pylist())
    closes = cast(list[Any], close_col.to_pylist())
    out: dict[date, float] = {}
    for stamp, close in zip(stamps, closes, strict=False):
        if stamp is None or close is None:
            continue
        day = _stamp_to_date(stamp)
        if day is None:
            continue
        value = _num(close)
        if value is None:
            continue
        out[day] = value
    return out


def _daily_returns(closes: dict[date, float]) -> dict[date, float]:
    out: dict[date, float] = {}
    prev: float | None = None
    for day in sorted(closes):
        value = closes[day]
        if prev is not None and prev != 0.0:
            out[day] = (value - prev) / prev
        prev = value
    return out


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 3:
        return None
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=False))
    var_x = sum((x - mean_x) ** 2 for x in xs)
    var_y = sum((y - mean_y) ** 2 for y in ys)
    if var_x <= 0 or var_y <= 0:
        return None
    return cov / math.sqrt(var_x * var_y)


def _correlation_matrix(root: Path) -> dict[str, Any]:
    labels = INSTRUMENT_ORDER
    returns: dict[str, dict[date, float]] = {}
    files: dict[str, str] = {}
    for selector in labels:
        cfg = INSTRUMENTS[selector]
        rel = str(cfg["h4_parquet"])
        files[selector] = rel
        returns[selector] = _daily_returns(
            _daily_last_close(root / rel)
        )
    values: list[list[float | None]] = []
    samples: list[list[int | None]] = []
    windows: list[list[str | None]] = []
    for row_selector in labels:
        row_vals: list[float | None] = []
        row_n: list[int | None] = []
        row_win: list[str | None] = []
        for col_selector in labels:
            if row_selector == col_selector:
                row_vals.append(1.0 if returns[row_selector] else None)
                row_n.append(None)
                row_win.append(None)
                continue
            common = sorted(
                set(returns[row_selector]) & set(returns[col_selector])
            )
            if len(common) < 60:
                row_vals.append(None)
                row_n.append(len(common))
                row_win.append(None)
                continue
            xs = [returns[row_selector][d] for d in common]
            ys = [returns[col_selector][d] for d in common]
            corr = _pearson(xs, ys)
            row_vals.append(_round(corr, 4))
            row_n.append(len(common))
            row_win.append(f"{common[0].isoformat()}..{common[-1].isoformat()}")
        values.append(row_vals)
        samples.append(row_n)
        windows.append(row_win)
    has_any = any(v is not None for row in values for v in row)
    if not has_any:
        return {
            "status": "NO_DATA",
            "reason": "H4 parquet closes missing or insufficient overlapping returns",
            "threshold": 0.35,
        }
    return {
        "status": "OK",
        "labels": labels,
        "values": values,
        "samples": samples,
        "windows": windows,
        "threshold": 0.35,
        "method": "pairwise Pearson correlation of daily close-to-close returns from H4 parquet (available bars only)",
        "sources": files,
    }


def _build_demo(root: Path, runtime: dict[str, Any]) -> dict[str, Any]:
    trades = cast(list[dict[str, Any]], runtime["trades"])
    demo_trades = [t for t in trades if str(t.get("data_tag") or "") != "live"]
    real_trades = [t for t in trades if str(t.get("data_tag") or "") == "live"]
    open_positions = [
        t for t in demo_trades if t.get("timestamp_exit_utc") in (None, "")
    ]
    closed = [
        t for t in demo_trades if t.get("timestamp_exit_utc") not in (None, "")
    ]
    state_rows = cast(list[dict[str, Any]], runtime["system_state"])
    system_state = state_rows[0] if state_rows else None
    equity_snapshot = _num(_dig(system_state, "equity_usd"))
    last_updated = _dig(system_state, "last_updated_utc")
    counts = cast(dict[str, int], runtime["counts"])
    return {
        "status": "OK" if runtime["exists"] else "NO_DATA",
        "label": "DEMO (MT5 Trial / Forward Test)",
        "source": "data/trading.db",
        "db_error": runtime["error"],
        "note": (
            "Forward-test rows in trading.db (data_tag != 'live'); no live/funded "
            "account artifact exists in the repository."
        ),
        "trades_rows": len(demo_trades),
        "open_positions": open_positions,
        "closed_positions": closed,
        "system_state": system_state,
        "table_counts": counts,
        "kpis": {
            "net_equity_usd": equity_snapshot,
            "equity_snapshot_utc": last_updated,
            "active_positions": len(open_positions),
            "total_return_pct": None,
            "max_dd_pct": None,
            "open_risk_pct": None,
            "profit_factor": None,
            "no_data_reasons": {
                "total_return_pct": "no closed trades / no equity history in trading.db",
                "max_dd_pct": "no equity time series persisted",
                "open_risk_pct": "entry SL present but no verified mark-to-market equity",
                "profit_factor": "0 closed trades",
            },
        },
        "equity_curve": {
            "status": "NO_DATA",
            "reason": "trading.db stores one system_state snapshot (no equity time series); 0 closed trades",
        },
        "parity": {
            "status": "NO_DATA",
            "reason": (
                "no backtest-vs-execution fill parity series exists; trading.db counts: "
                f"signal_observations={counts.get('signal_observations', 0)}, "
                f"blocked_signals={counts.get('blocked_signals', 0)}, "
                f"replay_runs={counts.get('replay_runs', 0)}"
            ),
        },
        "real_trades_rows": len(real_trades),
    }


def _build_real(runtime: dict[str, Any]) -> dict[str, Any]:
    trades = cast(list[dict[str, Any]], runtime["trades"])
    real_trades = [t for t in trades if str(t.get("data_tag") or "") == "live"]
    return {
        "status": "NOT_CONNECTED" if not real_trades else "OK",
        "label": "REAL (Live / Funded Account)",
        "message": "REAL ACCOUNT NOT CONNECTED — 0 TRADES"
        if not real_trades
        else f"{len(real_trades)} live-tagged trades",
        "trades_rows": len(real_trades),
        "open_positions": real_trades,
        "reason": "No live/funded account database, ledger, or trade rows are present in repo artifacts.",
    }


def _build_exposure(root: Path, runtime: dict[str, Any]) -> dict[str, Any]:
    trades = cast(list[dict[str, Any]], runtime["trades"])
    open_positions = [
        {
            "trade_id": t.get("trade_id"),
            "pair": t.get("pair"),
            "direction": t.get("direction"),
            "data_tag": t.get("data_tag"),
            "strategy_selected": t.get("strategy_selected"),
            "entry_price": t.get("entry_price"),
            "sl": t.get("sl"),
            "tp": t.get("tp"),
            "lot_size": t.get("lot_size"),
            "timestamp_entry_utc": t.get("timestamp_entry_utc"),
            "regime_detected": t.get("regime_detected"),
            "state_machine_state": t.get("state_machine_state"),
        }
        for t in trades
        if t.get("timestamp_exit_utc") in (None, "")
    ]
    report = _load_json(root, PORTFOLIO_RISK_REPORT)
    recommended = None
    if report is not None:
        rec = _dig(report, "recommended")
        recommended = {
            "status": "OK",
            "verdict": report.get("verdict"),
            "era": report.get("era"),
            "risk_xau_pct": _num(_dig(rec, "risk_xau_pct")),
            "risk_nas_pct": _num(_dig(rec, "risk_nas_pct")),
            "empirical_net_pct": _num(_dig(rec, "empirical_net_pct")),
            "empirical_max_dd_pct": _num(_dig(rec, "empirical_max_dd_pct")),
            "p95_max_dd_pct": _num(_dig(rec, "p95_max_dd_pct")),
            "daily_return_correlation": _num(report.get("daily_return_correlation")),
            "source": PORTFOLIO_RISK_REPORT,
        }
    return {
        "open_positions": open_positions,
        "recommended": recommended
        if recommended is not None
        else {"status": "NO_DATA", "reason": f"{PORTFOLIO_RISK_REPORT} missing"},
    }


def _profile_extract(kind: str, profile: dict[str, Any]) -> dict[str, Any]:
    core: dict[str, Any] = {
        "verdict": None,
        "n_oos": None,
        "wf_1x": None,
        "wf_3x": None,
        "wf_label": None,
        "gate": None,
        "mc": None,
        "candidate": None,
        "holdouts": None,
        "plateau_score": None,
        "plateau_passed": None,
    }
    if not profile:
        return core
    core["verdict"] = profile.get("verdict")
    if kind == "calibrated":
        wfo = _dict(profile.get("walkforward_oos"))
        core["n_oos"] = _num(wfo.get("matrix_n"))
        core["wf_1x"] = _num(wfo.get("matrix_mean_1x"))
        core["wf_3x"] = _num(wfo.get("matrix_mean_3x"))
        core["wf_label"] = "walkforward_oos matrix (1x vs 3x cost)"
        core["gate"] = wfo.get("falsifier_gate")
        funded = _dict(profile.get("funded_risk_calibration"))
        core["mc"] = {
            "recommended_risk_pct": funded.get("recommended_risk_pct"),
            "p95_max_dd_at_recommended": funded.get("p95_max_dd_at_recommended"),
            "table": funded.get("monte_carlo_table"),
        }
        core["holdouts"] = profile.get("holdouts")
        frozen = _dict(profile.get("frozen_canonical_config"))
        core["plateau_score"] = frozen.get("plateau_score_2020_2023")
        core["plateau_passed"] = frozen.get("strict_plateau_passed")
    elif kind == "recal_intraday":
        hi = _dict(profile.get("hard_intraday_flat"))
        after1x = _dict(hi.get("after_swap_1x"))
        after3x = _dict(hi.get("after_swap_3x"))
        gates_oos = _dict(hi.get("gates_oos_2020_2026_after_swap"))
        mc_map = _dict(hi.get("mc_50k_after_swap_1x"))
        by_era = _dict(hi.get("by_era"))
        dev_1x = _num(_dig(by_era, "DEV_2020_2023", "swap_1x", "mean_r"))
        rec_1x = _num(_dig(by_era, "RECENCY_2024_2026", "swap_1x", "mean_r"))
        core["verdict"] = _dig(gates_oos, "PORTFOLIO_SLEEVE_GATE", "verdict") or "NO_DATA"
        core["n_oos"] = (
            (_num(_dig(by_era, "DEV_2020_2023", "swap_1x", "n")) or 0.0)
            + (_num(_dig(by_era, "RECENCY_2024_2026", "swap_1x", "n")) or 0.0)
        )
        core["wf_1x"] = _num(after1x.get("mean_r"))
        core["wf_3x"] = _num(after3x.get("mean_r"))
        core["wf_label"] = "clean_recalibration HARD INTRADAY FLAT (1x vs 3x + prop swap)"
        core["gate"] = gates_oos.get("STANDALONE_GATE")
        rec_mc = _dict(mc_map.get("0.15%"))
        core["mc"] = {
            "recommended_risk_pct": 0.15,
            "p95_max_dd_at_recommended": _num(rec_mc.get("p95_max_dd_pct")),
            "table": mc_map,
        }
        core["candidate"] = {
            "dev_1x_r": dev_1x,
            "recency24_26_1x_r": rec_1x,
        }
    elif kind == "eur_nas":
        s3 = _dict(profile.get("stage3_walkforward"))
        core["n_oos"] = _num(s3.get("n_oos"))
        core["wf_1x"] = _num(s3.get("wf_1x_r"))
        core["wf_3x"] = _num(s3.get("wf_3x_r"))
        core["wf_label"] = "stage3 walkforward (1x vs 3x cost)"
        core["gate"] = s3.get("falsifier_gate")
        s4 = _dict(profile.get("stage4_monte_carlo"))
        core["mc"] = {
            "recommended_risk_pct": s4.get("recommended_risk_pct"),
            "p95_max_dd_at_recommended": s4.get("p95_max_dd_pct"),
            "table": s4.get("table"),
        }
        core["candidate"] = profile.get("stage1_winner")
    elif kind == "usdjpy_sec314":
        s3 = _dict(profile.get("stage3_walkforward"))
        core["n_oos"] = _num(s3.get("n_oos_gated"))
        core["wf_1x"] = _num(s3.get("wf_1x_r"))
        core["wf_3x"] = _num(s3.get("wf_3x_r"))
        core["wf_label"] = "stage3 walkforward (1x vs 3x cost)"
        core["gate"] = s3.get("falsifier_gate")
        s4 = _dict(profile.get("stage4_block_mc_50k"))
        core["mc"] = {
            "recommended_risk_pct": s4.get("recommended_risk_pct"),
            "p95_max_dd_at_recommended": None,
            "table": s4.get("table"),
        }
        core["candidate"] = profile.get("stage1")
    return core


def _p95_dd(core: dict[str, Any]) -> tuple[float | None, str]:
    mc = _dict(core.get("mc"))
    rec = _num(mc.get("recommended_risk_pct"))
    p95 = _num(mc.get("p95_max_dd_at_recommended"))
    table = _dict(mc.get("table"))
    if rec is not None and rec > 0:
        if p95 is not None:
            return p95, f"p95 max DD at recommended risk {rec:g}%"
        key = f"{rec:g}%"
        row = _dict(table.get(key))
        return _num(row.get("p95_max_dd_pct")), f"p95 max DD at recommended risk {rec:g}%"
    parsed_keys: list[tuple[float, str]] = []
    for key in table:
        val = _num(str(key))
        if val is not None:
            parsed_keys.append((val, str(key)))
    if not parsed_keys:
        return None, "no Monte Carlo risk table in profile"
    _, lowest_key = min(parsed_keys, key=lambda item: item[0])
    row = _dict(table.get(lowest_key))
    return (
        _num(row.get("p95_max_dd_pct")),
        f"recommended risk not passed ({rec}); lowest tested bucket {lowest_key}",
    )


def _drop_info(core: dict[str, Any]) -> dict[str, Any]:
    candidate = _dict(core.get("candidate"))
    if candidate:
        if "dev_1x_r" in candidate:
            dev = _num(candidate.get("dev_1x_r"))
            rec = _num(candidate.get("recency24_26_1x_r"))
            return {
                "label": "stage1 dev_1x_r -> recency24_26_1x_r",
                "is_value": dev,
                "oos_value": rec,
                "pct_change": _pct_change(dev, rec),
                "source": "stage1_winner (dev 1x vs recency 1x)",
            }
        dev_era = _dict(candidate.get("DEV"))
        rec_era = _dict(candidate.get("RECENCY"))
        if dev_era or rec_era:
            dev = _num(dev_era.get("mean_1x_r"))
            rec = _num(rec_era.get("mean_1x_r"))
            return {
                "label": "stage1 DEV mean_1x_r -> RECENCY mean_1x_r",
                "is_value": dev,
                "oos_value": rec,
                "pct_change": _pct_change(dev, rec),
                "source": "stage1 DEV vs RECENCY (mean 1x R)",
            }
    holdouts = _dict(core.get("holdouts"))
    if holdouts:
        pre = _num(_dig(holdouts, "PRE_2020_STRESS", "mean_r"))
        rec_val = _num(_dig(holdouts, "RECENCY_2024_2026", "mean_r"))
        return {
            "label": "holdout PRE_2020_STRESS mean_r -> RECENCY_2024_2026 mean_r",
            "is_value": pre,
            "oos_value": rec_val,
            "pct_change": _pct_change(pre, rec_val),
            "source": "holdouts (PRE_2020_STRESS vs RECENCY_2024_2026)",
        }
    return {
        "label": "no paired IS/OOS statistic available",
        "is_value": None,
        "oos_value": None,
        "pct_change": None,
        "source": "NO_DATA",
    }


def _pct_change(base: float | None, new: float | None) -> float | None:
    if base is None or new is None or base == 0:
        return None
    return (new - base) / abs(base) * 100.0


def _swap_state(root: Path, selector: str, cfg: dict[str, Any]) -> dict[str, Any]:
    ssot_path = root / "config" / "cost_models.yaml"
    if ssot_path.is_file():
        try:
            import yaml

            doc: Any = yaml.safe_load(ssot_path.read_text(encoding="utf-8"))
            inst_raw = _dig(doc, "instruments", selector)
            if isinstance(inst_raw, dict):
                inst = cast(dict[str, Any], inst_raw)
                swap_src = str(inst.get("swap_source") or "")
                if swap_src and not swap_src.upper().startswith("UNVERIFIED"):
                    return {
                        "status": "VERIFIED",
                        "source": f"config/cost_models.yaml#instruments.{selector} ({swap_src})",
                        "swap_long_bps_per_night": _num(inst.get("swap_long_bps_per_night")),
                        "swap_short_bps_per_night": _num(inst.get("swap_short_bps_per_night")),
                        "swap_triple_day": _num(inst.get("swap_triple_day")),
                    }
                return {
                    "status": "UNKNOWN",
                    "reason": swap_src or f"swap unverified in config/cost_models.yaml for {selector}",
                }
        except (OSError, ValueError):
            pass
    evidence_rel = cfg.get("swap_evidence")
    if not evidence_rel:
        return {
            "status": "UNKNOWN",
            "reason": "no swap verification artifact referenced for this instrument",
        }
    doc = _load_json(root, str(evidence_rel))
    if doc is None:
        return {
            "status": "UNKNOWN",
            "reason": f"swap evidence file missing: {evidence_rel}",
        }
    verified = _dig(doc, "swap_spec_pinned", "swap_verified")
    if verified is True:
        return {
            "status": "VERIFIED",
            "source": str(evidence_rel),
            "swap_long_points": _num(_dig(doc, "swap_spec_pinned", "swap_long_points")),
            "swap_short_points": _num(_dig(doc, "swap_spec_pinned", "swap_short_points")),
            "swap_rollover3days": _num(_dig(doc, "swap_spec_pinned", "swap_rollover3days")),
        }
    return {
        "status": "UNKNOWN",
        "reason": f"swap_verified not true in {evidence_rel}",
    }


def _flag(
    flag_id: str,
    label: str,
    value: Any,
    threshold: str,
    triggered: bool | None,
    source: str,
    note: str = "",
) -> dict[str, Any]:
    return {
        "id": flag_id,
        "label": label,
        "value": value,
        "threshold": threshold,
        "triggered": triggered,
        "source": source,
        "note": note,
    }


def _honesty_flags(
    core: dict[str, Any],
    drop: dict[str, Any],
    swap: dict[str, Any],
    profile_rel: str,
) -> dict[str, Any]:
    flags: list[dict[str, Any]] = []
    n_oos = _num(core.get("n_oos"))
    flags.append(
        _flag(
            "n_oos_lt_100",
            "OOS sample n_oos < 100",
            n_oos,
            "< 100",
            None if n_oos is None else n_oos < 100,
            f"{profile_rel}#walkforward",
        )
    )
    p95, p95_note = _p95_dd(core)
    flags.append(
        _flag(
            "p95_dd_ge_6",
            "p95 max drawdown >= 6.0%",
            p95,
            ">= 6.0%",
            None if p95 is None else p95 >= DD_THRESHOLD_PCT,
            f"{profile_rel}#monte_carlo",
            p95_note,
        )
    )
    wf3 = _num(core.get("wf_3x"))
    flags.append(
        _flag(
            "three_x_le_0",
            "3x-cost mean R <= 0",
            _round(wf3, 4),
            "<= 0",
            None if wf3 is None else wf3 <= 0,
            f"{profile_rel}#walkforward 3x",
            str(core.get("wf_label") or ""),
        )
    )
    pct = _num(drop.get("pct_change"))
    flags.append(
        _flag(
            "is_oos_drop_gt_50",
            "IS -> OOS drop > 50%",
            _round(pct, 2),
            "<= -50%",
            None if pct is None else pct <= -50.0,
            str(drop.get("source")),
            str(drop.get("label")),
        )
    )
    gate = _dict(core.get("gate"))
    ci_low = _num(gate.get("uplift_ci95_low"))
    flags.append(
        _flag(
            "uplift_ci95_low_le_0",
            "uplift CI95 low <= 0",
            _round(ci_low, 6),
            "<= 0",
            None if ci_low is None else ci_low <= 0,
            f"{profile_rel}#falsifier_gate",
            f"gate verdict: {gate.get('verdict')}",
        )
    )
    swap_status = str(swap.get("status"))
    flags.append(
        _flag(
            "swap_unknown",
            "swap specification UNKNOWN",
            swap_status,
            "== UNKNOWN",
            swap_status == "UNKNOWN",
            str(swap.get("source") or swap.get("reason") or "no artifact"),
        )
    )
    triggered = sum(1 for f in flags if f["triggered"] is True)
    evaluated = sum(1 for f in flags if f["triggered"] is not None)
    return {
        "flags": flags,
        "triggered_count": triggered,
        "evaluated_count": evaluated,
        "note": "Auto-triggered from persisted artifacts only. UNEVALUATED rows mean the statistic is absent, not passing.",
    }


def _era_rows(root: Path, cfg: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    lh_rel = LONG_HORIZON_REPORT
    lh = _load_json(root, lh_rel)
    key = cfg.get("long_horizon_key")
    if lh is not None and key:
        inst = _dict(_dig(lh, "instruments", str(key)))
        era_stats = _dict(inst.get("era_stats"))
        if era_stats:
            rows: list[dict[str, Any]] = []
            for era, vals in era_stats.items():
                rows.append(
                    {
                        "era": era,
                        "n": _num(_dict(vals).get("n")),
                        "mean_r": _num(_dict(vals).get("mean_r")),
                        "metric": "mean_r",
                    }
                )
            return rows, f"{lh_rel}#instruments.{key}.era_stats"
    if cfg["instrument_id"] == "USDJPY":
        ms = _load_json(root, "data/usdjpy_multisleeve_report.json")
        eras = _dict(_dig(ms, "combined_eras_flat_1x"))
        if eras:
            rows = []
            for era, vals in eras.items():
                rows.append(
                    {
                        "era": era,
                        "n": _num(_dict(vals).get("n")),
                        "mean_r": _num(_dict(vals).get("mean_1x_r")),
                        "metric": "mean_1x_r",
                    }
                )
            return rows, "data/usdjpy_multisleeve_report.json#combined_eras_flat_1x"
    return [], None


def _regime_data(
    root: Path, cfg: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    lh_rel = LONG_HORIZON_REPORT
    lh = _load_json(root, lh_rel)
    key = cfg.get("long_horizon_key")
    if lh is None or not key:
        return {}, None
    inst = _dict(_dig(lh, "instruments", str(key)))
    regime_stats = _dict(inst.get("regime_stats"))
    if not regime_stats:
        return {}, None
    return regime_stats, f"{lh_rel}#instruments.{key}.regime_stats"


def _regime_3d(
    regime_stats: dict[str, Any], source: str | None
) -> dict[str, Any]:
    if not regime_stats:
        return {
            "status": "NO_DATA",
            "reason": "no regime_stats block in long_horizon_baselines for this instrument",
        }
    family_order = ["vol", "trend", "rate"]
    family_labels = {"vol": "VOLATILITY", "trend": "TREND", "rate": "RATE"}
    y_labels: list[str] = []
    points: list[dict[str, Any]] = []
    for family in family_order:
        states = _dict(regime_stats.get(family))
        for state, vals in states.items():
            if state not in y_labels:
                y_labels.append(state)
            vals_dict = _dict(vals)
            points.append(
                {
                    "x": family_order.index(family),
                    "y": y_labels.index(state),
                    "z": _round(_num(vals_dict.get("mean_r")), 4),
                    "n": _num(vals_dict.get("n")),
                    "label": f"{family}={state}",
                }
            )
    if not points:
        return {"status": "NO_DATA", "reason": "regime_stats present but empty"}
    return {
        "status": "OK",
        "points": points,
        "x_ticks": list(range(len(family_order))),
        "x_labels": [family_labels[f] for f in family_order],
        "y_ticks": list(range(len(y_labels))),
        "y_labels": y_labels,
        "z_label": "mean R (walkforward baseline)",
        "source": source or "",
        "caveat": "Aggregate regime means only; per-trade ATR/ADX + MFE rows are not persisted.",
    }


def _arbitration(root: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    spec = _dict(cfg.get("arbitration"))
    spec_file = spec.get("file")
    raw_path = spec.get("path")
    if not isinstance(spec_file, str) or not isinstance(raw_path, list):
        return {
            "status": "NO_DATA",
            "reason": "no multi-sleeve arbitration artifact for this instrument",
        }
    keys = [str(p) for p in cast(list[Any], raw_path)]
    doc = _load_json(root, spec_file)
    if doc is None:
        return {"status": "NO_DATA", "reason": f"file missing: {spec_file}"}
    value = _dig(doc, *keys)
    value_dict = _dict(value)
    if not value_dict:
        return {"status": "NO_DATA", "reason": "arbitration block absent"}
    rows = [{"label": str(k), "value": v} for k, v in value_dict.items()]
    return {
        "status": "OK",
        "rows": rows,
        "source": f"{spec_file}#{'.'.join(keys)}",
    }


def build_instrument(
    root: Path,
    selector: str,
    *,
    n_paths: int = MC_DEFAULT_PATHS,
    block: int = MC_DEFAULT_BLOCK,
    seed: int = MC_DEFAULT_SEED,
) -> dict[str, Any]:
    cfg = INSTRUMENTS[selector]
    instrument_id = str(cfg["instrument_id"])
    profile_rel = str(cfg["profile_file"])
    profile_doc = _load_json(root, profile_rel)
    profile: dict[str, Any] = {}
    if profile_doc is not None:
        if cfg.get("profile_key"):
            profile = _dict(profile_doc.get(str(cfg["profile_key"])))
        else:
            profile = profile_doc
    core = _profile_extract(str(cfg["profile_kind"]), profile)
    drop = _drop_info(core)
    swap = _swap_state(root, selector, cfg)

    report_rel = cfg.get("primary_report")
    report: dict[str, Any]
    if isinstance(report_rel, str):
        report = build_report(
            root,
            report_rel,
            n_paths=n_paths,
            block=block,
            seed=seed,
        )
    else:
        report = {
            "status": "NO_DATA",
            "reason": "no MT5 Strategy Tester report exists in repo for this instrument",
        }
    report_ok = report.get("status") == "OK"
    report_summary = _dict(report.get("summary"))

    era_rows, era_source = _era_rows(root, cfg)
    regime_stats, regime_source = _regime_data(root, cfg)
    arbitration = _arbitration(root, cfg)
    selection_bias = {
        "falsifier_gate": core.get("gate"),
        "deflated_sharpe": None,
        "pbo": None,
        "note": "Deflated Sharpe / PBO are not present in repo artifacts (N/A, not computed here).",
        "cost_sensitivity": {
            "label": core.get("wf_label"),
            "points": [
                {"name": "1x cost", "r": _round(_num(core.get("wf_1x")), 4)},
                {"name": "3x cost", "r": _round(_num(core.get("wf_3x")), 4)},
            ],
        },
        "source": f"{profile_rel}#walkforward",
    }

    provenance: list[dict[str, str]] = [
        {"file": profile_rel, "role": "profile / falsifier summary"},
    ]
    if report_ok:
        provenance.append({"file": str(report.get("source")), "role": "primary MT5 Strategy Tester report"})
    if era_source:
        provenance.append({"file": era_source.split("#")[0], "role": "era statistics"})
    lh = _load_json(root, LONG_HORIZON_REPORT)
    lh_block: dict[str, Any] = {
        "status": "NO_DATA",
        "reason": "long_horizon_baselines has no entry for this instrument",
    }
    if lh is not None and cfg.get("long_horizon_key"):
        inst_lh = _dict(
            _dig(lh, "instruments", str(cfg["long_horizon_key"]))
        )
        if inst_lh:
            lh_block = {
                "status": "OK",
                "start_year": inst_lh.get("start_year"),
                "end_year": inst_lh.get("end_year"),
                "n_total": _num(inst_lh.get("n_total")),
                "wf_det_n": _num(inst_lh.get("wf_det_n")),
                "wf_det_1x": _num(inst_lh.get("wf_det_1x")),
                "wf_det_3x": _num(inst_lh.get("wf_det_3x")),
                "wf_det_net_pct": _num(inst_lh.get("wf_det_net_pct")),
                "wf_det_dd_pct": _num(inst_lh.get("wf_det_dd_pct")),
                "wf_det_verdict": inst_lh.get("wf_det_verdict"),
                "decay_baseline": inst_lh.get("decay_baseline"),
                "source": f"{LONG_HORIZON_REPORT}#instruments.{cfg['long_horizon_key']}",
            }
        provenance.append(
            {
                "file": LONG_HORIZON_REPORT,
                "role": f"long-horizon baselines ({cfg['long_horizon_key']})",
            }
        )
    if cfg.get("swap_evidence"):
        provenance.append({"file": str(cfg["swap_evidence"]), "role": "swap specification evidence"})
    if isinstance(cfg.get("arbitration"), dict):
        provenance.append({"file": str(cfg["arbitration"]["file"]), "role": "multi-sleeve arbitration"})
    provenance.append({"file": str(cfg["h4_parquet"]), "role": "H4 closes (correlation matrix, portfolio tab)"})

    honesty = _honesty_flags(core, drop, swap, profile_rel)
    verdict = core.get("verdict") or ("NO_DATA" if not profile else "UNKNOWN")

    strategy: dict[str, Any] = {
        "mae_mfe_scatter": {
            "status": "NO_DATA",
            "reason": "per-trade MAE/MFE rows are not persisted; only aggregate report correlations exist",
            "report_correlations": {
                "profits_mfe": report_summary.get("corr_profits_mfe") if report_ok else None,
                "profits_mae": report_summary.get("corr_profits_mae") if report_ok else None,
                "mfe_mae": report_summary.get("corr_mfe_mae") if report_ok else None,
                "source": report.get("source") if report_ok else None,
            },
        },
        "regime_edge_3d": _regime_3d(regime_stats, regime_source),
        "exit_efficiency": {
            "status": "OK" if report_ok else "NO_DATA",
            "buckets": report.get("exit_buckets") if report_ok else [],
            "reason": None if report_ok else report.get("reason"),
            "source": report.get("source") if report_ok else None,
        },
        "arbitration": arbitration,
        "regime_bars": {
            "status": "OK" if regime_stats else "NO_DATA",
            "stats": regime_stats,
            "reason": None if regime_stats else "no regime_stats block",
            "source": regime_source or "",
        },
        "session": {
            "status": "NO_DATA",
            "reason": "session attribution not persisted; MT5 report timestamps use an unpinned broker timezone",
        },
        "rolling_expectancy": {
            "status": "NO_DATA",
            "reason": "no per-trade R time series persisted; decay baseline shown as static reference only",
            "decay_baseline": None,
        },
    }
    # Decay baseline lives on long-horizon baselines (mean_r / std_r) - read if present.
    if lh_block["status"] == "OK":
        decay = _dict(lh_block.get("decay_baseline"))
        if decay:
            strategy["rolling_expectancy"]["decay_baseline"] = {
                "mu_bt": _num(decay.get("mean_r")),
                "sigma_bt": _num(decay.get("std_r")),
                "source": f"{LONG_HORIZON_REPORT}#instruments.{cfg['long_horizon_key']}.decay_baseline",
            }

    backtest: dict[str, Any] = {
        "honesty": honesty,
        "selection_bias": selection_bias,
        "long_horizon": lh_block,
        "era_split": {
            "status": "OK" if era_rows else "NO_DATA",
            "rows": era_rows,
            "reason": None if era_rows else "no era statistics persisted for this instrument",
            "source": era_source,
        },
        "drop": drop,
        "plateau_surface": {
            "status": "NO_DATA",
            "reason": (
                "no parameter-grid surface artifact is persisted (only scalar plateau_score in profile JSON)"
            ),
            "plateau_score": core.get("plateau_score"),
            "strict_plateau_passed": core.get("plateau_passed"),
            "source": profile_rel,
        },
        "equity_path": (
            {**report["equity"], "source": report["source"]}
            if report_ok
            else {"status": "NO_DATA", "reason": report.get("reason")}
        ),
        "cost_waterfall": (
            {**report["waterfall"], "source": report["source"]}
            if report_ok
            else {"status": "NO_DATA", "reason": report.get("reason")}
        ),
        "mc_bootstrap": (
            {**report["bootstrap"], "source": report["source"]}
            if report_ok
            else {"status": "NO_DATA", "reason": report.get("reason")}
        ),
        "monthly_returns": (
            {**report["monthly"], "source": report["source"]}
            if report_ok
            else {"status": "NO_DATA", "reason": report.get("reason")}
        ),
        "trade_ledger": (
            {
                **report["ledger"],
                "source": report["source"],
                "positions": report["positions_count"],
                "out_deals": report["out_deals"],
                "trades_reported": report["trades_reported"],
                "trades_parity": report["trades_parity"],
            }
            if report_ok
            else {"status": "NO_DATA", "reason": report.get("reason")}
        ),
        "report_summary": report_summary if report_ok else None,
        "report_status": {"status": report.get("status"), "source": report.get("source"), "reason": report.get("reason")},
    }

    return {
        "selector": selector,
        "instrument_id": instrument_id,
        "display": cfg["display"],
        "status": {
            "verdict": verdict,
            "verdict_source": f"{profile_rel}",
            "swap": swap["status"],
        },
        "provenance": provenance,
        "strategy": strategy,
        "backtest": backtest,
    }


def build_payload(
    root: Path,
    *,
    generated_at: str | None = None,
    n_paths: int = MC_DEFAULT_PATHS,
    block: int = MC_DEFAULT_BLOCK,
    seed: int = MC_DEFAULT_SEED,
    include_anatomy: bool = True,
) -> dict[str, Any]:
    """Assemble the full read-only dashboard payload from repository artifacts."""
    from scripts.dashboard.anatomy import compute_all_anatomy

    runtime = _load_runtime_db(root)
    state = _read_state_md(root)
    instruments = {
        selector: build_instrument(
            root, selector, n_paths=n_paths, block=block, seed=seed
        )
        for selector in INSTRUMENT_ORDER
    }
    anatomy_map = compute_all_anatomy(root) if include_anatomy else {}
    for selector, inst in instruments.items():
        an_raw = anatomy_map.get(selector)
        an: dict[str, Any] = an_raw if isinstance(an_raw, dict) else {"status": "NO_DATA", "reason": "anatomy disabled"}
        inst["anatomy"] = an
        if an.get("status") != "OK":
            continue
        active = cast(dict[str, Any], an["active"])
        if active.get("status") != "OK":
            continue
        pts = active["scatter_points"]
        inst["strategy"]["mae_mfe_scatter"] = {
            "status": "OK",
            "points": pts,
            "quantiles": active["mae_mfe_quantiles"],
            "runner_chokehold": active["runner_chokehold"],
            "paired_comparison": an.get("paired_comparison"),
            "report_correlations": inst["strategy"]["mae_mfe_scatter"]["report_correlations"],
            "source": f"{an['source_parquet']} ({an['spec_label']})",
        }
        inst["strategy"]["regime_edge_3d"] = {
            "status": "OK",
            "mode": "trade_level",
            "points": [
                {
                    "x": p["adx"],
                    "y": p["mfe"],
                    "z": p["net_r"],
                    "hold": p["hold"],
                    "atr_ratio": p["atr_ratio"],
                    "exit": p["exit"],
                    "era": p["era"],
                    "label": f"{p['exit']} · ADX={p['adx']} · MFE={p['mfe']}R · hold={p['hold']}b",
                }
                for p in pts
            ],
            "x_label": "ADX(14)",
            "y_label": "MFE in-trade (R)",
            "z_label": "Net 1x R",
            "source": f"{an['source_parquet']} ({an['spec_label']})",
            "caveat": "Zero-lookahead trade simulation on historical parquet (not live fills).",
        }
        inst["strategy"]["anatomy_exits"] = {
            "status": "OK",
            "buckets": active["exit_buckets"],
            "runner_chokehold": active["runner_chokehold"],
            "source": f"{an['source_parquet']} ({an['spec_label']})",
        }
        inst["strategy"]["session"] = {
            "status": "OK",
            "rows": active["sessions_utc"],
            "source": f"{an['source_parquet']} (UTC entry hour)",
        }
        inst["strategy"]["rolling_expectancy"] = {
            **active["rolling_expectancy"],
            "decay_baseline": inst["strategy"]["rolling_expectancy"].get("decay_baseline"),
            "source": f"{an['source_parquet']} ({an['spec_label']})",
        }
        grid = an.get("plateau_grid_dev")
        if isinstance(grid, dict) and grid.get("status") == "OK":
            inst["backtest"]["plateau_surface"] = {
                **grid,
                "plateau_score": inst["backtest"]["plateau_surface"].get("plateau_score"),
                "strict_plateau_passed": inst["backtest"]["plateau_surface"].get("strict_plateau_passed"),
                "source": f"{an['source_parquet']} (DEV 2020-2023 only)",
            }
        inst["backtest"]["equity_1x_3x_r"] = {
            **active["equity_1x_3x_r"],
            "spec_label": an["spec_label"],
            "source": an["source_parquet"],
        }
        inst["backtest"]["cost_waterfall_r"] = {
            "status": "OK",
            **active["cost_waterfall_r"],
            "cost_model": an["cost_model"],
            "source": an["source_parquet"],
        }

    demo = _build_demo(root, runtime)
    real = _build_real(runtime)
    return {
        "meta": {
            "generated_utc": generated_at
            or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generator": "scripts/render_quant_dashboard.py",
            "phase": state.get("phase"),
            "mode": state.get("mode"),
            "instrument_order": INSTRUMENT_ORDER,
            "mc_params": {"paths": n_paths, "block": block, "seed": seed},
            "disclaimer": (
                "Read-only diagnostic lab. Backtest / Strategy Tester figures are simulations, "
                "not live performance and not investment advice. No orders, no signals, no LLM."
            ),
        },
        "portfolio": {
            "demo": demo,
            "real": real,
            "correlation": _correlation_matrix(root),
            "exposure": _build_exposure(root, runtime),
        },
        "instruments": instruments,
    }
