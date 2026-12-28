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
import math
import os
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal, localcontext
from pathlib import Path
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
from engine.risk_gate.adapter_contract import (
    AdapterContract,
    AdapterContractError,
    build_adapter_contract_from_mt5_symbol_info,
    estimate_loss_per_lot_mt5,
)
from engine.risk_gate.universal_sizer import (
    LedgerSnapshot,
    SizingRequest,
    calculate_lot,
)
from engine.shared.cost_model import (
    ALLOWED_SIZING_LOSS_BASES,
    DEFAULT_SIZING_LOSS_BASIS,
    IntradayFlatSchedule,
    is_at_or_after_intraday_flat_open,
    load_cost_model,
    resolve_cost_config_path,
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
    magic_number: int | None = None
    sleeve_id: str | None = None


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

    def __init__(
        self,
        db_manager: DatabaseManager,
        *,
        telemetry_writer: Any | None = None,
        risk_profile_name: str = "legacy",
        sizing_method: str = DEFAULT_SIZING_LOSS_BASIS,
    ) -> None:
        self.db_manager = db_manager
        self.telemetry_writer = telemetry_writer
        self.risk_profile_name = str(risk_profile_name)
        self.sizing_method = str(sizing_method)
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
        magic_number: int | None = None,
    ) -> TradeRecord:
        """Persist opened deal into SQLite `trades` once per broker-scoped ticket."""
        eff_login = (
            account_login if account_login is not None else candidate.account_login
        )
        eff_server = (
            broker_server if broker_server is not None else candidate.broker_server
        )
        eff_mode = trade_mode if trade_mode is not None else candidate.trade_mode
        eff_magic = magic_number if magic_number is not None else candidate.magic_number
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
            initial_sl=float(candidate.sl_price),
            tp=float(candidate.tp_price),
            lot_size=float(lot_size),
            partial_closed=0,
            spread_at_entry=float(candidate.spread_at_entry),
            model_version_id=candidate.model_version_id,
            account_login=eff_login,
            broker_server=eff_server,
            trade_mode=eff_mode,
            magic_number=eff_magic,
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
        intended_exit_price: float | None = None,
        spread_at_exit: float = 0.0,
        commission_usd: float = 0.0,
        swap_usd: float = 0.0,
        net_r: float | None = None,
        sleeve_id: str | None = None,
        magic_number: int | None = None,
        lot_raw: float | None = None,
        position_id: int | None = None,
        mt5_client: Any | None = None,
        initial_risk_usd: float | None = None,
        deals: list[Any] | tuple[Any, ...] | None = None,
    ) -> bool:
        """Reconcile closed MT5 deal into SQLite `trades` and append full ENTRY+EXIT telemetry."""
        from engine.execution.trial_telemetry import aggregate_position_deals

        exit_ts = timestamp_exit_utc or datetime.now(tz=UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        eff_comm = float(commission_usd)
        eff_swap = float(swap_usd)
        eff_pnl_usd = float(pnl_usd)
        eff_net_r = net_r

        raw_deals: Any = deals
        if raw_deals is None and mt5_client is not None and position_id is not None:
            hist_fn = getattr(mt5_client, "history_deals_get", None)
            if callable(hist_fn):
                fetched: Any = hist_fn(position=int(position_id))
                if isinstance(fetched, (list, tuple)):
                    raw_deals = cast(list[Any] | tuple[Any, ...], fetched)
                else:
                    logger.warning(
                        "DEAL_HISTORY_MISSING trade_id=%s position_id=%s (history_deals_get returned %r)",
                        trade_id,
                        position_id,
                        type(fetched).__name__,
                    )
        if raw_deals is not None:
            totals = aggregate_position_deals(
                cast(list[Any] | tuple[Any, ...], raw_deals),
                initial_risk_usd=initial_risk_usd,
            )
            if totals.deals_complete:
                eff_comm = totals.commission_usd
                eff_swap = totals.swap_usd
                eff_pnl_usd = totals.total_net_pnl_usd
                if totals.net_r is not None:
                    eff_net_r = totals.net_r
            else:
                logger.warning(
                    "DEAL_HISTORY_EMPTY trade_id=%s position_id=%s; keeping explicit caller values",
                    trade_id,
                    position_id,
                )

        with self.db_manager.get_connection() as conn:
            row = conn.execute(
                "SELECT pair, direction, entry_price, sl, initial_sl, lot_size, "
                "strategy_selected, magic_number, spread_at_entry "
                "FROM trades WHERE trade_id = ? LIMIT 1",
                (trade_id,),
            ).fetchone()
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
                    eff_pnl_usd,
                    float(pnl_pips),
                    float(slippage_realized) if slippage_realized is not None else None,
                    trade_id,
                ),
            )
            updated = cur.rowcount > 0
        if updated and self.telemetry_writer is not None and row is not None:
            entry_px = float(row["entry_price"])
            init_sl = float(
                row["initial_sl"] if row["initial_sl"] is not None else row["sl"]
            )
            direction = str(row["direction"])
            risk_dist = abs(entry_px - init_sl)
            computed_net_r = eff_net_r
            if computed_net_r is None and risk_dist > 0.0:
                sign = 1.0 if direction.upper() in ("LONG", "BUY") else -1.0
                computed_net_r = (sign * (float(exit_price) - entry_px)) / risk_dist
            eff_magic = (
                int(magic_number)
                if magic_number is not None
                else int(row["magic_number"] or 0)
            )
            eff_lot = float(row["lot_size"])
            self.telemetry_writer.append_exit(
                timestamp_utc=exit_ts,
                sleeve_id=sleeve_id or str(row["strategy_selected"]),
                magic_number=eff_magic,
                symbol=str(row["pair"]),
                direction=direction,
                intended_entry_px=entry_px,
                exit_px=float(exit_price),
                intended_exit_px=intended_exit_price,
                spread_price_exit=float(spread_at_exit),
                commission_usd=eff_comm,
                swap_usd=eff_swap,
                lot_raw=float(lot_raw) if lot_raw is not None else eff_lot,
                lot_final=eff_lot,
                sizing_method=self.sizing_method,
                close_reason=str(exit_reason),
                net_r=float(computed_net_r or 0.0),
            )
        return updated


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
    cost_config_path: Path | str | None = None,
    intraday_flat_schedule: IntradayFlatSchedule | None = None,
    use_live_symbol_info: bool = True,
    symbol_info_provider: Callable[[str], Any] | None = None,
    allocation_profile: str | None = None,
) -> ExecutionPipeline:
    """Construct an ExecutionPipeline pre-wired with calibrated risk, decay, venue & regime gates."""
    from engine.runtime.instrument_registry import (
        load_calibrated_runtime_risk_profile,
        resolve_instrument_binding,
    )

    binding = resolve_instrument_binding(
        instrument_id, cost_config_path=cost_config_path
    )
    if not binding.runtime_ready:
        raise ValueError(
            f"Instrument {instrument_id!r} is fail-closed (runtime_ready=False)"
        )
    ctx = binding.context
    profile = load_calibrated_runtime_risk_profile(
        instrument_id,
        cost_config_path=cost_config_path,
        allocation_profile=allocation_profile,
    )

    effective_cost_path = resolve_cost_config_path(cost_config_path)
    cost_model = load_cost_model(ctx.instrument_id, config_path=effective_cost_path)
    venue_symbol = cost_model.symbol
    eff_flat_sched = (
        intraday_flat_schedule
        if intraday_flat_schedule is not None
        else cost_model.execution_profile.intraday_flat
    )
    if not use_live_symbol_info and (
        Decimal(str(cost_model.contract_size)) != Decimal(str(ctx.contract_size))
        or Decimal(str(cost_model.tick_size)) != Decimal(str(ctx.tick_size))
    ):
        raise ValueError(
            f"Mixed-venue contract mismatch for {instrument_id!r} ({venue_symbol}): "
            f"cost_model=({cost_model.contract_size}, {cost_model.tick_size}) vs "
            f"registry=({ctx.contract_size}, {ctx.tick_size}); use_live_symbol_info=True is required."
        )
    adapter = AdapterContract(
        instrument_id=ctx.instrument_id,
        venue_symbol=venue_symbol,
        contract_size=Decimal(str(cost_model.contract_size)),
        tick_size=Decimal(str(cost_model.tick_size)),
        tick_value=Decimal(str(ctx.tick_value)),
        min_lot=Decimal(str(ctx.min_lot)),
        lot_step=Decimal(str(ctx.lot_step)),
        max_lot=Decimal(100),
        risk_cap_pct=profile.risk_cap_pct,
        min_rr=Decimal(str(cost_model.execution_profile.min_rr)),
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
        intraday_flat_schedule=eff_flat_sched,
        use_live_symbol_info=use_live_symbol_info,
        symbol_info_provider=symbol_info_provider,
        sizing_loss_basis=cost_model.execution_profile.sizing_loss_basis,
    )


def build_baseline4_execution_pipeline(
    sleeve_id: str,
    *,
    bridge: ExnessBrokerBridge,
    position_manager: PositionManager,
    db_manager: DatabaseManager,
    execution_enabled: bool = False,
    risk_profile_name: str | None = None,
    watchdog_validator: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    cost_config_path: Path | str | None = None,
    telemetry_writer: Any | None = None,
    server_name: str | None = None,
    use_live_symbol_info: bool = True,
    symbol_info_provider: Callable[[str], Any] | None = None,
    order_calc_profit_provider: Callable[
        [str, str, Decimal, Decimal, Decimal], Decimal | AdapterContractError
    ]
    | None = None,
) -> ExecutionPipeline:
    """Construct a fail-closed BASELINE_4 sleeve pipeline strictly from SSOT YAML."""
    from engine.runtime.instrument_registry import resolve_baseline4_sleeve_binding
    from engine.shared.cost_model import (
        load_baseline4_sleeve_spec,
        load_concurrency_policy,
        load_cost_model,
        load_risk_profile,
        load_server_guard_policy,
        load_sizing_policy,
        validate_server_guard,
    )

    eff_cost_path = resolve_cost_config_path(cost_config_path)
    # Fail-closed unconditionally: omitting server_name MUST NOT bypass the allowed-server guard.
    validate_server_guard(server_name, config_path=eff_cost_path)
    guard = load_server_guard_policy(config_path=eff_cost_path)
    spec = load_baseline4_sleeve_spec(sleeve_id, config_path=eff_cost_path)
    binding = resolve_baseline4_sleeve_binding(
        sleeve_id, cost_config_path=eff_cost_path
    )
    risk_profile = load_risk_profile(risk_profile_name, config_path=eff_cost_path)
    concurrency = load_concurrency_policy(config_path=eff_cost_path)
    sizing_policy = load_sizing_policy(config_path=eff_cost_path)
    cost_model = load_cost_model(spec.instrument_id, config_path=eff_cost_path)
    ctx = binding.context
    sleeve_risk = Decimal(str(risk_profile.allocations[sleeve_id]))

    adapter = AdapterContract(
        instrument_id=ctx.instrument_id,
        venue_symbol=cost_model.symbol,
        contract_size=Decimal(str(cost_model.contract_size)),
        tick_size=Decimal(str(cost_model.tick_size)),
        tick_value=Decimal(str(ctx.tick_value)),
        min_lot=Decimal(str(ctx.min_lot)),
        lot_step=Decimal(str(ctx.lot_step)),
        max_lot=Decimal(100),
        risk_cap_pct=sleeve_risk,
        max_concurrent_positions=concurrency.max_concurrent_positions,
        max_trades_per_day=spec.max_trades_per_day,
        min_rr=Decimal(str(cost_model.execution_profile.min_rr)),
        session_verified=True,
        cost_model_complete=True,
        allow_no_tp=spec.allow_no_tp,
        max_risk_ceiling_pct=Decimal(str(risk_profile.max_single_sleeve_risk_pct)),
    )
    static_eq = (
        Decimal(str(sizing_policy.static_equity_usd))
        if sizing_policy.sizing_basis == "static"
        else None
    )
    return ExecutionPipeline(
        adapter=adapter,
        bridge=bridge,
        position_manager=position_manager,
        db_manager=db_manager,
        execution_enabled=execution_enabled,
        watchdog_validator=watchdog_validator,
        use_probability_scaling=False,
        intraday_flat_schedule=spec.intraday_flat,
        use_live_symbol_info=use_live_symbol_info,
        symbol_info_provider=symbol_info_provider,
        order_calc_profit_provider=order_calc_profit_provider,
        sizing_loss_basis=guard.sizing_loss_basis,
        risk_profile_name=risk_profile.name,
        sleeve_id=spec.sleeve_id,
        dd_throttle_profile=risk_profile if risk_profile.dd_throttle_enabled else None,
        telemetry_writer=telemetry_writer,
        static_equity_usd=static_eq,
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
        intraday_flat_schedule: IntradayFlatSchedule | None = None,
        use_live_symbol_info: bool = False,
        symbol_info_provider: Callable[[str], Any] | None = None,
        verify_order_calc_profit: bool | None = None,
        order_calc_profit_provider: Callable[
            [str, str, Decimal, Decimal, Decimal], Decimal | AdapterContractError
        ]
        | None = None,
        order_calc_profit_max_dev_pct: float = 1.0,
        sizing_loss_basis: str = DEFAULT_SIZING_LOSS_BASIS,
        risk_profile_name: str = "legacy",
        sleeve_id: str | None = None,
        dd_throttle_profile: Any | None = None,
        telemetry_writer: Any | None = None,
        static_equity_usd: Decimal | None = None,
    ) -> None:
        self.adapter = adapter
        self.bridge = bridge
        self.position_manager = position_manager
        self.recorder = TradeReconciliationRecorder(
            db_manager=db_manager,
            telemetry_writer=telemetry_writer,
            risk_profile_name=risk_profile_name,
            sizing_method=str(sizing_loss_basis).strip().lower(),
        )
        self.execution_enabled = bool(execution_enabled)
        self.watchdog_validator = watchdog_validator or http_watchdog_validator
        self.decay_monitor = decay_monitor
        self.regime_matrix = regime_matrix
        self.use_probability_scaling = bool(use_probability_scaling)
        self.intraday_flat_schedule = intraday_flat_schedule
        self.use_live_symbol_info = bool(use_live_symbol_info)
        self.symbol_info_provider = symbol_info_provider
        self.order_calc_profit_provider = order_calc_profit_provider
        self.risk_profile_name = str(risk_profile_name)
        self.sleeve_id = sleeve_id
        self.dd_throttle_profile = dd_throttle_profile
        self.telemetry_writer = telemetry_writer
        self.static_equity_usd = static_equity_usd
        from engine.shared.cost_model import DDThrottleState

        self._dd_throttle_state = DDThrottleState(active=False)
        norm_basis = str(sizing_loss_basis).strip().lower()
        if norm_basis not in ALLOWED_SIZING_LOSS_BASES:
            raise ValueError(
                f"Unsupported sizing_loss_basis {sizing_loss_basis!r}; "
                f"expected one of {sorted(ALLOWED_SIZING_LOSS_BASES)}"
            )
        self.sizing_loss_basis = norm_basis
        if (
            not math.isfinite(order_calc_profit_max_dev_pct)
            or order_calc_profit_max_dev_pct < 0.0
        ):
            raise ValueError("order_calc_profit_max_dev_pct must be finite and >= 0.0")
        self.order_calc_profit_max_dev_pct = float(order_calc_profit_max_dev_pct)
        # Fail-closed default: ALWAYS verify via order_calc_profit() on live MT5 connections
        # (use_live_symbol_info=True without a mock symbol_info_provider), whenever an
        # explicit order_calc_profit_provider is supplied, or whenever
        # sizing_loss_basis="mt5_order_calc_profit" is enabled.
        if verify_order_calc_profit is None:
            self.verify_order_calc_profit = bool(
                self.sizing_loss_basis == "mt5_order_calc_profit"
                or (self.use_live_symbol_info and self.symbol_info_provider is None)
                or self.order_calc_profit_provider is not None
            )
        else:
            if (
                self.sizing_loss_basis == "mt5_order_calc_profit"
                and not verify_order_calc_profit
            ):
                raise ValueError(
                    "verify_order_calc_profit=False is forbidden when "
                    "sizing_loss_basis='mt5_order_calc_profit'"
                )
            self.verify_order_calc_profit = bool(verify_order_calc_profit)

    @staticmethod
    def _is_usd_quoted_symbol(
        *,
        symbol: str,
        instrument_id: str,
        quote_currency: str | None,
    ) -> bool:
        """Determine whether SL loss in USD scales directly with ``abs(entry - sl) * contract_size``."""
        if quote_currency is not None and quote_currency.strip():
            return quote_currency.strip().upper() == "USD"
        for name in (instrument_id, symbol):
            clean = name.strip().upper()
            if len(clean) >= 6 and clean.endswith("USD"):
                return True
        return False

    def _preflight_order_calc_profit(
        self,
        *,
        candidate: ExecutionCandidate,
        adapter: AdapterContract,
        quote_currency: str | None = None,
    ) -> tuple[AdapterContract, str | None]:
        """Verify or authoritatively derive 1.0-lot SL loss via MT5 ``order_calc_profit``.

        In default ``"formula_crosscheck"`` mode, blocks fail-closed on ``> max_dev_pct``
        deviation between ``tick_value`` formula and MT5 ``order_calc_profit()``.
        In opt-in ``"mt5_order_calc_profit"`` mode, uses MT5's authoritative loss per
        1.0 lot (via an immutable ``AdapterContract`` update with derived ``tick_value``),
        while keeping strict fail-closed checks on non-positive/missing responses and a
        ``[0.5x, 2.0x]`` ``contract_size`` sanity guard for USD-quoted symbols.
        """
        if not self.verify_order_calc_profit:
            if self.sizing_loss_basis == "mt5_order_calc_profit":
                return adapter, "order_calc_profit_rejected:verification_disabled"
            return adapter, None
        if adapter.tick_size is None or adapter.tick_value is None:
            return adapter, "adapter_rejected:adapter_contract_invalid"
        if adapter.tick_size <= Decimal(0) or adapter.tick_value <= Decimal(0):
            return adapter, "adapter_rejected:adapter_contract_invalid"

        entry_d = Decimal(str(candidate.entry_price))
        sl_d = Decimal(str(candidate.sl_price))
        if not entry_d.is_finite() or not sl_d.is_finite() or entry_d == sl_d:
            return adapter, "order_calc_profit_rejected:invalid_risk_geometry"

        if self.order_calc_profit_provider is not None:
            mt5_res = self.order_calc_profit_provider(
                candidate.symbol,
                candidate.direction,
                entry_d,
                sl_d,
                Decimal("1.0"),
            )
        else:
            client = getattr(self.bridge, "client", None)
            if client is None or getattr(client, "connected", False) is not True:
                return adapter, "order_calc_profit_rejected:mt5_not_connected"
            mt5 = getattr(client, "mt5", None)
            if mt5 is None or not hasattr(mt5, "order_calc_profit"):
                return (
                    adapter,
                    "order_calc_profit_rejected:mt5_order_calc_profit_unavailable",
                )
            lock = getattr(client, "lock", None)
            if lock is not None:
                with lock:
                    mt5_res = estimate_loss_per_lot_mt5(
                        mt5,
                        venue_symbol=candidate.symbol,
                        direction=candidate.direction,
                        entry_price=entry_d,
                        sl_price=sl_d,
                        lot=Decimal("1.0"),
                    )
            else:
                mt5_res = estimate_loss_per_lot_mt5(
                    mt5,
                    venue_symbol=candidate.symbol,
                    direction=candidate.direction,
                    entry_price=entry_d,
                    sl_price=sl_d,
                    lot=Decimal("1.0"),
                )

        if isinstance(mt5_res, AdapterContractError):
            return adapter, f"order_calc_profit_rejected:{mt5_res}"
        if not mt5_res.is_finite() or mt5_res <= 0:
            return (
                adapter,
                "order_calc_profit_rejected:mt5_order_calc_profit_non_positive",
            )

        sl_dist = abs(entry_d - sl_d)
        formula_loss = (sl_dist / adapter.tick_size) * adapter.tick_value
        dev_pct = (abs(formula_loss - mt5_res) / mt5_res) * Decimal(100)
        max_dev = Decimal(str(self.order_calc_profit_max_dev_pct))

        if self.sizing_loss_basis == "mt5_order_calc_profit":
            if (
                adapter.contract_size is not None
                and adapter.contract_size > Decimal(0)
                and self._is_usd_quoted_symbol(
                    symbol=candidate.symbol,
                    instrument_id=adapter.instrument_id,
                    quote_currency=quote_currency,
                )
            ):
                contract_est = sl_dist * adapter.contract_size
                ratio = mt5_res / contract_est
                if ratio < Decimal("0.5") or ratio > Decimal("2.0"):
                    logger.critical(
                        "ORDER_CALC_PROFIT_SANITY_FAILED symbol=%s direction=%s "
                        "mt5_1lot=%s contract_est=%s ratio=%.4f allowed=[0.5,2.0] "
                        "— blocking order fail-closed",
                        candidate.symbol,
                        candidate.direction,
                        mt5_res,
                        contract_est,
                        float(ratio),
                    )
                    return (
                        adapter,
                        f"order_calc_profit_sanity_failed:{float(ratio):.4f}x",
                    )

            if dev_pct > max_dev:
                logger.warning(
                    "ORDER_CALC_PROFIT_AUTHORITATIVE_OVERRIDE symbol=%s direction=%s "
                    "formula_1lot=%s mt5_1lot=%s dev_pct=%.4f%% basis=mt5_order_calc_profit",
                    candidate.symbol,
                    candidate.direction,
                    formula_loss,
                    mt5_res,
                    float(dev_pct),
                )
            # Round UP on the 28th digit so reconstructed loss_per_lot never underestimates MT5 loss.
            with localcontext() as dec_ctx:
                dec_ctx.prec = 28
                dec_ctx.rounding = ROUND_CEILING
                authoritative_tick_value = (mt5_res * adapter.tick_size) / sl_dist
            return replace(adapter, tick_value=authoritative_tick_value), None

        if dev_pct > max_dev:
            logger.critical(
                "ORDER_CALC_PROFIT_DEVIATION symbol=%s direction=%s formula_1lot=%s "
                "mt5_1lot=%s dev_pct=%.4f%% max_allowed=%.2f%% — blocking order fail-closed",
                candidate.symbol,
                candidate.direction,
                formula_loss,
                mt5_res,
                float(dev_pct),
                self.order_calc_profit_max_dev_pct,
            )
            return adapter, f"order_calc_profit_deviation:{float(dev_pct):.4f}pct"
        return adapter, None

    def _resolve_active_adapter_with_meta(
        self, symbol: str
    ) -> tuple[AdapterContract | AdapterContractError, str | None]:
        """Return live MT5-derived AdapterContract and optional ``currency_profit``."""
        if not self.use_live_symbol_info and self.symbol_info_provider is None:
            return self.adapter, None
        symbol_info: Any = None
        if self.symbol_info_provider is not None:
            symbol_info = self.symbol_info_provider(symbol)
        else:
            client = getattr(self.bridge, "client", None)
            if client is None or getattr(client, "connected", False) is not True:
                return AdapterContractError("mt5_not_connected"), None
            mt5 = getattr(client, "mt5", None)
            if mt5 is None or not hasattr(mt5, "symbol_info"):
                return AdapterContractError("mt5_symbol_info_unavailable"), None
            lock = getattr(client, "lock", None)
            if lock is not None:
                with lock:
                    symbol_info = mt5.symbol_info(symbol)
            else:
                symbol_info = mt5.symbol_info(symbol)
        raw_cp = getattr(symbol_info, "currency_profit", None)
        quote_currency = raw_cp.strip() if isinstance(raw_cp, str) else None
        contract = build_adapter_contract_from_mt5_symbol_info(
            symbol_info,
            instrument_id=self.adapter.instrument_id,
            venue_symbol=symbol,
            risk_cap_pct=self.adapter.risk_cap_pct,
            max_daily_loss_pct=self.adapter.max_daily_loss_pct,
            max_drawdown_pct=self.adapter.max_drawdown_pct,
            max_concurrent_positions=self.adapter.max_concurrent_positions,
            max_trades_per_day=self.adapter.max_trades_per_day,
            min_rr=self.adapter.min_rr,
            session_verified=self.adapter.session_verified,
            cost_model_complete=self.adapter.cost_model_complete,
            allow_no_tp=self.adapter.allow_no_tp,
            max_risk_ceiling_pct=self.adapter.max_risk_ceiling_pct,
        )
        return contract, quote_currency

    def _resolve_active_adapter(
        self, symbol: str
    ) -> AdapterContract | AdapterContractError:
        """Return live MT5-derived AdapterContract when enabled (zero static fallback)."""
        contract, _ = self._resolve_active_adapter_with_meta(symbol)
        return contract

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
        current_utc: datetime | None = None,
    ) -> PipelineOutcome:
        """Size, validate via Watchdog, optionally execute on broker, and auto-record."""
        if not self.execution_enabled:
            return PipelineOutcome(executed=False, reason="signal_only_mode")

        if self.intraday_flat_schedule is not None:
            eval_utc = (
                datetime.now(UTC)
                if current_utc is None
                else (
                    current_utc.replace(tzinfo=UTC)
                    if current_utc.tzinfo is None
                    else current_utc.astimezone(UTC)
                )
            )
            if is_at_or_after_intraday_flat_open(
                int(eval_utc.timestamp()), self.intraday_flat_schedule
            ):
                return PipelineOutcome(
                    executed=False, reason="intraday_flat_cutoff_active"
                )

        eff_adapter_res, quote_currency = self._resolve_active_adapter_with_meta(
            candidate.symbol
        )
        if isinstance(eff_adapter_res, AdapterContractError):
            return PipelineOutcome(
                executed=False, reason=f"adapter_rejected:{eff_adapter_res}"
            )
        eff_adapter, preflight_err = self._preflight_order_calc_profit(
            candidate=candidate,
            adapter=eff_adapter_res,
            quote_currency=quote_currency,
        )
        if preflight_err is not None:
            return PipelineOutcome(executed=False, reason=preflight_err)

        eff_mult = multiplier
        if self.use_probability_scaling:
            prob_mult = probability_to_multiplier(candidate.confidence_score)
            if prob_mult <= Decimal(0):
                return PipelineOutcome(
                    executed=False, reason="probability_below_threshold"
                )
            eff_mult = min(eff_mult, prob_mult)
        if self.decay_monitor is not None:
            decay = self.decay_monitor.evaluate()
            if decay.multiplier <= 0.0:
                return PipelineOutcome(
                    executed=False, reason=f"decay_paused:{decay.reason}"
                )
            eff_mult = min(eff_mult, Decimal(str(decay.multiplier)))

        if self.regime_matrix is not None:
            reg_mult = self.regime_matrix.multiplier_for(vol_state, trend_state)
            if reg_mult <= 0.0:
                return PipelineOutcome(
                    executed=False,
                    reason=f"regime_blocked:{vol_state}|{trend_state}",
                )
            eff_mult = min(eff_mult, Decimal(str(reg_mult)))

        if self.dd_throttle_profile is not None:
            from engine.shared.cost_model import step_dd_throttle

            dd_val = float(ledger.drawdown_pct)
            self._dd_throttle_state, throttle_mult = step_dd_throttle(
                self._dd_throttle_state, dd_val, self.dd_throttle_profile
            )
            eff_mult = min(eff_mult, Decimal(str(throttle_mult)))

        eff_ledger = (
            replace(ledger, equity_usd=self.static_equity_usd)
            if self.static_equity_usd is not None and ledger.equity_usd is not None
            else ledger
        )
        sizing = calculate_lot(
            SizingRequest(
                adapter=eff_adapter,
                ledger=eff_ledger,
                entry_price=Decimal(str(candidate.entry_price)),
                sl_price=Decimal(str(candidate.sl_price)),
                tp_price=Decimal(str(candidate.tp_price)),
                multiplier=eff_mult,
                news_state=news_state,
                spread_state=spread_state,
            )
        )
        eff_magic = (
            int(candidate.magic_number)
            if candidate.magic_number is not None
            else int(self.position_manager.magic_number)
        )
        eff_sleeve = candidate.sleeve_id or self.sleeve_id or candidate.strategy_id
        if not sizing.allowed or sizing.lot_size <= Decimal(0):
            if (
                self.telemetry_writer is not None
                and sizing.reason_code == "insufficient_equity_for_min_lot"
            ):
                from engine.execution.trial_telemetry import (
                    TrialFillTelemetryRecord,
                    compute_spread_bps,
                )

                self.telemetry_writer.append(
                    TrialFillTelemetryRecord(
                        timestamp_utc=datetime.now(tz=UTC).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        ),
                        sleeve_id=eff_sleeve,
                        magic_number=eff_magic,
                        symbol=candidate.symbol,
                        direction=candidate.direction,
                        risk_profile=self.risk_profile_name,
                        intended_entry_px=float(candidate.entry_price),
                        fill_px=0.0,
                        spread_bps_entry=compute_spread_bps(
                            spread_price=float(candidate.spread_at_entry),
                            reference_px=float(candidate.entry_price),
                        ),
                        spread_bps_exit=None,
                        slippage_bps_entry=0.0,
                        slippage_bps_exit=None,
                        commission_usd=0.0,
                        swap_usd=0.0,
                        lot_raw=float(sizing.raw_lot),
                        lot_final=0.0,
                        lot_quantization_skip=True,
                        sizing_method=self.sizing_loss_basis,
                        close_reason=sizing.reason_code,
                        net_r=None,
                    )
                )
            return PipelineOutcome(
                executed=False, reason=f"sizer_rejected:{sizing.reason_code}"
            )

        lot_f = float(sizing.lot_size)
        eq_usd = (
            eff_ledger.equity_usd if eff_ledger.equity_usd is not None else Decimal(0)
        )
        if (
            eff_adapter.contract_size is None
            or eff_adapter.tick_size is None
            or eff_adapter.tick_value is None
        ):
            return PipelineOutcome(
                executed=False, reason="adapter_rejected:adapter_contract_invalid"
            )
        wd_payload: dict[str, Any] = {
            "pair": candidate.symbol,
            "direction": candidate.direction,
            "lot_size": lot_f,
            "entry_price": float(candidate.entry_price),
            "sl_price": float(candidate.sl_price),
            "account_equity": float(eq_usd),
            "contract_size": float(eff_adapter.contract_size),
            "tick_size": float(eff_adapter.tick_size),
            "tick_value": float(eff_adapter.tick_value),
            "magic_number": eff_magic,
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
            magic_number=eff_magic,
            comment=f"AETERNA-{candidate.strategy_id[:16]}",
            min_lot=float(eff_adapter.min_lot)
            if eff_adapter.min_lot is not None
            else None,
            lot_step=float(eff_adapter.lot_step)
            if eff_adapter.lot_step is not None
            else None,
            max_lot=float(eff_adapter.max_lot)
            if eff_adapter.max_lot is not None
            else None,
            allow_no_tp=eff_adapter.allow_no_tp,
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
            account_login=candidate.account_login,
            broker_server=candidate.broker_server,
            magic_number=eff_magic,
        )
        self.position_manager.track_position(pos_state)
        trade_rec = self.recorder.record_open(
            ticket=res.order_ticket,
            candidate=candidate,
            lot_size=lot_f,
            executed_price=exec_px,
            magic_number=eff_magic,
        )
        if self.telemetry_writer is not None:
            from engine.execution.trial_telemetry import (
                TrialFillTelemetryRecord,
                compute_adverse_slippage_bps,
                compute_spread_bps,
            )

            self.telemetry_writer.append(
                TrialFillTelemetryRecord(
                    timestamp_utc=datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    sleeve_id=eff_sleeve,
                    magic_number=eff_magic,
                    symbol=candidate.symbol,
                    direction=candidate.direction,
                    risk_profile=self.risk_profile_name,
                    intended_entry_px=float(candidate.entry_price),
                    fill_px=exec_px,
                    spread_bps_entry=compute_spread_bps(
                        spread_price=float(candidate.spread_at_entry),
                        reference_px=float(candidate.entry_price),
                    ),
                    spread_bps_exit=None,
                    slippage_bps_entry=compute_adverse_slippage_bps(
                        direction=candidate.direction,
                        intended_px=float(candidate.entry_price),
                        fill_px=exec_px,
                    ),
                    slippage_bps_exit=None,
                    commission_usd=0.0,
                    swap_usd=0.0,
                    lot_raw=float(sizing.raw_lot),
                    lot_final=lot_f,
                    lot_quantization_skip=False,
                    sizing_method=self.sizing_loss_basis,
                    close_reason=None,
                    net_r=None,
                )
            )
        return PipelineOutcome(
            executed=True,
            reason="executed_and_recorded",
            ticket=res.order_ticket,
            lot_size=lot_f,
            trade_id=trade_rec.trade_id,
        )
