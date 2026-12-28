"""Append-only structured JSONL telemetry for FundingPips-Trial forward-test fills.

Writes strictly outside `data/trading.db` (default `data/trial_telemetry/`) so
the runtime SQLite ledger and dashboard remain untouched during calibration.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

DEFAULT_TELEMETRY_DIR = Path("data/trial_telemetry")


@dataclass(frozen=True)
class PositionDealTotals:
    """Aggregated cashflows across ALL deals (DEAL_ENTRY_IN + DEAL_ENTRY_OUT) for one position_id."""

    deal_count: int
    gross_profit_usd: float
    commission_usd: float
    swap_usd: float
    fee_usd: float
    total_net_pnl_usd: float
    net_r: float | None
    deals_complete: bool


def aggregate_position_deals(
    deals: Iterable[Any] | None,
    *,
    initial_risk_usd: float | None = None,
) -> PositionDealTotals:
    """Sum profit, commission, swap, and fee across ALL deals in one MT5 position_id."""
    if deals is None:
        return PositionDealTotals(
            deal_count=0,
            gross_profit_usd=0.0,
            commission_usd=0.0,
            swap_usd=0.0,
            fee_usd=0.0,
            total_net_pnl_usd=0.0,
            net_r=None,
            deals_complete=False,
        )
    deal_list = list(deals)
    if not deal_list:
        return PositionDealTotals(
            deal_count=0,
            gross_profit_usd=0.0,
            commission_usd=0.0,
            swap_usd=0.0,
            fee_usd=0.0,
            total_net_pnl_usd=0.0,
            net_r=None,
            deals_complete=False,
        )
    gross = 0.0
    comm = 0.0
    swap = 0.0
    fee = 0.0
    for d in deal_list:
        gross += float(getattr(d, "profit", 0.0) or 0.0)
        comm += float(getattr(d, "commission", 0.0) or 0.0)
        swap += float(getattr(d, "swap", 0.0) or 0.0)
        fee += float(getattr(d, "fee", 0.0) or 0.0)
    total_net = gross + comm + swap + fee
    net_r: float | None = None
    if initial_risk_usd is not None and initial_risk_usd > 0.0:
        net_r = round(total_net / float(initial_risk_usd), 6)
    return PositionDealTotals(
        deal_count=len(deal_list),
        gross_profit_usd=round(gross, 6),
        commission_usd=round(comm, 6),
        swap_usd=round(swap, 6),
        fee_usd=round(fee, 6),
        total_net_pnl_usd=round(total_net, 6),
        net_r=net_r,
        deals_complete=True,
    )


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

    def append_exit(
        self,
        *,
        timestamp_utc: str,
        sleeve_id: str,
        magic_number: int,
        symbol: str,
        direction: str,
        intended_entry_px: float,
        exit_px: float,
        intended_exit_px: float | None = None,
        spread_bps_entry: float = 0.0,
        spread_price_exit: float = 0.0,
        slippage_bps_entry: float = 0.0,
        commission_usd: float = 0.0,
        swap_usd: float = 0.0,
        lot_raw: float = 0.0,
        lot_final: float = 0.0,
        sizing_method: str = "mt5_order_calc_profit",
        close_reason: str,
        net_r: float,
    ) -> Path:
        """Append an exit-side fill record capturing exit_px, slippage, comm, swap, and net_r."""
        # Closing a BUY executes a SELL; closing a SELL executes a BUY.
        norm_dir = direction.strip().upper()
        exit_dir = "SELL" if norm_dir in ("BUY", "LONG") else "BUY"
        slip_exit = (
            compute_adverse_slippage_bps(
                direction=exit_dir,
                intended_px=float(intended_exit_px),
                fill_px=float(exit_px),
            )
            if intended_exit_px is not None and intended_exit_px > 0.0
            else 0.0
        )
        rec = TrialFillTelemetryRecord(
            timestamp_utc=timestamp_utc,
            sleeve_id=sleeve_id,
            magic_number=int(magic_number),
            symbol=symbol,
            direction=norm_dir,
            risk_profile=self.risk_profile,
            intended_entry_px=float(intended_entry_px),
            fill_px=float(exit_px),
            spread_bps_entry=float(spread_bps_entry),
            spread_bps_exit=compute_spread_bps(
                spread_price=float(spread_price_exit),
                reference_px=float(exit_px),
            ),
            slippage_bps_entry=float(slippage_bps_entry),
            slippage_bps_exit=slip_exit,
            commission_usd=float(commission_usd),
            swap_usd=float(swap_usd),
            lot_raw=float(lot_raw),
            lot_final=float(lot_final),
            lot_quantization_skip=False,
            sizing_method=sizing_method,
            close_reason=close_reason,
            net_r=round(float(net_r), 6),
        )
        return self.append(rec)
