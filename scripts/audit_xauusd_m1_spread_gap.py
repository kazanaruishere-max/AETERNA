# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
# pyright: reportOperatorIssue=false
# pyright: reportAttributeAccessIssue=false
# pyright: reportArgumentType=false
# pyright: reportCallIssue=false
# pyright: reportUnknownLambdaType=false
# pyright: reportIndexIssue=false
# pyright: reportMissingTypeArgument=false
"""M1 spread term-structure + gap census audit (descriptive, no PnL)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

PARQUET = Path("data/historical/xauusdm_m1_probe.parquet")
GAP_THRESHOLDS_S = (15 * 60, 60 * 60, 6 * 3600, 24 * 3600)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def audit_frame(df: pd.DataFrame) -> dict[str, object]:
    if "spread" not in df.columns:
        return {"ok": False, "error": "BLOCKED_SPREAD_COLUMN"}
    d = df.copy()
    d["ts"] = pd.to_datetime(d["timestamp_utc"], utc=True)
    d = d.sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    d["hour"] = d["ts"].dt.hour
    d["spread_num"] = pd.to_numeric(d["spread"], errors="coerce")
    hourly: list[dict[str, object]] = []
    for h in range(24):
        sub = d[d["hour"] == h]
        if sub.empty:
            hourly.append({"hour": h, "n": 0, "median_spread_pts": None, "p90_spread_pts": None, "max_spread_pts": None})
            continue
        hourly.append(
            {
                "hour": h,
                "n": len(sub),
                "median_spread_pts": float(sub["spread_num"].median()),
                "p90_spread_pts": float(sub["spread_num"].quantile(0.90)),
                "max_spread_pts": float(sub["spread_num"].max()),
            }
        )
    gaps_s = d["ts"].diff().dt.total_seconds().dropna().to_numpy(dtype=float)
    start = d["ts"].shift(1)
    end = d["ts"]
    order = np.argsort(gaps_s)[::-1][:10]
    largest = [
        {
            "start_utc": str(start.iloc[int(i)]),
            "end_utc": str(end.iloc[int(i) + 1]),
            "duration_hours": round(float(gaps_s[int(i)] / 3600.0), 3),
            "duration_seconds": float(gaps_s[int(i)]),
        }
        for i in order
    ]
    return {
        "ok": True,
        "rows": len(d),
        "first_utc": str(d["ts"].min()) if len(d) else None,
        "last_utc": str(d["ts"].max()) if len(d) else None,
        "has_real_volume": "real_volume" in d.columns,
        "hourly_spread": hourly,
        "gap_counts": {str(int(t)): int((gaps_s > t).sum()) for t in GAP_THRESHOLDS_S},
        "largest_gaps": largest,
        "median_spread_pts": float(d["spread_num"].median()) if len(d) else None,
        "p90_spread_pts": float(d["spread_num"].quantile(0.90)) if len(d) else None,
        "max_spread_pts": float(d["spread_num"].max()) if len(d) else None,
    }


def main() -> int:
    if not PARQUET.exists():
        print(json.dumps({"ok": False, "error": "PARQUET_MISSING", "path": str(PARQUET)}, indent=2))
        return 2
    out = audit_frame(pd.read_parquet(PARQUET))
    out["sha256"] = sha256_file(PARQUET)
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if bool(out.get("ok")) else 2


if __name__ == "__main__":
    raise SystemExit(main())
