"""Render the AETERNA Visual Diagnostic Lab static HTML dashboard (read-only).

Usage:
    uv run python scripts/render_quant_dashboard.py [--root PATH] [--out PATH]

Reads existing repo artifacts only (JSON reports, MT5 HTML reports, H4 Parquet
closes, SQLite read-only) and writes one self-contained HTML file. It never
touches strategy code, instrument registries, execution paths, or live data.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.dashboard.anatomy import build_diagnostic_summary
from scripts.dashboard.html import render_html
from scripts.dashboard.mt5_report import (
    MC_DEFAULT_BLOCK,
    MC_DEFAULT_PATHS,
    MC_DEFAULT_SEED,
)
from scripts.dashboard.sources import INSTRUMENT_ORDER, build_payload

DEFAULT_OUT = "docs/dashboard/aeterna_lab.html"
DEFAULT_SUMMARY_OUT = "data/diagnostic_summary.json"


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Render AETERNA Visual Diagnostic Lab (read-only static HTML)."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root (default: project root).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help=f"Output HTML path (default: <root>/{DEFAULT_OUT}).",
    )
    parser.add_argument(
        "--summary-out",
        type=Path,
        default=None,
        help=f"Output JSON summary path (default: <root>/{DEFAULT_SUMMARY_OUT}).",
    )
    parser.add_argument(
        "--no-anatomy", action="store_true", help="Skip parquet trade-level anatomy."
    )
    parser.add_argument(
        "--generated-at",
        type=str,
        default=None,
        help="Override generated_utc timestamp (used by tests).",
    )
    parser.add_argument("--mc-paths", type=int, default=MC_DEFAULT_PATHS)
    parser.add_argument("--mc-block", type=int, default=MC_DEFAULT_BLOCK)
    parser.add_argument("--mc-seed", type=int, default=MC_DEFAULT_SEED)
    return parser


def _summary(payload: dict[str, Any]) -> dict[str, Any]:
    instruments: dict[str, Any] = {}
    for key, inst in payload["instruments"].items():
        bt = inst["backtest"]
        strat = inst["strategy"]
        instruments[key] = {
            "verdict": inst["status"]["verdict"],
            "swap": inst["status"]["swap"],
            "report_status": bt["report_status"]["status"],
            "ledger_positions": (
                bt["trade_ledger"].get("positions")
                if bt["trade_ledger"].get("status") == "OK"
                else None
            ),
            "mc_status": bt["mc_bootstrap"].get("status"),
            "honesty_triggered": bt["honesty"]["triggered_count"],
            "honesty_evaluated": bt["honesty"]["evaluated_count"],
            "regime_3d": strat["regime_edge_3d"].get("status"),
        }
    return {
        "ok": True,
        "instruments": instruments,
        "portfolio": {
            "demo_status": payload["portfolio"]["demo"]["status"],
            "real_status": payload["portfolio"]["real"]["status"],
            "correlation_status": payload["portfolio"]["correlation"]["status"],
        },
    }


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    root = args.root.resolve()
    out_path = args.out if args.out is not None else root / DEFAULT_OUT
    summary_path = (
        args.summary_out if args.summary_out is not None else root / DEFAULT_SUMMARY_OUT
    )
    payload = build_payload(
        root,
        generated_at=args.generated_at,
        n_paths=args.mc_paths,
        block=args.mc_block,
        seed=args.mc_seed,
        include_anatomy=not args.no_anatomy,
    )
    summary_doc = build_diagnostic_summary(payload)
    summary_text = json.dumps(
        summary_doc, indent=2, ensure_ascii=False, allow_nan=False
    )
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(summary_text, encoding="utf-8")

    # Save full anatomy payload cache and append diagnostic snapshot into lab history
    from scripts.lab_history import (
        build_lab_data,
        record_and_rebuild_lab,
        save_payload_cache,
    )

    save_payload_cache(root, payload)
    record_and_rebuild_lab(
        root=root,
        script_name="scripts/render_quant_dashboard.py",
        strategy_id="DIAGNOSTIC_SUMMARY_4SLEEVE",
        broker_venue="exness",
        report=summary_doc,
        source_artifact=str(summary_path),
        cost_config="config/cost_models.yaml",
        rebuild_html=False,
    )
    lab_data = build_lab_data(root, generated_at=args.generated_at)
    html_text = render_html(payload, lab_data=lab_data)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html_text, encoding="utf-8")
    report = _summary(payload)
    report["out"] = str(out_path)
    report["summary_out"] = str(summary_path)
    report["bytes"] = len(html_text.encode("utf-8"))
    report["summary_bytes"] = len(summary_text.encode("utf-8"))
    report["instrument_order"] = INSTRUMENT_ORDER
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
