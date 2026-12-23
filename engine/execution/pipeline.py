"""Task Packet #4 Execution Pipeline & SQLite Trade Reconciliation Recorder.

Module: engine.execution.pipeline
Responsibility: Connects Signal -> UniversalSizer -> Go Watchdog /v1/validate_order
    -> ExnessBrokerBridge -> PositionManager -> SQLite `trades` ledger.
    Fail-closed by default (`execution_enabled=False`, MODE=SIGNAL_ONLY).
Owner: aeterna-architect
Tier: Tier A
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

from engine.execution.broker_bridge import (
    ExnessBrokerBridge,
    OrderDirection,
    OrderRequest,
)
from engine.execution.position_manager import PositionManager, PositionState
from engine.models import (
    DataTag,
    ExitReason,
    StateMachineState,
    TradeDirection,
    TradeRecord,
)
from engine.monitoring.decay_monitor import LiveDecayMonitor, RegimePermissionMatrix
from engine.risk_gate.adapter_contract import AdapterContract
from engine.risk_gate.universal_sizer import (
    LedgerSnapshot,
    SizingRequest,
    calculate_lot,
)
from engine.shared.db.database import DatabaseManager, format_trade_id

logger = logging.getLogger("aeterna.execution.pipeline")

DEFAULT_WATCHDOG_BIND_ADDR = "127.0.0.1:20129"
DEFAULT_WATCHDOG_URL = f"http://{DEFAULT_WATCHDOG_BIND_ADDR}/v1/validate_order"


def resolve_watchdog_url() -> str:
    """Resolve Go Watchdog validation URL from SSOT env vars, defaulting to 127.0.0.1:20129."""
    explicit_url = os.environ.get("AETERNA_WATCHDOG_URL", "").strip()
    if explicit_url:
        return explicit_url
    bind_addr = os.environ.get("AETERNA_WATCHDOG_BIND_ADDR", "").strip()
    if bind_addr:
        if bind_addr.startswith(("http://", "https://")):
            return f"{bind_addr.rstrip('/')}/v1/validate_order"
        return f"http://{bind_addr.rstrip('/')}/v1/validate_order"
    return DEFAULT_WATCHDOG_URL


@dataclass(frozen=True)
class ExecutionCandidate:
    """Normalized execution candidate passed from strategy/Loop B into pipeline."""

    signal_id: str
    symbol: str
    direction: OrderDirection
    entry_price: float
    sl_price: float
    tp_price: float
    strategy_id: str
    regime_detected: str
    confidence_score: float
    hypothesis: str
    spread_at_entry: float
    model_version_id: str = "deterministic-quant-v1"
    data_tag: DataTag = "forward_test"
    state_machine_state: StateMachineState = "NORMAL"
    account_login: int | None = None
    broker_server: str | None = None
    trade_mode: int | None = None


@dataclass(frozen=True)
class PipelineOutcome:
    """Auditable result of one ExecutionPipeline dispatch."""

    executed: bool
    reason: str
    ticket: int | None = None
    lot_size: float = 0.0
    trade_id: str | None = None


def http_watchdog_validator(
    payload: dict[str, Any],
    *,
    url: str | None = None,
    timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Call Go Watchdog /v1/validate_order with fail-closed error handling."""
    effective_url = url if url is not None else resolve_watchdog_url()
    req = urllib.request.Request(
        effective_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8")
            parsed: Any = json.loads(raw)
            if isinstance(parsed, dict):
                return cast(dict[str, Any], parsed)
            return {"allowed": False, "reason": "invalid_watchdog_response"}
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        logger.error("Watchdog validation failed (fail-closed): %s", exc)
        return {"allowed": False, "reason": f"watchdog_unavailable:{exc}"}


class TradeReconciliationRecorder:
    """Records executed trades idempotently into SQLite `trades` ledger."""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db_manager = db_manager
        self._recorded_trade_ids: set[str] = set()

    def record_open(
        self,
        *,
        ticket: int,
        candidate: ExecutionCandidate,
        lot_size: float,
        executed_price: float,
        account_login: int | None = None,
        broker_server: str | None = None,
        trade_mode: int | None = None,
    ) -> TradeRecord:
        """Persist opened deal into SQLite `trades` once per broker-scoped ticket."""
        eff_login = account_login if account_login is not None else candidate.account_login
        eff_server = broker_server if broker_server is not None else candidate.broker_server
        eff_mode = trade_mode if trade_mode is not None else candidate.trade_mode
        trade_id = format_trade_id(
            ticket, broker_server=eff_server, account_login=eff_login
        )
        dir_db: TradeDirection = "LONG" if candidate.direction == "BUY" else "SHORT"
        rec = TradeRecord(
            trade_id=trade_id,
            timestamp_entry_utc=datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            pair=candidate.symbol,
            direction=dir_db,
            data_tag=candidate.data_tag,
            state_machine_state=candidate.state_machine_state,
            regime_detected=candidate.regime_detected,
            strategy_selected=candidate.strategy_id,
            confidence_score=min(100.0, max(0.0, float(candidate.confidence_score))),
            hypothesis=candidate.hypothesis,
            entry_price=float(executed_price),
            sl=float(candidate.sl_price),
            tp=float(candidate.tp_price),
            lot_size=float(lot_size),
            spread_at_entry=float(candidate.spread_at_entry),
            model_version_id=candidate.model_version_id,
            account_login=eff_login,
            broker_server=eff_server,
            trade_mode=eff_mode,
        )
        if trade_id not in self._recorded_trade_ids:
            self.db_manager.insert_trade(rec)
            self._recorded_trade_ids.add(trade_id)
        return rec

    def record_close(
        self,
        *,
        trade_id: str,
        exit_price: float,
        pnl_usd: float,
        pnl_pips: float,
        exit_reason: ExitReason,
        slippage_realized: float | None = None,
        timestamp_exit_utc: str | None = None,
    ) -> bool:
        """Reconcile closed MT5 deal into SQLite `trades` idempotently."""
        exit_ts = timestamp_exit_utc or datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.db_manager.get_connection() as conn:
            cur = conn.execute(
                """
                UPDATE trades
                SET timestamp_exit_utc = ?,
                    exit_price = ?,
                    exit_reason = ?,
                    pnl_usd = ?,
                    pnl_pips = ?,
                    slippage_realized = ?
                WHERE trade_id = ? AND timestamp_exit_utc IS NULL
                """,
                (
                    exit_ts,
                    float(exit_price),
                    exit_reason,
                    float(pnl_usd),
                    float(pnl_pips),
                    float(slippage_realized) if slippage_realized is not None else None,
                    trade_id,
                ),
            )
            return cur.rowcount > 0


def probability_to_multiplier(confidence_score: float) -> Decimal:
    """Map calibrated probability score [0..1] to deterministic sizer tier {0, 0.25, 0.5, 1}."""
    if confidence_score < 0.50:
        return Decimal(0)
    if confidence_score < 0.60:
        return Decimal("0.25")
    if confidence_score < 0.72:
        return Decimal("0.5")
    return Decimal(1)


def build_calibrated_execution_pipeline(
    instrument_id: str,
    *,
    bridge: ExnessBrokerBridge,
    position_manager: PositionManager,
    db_manager: DatabaseManager,
    execution_enabled: bool = False,
    watchdog_validator: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> ExecutionPipeline:
    """Construct an ExecutionPipeline pre-wired with calibrated risk, decay, & regime gates."""
    from engine.runtime.instrument_registry import (
        load_calibrated_runtime_risk_profile,
        resolve_instrument_binding,
    )

    binding = resolve_instrument_binding(instrument_id)
    if not binding.runtime_ready:
        raise ValueError(f"Instrument {instrument_id!r} is fail-closed (runtime_ready=False)")
    ctx = binding.context
    profile = load_calibrated_runtime_risk_profile(instrument_id)
    adapter = AdapterContract(
        instrument_id=ctx.instrument_id,
        venue_symbol=ctx.venue_symbol,
        contract_size=Decimal(str(ctx.contract_size)),
        tick_size=Decimal(str(ctx.tick_size)),
        tick_value=Decimal(str(ctx.tick_value)),
        min_lot=Decimal(str(ctx.min_lot)),
        lot_step=Decimal(str(ctx.lot_step)),
        max_lot=Decimal(100),
        risk_cap_pct=profile.risk_cap_pct,
        session_verified=True,
        cost_model_complete=True,
    )
    return ExecutionPipeline(
        adapter=adapter,
        bridge=bridge,
        position_manager=position_manager,
        db_manager=db_manager,
        execution_enabled=execution_enabled,
        watchdog_validator=watchdog_validator,
        decay_monitor=LiveDecayMonitor(baseline=profile.decay_baseline),
        regime_matrix=profile.regime_matrix,
        use_probability_scaling=True,
    )


class ExecutionPipeline:
    """Fail-closed execution pipeline wiring UniversalSizer, Watchdog, Bridge, PM, and DB."""

    def __init__(
        self,
        *,
        adapter: AdapterContract,
        bridge: ExnessBrokerBridge,
        position_manager: PositionManager,
        db_manager: DatabaseManager,
        execution_enabled: bool = False,
        watchdog_validator: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        decay_monitor: LiveDecayMonitor | None = None,
        regime_matrix: RegimePermissionMatrix | None = None,
        use_probability_scaling: bool = False,
    ) -> None:
        self.adapter = adapter
        self.bridge = bridge
        self.position_manager = position_manager
        self.recorder = TradeReconciliationRecorder(db_manager=db_manager)
        self.execution_enabled = bool(execution_enabled)
        self.watchdog_validator = watchdog_validator or http_watchdog_validator
        self.decay_monitor = decay_monitor
        self.regime_matrix = regime_matrix
        self.use_probability_scaling = bool(use_probability_scaling)

    def execute_candidate(
        self,
        candidate: ExecutionCandidate,
        ledger: LedgerSnapshot,
        *,
        news_state: str = "NORMAL",
        spread_state: str = "NORMAL",
        multiplier: Decimal = Decimal(1),
        vol_state: str = "HIGH_VOL",
        trend_state: str = "TRENDING",
    ) -> PipelineOutcome:
        """Size, validate via Watchdog, optionally execute on broker, and auto-record."""
        if not self.execution_enabled:
            return PipelineOutcome(executed=False, reason="signal_only_mode")

        eff_mult = multiplier
        if self.use_probability_scaling:
            prob_mult = probability_to_multiplier(candidate.confidence_score)
            if prob_mult <= Decimal(0):
                return PipelineOutcome(executed=False, reason="probability_below_threshold")
            eff_mult = min(eff_mult, prob_mult)
        if self.decay_monitor is not None:
            decay = self.decay_monitor.evaluate()
            if decay.multiplier <= 0.0:
                return PipelineOutcome(executed=False, reason=f"decay_paused:{decay.reason}")
            eff_mult = min(eff_mult, Decimal(str(decay.multiplier)))

        if self.regime_matrix is not None:
            reg_mult = self.regime_matrix.multiplier_for(vol_state, trend_state)
            if reg_mult <= 0.0:
                return PipelineOutcome(
                    executed=False,
                    reason=f"regime_blocked:{vol_state}|{trend_state}",
                )
            eff_mult = min(eff_mult, Decimal(str(reg_mult)))

        sizing = calculate_lot(
            SizingRequest(
                adapter=self.adapter,
                ledger=ledger,
                entry_price=Decimal(str(candidate.entry_price)),
                sl_price=Decimal(str(candidate.sl_price)),
                tp_price=Decimal(str(candidate.tp_price)),
                multiplier=eff_mult,
                news_state=news_state,
                spread_state=spread_state,
            )
        )
        if not sizing.allowed or sizing.lot_size <= Decimal(0):
            return PipelineOutcome(executed=False, reason=f"sizer_rejected:{sizing.reason_code}")

        lot_f = float(sizing.lot_size)
        eq_usd = ledger.equity_usd if ledger.equity_usd is not None else Decimal(0)
        c_size = self.adapter.contract_size if self.adapter.contract_size is not None else Decimal(1)
        t_size = self.adapter.tick_size if self.adapter.tick_size is not None else Decimal("0.01")
        t_val = self.adapter.tick_value if self.adapter.tick_value is not None else Decimal(1)
        wd_payload: dict[str, Any] = {
            "pair": candidate.symbol,
            "direction": candidate.direction,
            "lot_size": lot_f,
            "entry_price": float(candidate.entry_price),
            "sl_price": float(candidate.sl_price),
            "account_equity": float(eq_usd),
            "contract_size": float(c_size),
            "tick_size": float(t_size),
            "tick_value": float(t_val),
        }
        wd_res = self.watchdog_validator(wd_payload)
        if not wd_res.get("allowed"):
            return PipelineOutcome(
                executed=False,
                reason=f"watchdog_rejected:{wd_res.get('reason', 'unknown')}",
                lot_size=lot_f,
            )

        order_req = OrderRequest(
            symbol=candidate.symbol,
            direction=candidate.direction,
            lot_size=lot_f,
            entry_price=float(candidate.entry_price),
            sl_price=float(candidate.sl_price),
            tp_price=float(candidate.tp_price),
            comment=f"AETERNA-{candidate.strategy_id[:16]}",
        )
        res = self.bridge.send_market_order(order_req)
        if not res.success or res.order_ticket is None:
            return PipelineOutcome(
                executed=False,
                reason=f"broker_rejected:{res.error_message or res.error_code}",
                lot_size=lot_f,
            )

        exec_px = float(res.executed_price or candidate.entry_price)
        pos_state = PositionState(
            ticket=res.order_ticket,
            position_identifier=res.order_ticket,
            symbol=candidate.symbol,
            direction=candidate.direction,
            open_price=exec_px,
            current_lot=lot_f,
            initial_sl=float(candidate.sl_price),
            current_sl=float(candidate.sl_price),
            tp=float(candidate.tp_price),
            initial_r_pts=abs(exec_px - float(candidate.sl_price)),
            spread_at_entry_usd=float(candidate.spread_at_entry),
        )
        self.position_manager.track_position(pos_state)
        trade_rec = self.recorder.record_open(
            ticket=res.order_ticket,
            candidate=candidate,
            lot_size=lot_f,
            executed_price=exec_px,
        )
        return PipelineOutcome(
            executed=True,
            reason="executed_and_recorded",
            ticket=res.order_ticket,
            lot_size=lot_f,
            trade_id=trade_rec.trade_id,
        )
