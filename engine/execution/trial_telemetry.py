"""Append-only structured JSONL telemetry for FundingPips-Trial forward-test fills.

Writes strictly outside `data/trading.db` (default `data/trial_telemetry/`) so
the runtime SQLite ledger and dashboard remain untouched during calibration.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

DEFAULT_TELEMETRY_DIR = Path("data/trial_telemetry")


@dataclass(frozen=True)
class TrialFillTelemetryRecord:
    """One auditable entry/exit telemetry record for live slippage & spread calibration."""

    timestamp_utc: str
    sleeve_id: str
    magic_number: int
    symbol: str
    direction: str
    risk_profile: str
    intended_entry_px: float
    fill_px: float
    spread_bps_entry: float
    spread_bps_exit: float | None
    slippage_bps_entry: float
    slippage_bps_exit: float | None
    commission_usd: float
    swap_usd: float
    lot_raw: float
    lot_final: float
    lot_quantization_skip: bool
    sizing_method: str
    close_reason: str | None
    net_r: float | None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def compute_adverse_slippage_bps(
    *, direction: str, intended_px: float, fill_px: float
) -> float:
    """Positive bps means worse fill than intended (BUY paid higher, SELL filled lower)."""
    if intended_px <= 0.0:
        return 0.0
    norm = direction.strip().upper()
    if norm in ("BUY", "LONG"):
        delta = fill_px - intended_px
    elif norm in ("SELL", "SHORT"):
        delta = intended_px - fill_px
    else:
        raise ValueError(f"Unsupported direction {direction!r}")
    return round((delta / intended_px) * 10_000.0, 6)


def compute_spread_bps(*, spread_price: float, reference_px: float) -> float:
    """Convert price spread to basis points relative to reference price."""
    if reference_px <= 0.0 or spread_price < 0.0:
        return 0.0
    return round((spread_price / reference_px) * 10_000.0, 6)


class TrialTelemetryWriter:
    """Append-only JSONL writer for forward-test fill records (zero DB mutation)."""

    def __init__(
        self,
        *,
        risk_profile: str,
        output_dir: Path | str = DEFAULT_TELEMETRY_DIR,
    ) -> None:
        self.risk_profile = str(risk_profile).strip()
        if not self.risk_profile:
            raise ValueError("risk_profile must be non-empty")
        self.output_dir = Path(output_dir)
        self.path = self.output_dir / f"fills_{self.risk_profile}.jsonl"

    def append(self, record: TrialFillTelemetryRecord) -> Path:
        """Append one validated telemetry record as a single JSON line."""
        self.output_dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record.to_dict(), ensure_ascii=False, allow_nan=False)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        return self.path
