# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false
"""Append-only history recorder and static HTML rebuilder for AETERNA Visual Diagnostic Lab.

Quick 1-line auto-update hook for any new strategy/backtest/research script::

    from scripts.lab_history import record_and_rebuild_lab

    record_and_rebuild_lab(
        root=args.root.resolve(),
        script_name="scripts/my_new_strategy.py",
        strategy_id="MY_STRAT_V1",
        broker_venue="fundingpips_50k",
        report=report_dict,
        source_artifact=str(args.out),
    )

Features:
- Append-only immutable ledger at ``data/lab_history/runs.jsonl`` plus optional
  per-run snapshot files under ``data/lab_history/runs/<run_id>.json``.
- Payload-hash deduplication so repeated ``--backfill-existing`` or ``--rebuild``
  never overwrite history or create duplicate rows.
- Strict fail-safe hook wrapper: errors while recording/rebuilding are logged
  explicitly (logger + stderr) and NEVER silently swallowed or allowed to break
  the primary backtest/research script exit code.
- Zero background daemon or watcher: rebuilds run deterministically once when a
  script finishes.
- ZERO-DUMMY: missing metrics remain ``None`` and render as ``N/A`` in HTML.

CLI usage::

    uv run python scripts/lab_history.py --backfill-existing --rebuild
    uv run python scripts/lab_history.py --rebuild
    uv run python scripts/lab_history.py --serve --port 8765
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import yaml

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

LOGGER = logging.getLogger("aeterna.lab_history")

SCHEMA_VERSION = "1.0.0"
WIB_TZ = timezone(timedelta(hours=7), name="WIB")

DEFAULT_HISTORY_REL = Path("data/lab_history")
DEFAULT_RUNS_REL = DEFAULT_HISTORY_REL / "runs.jsonl"
DEFAULT_DETAILS_DIR_REL = DEFAULT_HISTORY_REL / "runs"
DEFAULT_CACHE_PAYLOAD_REL = DEFAULT_HISTORY_REL / "latest_lab_payload.json"
DEFAULT_HTML_REL = Path("docs/dashboard/aeterna_lab.html")

CANONICAL_SLEEVES: tuple[str, ...] = ("XAUUSD", "NDX100", "BTCUSD", "USDJPY")
_SLEEVE_ALIAS: dict[str, str] = {
    "XAUUSD": "XAUUSD",
    "XAUUSDm": "XAUUSD",
    "USTECm": "NDX100",
    "NAS100": "NDX100",
    "NDX100": "NDX100",
    "BTCUSD": "BTCUSD",
    "BTCUSDm": "BTCUSD",
    "USDJPY": "USDJPY",
    "USDJPYm": "USDJPY",
}

_WP_SPECS: tuple[tuple[str, str], ...] = (
    ("WP-1", "Watchdog port, drawdown ratio, gate forwarding & MT5 guards"),
    ("WP-2", "Broker/account DB isolation, WAL backup & deal reconcile"),
    ("WP-3", "DST-aware FundingPips watchdog rules & static max DD"),
    ("WP-4", "Fail-closed news blackout, JPY coverage & ±10m exit guard"),
    ("WP-5", "FundingPips overlay, live MT5 AdapterContract & intraday flat"),
    ("WP-6", "4-sleeve runtime wiring, H1 Loop B & tick_value_loss hardening"),
    ("WP-7", "Local non-VPS reconnect resilience & magic/partial_closed state"),
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_wib(dt: datetime) -> str:
    return dt.astimezone(WIB_TZ).strftime("%Y-%m-%dT%H:%M:%S+07:00")


def _parse_timestamp_utc(value: Any, fallback_path: Path | None = None) -> datetime:
    """Parse an ISO-8601 UTC string strictly; fallback to source file mtime (never fake)."""
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC)
        except ValueError:
            pass
    if fallback_path is not None and fallback_path.exists():
        return datetime.fromtimestamp(fallback_path.stat().st_mtime, tz=UTC)
    return _utc_now()


def _safe_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        return fval if math.isfinite(fval) else None
    return None


def _safe_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float) and math.isfinite(val):
        return int(val)
    return None


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        obj, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )


def _compute_payload_hash(record_body: dict[str, Any]) -> str:
    """Deterministic SHA-256 over immutable semantic fields (ignores run_id/detail_file)."""
    hash_input = {
        "timestamp_utc": record_body.get("timestamp_utc"),
        "script_name": record_body.get("script_name"),
        "strategy_id": record_body.get("strategy_id"),
        "broker_venue": record_body.get("broker_venue"),
        "cost_config": record_body.get("cost_config"),
        "verdict": record_body.get("verdict"),
        "metrics": record_body.get("metrics"),
        "honesty_flags": record_body.get("honesty_flags"),
        "source_artifact": record_body.get("source_artifact"),
    }
    return hashlib.sha256(_canonical_json(hash_input).encode("utf-8")).hexdigest()[:20]


def _slug(text: str, max_len: int = 32) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", text).strip("_").lower()
    return (cleaned or "run")[:max_len]


def _normalize_sleeve(name: str) -> str:
    return _SLEEVE_ALIAS.get(name, name)


def _git_info(root: Path) -> tuple[str, str]:
    """Read HEAD short SHA and branch deterministically; return UNKNOWN if unavailable."""
    commit = "UNKNOWN"
    branch = "UNKNOWN"
    try:
        r_sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if r_sha.returncode == 0 and r_sha.stdout.strip():
            commit = r_sha.stdout.strip()
        r_br = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if r_br.returncode == 0 and r_br.stdout.strip():
            branch = r_br.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return commit, branch


def _collect_wp_status(root: Path) -> list[dict[str, str]]:
    """Derive WP-1..WP-7 completion state honestly from repo git commit log."""
    commits_by_wp: dict[str, dict[str, str]] = {}
    try:
        proc = subprocess.run(
            ["git", "log", "-n", "60", "--pretty=format:%h|%cs|%s"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                parts = line.split("|", 2)
                if len(parts) != 3:
                    continue
                sha, date_str, subject = parts
                m = re.search(r"\bwp[-_ ]?([1-7])\b", subject, flags=re.IGNORECASE)
                if m:
                    key = f"WP-{m.group(1)}"
                    if key not in commits_by_wp:
                        commits_by_wp[key] = {
                            "commit": sha,
                            "date": date_str,
                            "subject": subject,
                        }
    except (OSError, subprocess.SubprocessError):
        pass

    out: list[dict[str, str]] = []
    for wp_id, label in _WP_SPECS:
        hit = commits_by_wp.get(wp_id)
        if hit:
            out.append(
                {
                    "id": wp_id,
                    "label": label,
                    "status": "COMMITTED",
                    "commit": hit["commit"],
                    "date": hit["date"],
                    "subject": hit["subject"],
                }
            )
        else:
            out.append(
                {
                    "id": wp_id,
                    "label": label,
                    "status": "NOT_FOUND",
                    "commit": "N/A",
                    "date": "N/A",
                    "subject": "",
                }
            )
    return out


def _as_dict(val: Any) -> dict[str, Any]:
    return cast(dict[str, Any], val) if isinstance(val, dict) else {}


def _as_list(val: Any) -> list[Any]:
    return cast(list[Any], val) if isinstance(val, list) else []


def _read_yaml_safe(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
        return cast(dict[str, Any], data) if isinstance(data, dict) else None
    except (OSError, yaml.YAMLError):
        return None


def _load_ssot_thresholds(root: Path) -> dict[str, Any]:
    """Load guardrail thresholds from SSOT YAML configs (never fabricate magic constants)."""
    fp_doc = _read_yaml_safe(root / "config" / "cost_models_fundingpips_50k.yaml") or {}
    gates_doc = _read_yaml_safe(root / "config" / "validation_gates.yaml") or {}
    rules = _as_dict(fp_doc.get("challenge_rules_50k"))
    modes = _as_dict(gates_doc.get("modes"))
    sleeve_gate = _as_dict(modes.get("PORTFOLIO_SLEEVE_GATE"))
    assumptions: list[str] = []
    insts = _as_dict(fp_doc.get("instruments"))
    seen: set[str] = set()
    for blk in insts.values():
        bdict = _as_dict(blk)
        src = bdict.get("slippage_source")
        if isinstance(src, str) and src and src not in seen:
            seen.add(src)
            assumptions.append(src)
    return {
        "p95_dd_target_pct": _safe_float(rules.get("internal_p95_dd_target_pct")),
        "daily_loss_cap_pct": _safe_float(rules.get("internal_daily_loss_cap_pct")),
        "prop_max_daily_loss_usd": _safe_float(rules.get("max_daily_loss_usd")),
        "prop_max_total_loss_usd": _safe_float(rules.get("max_total_loss_usd")),
        "prop_initial_balance_usd": _safe_float(rules.get("initial_balance_usd")),
        "max_daily_corr": _safe_float(sleeve_gate.get("max_daily_corr")),
        "fundingpips_probe_status": fp_doc.get("probe_status"),
        "slippage_assumptions": assumptions,
    }


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        obj: Any = json.loads(path.read_text(encoding="utf-8"))
        return cast(dict[str, Any], obj) if isinstance(obj, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _rel_or_str(path: Path | str | None, root: Path) -> str | None:
    if path is None:
        return None
    p = Path(path)
    try:
        return p.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(p).replace("\\", "/")


def _extract_slippage_flags(root: Path, broker_venue: str) -> list[str]:
    flags: list[str] = []
    if "fundingpips" in broker_venue.lower():
        fp_doc = _read_yaml_safe(root / "config" / "cost_models_fundingpips_50k.yaml")
        if fp_doc is None:
            return ["SLIPPAGE:CONFIG_MISSING"]
        insts = _as_dict(fp_doc.get("instruments"))
        sources = sorted(
            {
                str(bdict.get("slippage_source"))
                for blk in insts.values()
                for bdict in (_as_dict(blk),)
                if bdict.get("slippage_source")
            }
        )
        for src in sources:
            flags.append(f"SLIPPAGE:{src}")
    return flags


def _extract_is_oos_flags_from_summary(summary_doc: dict[str, Any] | None) -> list[str]:
    if summary_doc is None:
        return []
    flags: list[str] = []
    insts = _as_dict(summary_doc.get("instruments"))
    for sym, blk in insts.items():
        bdict = _as_dict(blk)
        for hf_raw in _as_list(bdict.get("honesty_flags")):
            hf = _as_dict(hf_raw)
            if hf.get("id") == "is_oos_drop_gt_50" and hf.get("triggered") is True:
                norm = _normalize_sleeve(str(sym))
                val = _safe_float(hf.get("value"))
                val_txt = f"{val:+.2f}%" if val is not None else "triggered"
                flags.append(f"IS_OOS_DROP_GT_50:{norm}({val_txt})")
    return flags


def _normalize_profile_metrics(prof: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(prof, dict):
        return {}
    gm_all = _as_dict(prof.get("green_months_all"))
    gm_22 = _as_dict(prof.get("green_months_2025_2026_22m"))
    risk_raw = prof.get("risk_pct")
    yearly_raw = prof.get("yearly")
    return {
        "mode": prof.get("mode"),
        "risk_pct": cast(dict[str, Any], risk_raw)
        if isinstance(risk_raw, dict)
        else None,
        "total_trades": _safe_int(prof.get("total_trades")),
        "trades_per_week": _safe_float(prof.get("trades_per_week")),
        "final_equity_usd": _safe_float(prof.get("final_equity_usd")),
        "net_profit_pct": _safe_float(prof.get("net_profit_pct")),
        "cagr_pct": _safe_float(prof.get("cagr_pct")),
        "profit_factor": _safe_float(
            prof.get("profit_factor_trade") or prof.get("profit_factor")
        ),
        "recovery_factor": _safe_float(prof.get("recovery_factor")),
        "max_empirical_dd_pct": _safe_float(prof.get("max_empirical_dd_pct")),
        "mc_p95_max_dd_pct": _safe_float(prof.get("mc_p95_max_dd_pct")),
        "mc_p99_daily_loss_pct": _safe_float(prof.get("mc_p99_daily_loss_pct")),
        "mc_median_net_pct": _safe_float(prof.get("mc_median_net_pct")),
        "green_months_pct": _safe_float(gm_all.get("pct_green")),
        "green_months_22m_pct": _safe_float(gm_22.get("pct_green")),
        "pass_p95_dd_lt_6": prof.get("pass_p95_dd_lt_6"),
        "pass_daily_loss_lt_2": prof.get("pass_daily_loss_lt_2"),
        "yearly": cast(dict[str, Any], yearly_raw)
        if isinstance(yearly_raw, dict)
        else None,
    }


def _normalize_sleeve_block(
    sleeves_raw: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    if not isinstance(sleeves_raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for raw_key, blk_raw in sleeves_raw.items():
        if not isinstance(blk_raw, dict):
            continue
        blk = cast(dict[str, Any], blk_raw)
        key = _normalize_sleeve(str(raw_key))
        os_blk = _as_dict(blk.get("oos_summary")) or blk
        out[key] = {
            "source_symbol": raw_key,
            "venue_symbol": blk.get("symbol") or raw_key,
            "rt_bps": _safe_float(blk.get("rt_bps")),
            "n_trades": _safe_int(os_blk.get("n_trades")),
            "mean_net_1x_r": _safe_float(os_blk.get("mean_net_1x_r")),
            "sum_net_1x_r": _safe_float(os_blk.get("sum_net_1x_r")),
            "mean_swap_r": _safe_float(os_blk.get("mean_swap_r")),
            "pf_1x": _safe_float(os_blk.get("pf_1x")),
            "win_rate_pct": _safe_float(os_blk.get("win_rate_pct")),
        }
    return out


def _compute_weighted_mean_r(sleeves: dict[str, dict[str, Any]]) -> float | None:
    total_n = 0
    total_sum = 0.0
    for s in sleeves.values():
        n = _safe_int(s.get("n_trades"))
        sm = _safe_float(s.get("sum_net_1x_r"))
        mr = _safe_float(s.get("mean_net_1x_r"))
        if n is not None and n > 0:
            if sm is not None:
                total_sum += sm
                total_n += n
            elif mr is not None:
                total_sum += mr * n
                total_n += n
    if total_n <= 0:
        return None
    return round(total_sum / total_n, 4)


def _compute_weighted_swap_r(sleeves: dict[str, dict[str, Any]]) -> float | None:
    total_n = 0
    total_sw = 0.0
    for s in sleeves.values():
        n = _safe_int(s.get("n_trades"))
        sw = _safe_float(s.get("mean_swap_r"))
        if n is not None and n > 0 and sw is not None:
            total_sw += sw * n
            total_n += n
    if total_n <= 0:
        return None
    return round(total_sw / total_n, 4)


def _extract_portfolio_from_profiles(
    profiles: dict[str, Any], primary_key: str | None = None
) -> dict[str, Any]:
    norm_profiles = {
        pname: _normalize_profile_metrics(cast(dict[str, Any], pblk))
        for pname, pblk in profiles.items()
        if isinstance(pblk, dict)
    }
    chosen_name = primary_key
    if chosen_name is None or chosen_name not in norm_profiles:
        for cand in (
            "adjusted_012_cons",
            "adjusted_012_target",
            "conservative",
            "balanced",
        ):
            if cand in norm_profiles:
                chosen_name = cand
                break
        if chosen_name is None and norm_profiles:
            chosen_name = next(iter(norm_profiles))
    primary = norm_profiles.get(chosen_name, {}) if chosen_name else {}
    return {
        "primary_profile": chosen_name,
        "portfolio": primary,
        "profiles": norm_profiles,
    }


def extract_records_from_report(
    *,
    root: Path,
    script_name: str,
    strategy_id: str,
    broker_venue: str,
    report: dict[str, Any],
    source_artifact: str | None = None,
    cost_config: str | None = None,
    timestamp_utc: str | None = None,
    fallback_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Normalize a known or generic AETERNA report dict into one or more history specs."""
    meta = _as_dict(report.get("meta"))
    ts_dt = _parse_timestamp_utc(
        timestamp_utc or meta.get("generated_utc"), fallback_path
    )
    ts_utc = _format_utc(ts_dt)
    ts_wib = _format_wib(ts_dt)
    rel_src = _rel_or_str(source_artifact, root) if source_artifact else None

    # 1. compare_exness_vs_prop_4sleeve.py (complete report with exness + prop_50k + optional btc sensitivity)
    if (
        "exness" in report
        and "prop_50k" in report
        and isinstance(report["exness"], dict)
    ):
        broker_id = str(meta.get("broker_id") or broker_venue or "prop").lower()
        specs: list[dict[str, Any]] = []
        venue_entries: list[tuple[str, str, str, dict[str, Any], list[str]]] = [
            (
                "exness",
                f"{strategy_id}_EXNESS",
                _rel_or_str(meta.get("exness_yaml"), root) or "config/cost_models.yaml",
                _as_dict(report.get("exness")),
                ["VENUE:EXNESS_BASELINE"],
            ),
            (
                f"{broker_id}_50k",
                f"{strategy_id}_{broker_id.upper()}_50K",
                _rel_or_str(meta.get("prop_yaml"), root)
                or f"config/cost_models_{broker_id}_50k.yaml",
                _as_dict(report.get("prop_50k")),
                _extract_slippage_flags(root, broker_id),
            ),
        ]
        if isinstance(report.get("prop_50k_btc_sensitivity"), dict):
            sens_blk = _as_dict(report.get("prop_50k_btc_sensitivity"))
            sens_bps = sens_blk.get("btc_commission_bps_rt")
            venue_entries.append(
                (
                    f"{broker_id}_50k_btc{sens_bps}bps",
                    f"{strategy_id}_{broker_id.upper()}_BTC_SENS",
                    _rel_or_str(meta.get("prop_yaml"), root)
                    or f"config/cost_models_{broker_id}_50k.yaml",
                    sens_blk,
                    [
                        *_extract_slippage_flags(root, broker_id),
                        f"SENSITIVITY:BTC_COMM_{sens_bps}BPS_RT",
                    ],
                )
            )
        for v_id, s_id, c_cfg, blk, extra_flags in venue_entries:
            sleeves = _normalize_sleeve_block(_as_dict(blk.get("sleeves")))
            prof_info = _extract_portfolio_from_profiles(
                _as_dict(blk.get("profiles")),
                primary_key="adjusted_012_cons",
            )
            p_metrics = dict(prof_info["portfolio"])
            p_metrics["mean_r"] = _compute_weighted_mean_r(sleeves)
            p_metrics["mean_swap_r"] = _compute_weighted_swap_r(sleeves)
            specs.append(
                {
                    "timestamp_utc": ts_utc,
                    "timestamp_wib": ts_wib,
                    "script_name": script_name,
                    "strategy_id": s_id,
                    "broker_venue": v_id,
                    "cost_config": c_cfg,
                    "verdict": str(report.get("status") or "UNKNOWN"),
                    "source_artifact": rel_src,
                    "metrics": {
                        "primary_profile": prof_info["primary_profile"],
                        "portfolio": p_metrics,
                        "profiles": prof_info["profiles"],
                        "sleeves": sleeves,
                        "series": None,  # No trade/daily equity curve array stored in this JSON
                    },
                    "honesty_flags": extra_flags,
                    "detail_payload": {
                        "meta": meta,
                        "status": report.get("status"),
                        "venue_block": blk,
                    },
                }
            )
        return specs

    # 2. Prop comparison incomplete (e.g. NEEDS_PROP_PROBE / NEEDS_FTMO_PROBE)
    if str(report.get("status", "")).startswith("NEEDS_"):
        return [
            {
                "timestamp_utc": ts_utc,
                "timestamp_wib": ts_wib,
                "script_name": script_name,
                "strategy_id": strategy_id,
                "broker_venue": broker_venue,
                "cost_config": cost_config
                or _rel_or_str(meta.get("prop_yaml") or meta.get("ftmo_yaml"), root),
                "verdict": str(report.get("status")),
                "source_artifact": rel_src,
                "metrics": {
                    "primary_profile": None,
                    "portfolio": {
                        "missing_fields_count": _safe_int(
                            report.get("missing_fields_count")
                        )
                    },
                    "profiles": {},
                    "sleeves": {},
                    "series": None,
                },
                "honesty_flags": ["INCOMPLETE_BROKER_SPECS_NO_DUMMY_NUMBERS"],
                "detail_payload": report,
            }
        ]

    # 3. simulate_4sleeve_portfolio.py
    if "portfolios_4sleeve" in report and isinstance(
        report["portfolios_4sleeve"], dict
    ):
        cfg_key = "4S_ARCH06_LONG_SHORT_BE_TRAIL_1_5"
        p4_all = report["portfolios_4sleeve"]
        cfg = p4_all.get(cfg_key) if isinstance(p4_all.get(cfg_key), dict) else None
        if cfg is None and p4_all:
            cfg_key = next(iter(p4_all))
            cfg = p4_all[cfg_key] if isinstance(p4_all[cfg_key], dict) else {}
        profs_comp: dict[str, Any] = {}
        if isinstance(cfg, dict) and isinstance(cfg.get("profiles"), dict):
            for pname, pblk in cfg["profiles"].items():
                if isinstance(pblk, dict) and isinstance(pblk.get("compounding"), dict):
                    profs_comp[pname] = pblk["compounding"]
        prof_info = _extract_portfolio_from_profiles(
            profs_comp, primary_key="adjusted_012_cons"
        )
        verdict = (
            "PASS"
            if (isinstance(cfg, dict) and cfg.get("corr_gate_pass") is True)
            else "REVIEW"
        )
        flags: list[str] = []
        if meta.get("caveat"):
            flags.append("USDJPY_RANDOM_SIGN_CI95_SPANS_ZERO")
        return [
            {
                "timestamp_utc": ts_utc,
                "timestamp_wib": ts_wib,
                "script_name": script_name,
                "strategy_id": cfg_key or strategy_id,
                "broker_venue": broker_venue,
                "cost_config": cost_config or "config/cost_models.yaml",
                "verdict": verdict,
                "source_artifact": rel_src,
                "metrics": {
                    "primary_profile": prof_info["primary_profile"],
                    "portfolio": {
                        **prof_info["portfolio"],
                        "max_abs_pairwise_corr": _safe_float(
                            cfg.get("max_abs_pairwise_corr")
                        )
                        if isinstance(cfg, dict)
                        else None,
                        "corr_gate_pass": cfg.get("corr_gate_pass")
                        if isinstance(cfg, dict)
                        else None,
                        "era_start_utc": meta.get("era_start_utc"),
                        "era_end_utc": meta.get("era_end_utc"),
                    },
                    "profiles": prof_info["profiles"],
                    "sleeves": {},
                    "series": None,
                },
                "honesty_flags": flags,
                "detail_payload": {
                    "meta": meta,
                    "selected_config": cfg_key,
                    "max_abs_pairwise_corr": cfg.get("max_abs_pairwise_corr")
                    if isinstance(cfg, dict)
                    else None,
                    "profiles": cfg.get("profiles") if isinstance(cfg, dict) else {},
                },
            }
        ]

    # 4. simulate_3sleeve_portfolio.py
    if "strategy_return_correlation" in report and "profiles" in report:
        sleeves = _normalize_sleeve_block(report.get("sleeves"))
        profs_comp = {}
        for pname, pblk in (report.get("profiles") or {}).items():
            if isinstance(pblk, dict) and isinstance(pblk.get("compounding"), dict):
                profs_comp[pname] = pblk["compounding"]
        prof_info = _extract_portfolio_from_profiles(
            profs_comp, primary_key="conservative"
        )
        p_metrics = dict(prof_info["portfolio"])
        p_metrics["mean_r"] = _compute_weighted_mean_r(sleeves)
        p_metrics["mean_swap_r"] = _compute_weighted_swap_r(sleeves)
        cr = report.get("strategy_return_correlation", {})
        p_metrics["ustec_x_btc_daily_corr"] = (
            _safe_float(cr.get("ustec_x_btc_daily_corr"))
            if isinstance(cr, dict)
            else None
        )
        return [
            {
                "timestamp_utc": ts_utc,
                "timestamp_wib": ts_wib,
                "script_name": script_name,
                "strategy_id": strategy_id,
                "broker_venue": broker_venue,
                "cost_config": cost_config
                or str(meta.get("cost_ssot") or "config/cost_models.yaml"),
                "verdict": "PASS"
                if (
                    isinstance(cr, dict)
                    and cr.get("ustec_x_btc_below_threshold") is True
                )
                else "REVIEW",
                "source_artifact": rel_src,
                "metrics": {
                    "primary_profile": prof_info["primary_profile"],
                    "portfolio": p_metrics,
                    "profiles": prof_info["profiles"],
                    "sleeves": sleeves,
                    "series": None,
                },
                "honesty_flags": ["BASELINE_3SLEEVE_NO_USDJPY"],
                "detail_payload": report,
            }
        ]

    # 5. forensic_audit.py
    if "findings" in report and "counts" in report:
        counts = (
            report.get("counts", {}) if isinstance(report.get("counts"), dict) else {}
        )
        findings = (
            report.get("findings", [])
            if isinstance(report.get("findings"), list)
            else []
        )
        flags = [
            f"{f.get('severity')}:{f.get('check')}:{str(f.get('title', ''))[:90]}"
            for f in findings
            if isinstance(f, dict) and f.get("severity") == "CRITICAL"
        ]
        return [
            {
                "timestamp_utc": ts_utc,
                "timestamp_wib": ts_wib,
                "script_name": script_name,
                "strategy_id": strategy_id,
                "broker_venue": broker_venue,
                "cost_config": cost_config or "read_only_audit",
                "verdict": str(report.get("verdict") or "UNKNOWN"),
                "source_artifact": rel_src,
                "metrics": {
                    "primary_profile": None,
                    "portfolio": {
                        "critical_count": _safe_int(counts.get("critical")),
                        "warn_count": _safe_int(counts.get("warn")),
                        "total_findings": _safe_int(counts.get("total")),
                    },
                    "profiles": {},
                    "sleeves": {},
                    "series": None,
                },
                "honesty_flags": flags,
                "detail_payload": report,
            }
        ]

    # 6. falsify_usdjpy_h4.py
    if "overall_verdict" in report and "variants" in report:
        variants = _as_list(report.get("variants"))
        best_id = report.get("best_winner_id")
        best = next(
            (
                v
                for v in variants
                if isinstance(v, dict) and v.get("variant_id") == best_id
            ),
            variants[0] if variants and isinstance(variants[0], dict) else None,
        )
        sleeves: dict[str, dict[str, Any]] = {}
        flags = []
        if isinstance(best, dict):
            oos = (
                best.get("oos_2020_2026", {})
                if isinstance(best.get("oos_2020_2026"), dict)
                else {}
            )
            a1 = (
                oos.get("after_swap_1x", {})
                if isinstance(oos.get("after_swap_1x"), dict)
                else {}
            )
            sleeves["USDJPY"] = {
                "source_symbol": "USDJPYm",
                "venue_symbol": "USDJPYm",
                "variant_id": best.get("variant_id"),
                "rt_bps": _safe_float(
                    (meta.get("cost_model") or {}).get("total_rt_bps")
                )
                if isinstance(meta.get("cost_model"), dict)
                else None,
                "n_trades": _safe_int(oos.get("n_trades")),
                "mean_net_1x_r": _safe_float(a1.get("mean_r")),
                "sum_net_1x_r": _safe_float(a1.get("sum_r")),
                "mean_swap_r": _safe_float(oos.get("mean_swap_r")),
                "pf_1x": _safe_float(a1.get("pf")),
                "win_rate_pct": _safe_float(a1.get("win_rate_pct")),
            }
            ci_lo = _safe_float(oos.get("uplift_vs_random_sign_ci95_low"))
            if ci_lo is not None and ci_lo <= 0:
                flags.append("USDJPY_CI95_LOW_LE_0")
        return [
            {
                "timestamp_utc": ts_utc,
                "timestamp_wib": ts_wib,
                "script_name": script_name,
                "strategy_id": str(best_id or strategy_id),
                "broker_venue": broker_venue,
                "cost_config": cost_config
                or str(meta.get("cost_ssot") or "config/cost_models.yaml"),
                "verdict": str(report.get("overall_verdict") or "UNKNOWN"),
                "source_artifact": rel_src,
                "metrics": {
                    "primary_profile": None,
                    "portfolio": {
                        "total_trades": sleeves.get("USDJPY", {}).get("n_trades"),
                        "mean_r": sleeves.get("USDJPY", {}).get("mean_net_1x_r"),
                        "profit_factor": sleeves.get("USDJPY", {}).get("pf_1x"),
                        "mean_swap_r": sleeves.get("USDJPY", {}).get("mean_swap_r"),
                        "winners_count": _safe_int(report.get("winners_count")),
                    },
                    "profiles": {},
                    "sleeves": sleeves,
                    "series": None,
                },
                "honesty_flags": flags,
                "detail_payload": report,
            }
        ]

    # 7. research_btcusd_alpha.py
    if "instrument_id" in report and "stage3_walkforward" in report:
        s3 = (
            report.get("stage3_walkforward", {})
            if isinstance(report.get("stage3_walkforward"), dict)
            else {}
        )
        s4 = (
            report.get("stage4_monte_carlo", {})
            if isinstance(report.get("stage4_monte_carlo"), dict)
            else {}
        )
        sleeves = {
            "BTCUSD": {
                "source_symbol": "BTCUSDm",
                "venue_symbol": "BTCUSDm",
                "rt_bps": None,
                "n_trades": _safe_int(s3.get("n_oos")),
                "mean_net_1x_r": _safe_float(s3.get("wf_1x_r")),
                "sum_net_1x_r": None,
                "mean_swap_r": None,
                "pf_1x": None,
                "win_rate_pct": None,
            }
        }
        return [
            {
                "timestamp_utc": ts_utc,
                "timestamp_wib": ts_wib,
                "script_name": script_name,
                "strategy_id": strategy_id,
                "broker_venue": broker_venue,
                "cost_config": cost_config or "config/cost_models.yaml",
                "verdict": str(report.get("verdict") or "UNKNOWN"),
                "source_artifact": rel_src,
                "metrics": {
                    "primary_profile": None,
                    "portfolio": {
                        "total_trades": _safe_int(s3.get("n_oos")),
                        "mean_r": _safe_float(s3.get("wf_1x_r")),
                        "mc_p95_max_dd_pct": _safe_float(s4.get("p95_max_dd_pct")),
                    },
                    "profiles": {},
                    "sleeves": sleeves,
                    "series": None,
                },
                "honesty_flags": [],
                "detail_payload": report,
            }
        ]

    # 8. recalibrate_symmetrical.py
    if "XAUUSDm" in report and "USTECm" in report and "BTCUSDm" in report:
        sleeves = {}
        mapping = (
            ("XAUUSD", "XAUUSDm", (report.get("XAUUSDm") or {}).get("result")),
            (
                "NDX100",
                "USTECm",
                (report.get("USTECm") or {}).get("hard_intraday_flat"),
            ),
            ("BTCUSD", "BTCUSDm", (report.get("BTCUSDm") or {}).get("squeeze_fixed")),
        )
        for norm, raw_sym, res_blk in mapping:
            if not isinstance(res_blk, dict):
                continue
            a1 = (
                res_blk.get("after_swap_1x", {})
                if isinstance(res_blk.get("after_swap_1x"), dict)
                else {}
            )
            cm = (report.get(raw_sym) or {}).get("cost_model", {})
            sleeves[norm] = {
                "source_symbol": raw_sym,
                "venue_symbol": raw_sym,
                "rt_bps": _safe_float(cm.get("rt_bps"))
                if isinstance(cm, dict)
                else None,
                "n_trades": _safe_int(res_blk.get("n_trades")),
                "mean_net_1x_r": _safe_float(a1.get("mean_r")),
                "sum_net_1x_r": _safe_float(a1.get("sum_r")),
                "mean_swap_r": _safe_float(res_blk.get("mean_swap_r")),
                "pf_1x": _safe_float(a1.get("pf")),
                "win_rate_pct": _safe_float(a1.get("win_rate_pct")),
            }
        return [
            {
                "timestamp_utc": ts_utc,
                "timestamp_wib": ts_wib,
                "script_name": script_name,
                "strategy_id": strategy_id,
                "broker_venue": broker_venue,
                "cost_config": cost_config
                or str(meta.get("cost_ssot") or "config/cost_models.yaml"),
                "verdict": "CALIBRATED",
                "source_artifact": rel_src,
                "metrics": {
                    "primary_profile": None,
                    "portfolio": {
                        "mean_r": _compute_weighted_mean_r(sleeves),
                        "mean_swap_r": _compute_weighted_swap_r(sleeves),
                        "total_trades": sum(
                            s["n_trades"] or 0 for s in sleeves.values()
                        )
                        or None,
                    },
                    "profiles": {},
                    "sleeves": sleeves,
                    "series": None,
                },
                "honesty_flags": [],
                "detail_payload": report,
            }
        ]

    # 9. diagnostic_summary.json
    if "instruments" in report and "portfolio" in report:
        sleeves = {}
        insts = report.get("instruments", {})
        if isinstance(insts, dict):
            for raw_sym, blk in insts.items():
                if not isinstance(blk, dict):
                    continue
                cw = (
                    blk.get("cost_waterfall_r", {})
                    if isinstance(blk.get("cost_waterfall_r"), dict)
                    else {}
                )
                n_tr = _safe_int(blk.get("n_trades"))
                net_1x = _safe_float(cw.get("net_1x_sum_r"))
                swap_sum = _safe_float(cw.get("swap_sum_r"))
                sleeves[_normalize_sleeve(str(raw_sym))] = {
                    "source_symbol": raw_sym,
                    "venue_symbol": raw_sym,
                    "rt_bps": None,
                    "n_trades": n_tr,
                    "mean_net_1x_r": round(net_1x / n_tr, 4)
                    if (net_1x is not None and n_tr)
                    else None,
                    "sum_net_1x_r": round(net_1x, 3) if net_1x is not None else None,
                    "mean_swap_r": round(swap_sum / n_tr, 4)
                    if (swap_sum is not None and n_tr)
                    else None,
                    "pf_1x": None,
                    "win_rate_pct": None,
                }
        flags = _extract_is_oos_flags_from_summary(report)
        return [
            {
                "timestamp_utc": ts_utc,
                "timestamp_wib": ts_wib,
                "script_name": script_name,
                "strategy_id": strategy_id,
                "broker_venue": broker_venue,
                "cost_config": cost_config or "config/cost_models.yaml",
                "verdict": "DIAGNOSTIC_OK" if not flags else "HONESTY_FLAGS_ACTIVE",
                "source_artifact": rel_src,
                "metrics": {
                    "primary_profile": None,
                    "portfolio": {
                        "mean_r": _compute_weighted_mean_r(sleeves),
                        "mean_swap_r": _compute_weighted_swap_r(sleeves),
                        "total_trades": sum(
                            s["n_trades"] or 0 for s in sleeves.values()
                        )
                        or None,
                    },
                    "profiles": {},
                    "sleeves": sleeves,
                    "series": None,
                },
                "honesty_flags": flags,
                "detail_payload": None,
            }
        ]

    # 10. Generic fallback (for any future strategy script calling the 1-line hook)
    verdict = str(
        report.get("verdict")
        or report.get("status")
        or report.get("overall_verdict")
        or "RECORDED"
    )
    raw_metrics = _as_dict(report.get("metrics"))
    portfolio_blk = _as_dict(raw_metrics.get("portfolio")) or raw_metrics
    sleeves_blk = _normalize_sleeve_block(
        raw_metrics.get("sleeves") or report.get("sleeves")
    )
    series_raw = raw_metrics.get("series")
    series_blk = (
        cast(dict[str, Any], series_raw) if isinstance(series_raw, dict) else None
    )
    extra_flags = _as_list(report.get("honesty_flags"))
    return [
        {
            "timestamp_utc": ts_utc,
            "timestamp_wib": ts_wib,
            "script_name": script_name,
            "strategy_id": strategy_id,
            "broker_venue": broker_venue,
            "cost_config": cost_config,
            "verdict": verdict,
            "source_artifact": rel_src,
            "metrics": {
                "primary_profile": raw_metrics.get("primary_profile"),
                "portfolio": portfolio_blk,
                "profiles": _as_dict(raw_metrics.get("profiles")),
                "sleeves": sleeves_blk,
                "series": series_blk,
            },
            "honesty_flags": [str(f) for f in extra_flags],
            "detail_payload": report,
        }
    ]


def load_runs(root: Path, runs_path: Path | None = None) -> list[dict[str, Any]]:
    """Read all append-only records from runs.jsonl safely (skip malformed blank lines)."""
    rp = runs_path if runs_path is not None else root / DEFAULT_RUNS_REL
    if not rp.exists():
        return []
    records: list[dict[str, Any]] = []
    for line_no, raw in enumerate(rp.read_text(encoding="utf-8").splitlines(), start=1):
        txt = raw.strip()
        if not txt:
            continue
        try:
            obj = json.loads(txt)
            if isinstance(obj, dict):
                records.append(obj)
        except json.JSONDecodeError as exc:
            LOGGER.warning("Skipping corrupt JSONL line %d in %s: %s", line_no, rp, exc)
    return records


def _append_single_record(
    *,
    root: Path,
    spec: dict[str, Any],
    git_commit: str,
    git_branch: str,
    runs_path: Path | None = None,
    details_dir: Path | None = None,
    save_detail: bool = True,
    allow_duplicate: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Append one immutable record to runs.jsonl. Returns (record, appended_bool)."""
    rp = runs_path if runs_path is not None else root / DEFAULT_RUNS_REL
    ddir = details_dir if details_dir is not None else root / DEFAULT_DETAILS_DIR_REL
    rp.parent.mkdir(parents=True, exist_ok=True)

    existing = load_runs(root, rp)
    existing_by_hash = {
        str(r.get("payload_hash")): r for r in existing if r.get("payload_hash")
    }

    body: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "timestamp_utc": spec["timestamp_utc"],
        "timestamp_wib": spec["timestamp_wib"],
        "git_commit": git_commit,
        "git_branch": git_branch,
        "script_name": spec["script_name"],
        "strategy_id": spec["strategy_id"],
        "broker_venue": spec["broker_venue"],
        "cost_config": spec.get("cost_config"),
        "verdict": spec["verdict"],
        "source_artifact": spec.get("source_artifact"),
        "metrics": spec["metrics"],
        "honesty_flags": list(spec.get("honesty_flags") or []),
    }
    payload_hash = _compute_payload_hash(body)
    if not allow_duplicate and payload_hash in existing_by_hash:
        return existing_by_hash[payload_hash], False

    ts_compact = (
        re.sub(r"[^0-9]", "", str(spec["timestamp_utc"]))[:14] or "00000000000000"
    )
    run_id = f"{ts_compact}_{_slug(spec['broker_venue'], 18)}_{_slug(spec['strategy_id'], 22)}_{payload_hash[:8]}"
    # Ensure strict uniqueness even if allow_duplicate=True
    existing_ids = {str(r.get("run_id")) for r in existing}
    if run_id in existing_ids:
        seq = len(existing) + 1
        run_id = f"{run_id}_{seq}"

    detail_rel: str | None = None
    detail_payload = spec.get("detail_payload")
    if save_detail and detail_payload is not None:
        ddir.mkdir(parents=True, exist_ok=True)
        detail_path = ddir / f"{run_id}.json"
        if not detail_path.exists():
            # Exclusive create prevents accidental overwrite of historical detail snapshots.
            with detail_path.open("x", encoding="utf-8") as fh:
                json.dump(
                    detail_payload, fh, indent=2, ensure_ascii=False, allow_nan=False
                )
        detail_rel = _rel_or_str(detail_path, root)

    record: dict[str, Any] = {
        "run_id": run_id,
        "payload_hash": payload_hash,
        "detail_file": detail_rel,
        **body,
    }
    line = json.dumps(record, ensure_ascii=False, allow_nan=False)
    with rp.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
        fh.flush()
    return record, True


def record_lab_run(
    *,
    root: Path,
    script_name: str,
    strategy_id: str,
    broker_venue: str,
    report: dict[str, Any],
    source_artifact: str | None = None,
    cost_config: str | None = None,
    timestamp_utc: str | None = None,
    fallback_path: Path | None = None,
    git_commit: str | None = None,
    git_branch: str | None = None,
    runs_path: Path | None = None,
    details_dir: Path | None = None,
    save_detail: bool = True,
    allow_duplicate: bool = False,
) -> list[tuple[dict[str, Any], bool]]:
    """Record one or more immutable run entries extracted from ``report``."""
    commit, branch = _git_info(root)
    use_commit = git_commit if git_commit is not None else commit
    use_branch = git_branch if git_branch is not None else branch
    specs = extract_records_from_report(
        root=root,
        script_name=script_name,
        strategy_id=strategy_id,
        broker_venue=broker_venue,
        report=report,
        source_artifact=source_artifact,
        cost_config=cost_config,
        timestamp_utc=timestamp_utc,
        fallback_path=fallback_path,
    )
    results: list[tuple[dict[str, Any], bool]] = []
    for spec in specs:
        results.append(
            _append_single_record(
                root=root,
                spec=spec,
                git_commit=use_commit,
                git_branch=use_branch,
                runs_path=runs_path,
                details_dir=details_dir,
                save_detail=save_detail,
                allow_duplicate=allow_duplicate,
            )
        )
    return results


def backfill_existing_reports(
    root: Path,
    *,
    runs_path: Path | None = None,
    details_dir: Path | None = None,
) -> dict[str, Any]:
    """Ingest existing valid repo reports with their original timestamps (idempotent)."""
    candidates: tuple[tuple[str, str, str, str], ...] = (
        (
            "data/portfolio_3sleeve_report.json",
            "scripts/simulate_3sleeve_portfolio.py",
            "PORTFOLIO_3SLEEVE_BASE",
            "exness",
        ),
        (
            "data/btcusd_alpha_report.json",
            "scripts/research_btcusd_alpha.py",
            "BTCUSD_ALPHA_MATURATION",
            "exness",
        ),
        (
            "data/usdjpy_h4_falsification.json",
            "scripts/falsify_usdjpy_h4.py",
            "USDJPY_H4_FALSIFICATION",
            "exness",
        ),
        (
            "data/exness_vs_ftmo_4sleeve_report.json",
            "scripts/compare_exness_vs_ftmo_4sleeve.py",
            "PORTFOLIO_4SLEEVE_FTMO",
            "ftmo_50k",
        ),
        (
            "data/clean_recalibration_xau_nas_btc.json",
            "scripts/recalibrate_symmetrical.py",
            "CLEAN_RECAL_XAU_NAS_BTC",
            "exness",
        ),
        (
            "data/portfolio_4sleeve_report.json",
            "scripts/simulate_4sleeve_portfolio.py",
            "PORTFOLIO_4SLEEVE",
            "exness",
        ),
        (
            "data/diagnostic_summary.json",
            "scripts/render_quant_dashboard.py",
            "DIAGNOSTIC_SUMMARY_4SLEEVE",
            "exness",
        ),
        (
            "data/exness_vs_fundingpips_4sleeve_report.json",
            "scripts/compare_exness_vs_prop_4sleeve.py",
            "PORTFOLIO_4SLEEVE",
            "fundingpips_50k",
        ),
        (
            "data/forensic_audit.json",
            "scripts/forensic_audit.py",
            "FORENSIC_AUDIT",
            "audit_readonly",
        ),
    )
    appended = 0
    skipped = 0
    missing = 0
    details: list[dict[str, Any]] = []
    for rel_path, script_name, strat_id, venue in candidates:
        full_path = root / rel_path
        doc = _read_json_safe(full_path)
        if doc is None:
            missing += 1
            continue
        results = record_lab_run(
            root=root,
            script_name=script_name,
            strategy_id=strat_id,
            broker_venue=venue,
            report=doc,
            source_artifact=rel_path,
            fallback_path=full_path,
            runs_path=runs_path,
            details_dir=details_dir,
        )
        for rec, was_appended in results:
            if was_appended:
                appended += 1
            else:
                skipped += 1
            details.append(
                {
                    "run_id": rec["run_id"],
                    "source": rel_path,
                    "venue": rec["broker_venue"],
                    "timestamp_wib": rec["timestamp_wib"],
                    "appended": was_appended,
                }
            )
    return {
        "appended": appended,
        "skipped_duplicates": skipped,
        "missing_artifacts": missing,
        "details": details,
    }


def _build_minimal_payload(root: Path, generated_at: str) -> dict[str, Any]:
    """Build lightweight fallback payload when no cached full anatomy payload exists."""
    return {
        "meta": {
            "generated_utc": generated_at,
            "generator": "scripts/lab_history.py",
            "phase": "P1 (Multi-Class Foundation)",
            "mode": "SIGNAL_ONLY",
            "instrument_order": ["XAUUSDm", "USTECm", "BTCUSDm", "USDJPYm"],
            "mc_params": {"paths": 1000, "block": 5, "seed": 42},
            "disclaimer": (
                "Read-only diagnostic lab. Backtest / Strategy Tester figures are simulations, "
                "not live performance and not investment advice. No orders, no signals, no LLM."
            ),
        },
        "portfolio": {
            "demo": {
                "status": "NO_DATA",
                "note": "Run scripts/render_quant_dashboard.py to populate full SQLite DEMO snapshot.",
                "trades_rows": 0,
                "closed_positions": [],
                "system_state": {},
                "kpis": {
                    "net_equity_usd": None,
                    "equity_snapshot_utc": None,
                    "active_positions": 0,
                    "no_data_reasons": {},
                },
                "equity_curve": {
                    "status": "NO_DATA",
                    "reason": "No equity series in fallback payload",
                },
                "parity": {
                    "status": "NO_DATA",
                    "reason": "Run render_quant_dashboard.py",
                },
            },
            "real": {
                "status": "NOT_CONNECTED",
                "message": "REAL ACCOUNT NOT CONNECTED — 0 TRADES",
                "reason": "No live account connected.",
                "trades_rows": 0,
            },
            "correlation": {
                "status": "NO_DATA",
                "reason": "Run render_quant_dashboard.py",
            },
            "exposure": {
                "open_positions": [],
                "recommended": {
                    "status": "NO_DATA",
                    "reason": "Run render_quant_dashboard.py",
                },
            },
        },
        "instruments": {
            sym: {
                "display": sym,
                "status": {
                    "verdict": "NO_DATA",
                    "verdict_source": "fallback",
                    "swap": "UNKNOWN",
                },
                "strategy": {
                    "mae_mfe_scatter": {
                        "status": "NO_DATA",
                        "reason": "Run render_quant_dashboard.py",
                        "report_correlations": {},
                    },
                    "regime_edge_3d": {
                        "status": "NO_DATA",
                        "reason": "Run render_quant_dashboard.py",
                    },
                    "exit_efficiency": {
                        "status": "NO_DATA",
                        "reason": "Run render_quant_dashboard.py",
                    },
                    "arbitration": {
                        "status": "NO_DATA",
                        "reason": "Run render_quant_dashboard.py",
                    },
                    "regime_bars": {
                        "status": "NO_DATA",
                        "reason": "Run render_quant_dashboard.py",
                    },
                },
                "backtest": {
                    "report_status": {
                        "status": "NO_DATA",
                        "reason": "Run render_quant_dashboard.py",
                    },
                    "report_summary": None,
                    "honesty": {
                        "flags": [],
                        "triggered_count": 0,
                        "evaluated_count": 0,
                        "note": "No full anatomy payload cached yet.",
                    },
                    "era_split": {
                        "status": "NO_DATA",
                        "reason": "Run render_quant_dashboard.py",
                    },
                    "drop": {
                        "pct_change": None,
                        "label": "N/A",
                        "is_value": None,
                        "oos_value": None,
                        "source": "N/A",
                    },
                    "selection_bias": {"note": "N/A", "source": "N/A"},
                    "long_horizon": {"status": "NO_DATA", "reason": "N/A"},
                    "plateau_surface": {
                        "status": "NO_DATA",
                        "reason": "Run render_quant_dashboard.py",
                    },
                    "equity_path": {
                        "status": "NO_DATA",
                        "reason": "Run render_quant_dashboard.py",
                    },
                    "cost_waterfall": {
                        "status": "NO_DATA",
                        "reason": "Run render_quant_dashboard.py",
                    },
                    "mc_bootstrap": {
                        "status": "NO_DATA",
                        "reason": "Run render_quant_dashboard.py",
                    },
                    "monthly_returns": {
                        "status": "NO_DATA",
                        "reason": "Run render_quant_dashboard.py",
                    },
                    "trade_ledger": {
                        "status": "NO_DATA",
                        "reason": "Run render_quant_dashboard.py",
                    },
                },
                "provenance": [],
            }
            for sym in ("XAUUSDm", "USTECm", "BTCUSDm", "USDJPYm")
        },
    }


def build_lab_data(
    root: Path,
    *,
    runs_path: Path | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Assemble ``window.__AETERNA_LAB_DATA__`` from append-only ledger + SSOT reports."""
    now_dt = _parse_timestamp_utc(generated_at) if generated_at else _utc_now()
    commit, branch = _git_info(root)
    runs = load_runs(root, runs_path)
    # Sort deterministically chronologically (oldest -> newest) for trend charts.
    runs.sort(
        key=lambda r: (str(r.get("timestamp_utc") or ""), str(r.get("run_id") or ""))
    )

    forensic = _read_json_safe(root / "data" / "forensic_audit.json")
    summary = _read_json_safe(root / "data" / "diagnostic_summary.json")
    fp_compare = _read_json_safe(
        root / "data" / "exness_vs_fundingpips_4sleeve_report.json"
    )
    thresholds = _load_ssot_thresholds(root)
    wp_status = _collect_wp_status(root)
    is_oos_flags = _extract_is_oos_flags_from_summary(summary)

    # Active assumptions banner (derived from SSOT YAML & forensic/summary artifacts)
    assumptions: list[dict[str, str]] = []
    for src in thresholds.get("slippage_assumptions", []):
        assumptions.append(
            {
                "kind": "SLIPPAGE",
                "level": "WARN",
                "text": f"FundingPips slippage uses {src} until live fills are recorded.",
            }
        )
    for flag in is_oos_flags:
        assumptions.append(
            {
                "kind": "IS_OOS_DECAY",
                "level": "CRITICAL",
                "text": f"Active honesty flag: {flag}",
            }
        )

    latest_compare: dict[str, Any] | None = None
    if (
        isinstance(fp_compare, dict)
        and "exness" in fp_compare
        and "prop_50k" in fp_compare
    ):
        comp_meta = _as_dict(fp_compare.get("meta"))
        comp_dt = _parse_timestamp_utc(
            comp_meta.get("generated_utc"),
            root / "data" / "exness_vs_fundingpips_4sleeve_report.json",
        )
        latest_compare = {
            "status": fp_compare.get("status"),
            "broker_id": comp_meta.get("broker_id") or "fundingpips",
            "timestamp_utc": _format_utc(comp_dt),
            "timestamp_wib": _format_wib(comp_dt),
            "source_artifact": "data/exness_vs_fundingpips_4sleeve_report.json",
            "exness": {
                "sleeves": _normalize_sleeve_block(
                    (fp_compare.get("exness") or {}).get("sleeves")
                ),
                "profiles": {
                    k: _normalize_profile_metrics(v)
                    for k, v in (
                        (fp_compare.get("exness") or {}).get("profiles") or {}
                    ).items()
                    if isinstance(v, dict)
                },
            },
            "prop_50k": {
                "sleeves": _normalize_sleeve_block(
                    (fp_compare.get("prop_50k") or {}).get("sleeves")
                ),
                "profiles": {
                    k: _normalize_profile_metrics(v)
                    for k, v in (
                        (fp_compare.get("prop_50k") or {}).get("profiles") or {}
                    ).items()
                    if isinstance(v, dict)
                },
            },
            "prop_50k_btc_sensitivity": (
                {
                    "btc_commission_bps_rt": fp_compare["prop_50k_btc_sensitivity"].get(
                        "btc_commission_bps_rt"
                    ),
                    "sleeves": _normalize_sleeve_block(
                        fp_compare["prop_50k_btc_sensitivity"].get("sleeves")
                    ),
                    "profiles": {
                        k: _normalize_profile_metrics(v)
                        for k, v in (
                            fp_compare["prop_50k_btc_sensitivity"].get("profiles") or {}
                        ).items()
                        if isinstance(v, dict)
                    },
                }
                if isinstance(fp_compare.get("prop_50k_btc_sensitivity"), dict)
                else None
            ),
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": _format_utc(now_dt),
        "generated_wib": _format_wib(now_dt),
        "git_commit": commit,
        "git_branch": branch,
        "sleeve_order": list(CANONICAL_SLEEVES),
        "thresholds": thresholds,
        "wp_status": wp_status,
        "assumptions": assumptions,
        "is_oos_flags": is_oos_flags,
        "forensic_audit": {
            "status": "OK" if isinstance(forensic, dict) else "NO_DATA",
            "verdict": forensic.get("verdict") if isinstance(forensic, dict) else None,
            "generated_utc": (forensic.get("meta") or {}).get("generated_utc")
            if isinstance(forensic, dict)
            else None,
            "counts": forensic.get("counts") if isinstance(forensic, dict) else None,
            "findings": forensic.get("findings", [])
            if isinstance(forensic, dict)
            else [],
            "source_artifact": "data/forensic_audit.json",
        },
        "latest_compare": latest_compare,
        "summary_meta": {
            "generated_utc": (summary.get("meta") or {}).get("generated_utc")
            if isinstance(summary, dict)
            else None,
            "source_artifact": "data/diagnostic_summary.json",
            "present": isinstance(summary, dict),
        },
        "history_ledger_path": _rel_or_str(
            runs_path or (root / DEFAULT_RUNS_REL), root
        ),
        "runs_count": len(runs),
        "runs": runs,
    }


def save_payload_cache(root: Path, payload: dict[str, Any]) -> Path:
    """Persist full anatomy payload locally so incremental lab rebuilds stay fast (<0.3s)."""
    cache_path = root / DEFAULT_CACHE_PAYLOAD_REL
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return cache_path


def rebuild_lab_html(
    root: Path,
    *,
    out_path: Path | None = None,
    runs_path: Path | None = None,
    payload: dict[str, Any] | None = None,
    generated_at: str | None = None,
) -> Path:
    """Render self-contained ``docs/dashboard/aeterna_lab.html`` with inline history data."""
    from scripts.dashboard.html import render_html

    target = out_path if out_path is not None else root / DEFAULT_HTML_REL
    lab_data = build_lab_data(root, runs_path=runs_path, generated_at=generated_at)

    use_payload = payload
    if use_payload is None:
        cached = _read_json_safe(root / DEFAULT_CACHE_PAYLOAD_REL)
        if cached is not None and "instruments" in cached and "portfolio" in cached:
            use_payload = cached
        else:
            use_payload = _build_minimal_payload(root, lab_data["generated_utc"])

    html_text = render_html(use_payload, lab_data=lab_data)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(html_text, encoding="utf-8")
    return target


def record_and_rebuild_lab(
    *,
    root: Path,
    script_name: str,
    strategy_id: str,
    broker_venue: str,
    report: dict[str, Any] | None = None,
    source_artifact: str | None = None,
    cost_config: str | None = None,
    timestamp_utc: str | None = None,
    rebuild_html: bool = True,
    out_html: Path | None = None,
    runs_path: Path | None = None,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fail-safe 1-line hook: append run to ledger and rebuild static HTML dashboard.

    Never raises and never swallows silently: any failure logs a WARNING via both
    ``logging`` and ``sys.stderr`` and returns ``{"ok": False, "error": ...}``.
    Set ``AETERNA_LAB_NO_AUTO_REBUILD=1`` to skip HTML rebuild in headless tests.
    """
    if os.environ.get("AETERNA_LAB_DISABLE_HOOK") == "1":
        return {"ok": True, "skipped": True, "reason": "AETERNA_LAB_DISABLE_HOOK=1"}
    try:
        recorded: list[dict[str, Any]] = []
        appended = 0
        deduped = 0
        if report is not None:
            results = record_lab_run(
                root=root,
                script_name=script_name,
                strategy_id=strategy_id,
                broker_venue=broker_venue,
                report=report,
                source_artifact=source_artifact,
                cost_config=cost_config,
                timestamp_utc=timestamp_utc,
                runs_path=runs_path,
            )
            for rec, was_appended in results:
                recorded.append(rec)
                if was_appended:
                    appended += 1
                else:
                    deduped += 1

        html_path: str | None = None
        if rebuild_html and os.environ.get("AETERNA_LAB_NO_AUTO_REBUILD") != "1":
            built = rebuild_lab_html(
                root,
                out_path=out_html,
                runs_path=runs_path,
                payload=payload,
            )
            html_path = str(built)

        return {
            "ok": True,
            "appended": appended,
            "deduplicated": deduped,
            "run_ids": [r["run_id"] for r in recorded],
            "html_path": html_path,
        }
    except Exception as exc:  # noqa: BLE001 — fail-safe hook must never break primary script
        msg = f"[WARN] lab_history hook failed ({script_name} / {strategy_id}): {type(exc).__name__}: {exc}"
        LOGGER.warning("%s", msg)
        print(msg, file=sys.stderr)
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _serve_dashboard(html_path: Path, host: str, port: int) -> int:
    directory = html_path.parent
    handler = partial(SimpleHTTPRequestHandler, directory=str(directory))
    server = ThreadingHTTPServer((host, port), handler)
    url = f"http://{host}:{port}/{html_path.name}"
    print(f"Serving AETERNA Visual Diagnostic Lab at {url} (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Append-only lab history recorder and HTML rebuilder."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root directory.",
    )
    parser.add_argument(
        "--backfill-existing",
        action="store_true",
        help="Ingest existing valid data/*.json reports with original timestamps (idempotent).",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="Rebuild docs/dashboard/aeterna_lab.html with inline history ledger.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Optional output HTML path.",
    )
    parser.add_argument(
        "--serve",
        action="store_true",
        help="Optional lightweight local HTTP server for the static HTML folder.",
    )
    parser.add_argument("--host", type=str, default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    root = args.root.resolve()
    summary: dict[str, Any] = {"ok": True, "root": str(root)}

    if args.backfill_existing:
        summary["backfill"] = backfill_existing_reports(root)

    if args.rebuild or (not args.backfill_existing and not args.serve):
        out_path = rebuild_lab_html(root, out_path=args.out)
        summary["rebuilt_html"] = str(out_path)
        summary["bytes"] = out_path.stat().st_size
        summary["runs_total"] = len(load_runs(root))

    print(json.dumps(summary, indent=2, ensure_ascii=False))

    if args.serve:
        html_path = args.out if args.out is not None else root / DEFAULT_HTML_REL
        if not html_path.exists():
            html_path = rebuild_lab_html(root, out_path=args.out)
        return _serve_dashboard(html_path, args.host, args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
