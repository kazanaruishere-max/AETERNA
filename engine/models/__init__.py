"""Core domain data models for Aeterna Quant Engine.

All models are immutable dataclasses (frozen=True) to guarantee thread safety
and data integrity across ingestion, risk gating, and storage.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

Timeframe = Literal["M1", "M15", "H1", "H4"]
CandleSource = Literal["exness_mt5", "oanda_v20", "fundingpips_mt5"]
TradeDirection = Literal["LONG", "SHORT"]
DataTag = Literal["training", "validation", "forward_test", "live_production"]
StateMachineState = Literal[
    "NORMAL", "PRE_NEWS_WATCH", "PAUSED", "RECOVERY_CHECK", "MANUAL_OVERRIDE"
]
ExitReason = Literal[
    "sl_hit",
    "tp_hit",
    "trailing_hit",
    "partial_close",
    "time_invalidation",
    "regime_invalidation",
    "pre_rollover_force",
    "manual_emergency",
]
BlockedReason = Literal[
    "risk_gate_daily_loss",
    "risk_gate_max_dd",
    "state_machine_paused",
    "state_machine_pre_news",
    "low_liquidity_extreme",
    "max_concurrent_exceeded",
    "stale_signal_expired",
    "arbitration_lost",
]
ModelStatus = Literal["candidate", "active", "archived", "rejected"]
ReplayStatus = Literal["PENDING", "RUNNING", "COMPLETED", "BLOCKED", "INTERRUPTED"]
ReplayMode = Literal["STRATEGY_ONLY", "NEWS_BLOCK_ONLY"]
RecordOrigin = Literal["LIVE", "REPLAY"]


@dataclass(frozen=True)
class CandleRecord:
    """Historical or live OHLCV candle for hot-tier storage."""

    pair: str
    timeframe: Timeframe
    timestamp_utc: str  # ISO-8601 UTC format: YYYY-MM-DDTHH:MM:SSZ
    source: CandleSource
    open: float
    high: float
    low: float
    close: float
    tick_volume: int


@dataclass(frozen=True)
class TradeRecord:
    """Execution trade ledger entry."""

    trade_id: str
    timestamp_entry_utc: str
    pair: str
    direction: TradeDirection
    data_tag: DataTag
    state_machine_state: StateMachineState
    regime_detected: str
    strategy_selected: str
    confidence_score: float  # Range: 0.0 - 100.0
    hypothesis: str
    entry_price: float
    sl: float
    tp: float
    lot_size: float  # Min: 0.01
    spread_at_entry: float
    model_version_id: str
    timestamp_exit_utc: str | None = None
    exit_price: float | None = None
    exit_reason: ExitReason | None = None
    pnl_usd: float | None = None
    pnl_pips: float | None = None
    slippage_realized: float | None = None
    account_login: int | None = None
    broker_server: str | None = None
    trade_mode: int | None = None
    initial_sl: float | None = None
    partial_closed: int = 0
    magic_number: int | None = None


@dataclass(frozen=True)
class BlockedSignalRecord:
    """Audit entry for signals rejected by risk gates or news state machine."""

    timestamp_utc: str
    pair: str
    direction: TradeDirection
    strategy_selected: str
    reason_blocked: BlockedReason
    confidence_at_time: float
    would_be_entry_price: float
    current_spread: float
    details: str | None = None
    id: int | None = None
    origin: RecordOrigin = "LIVE"
    replay_id: str | None = None


@dataclass(frozen=True)
class ModelRegistryRecord:
    """Model version tracking metadata."""

    model_version: str
    training_date_utc: str
    data_range: str
    hyperparameters: str
    backtest_metrics: str
    status: ModelStatus
    forward_test_metrics: str | None = None
    deployed_at_utc: str | None = None


@dataclass(frozen=True)
class SystemStateRecord:
    """IPC shared memory/state singleton record."""

    state: StateMachineState
    current_spread: float
    spread_baseline: float
    spread_z_score: float
    active_positions_count: int  # >= 0 (multi-sleeve portfolio)
    equity_usd: float
    daily_pnl_usd: float
    trades_today_count: int  # 0 to 5
    last_updated_utc: str
    last_news_event: str | None = None
    id: int = 1
    account_login: int | None = None
    broker_server: str | None = None
    trade_mode: int | None = None
    initial_balance_usd: float | None = None
    peak_equity_usd: float | None = None
    day_open_balance_usd: float | None = None
    day_open_equity_usd: float | None = None
    day_open_utc: str | None = None
    last_heartbeat_utc: str | None = None


@dataclass(frozen=True)
class BarCursorRecord:
    """Tracks the last closed bar timestamp per symbol/timeframe for resume safety."""

    symbol: str
    timeframe: Timeframe
    last_closed_bar_ts: int
    updated_at_ms: int
    config_hash: str | None = None


@dataclass(frozen=True)
class SignalObservationRecord:
    """Virtual position and forward-test tracker for a single trading signal."""

    signal_id: str
    symbol: str
    bar_ts: int
    strategy_id: str
    order_type: str
    state: str
    entry_px: float
    sl_px: float
    tp_px: float
    lot_virtual: float
    partial_skipped_min_lot: int = 0
    r_realized_net: float = 0.0
    exit_reason: str | None = None
    origin: RecordOrigin = "LIVE"
    replay_id: str | None = None


@dataclass(frozen=True)
class NewsTelemetryRecord:
    """Audit telemetry for news deviation impact on spread."""

    event_id: str
    symbol: str
    release_ts: int
    peak_spread_pts: float
    max_z_score: float
    actual_val: float | None = None
    consensus_val: float | None = None
    range_1m: float | None = None
    range_5m: float | None = None
    range_15m: float | None = None
    range_60m: float | None = None


@dataclass(frozen=True)
class ReplayRunRecord:
    """Audit trail record for restart gap replay execution runs."""

    replay_id: str
    symbol: str
    timeframe: Timeframe
    last_cursor_ts: int
    first_missed_bar_ts: int
    last_missed_bar_ts: int
    missed_count: int
    started_at_utc: str
    status: ReplayStatus
    replay_mode: ReplayMode
    config_hash: str
    strategy_id: str
    model_id: str
    finished_at_utc: str | None = None
    observations_created: int = 0
    blocked_created: int = 0
    error_text: str | None = None


@dataclass(frozen=True)
class InstrumentContext:
    """Immutable per-instrument identity and specification contract for multi-asset runtime."""

    instrument_id: str
    venue_id: str
    venue_symbol: str
    display_name: str
    strategy_id: str
    contract_size: float
    tick_size: float
    tick_value: float
    min_lot: float
    lot_step: float
    pip_size: float
    config_hash: str

    def __post_init__(self) -> None:
        """Validate non-empty string identities and positive finite numeric specs."""
        str_fields = (
            ("instrument_id", self.instrument_id),
            ("venue_id", self.venue_id),
            ("venue_symbol", self.venue_symbol),
            ("display_name", self.display_name),
            ("strategy_id", self.strategy_id),
            ("config_hash", self.config_hash),
        )
        for field_name, str_value in str_fields:
            if not str_value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")

        num_fields = (
            ("contract_size", self.contract_size),
            ("tick_size", self.tick_size),
            ("tick_value", self.tick_value),
            ("min_lot", self.min_lot),
            ("lot_step", self.lot_step),
            ("pip_size", self.pip_size),
        )
        for field_name, num_value in num_fields:
            if (
                isinstance(num_value, bool)
                or not math.isfinite(num_value)
                or num_value <= 0
            ):
                raise ValueError(f"{field_name} must be a finite number > 0")
