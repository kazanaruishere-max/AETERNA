"""Read-only FundingPips-Trial fill telemetry report & slippage kill check.

Compares mean & p90 realized entry slippage and entry spread against the
`ASSUMPTION_EXNESS_BASELINE` loaded strictly from `config/cost_models_fundingpips_50k.yaml`.
Emits explicit `KILL_SLIPPAGE_CHECK` whenever realized slippage exceeds 1.5x assumption.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import numpy as np

from engine.shared.cost_model import (
    load_all_baseline4_sleeves,
    load_cost_model,
)

DEFAULT_FP_CONFIG = Path("config/cost_models_fundingpips_50k.yaml")
DEFAULT_TELEMETRY_GLOB = "data/trial_telemetry/fills_*.jsonl"
SLIPPAGE_KILL_MULT = 1.5


def load_fill_records(path: Path) -> list[dict[str, Any]]:
    """Read structured JSONL fill records without mutating anything."""
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        parsed: Any = json.loads(line)
        if isinstance(parsed, dict):
            out.append(cast(dict[str, Any], parsed))
    return out


def analyze_trial_fills(
    records: Sequence[dict[str, Any]],
    *,
    config_path: Path | str = DEFAULT_FP_CONFIG,
    kill_mult: float = SLIPPAGE_KILL_MULT,
) -> dict[str, Any]:
    """Summarize realized slippage & spread vs SSOT baseline (in-memory, zero side effects)."""
    sleeves = load_all_baseline4_sleeves(config_path=config_path)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        if rec.get("lot_quantization_skip"):
            continue
        sid = str(rec.get("sleeve_id") or "").strip()
        if not sid:
            continue
        grouped.setdefault(sid, []).append(rec)

    skipped_count = sum(1 for r in records if bool(r.get("lot_quantization_skip")))
    summary: dict[str, Any] = {
        "total_records": len(records),
        "filled_records": sum(len(v) for v in grouped.values()),
        "quantization_skips": skipped_count,
        "kill_mult": float(kill_mult),
        "sleeves": {},
        "kill_alerts": [],
    }

    for sid, rows in sorted(grouped.items()):
        if sid in sleeves:
            spec = sleeves[sid]
            cm = load_cost_model(spec.instrument_id, config_path=config_path)
            assumed_slip_bps = float(cm.slippage_bps)
            assumed_spread_bps = float(cm.spread_bps)
            symbol = spec.broker_symbol
        else:
            sym = str(rows[0].get("symbol") or "").strip()
            cm = load_cost_model(sym, config_path=config_path)
            assumed_slip_bps = float(cm.slippage_bps)
            assumed_spread_bps = float(cm.spread_bps)
            symbol = cm.symbol

        slips = np.array(
            [float(r.get("slippage_bps_entry", 0.0)) for r in rows], dtype=float
        )
        spreads = np.array(
            [float(r.get("spread_bps_entry", 0.0)) for r in rows], dtype=float
        )
        mean_slip = float(np.mean(slips))
        p90_slip = float(np.percentile(slips, 90))
        mean_spread = float(np.mean(spreads))
        p90_spread = float(np.percentile(spreads, 90))
        kill_threshold = assumed_slip_bps * float(kill_mult)
        kill_triggered = (mean_slip > kill_threshold) or (p90_slip > kill_threshold)
        entry: dict[str, Any] = {
            "symbol": symbol,
            "n_fills": len(rows),
            "assumed_slippage_bps": round(assumed_slip_bps, 4),
            "mean_slippage_bps": round(mean_slip, 4),
            "p90_slippage_bps": round(p90_slip, 4),
            "kill_threshold_bps": round(kill_threshold, 4),
            "assumed_spread_bps": round(assumed_spread_bps, 4),
            "mean_spread_bps": round(mean_spread, 4),
            "p90_spread_bps": round(p90_spread, 4),
            "kill_slippage_check": bool(kill_triggered),
        }
        summary["sleeves"][sid] = entry
        if kill_triggered:
            summary["kill_alerts"].append(
                f"KILL_SLIPPAGE_CHECK {sid} ({symbol}): mean={mean_slip:.4f}bps p90={p90_slip:.4f}bps > {kill_threshold:.4f}bps ({kill_mult:.2f}x of {assumed_slip_bps:.4f}bps)"
            )
    return summary


def format_report_text(summary: dict[str, Any]) -> str:
    """Format human-readable CLI summary."""
    lines = [
        f"TRIAL FILL TELEMETRY REPORT: total={summary['total_records']} filled={summary['filled_records']} skips={summary['quantization_skips']}",
    ]
    if not summary["sleeves"]:
        lines.append("NO_FILLS_RECORDED")
        return "\n".join(lines)
    for sid, st in summary["sleeves"].items():
        flag = " [KILL_SLIPPAGE_CHECK]" if st["kill_slippage_check"] else " [OK]"
        lines.append(
            f"  {sid:36s} n={st['n_fills']:3d} "
            f"slip={st['mean_slippage_bps']:.4f}/{st['p90_slippage_bps']:.4f}bps (base={st['assumed_slippage_bps']:.4f}, thr={st['kill_threshold_bps']:.4f}) "
            f"spread={st['mean_spread_bps']:.4f}/{st['p90_spread_bps']:.4f}bps (base={st['assumed_spread_bps']:.4f}){flag}"
        )
    for alert in summary["kill_alerts"]:
        lines.append(f"ALERT: {alert}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only FundingPips-Trial fill slippage & spread report."
    )
    parser.add_argument(
        "--input", type=Path, required=True, help="JSONL telemetry file"
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_FP_CONFIG)
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    records = load_fill_records(args.input)
    summary = analyze_trial_fills(records, config_path=args.config)
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(format_report_text(summary))
    return 1 if summary["kill_alerts"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
