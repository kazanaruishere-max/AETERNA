"""Deterministic read-only Forensic Gate for AETERNA Quant.

Usage:
    uv run python scripts/forensic_audit.py [--root PATH] [--out PATH]

Runs 5 hard checks without modifying strategy, engine, or database files:
  1. Artifact Lineage (Anti Split-Brain: stale M15 MT5 reports wired to H4/H1 profiles)
  2. Granularity & Coverage (MAE/MFE, exit_buckets, cost_waterfall_r, plateau_grid_dev)
  3. Spec, Swap & Correlation Hygiene (runtime_ready swap UNKNOWN, IS->OOS drop, corr > 0.35)
  4. Runtime DB Sync (open trades vs system_state, frozen timestamp, equity=0, obs=0)
  5. Hardcode & Asymmetric Gate Audit (min_rr=2.0, time_invalidation=8, max_pos=1, XAU cost_px)

Exits with code 1 when any CRITICAL finding is detected, 0 otherwise.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

BROKER_SYMBOL_LITERALS: frozenset[str] = frozenset(
    {
        "XAUUSDm",
        "USTECm",
        "USTEC_x100m",
        "BTCUSDm",
        "EURUSDm",
        "USDJPYm",
        "GBPUSDm",
    }
)
AST_PARAM_TARGETS: frozenset[str] = frozenset(
    {
        "min_rr",
        "min_rr_ratio",
        "cost_px",
        "swap_long",
        "swap_short",
        "swap_long_points",
        "swap_short_points",
        "max_hold",
        "max_hold_bars",
        "time_invalidation_bars",
    }
)
AST_SYMBOL_ALLOWLIST: frozenset[str] = frozenset(
    {
        "engine/runtime/instrument_registry.py",
        "scripts/forensic_audit.py",
        "scripts/dashboard/sources.py",
        "scripts/dashboard/anatomy.py",
        "scripts/audit_swap_xau_nas.py",
    }
)

EXPECTED_INSTRUMENTS: tuple[str, ...] = ("XAUUSDm", "USTECm", "BTCUSDm", "USDJPYm")
CORR_THRESHOLD = 0.35
STALE_REPORTS: tuple[str, ...] = (
    "L06_RealTick_Calibrated_732USD",
    "USDJPY_DayTrading_M15",
)
INSTRUMENT_ID_TO_SELECTOR: dict[str, str] = {
    "XAUUSD": "XAUUSDm",
    "NAS100": "USTECm",
    "BTCUSD": "BTCUSDm",
    "EURUSD": "EURUSDm",
    "USDJPY": "USDJPYm",
}


def _finding(
    check_id: str,
    severity: str,
    title: str,
    evidence: str,
    detail: str,
) -> dict[str, str]:
    return {
        "check": check_id,
        "severity": severity,
        "title": title,
        "evidence": evidence,
        "detail": detail,
    }


def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return cast(dict[str, Any], raw) if isinstance(raw, dict) else None


def _detect_runtime_ready_selectors(root: Path) -> set[str]:
    reg_path = root / "engine" / "runtime" / "instrument_registry.py"
    if not reg_path.is_file():
        return set()
    text = reg_path.read_text(encoding="utf-8", errors="ignore")
    ready: set[str] = set()
    pattern = re.compile(
        r'"([A-Z0-9]+)"\s*:\s*InstrumentRuntimeBinding\((.*?)\)',
        flags=re.DOTALL,
    )
    for match in pattern.finditer(text):
        inst_id, body = match.group(1), match.group(2)
        if re.search(r"runtime_ready\s*=\s*True", body):
            ready.add(INSTRUMENT_ID_TO_SELECTOR.get(inst_id, inst_id))
    return ready


def check_artifact_lineage(root: Path) -> list[dict[str, str]]:
    """Check 1: Detect stale M15 MT5 reports wired into dashboard H4/H1 profiles."""
    findings: list[dict[str, str]] = []
    sources_path = root / "scripts" / "dashboard" / "sources.py"
    if not sources_path.is_file():
        return [
            _finding(
                "LINEAGE",
                "WARN",
                "dashboard sources.py missing",
                str(sources_path.relative_to(root)),
                "Cannot audit artifact lineage.",
            )
        ]
    lines = sources_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    for idx, line in enumerate(lines, start=1):
        for stale in STALE_REPORTS:
            if stale in line:
                findings.append(
                    _finding(
                        "LINEAGE",
                        "CRITICAL",
                        f"Stale M15 MT5 report wired in dashboard: {stale}",
                        f"scripts/dashboard/sources.py:{idx}",
                        "Split-brain risk: M15 legacy report sits inside an H4/H1 instrument profile.",
                    )
                )
    return findings


def check_granularity_coverage(summary_doc: dict[str, Any] | None, rel_path: str) -> list[dict[str, str]]:
    """Check 2: Verify diagnostic_summary.json covers all 4 instruments with full anatomy."""
    if summary_doc is None:
        return [
            _finding(
                "COVERAGE",
                "CRITICAL",
                "diagnostic_summary.json missing or unreadable",
                rel_path,
                "Run scripts/render_quant_dashboard.py first.",
            )
        ]
    findings: list[dict[str, str]] = []
    instruments = cast(dict[str, Any], summary_doc.get("instruments") or {})
    required_keys = ("mae_mfe_quantiles", "exit_buckets", "cost_waterfall_r", "plateau_grid_dev")
    for selector in EXPECTED_INSTRUMENTS:
        inst = instruments.get(selector)
        if not isinstance(inst, dict):
            findings.append(
                _finding(
                    "COVERAGE",
                    "CRITICAL",
                    f"{selector} absent from diagnostic_summary.json",
                    f"{rel_path}#instruments.{selector}",
                    "Expected all 4 portfolio instruments.",
                )
            )
            continue
        inst_d = cast(dict[str, Any], inst)
        if inst_d.get("anatomy_status") != "OK":
            findings.append(
                _finding(
                    "COVERAGE",
                    "CRITICAL",
                    f"{selector} missing trade-level anatomy (status={inst_d.get('anatomy_status')})",
                    f"{rel_path}#instruments.{selector}",
                    str(inst_d.get("reason") or "NO_DATA"),
                )
            )
            continue
        missing = [k for k in required_keys if k not in inst_d]
        if missing:
            findings.append(
                _finding(
                    "COVERAGE",
                    "CRITICAL",
                    f"{selector} missing anatomy sections: {', '.join(missing)}",
                    f"{rel_path}#instruments.{selector}",
                    "Incomplete diagnostic granularity.",
                )
            )
    return findings


def check_spec_swap_correlation(
    root: Path,
    summary_doc: dict[str, Any] | None,
    rel_path: str,
    *,
    strategy_corr_path: Path | None = None,
) -> list[dict[str, str]]:
    """Check 3: Flag runtime_ready swap UNKNOWN, IS->OOS drop <= -50%, and correlation hygiene.

    Distinguishes:
      - WARN: raw H4 price-return correlation > 0.35 (diagnostic_summary.json)
      - CRITICAL: realized strategy-return correlation > 0.35 across active sleeves
        (data/portfolio_3sleeve_report.json)
    """
    if summary_doc is None:
        return []
    findings: list[dict[str, str]] = []
    ready = _detect_runtime_ready_selectors(root)
    instruments = cast(dict[str, Any], summary_doc.get("instruments") or {})
    for selector in sorted(ready):
        inst = instruments.get(selector)
        if not isinstance(inst, dict):
            continue
        inst_d = cast(dict[str, Any], inst)
        if inst_d.get("swap_status") == "UNKNOWN":
            findings.append(
                _finding(
                    "SPEC_SWAP_CORR",
                    "CRITICAL",
                    f"runtime_ready instrument {selector} has swap_status=UNKNOWN",
                    f"{rel_path}#instruments.{selector}.swap_status",
                    "Overnight H4/H1 live risk is unpriced until broker swap is verified and modeled.",
                )
            )
        for raw_flag in cast(list[Any], inst_d.get("honesty_flags") or []):
            if not isinstance(raw_flag, dict):
                continue
            flag = cast(dict[str, Any], raw_flag)
            if flag.get("id") == "is_oos_drop_gt_50" and flag.get("triggered") is True:
                findings.append(
                    _finding(
                        "SPEC_SWAP_CORR",
                        "CRITICAL",
                        f"runtime_ready instrument {selector} triggered IS->OOS drop > 50% ({flag.get('value')}%)",
                        f"{rel_path}#instruments.{selector}.honesty_flags",
                        "Severe regime decay between DEV and RECENCY holdout.",
                    )
                )
    # Raw H4 price-return correlation -> WARN only (not strategy-return correlation)
    corr = cast(dict[str, Any], cast(dict[str, Any], summary_doc.get("portfolio") or {}).get("correlation") or {})
    if corr.get("status") == "OK":
        labels = cast(list[str], corr.get("labels") or [])
        matrix = cast(list[list[float | None]], corr.get("values") or [])
        for i in range(len(labels)):
            for j in range(i + 1, len(labels)):
                val = matrix[i][j] if i < len(matrix) and j < len(matrix[i]) else None
                if isinstance(val, (int, float)) and abs(float(val)) > CORR_THRESHOLD:
                    findings.append(
                        _finding(
                            "SPEC_SWAP_CORR",
                            "WARN",
                            f"Raw H4 price return correlation exceeds {CORR_THRESHOLD}: {labels[i]} x {labels[j]} = {val:.4f}",
                            f"{rel_path}#portfolio.correlation",
                            "Monitor raw market co-movement; sleeve diversification is gated by realized strategy return correlation.",
                        )
                    )
    # Realized strategy-return correlation -> CRITICAL if > 0.35
    strat_p = (
        strategy_corr_path
        if strategy_corr_path is not None
        else root / "data" / "portfolio_3sleeve_report.json"
    )
    strat_rel = strat_p.relative_to(root).as_posix() if strat_p.is_relative_to(root) else str(strat_p)
    strat_doc = _load_json(strat_p)
    if strat_doc is None:
        findings.append(
            _finding(
                "SPEC_SWAP_CORR",
                "WARN",
                "Strategy return correlation report missing (portfolio_3sleeve_report.json)",
                strat_rel,
                "Run scripts/simulate_3sleeve_portfolio.py to verify inter-sleeve realized return correlation.",
            )
        )
    else:
        sc_block = cast(dict[str, Any], strat_doc.get("strategy_return_correlation") or {})
        daily = cast(dict[str, Any], sc_block.get("daily_all_calendar_days") or {})
        s_labels = cast(list[str], daily.get("labels") or [])
        s_matrix = cast(list[list[float | None]], daily.get("values") or [])
        for i in range(len(s_labels)):
            for j in range(i + 1, len(s_labels)):
                val = s_matrix[i][j] if i < len(s_matrix) and j < len(s_matrix[i]) else None
                if isinstance(val, (int, float)) and abs(float(val)) > CORR_THRESHOLD:
                    findings.append(
                        _finding(
                            "SPEC_SWAP_CORR",
                            "CRITICAL",
                            f"Strategy daily return correlation exceeds {CORR_THRESHOLD}: {s_labels[i]} x {s_labels[j]} = {val:.4f}",
                            f"{strat_rel}#strategy_return_correlation.daily_all_calendar_days",
                            "Realized inter-sleeve strategy correlation breaches diversification limit; cap combined risk.",
                        )
                    )
    return findings


def _parse_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def check_runtime_db_sync(db_path: Path, rel_path: str) -> list[dict[str, str]]:
    """Check 4: Validate data/trading.db read-only sync invariants."""
    if not db_path.is_file():
        return [
            _finding(
                "DB_SYNC",
                "WARN",
                "runtime SQLite DB missing",
                rel_path,
                "Cannot check live/demo state synchronization.",
            )
        ]
    uri = db_path.resolve().as_uri() + "?mode=ro"
    findings: list[dict[str, str]] = []
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.row_factory = sqlite3.Row
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        ss_row = conn.execute("SELECT * FROM system_state LIMIT 1").fetchone() if "system_state" in tables else None
        open_trades = 0
        latest_trade_dt: datetime | None = None
        if "trades" in tables:
            rows = conn.execute("SELECT timestamp_entry_utc, timestamp_exit_utc FROM trades").fetchall()
            for r in rows:
                if r["timestamp_exit_utc"] in (None, ""):
                    open_trades += 1
                dt = _parse_iso(r["timestamp_entry_utc"])
                if dt is not None and (latest_trade_dt is None or dt > latest_trade_dt):
                    latest_trade_dt = dt
        if ss_row is not None:
            ss = dict(ss_row)
            active_cnt = int(ss.get("active_positions_count") or 0)
            if active_cnt != open_trades:
                findings.append(
                    _finding(
                        "DB_SYNC",
                        "CRITICAL",
                        f"Open position mismatch: trades={open_trades} vs system_state.active_positions_count={active_cnt}",
                        rel_path,
                        "State desynchronization between trades ledger and system_state.",
                    )
                )
            ss_dt = _parse_iso(ss.get("last_updated_utc"))
            if ss_dt is not None and latest_trade_dt is not None and ss_dt < latest_trade_dt:
                findings.append(
                    _finding(
                        "DB_SYNC",
                        "CRITICAL",
                        f"Frozen system_state.last_updated_utc ({ss.get('last_updated_utc')}) older than latest trade ({latest_trade_dt.isoformat()})",
                        rel_path,
                        "Heartbeat/state writer stalled relative to trade recording.",
                    )
                )
            eq_val = float(ss.get("equity_usd") or 0.0)
            if eq_val == 0.0:
                findings.append(
                    _finding(
                        "DB_SYNC",
                        "CRITICAL",
                        "system_state.equity_usd == 0.0",
                        rel_path,
                        "Equity snapshot is zero / uninitialized.",
                    )
                )
        if "signal_observations" in tables:
            obs_row = conn.execute("SELECT COUNT(*) FROM signal_observations").fetchone()
            obs_cnt = int(obs_row[0]) if obs_row is not None else 0
            if obs_cnt == 0:
                findings.append(
                    _finding(
                        "DB_SYNC",
                        "CRITICAL",
                        "signal_observations table has 0 rows",
                        rel_path,
                        "No persisted signal observations for parity or decay auditing.",
                    )
                )
    finally:
        conn.close()
    return findings


def _scan_pattern(root: Path, rel_paths: tuple[str, ...], regex: str) -> list[str]:
    compiled = re.compile(regex)
    hits: list[str] = []
    for rel in rel_paths:
        target = root / rel
        if not target.is_file():
            continue
        for idx, line in enumerate(target.read_text(encoding="utf-8", errors="ignore").splitlines(), start=1):
            if compiled.search(line):
                hits.append(f"{rel}:{idx}")
    return hits


def scan_ast_hardcodes(root: Path) -> list[dict[str, str]]:
    """Deterministic Python AST scan across engine/ for hardcoded broker symbols & magic params."""
    findings: list[dict[str, str]] = []
    engine_dir = root / "engine"
    if not engine_dir.is_dir():
        return findings
    sym_hits: list[str] = []
    param_hits: list[str] = []
    for py_file in sorted(engine_dir.rglob("*.py")):
        rel = py_file.relative_to(root).as_posix()
        if rel in AST_SYMBOL_ALLOWLIST or "/tests/" in rel:
            continue
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8", errors="ignore"), filename=rel)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value in BROKER_SYMBOL_LITERALS
            ):
                sym_hits.append(f"{rel}:{node.lineno}={node.value}")
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Name)
                        and target.id.lower() in AST_PARAM_TARGETS
                        and isinstance(node.value, ast.Constant)
                        and isinstance(node.value.value, (int, float))
                    ):
                        param_hits.append(f"{rel}:{node.lineno}({target.id}={node.value.value})")
    if sym_hits:
        findings.append(
            _finding(
                "HARDCODE",
                "WARN",
                f"AST detected {len(sym_hits)} hardcoded broker symbol literal(s) in engine/",
                ", ".join(sym_hits[:8]),
                "Pass venue_symbol via InstrumentContext / config/cost_models.yaml instead of inline literals.",
            )
        )
    if param_hits:
        findings.append(
            _finding(
                "HARDCODE",
                "WARN",
                f"AST detected {len(param_hits)} hardcoded instrument parameter assignment(s) in engine/",
                ", ".join(param_hits[:8]),
                "Load min_rr/cost/swap/max_hold/time_invalidation_bars from SSOT YAML config.",
            )
        )
    return findings


def check_hardcodes_and_asymmetry(root: Path) -> list[dict[str, str]]:
    """Check 5: Map global hardcodes, AST literals, & asymmetric XAUUSD cost model without swap."""
    findings: list[dict[str, str]] = []
    rules: tuple[tuple[str, str, tuple[str, ...], str, str], ...] = (
        (
            "WARN",
            "Global min_rr=2.0 default still present (per-instrument override supported in UniversalSizer)",
            ("engine/risk_gate/universal_sizer.py", "engine/runtime/loop_b.py", "engine/runtime/restart_replay.py"),
            r"min_rr(?:_ratio)?\s*(?::[^=]+)?=\s*(?:Decimal\(\")?2\.0",
            "Prefer loading min_rr strictly from config/cost_models.yaml.",
        ),
        (
            "WARN",
            "Default time_invalidation_bars=8 (2h M15) fallback exists in legacy resolve_exit_profile()",
            ("engine/execution/position_manager.py",),
            r"LEGACY_PARTIAL.*,\s*8\)",
            "Prefer PositionManager.resolve_exit_profile_from_config(venue_symbol).",
        ),
        (
            "WARN",
            "max_concurrent_positions=1 invariant default exists (keep per-instrument vs portfolio split explicit)",
            ("engine/risk_gate/universal_sizer.py", "engine/main.py"),
            r"max_concurrent_positions\s*(?::[^=]+)?=\s*1\b",
            "Single-position cap default.",
        ),
        (
            "CRITICAL",
            "Asymmetric XAUUSD cost model: fixed cost_px=0.34 without Exness swap (-477.8 pts)",
            ("scripts/calibrate_xau_btc.py",),
            r'"cost_px"\s*:\s*0\.34',
            "XAUUSD H4 calibration omitted overnight swap while BTCUSD/USDJPY included swap stress.",
        ),
    )
    for severity, title, files, pattern, detail in rules:
        hits = _scan_pattern(root, files, pattern)
        if hits:
            findings.append(_finding("HARDCODE", severity, title, ", ".join(hits), detail))
    findings.extend(scan_ast_hardcodes(root))
    return findings


def run_forensic_audit(
    root: Path,
    *,
    summary_path: Path | None = None,
    db_path: Path | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Execute all 5 deterministic forensic checks and return the structured report."""
    sum_p = summary_path if summary_path is not None else root / "data" / "diagnostic_summary.json"
    db_p = db_path if db_path is not None else root / "data" / "trading.db"
    sum_rel = sum_p.relative_to(root).as_posix() if sum_p.is_relative_to(root) else str(sum_p)
    db_rel = db_p.relative_to(root).as_posix() if db_p.is_relative_to(root) else str(db_p)
    summary_doc = _load_json(sum_p)

    findings: list[dict[str, str]] = []
    findings.extend(check_artifact_lineage(root))
    findings.extend(check_granularity_coverage(summary_doc, sum_rel))
    findings.extend(check_spec_swap_correlation(root, summary_doc, sum_rel))
    findings.extend(check_runtime_db_sync(db_p, db_rel))
    findings.extend(check_hardcodes_and_asymmetry(root))

    critical = [f for f in findings if f["severity"] == "CRITICAL"]
    warns = [f for f in findings if f["severity"] == "WARN"]
    return {
        "meta": {
            "generated_utc": generated_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generator": "scripts/forensic_audit.py",
            "read_only": True,
        },
        "verdict": "FAIL" if critical else "PASS",
        "counts": {
            "critical": len(critical),
            "warn": len(warns),
            "total": len(findings),
        },
        "findings": findings,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AETERNA deterministic read-only forensic gate.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--summary", type=Path, default=None)
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    root = args.root.resolve()
    out_path = args.out if args.out is not None else root / "data" / "forensic_audit.json"
    report = run_forensic_audit(root, summary_path=args.summary, db_path=args.db)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    from scripts.lab_history import record_and_rebuild_lab

    record_and_rebuild_lab(
        root=root,
        script_name="scripts/forensic_audit.py",
        strategy_id="FORENSIC_AUDIT",
        broker_venue="audit_readonly",
        report=report,
        source_artifact=str(out_path),
        cost_config="read_only_audit",
    )

    counts = report["counts"]
    print(f"FORENSIC_AUDIT verdict={report['verdict']} critical={counts['critical']} warn={counts['warn']} out={out_path}")
    for f in report["findings"]:
        print(f"[{f['severity']}] {f['check']}: {f['title']} ({f['evidence']})")
    return 1 if counts["critical"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
