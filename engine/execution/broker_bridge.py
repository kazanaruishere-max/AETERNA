"""MetaTrader 5 Broker Execution Bridge.

Enforces mandatory server-side attached Stop Loss (SL) and Take Profit (TP)
on all orders sent to Exness terminal. Naked orders strictly prohibited.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from engine.ingestion.python.exness_client import ExnessClient

logger = logging.getLogger("aeterna.execution.broker_bridge")

OrderDirection = Literal["BUY", "SELL"]


class ExnessExecutionError(Exception):
    """Raised when Exness MT5 order execution cannot proceed."""


def _parse_positive_decimal(value: Any, field_name: str) -> Decimal:
    if value is None or isinstance(value, bool):
        raise ValueError(f"{field_name} must be a positive finite number.")
    try:
        if isinstance(value, Decimal):
            dec = value
        elif isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError(f"{field_name} must be a positive finite number.")
            dec = Decimal(f"{value:.12g}")
        else:
            dec = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field_name} must be a positive finite number.") from exc
    if not dec.is_finite() or dec <= Decimal(0):
        raise ValueError(f"{field_name} must be strictly positive, got {value}.")
    return dec


def extract_mt5_volume_spec(symbol_info: Any) -> tuple[Decimal, Decimal, Decimal]:
    """Extract validated (volume_min, volume_step, volume_max) from MT5 symbol_info (fail-closed)."""
    if symbol_info is None:
        raise ExnessExecutionError(
            "MT5 symbol_info is missing; cannot validate lot volume."
        )
    try:
        vol_min = _parse_positive_decimal(
            getattr(symbol_info, "volume_min", None), "volume_min"
        )
        vol_step = _parse_positive_decimal(
            getattr(symbol_info, "volume_step", None), "volume_step"
        )
        vol_max = _parse_positive_decimal(
            getattr(symbol_info, "volume_max", None), "volume_max"
        )
    except ValueError as exc:
        raise ExnessExecutionError(f"Invalid MT5 volume spec: {exc}") from exc
    if vol_max < vol_min or vol_step > vol_max:
        raise ExnessExecutionError(
            f"Invalid MT5 volume bounds: min={vol_min}, step={vol_step}, max={vol_max}."
        )
    return vol_min, vol_step, vol_max


def validate_lot_against_spec(
    lot_size: float | Decimal,
    *,
    volume_min: float | Decimal | None = None,
    volume_step: float | Decimal | None = None,
    volume_max: float | Decimal | None = None,
) -> None:
    """Validate lot volume dynamically against broker symbol volume constraints.

    Always rejects non-finite or non-positive volumes. When contract spec fields
    are supplied, enforces ``volume_min``, ``volume_step`` alignment, and
    ``volume_max`` with exact Decimal arithmetic (zero hardcoded 0.01 literal).
    """
    lot_dec = _parse_positive_decimal(lot_size, "lot_size")
    min_dec = (
        _parse_positive_decimal(volume_min, "volume_min")
        if volume_min is not None
        else None
    )
    step_dec = (
        _parse_positive_decimal(volume_step, "volume_step")
        if volume_step is not None
        else None
    )
    max_dec = (
        _parse_positive_decimal(volume_max, "volume_max")
        if volume_max is not None
        else None
    )

    if min_dec is not None and lot_dec < min_dec:
        raise ValueError(f"Lot size {lot_dec} is below volume_min {min_dec}.")
    if max_dec is not None and lot_dec > max_dec:
        raise ValueError(f"Lot size {lot_dec} exceeds volume_max {max_dec}.")
    if step_dec is not None:
        anchor = min_dec if min_dec is not None else Decimal(0)
        if ((lot_dec - anchor) % step_dec) != Decimal(0):
            raise ValueError(
                f"Lot size {lot_dec} is not aligned to volume_step {step_dec} (min={anchor})."
            )


def validate_order_request(
    req: OrderRequest,
    *,
    volume_min: float | Decimal | None = None,
    volume_step: float | Decimal | None = None,
    volume_max: float | Decimal | None = None,
) -> None:
    """Validate order request parameters strictly against naked orders, invalid brackets, and dynamic lot bounds."""
    eff_min = volume_min if volume_min is not None else req.min_lot
    eff_step = volume_step if volume_step is not None else req.lot_step
    eff_max = volume_max if volume_max is not None else req.max_lot
    validate_lot_against_spec(
        req.lot_size,
        volume_min=eff_min,
        volume_step=eff_step,
        volume_max=eff_max,
    )
    if req.sl_price <= 0.0:
        raise ValueError(
            "Server-side SL is strictly mandatory. Naked orders are prohibited."
        )
    if not req.allow_no_tp and req.tp_price <= 0.0:
        raise ValueError(
            "Server-side SL and TP are strictly mandatory. Naked orders are prohibited."
        )
    if req.direction == "BUY":
        if not (req.sl_price < req.entry_price):
            raise ValueError("Invalid BUY price bracket: must satisfy SL < Entry.")
        if not req.allow_no_tp and not (req.entry_price < req.tp_price):
            raise ValueError("Invalid BUY price bracket: must satisfy SL < Entry < TP.")
    if req.direction == "SELL":
        if not (req.entry_price < req.sl_price):
            raise ValueError("Invalid SELL price bracket: must satisfy Entry < SL.")
        if not req.allow_no_tp and not (req.tp_price < req.entry_price):
            raise ValueError(
                "Invalid SELL price bracket: must satisfy TP < Entry < SL."
            )


@dataclass(frozen=True)
class OrderRequest:
    """Immutable order placement request."""

    symbol: str
    direction: OrderDirection
    lot_size: float
    entry_price: float
    sl_price: float
    tp_price: float
    deviation_points: int = 20
    magic_number: int = 202611
    comment: str = "AETERNA-M15-BREAKOUT"
    min_lot: float | None = None
    lot_step: float | None = None
    max_lot: float | None = None
    allow_no_tp: bool = False

    def __post_init__(self) -> None:
        validate_order_request(self)


@dataclass(frozen=True)
class OrderExecutionResult:
    """Immutable result of MT5 order placement attempt."""

    success: bool
    order_ticket: int | None
    executed_price: float | None
    sl_price: float | None
    tp_price: float | None
    error_code: int | None = None
    error_message: str | None = None


@dataclass(frozen=True)
class ModifyResult:
    """Immutable result of MT5 position SL/TP modification attempt."""

    success: bool
    ticket: int
    new_sl: float
    new_tp: float
    error_code: int | None = None
    error_message: str | None = None


@dataclass(frozen=True)
class PartialCloseResult:
    """Immutable result of MT5 partial close execution attempt."""

    success: bool
    closed_ticket: int | None
    new_ticket: int | None
    closed_lot: float
    remaining_lot: float
    executed_price: float | None
    error_code: int | None = None
    error_message: str | None = None


class ExnessBrokerBridge:
    """Bridge for executing orders on MetaTrader 5 with server-side attached SL/TP."""

    def __init__(self, client: ExnessClient) -> None:
        self.client = client

    @staticmethod
    def validate_order_request(request: OrderRequest) -> None:
        """Validate order request parameters."""
        validate_order_request(request)

    @staticmethod
    def resolve_filling_mode(mt5: Any, symbol_info: Any) -> int:
        """Determine dynamic filling mode favoring IOC with fallback to FOK.

        # ponytail: binary IOC/FOK selection; upgrade to RETURN flag if exchange execution is enabled.
        """
        order_ioc = getattr(mt5, "ORDER_FILLING_IOC", 1)
        order_fok = getattr(mt5, "ORDER_FILLING_FOK", 0)
        symbol_ioc = getattr(mt5, "SYMBOL_FILLING_IOC", 2)

        if symbol_info is not None:
            filling_mode = int(getattr(symbol_info, "filling_mode", 0))
            if bool(filling_mode & symbol_ioc):
                return int(order_ioc)
            return int(order_fok)
        return int(order_ioc)

    def send_market_order(self, request: OrderRequest) -> OrderExecutionResult:
        """Send a market order with mandatory server-side SL/TP attached."""
        self.validate_order_request(request)
        with self.client.lock:
            if not self.client.connected or self.client.mt5 is None:
                raise ExnessExecutionError("MT5 terminal is not connected.")

            mt5 = self.client.mt5
            tick = mt5.symbol_info_tick(request.symbol)
            if tick is None:
                raise ExnessExecutionError(
                    f"Failed to fetch market tick for {request.symbol}"
                )

            symbol_info = (
                mt5.symbol_info(request.symbol) if hasattr(mt5, "symbol_info") else None
            )
            vol_min, vol_step, vol_max = extract_mt5_volume_spec(symbol_info)
            validate_lot_against_spec(
                request.lot_size,
                volume_min=vol_min,
                volume_step=vol_step,
                volume_max=vol_max,
            )
            filling_mode = self.resolve_filling_mode(mt5, symbol_info)

            if request.direction == "BUY":
                order_type = getattr(mt5, "ORDER_TYPE_BUY", 0)
                price = float(tick.ask)
            else:
                order_type = getattr(mt5, "ORDER_TYPE_SELL", 1)
                price = float(tick.bid)

            action_deal = getattr(mt5, "TRADE_ACTION_DEAL", 1)

            order_payload = {
                "action": action_deal,
                "symbol": request.symbol,
                "volume": request.lot_size,
                "type": order_type,
                "price": price,
                "sl": request.sl_price,
                "tp": request.tp_price,
                "deviation": request.deviation_points,
                "magic": request.magic_number,
                "comment": request.comment,
                "type_filling": filling_mode,
            }

            res = mt5.order_send(order_payload)

            if res is None:
                err = mt5.last_error() if hasattr(mt5, "last_error") else None
                logger.error(
                    "MT5 order_send returned None for %s: %s", request.symbol, err
                )
                return OrderExecutionResult(
                    success=False,
                    order_ticket=None,
                    executed_price=None,
                    sl_price=None,
                    tp_price=None,
                    error_code=-1,
                    error_message=f"MT5 order_send returned None: {err}",
                )

            retcode_done = getattr(mt5, "TRADE_RETCODE_DONE", 10009)
            if res.retcode == retcode_done:
                logger.info(
                    "Order executed successfully: ticket=%s, price=%s, sl=%s, tp=%s",
                    res.order,
                    res.price,
                    request.sl_price,
                    request.tp_price,
                )
                return OrderExecutionResult(
                    success=True,
                    order_ticket=int(res.order),
                    executed_price=float(res.price),
                    sl_price=request.sl_price,
                    tp_price=request.tp_price,
                )

            logger.warning(
                "Order rejected by broker: code=%s, comment=%s",
                res.retcode,
                getattr(res, "comment", ""),
            )
            return OrderExecutionResult(
                success=False,
                order_ticket=None,
                executed_price=None,
                sl_price=None,
                tp_price=None,
                error_code=int(res.retcode),
                error_message=str(getattr(res, "comment", "")),
            )

    def modify_position_sltp(
        self,
        ticket: int,
        symbol: str,
        new_sl: float,
        new_tp: float,
    ) -> ModifyResult:
        """Modify server-side SL and TP of an active MT5 position."""
        with self.client.lock:
            if not self.client.connected or self.client.mt5 is None:
                raise ExnessExecutionError("MT5 terminal is not connected.")

            mt5 = self.client.mt5
            action_sltp = getattr(mt5, "TRADE_ACTION_SLTP", 6)
            order_payload = {
                "action": action_sltp,
                "position": ticket,
                "symbol": symbol,
                "sl": float(new_sl),
                "tp": float(new_tp),
            }

            res = mt5.order_send(order_payload)
            if res is None:
                err = mt5.last_error() if hasattr(mt5, "last_error") else None
                logger.error(
                    "MT5 order_send (modify) returned None for ticket %s: %s",
                    ticket,
                    err,
                )
                return ModifyResult(
                    success=False,
                    ticket=ticket,
                    new_sl=new_sl,
                    new_tp=new_tp,
                    error_code=-1,
                    error_message=f"MT5 order_send returned None: {err}",
                )

            retcode_done = getattr(mt5, "TRADE_RETCODE_DONE", 10009)
            if res.retcode == retcode_done:
                logger.info(
                    "Position %s SL/TP modified successfully: sl=%s, tp=%s",
                    ticket,
                    new_sl,
                    new_tp,
                )
                return ModifyResult(
                    success=True,
                    ticket=ticket,
                    new_sl=new_sl,
                    new_tp=new_tp,
                )

            logger.warning(
                "Position %s modify rejected by broker: code=%s, comment=%s",
                ticket,
                res.retcode,
                getattr(res, "comment", ""),
            )
            return ModifyResult(
                success=False,
                ticket=ticket,
                new_sl=new_sl,
                new_tp=new_tp,
                error_code=int(res.retcode),
                error_message=str(getattr(res, "comment", "")),
            )

    @staticmethod
    def _resolve_reanchored_position(
        mt5: Any,
        symbol: str,
        position_identifier: int,
        fallback_ticket: int,
    ) -> tuple[int, float]:
        """Find active position matching permanent identifier post-partial close."""
        # ponytail: direct positions_get lookup by identifier; upgrade to retry loop if broker async re-anchoring has propagation delay.
        if hasattr(mt5, "positions_get"):
            positions = mt5.positions_get(symbol=symbol)
            if positions:
                for p in positions:
                    if getattr(p, "identifier", None) == position_identifier:
                        return int(getattr(p, "ticket", fallback_ticket)), float(
                            getattr(p, "volume", 0.0)
                        )
        return fallback_ticket, 0.0

    def close_partial_position(
        self,
        ticket: int,
        position_identifier: int,
        symbol: str,
        direction: OrderDirection,
        close_lot: float,
        deviation: int = 20,
        *,
        volume_min: float | Decimal | None = None,
        volume_step: float | Decimal | None = None,
        volume_max: float | Decimal | None = None,
    ) -> PartialCloseResult:
        """Execute partial position close and refresh new active ticket via POSITION_IDENTIFIER."""
        validate_lot_against_spec(
            close_lot,
            volume_min=volume_min,
            volume_step=volume_step,
            volume_max=volume_max,
        )

        with self.client.lock:
            if not self.client.connected or self.client.mt5 is None:
                raise ExnessExecutionError("MT5 terminal is not connected.")

            mt5 = self.client.mt5
            tick = mt5.symbol_info_tick(symbol)
            if tick is None:
                raise ExnessExecutionError(f"Failed to fetch market tick for {symbol}")

            symbol_info = (
                mt5.symbol_info(symbol) if hasattr(mt5, "symbol_info") else None
            )
            live_min, live_step, live_max = extract_mt5_volume_spec(symbol_info)
            validate_lot_against_spec(
                close_lot,
                volume_min=live_min,
                volume_step=live_step,
                volume_max=live_max,
            )
            filling_mode = self.resolve_filling_mode(mt5, symbol_info)

            # Closing deal direction is opposite of current position
            if direction == "BUY":
                order_type = getattr(mt5, "ORDER_TYPE_SELL", 1)
                price = float(tick.bid)
            else:
                order_type = getattr(mt5, "ORDER_TYPE_BUY", 0)
                price = float(tick.ask)

            action_deal = getattr(mt5, "TRADE_ACTION_DEAL", 1)
            order_payload = {
                "action": action_deal,
                "position": ticket,
                "symbol": symbol,
                "volume": float(close_lot),
                "type": order_type,
                "price": price,
                "deviation": int(deviation),
                "type_filling": filling_mode,
            }

            res = mt5.order_send(order_payload)
            if res is None:
                err = mt5.last_error() if hasattr(mt5, "last_error") else None
                logger.error(
                    "MT5 order_send (partial close) returned None for ticket %s: %s",
                    ticket,
                    err,
                )
                return PartialCloseResult(
                    success=False,
                    closed_ticket=ticket,
                    new_ticket=None,
                    closed_lot=0.0,
                    remaining_lot=0.0,
                    executed_price=None,
                    error_code=-1,
                    error_message=f"MT5 order_send returned None: {err}",
                )

            retcode_done = getattr(mt5, "TRADE_RETCODE_DONE", 10009)
            if res.retcode != retcode_done:
                logger.warning(
                    "Partial close deal rejected by broker: code=%s, comment=%s",
                    res.retcode,
                    getattr(res, "comment", ""),
                )
                return PartialCloseResult(
                    success=False,
                    closed_ticket=ticket,
                    new_ticket=None,
                    closed_lot=0.0,
                    remaining_lot=0.0,
                    executed_price=None,
                    error_code=int(res.retcode),
                    error_message=str(getattr(res, "comment", "")),
                )

            executed_price = float(getattr(res, "price", price))
            new_ticket, remaining_lot = self._resolve_reanchored_position(
                mt5, symbol, position_identifier, ticket
            )
            logger.info(
                "Partial close executed: closed_ticket=%s, new_ticket=%s, closed_lot=%s, remaining_lot=%s",
                ticket,
                new_ticket,
                close_lot,
                remaining_lot,
            )
            return PartialCloseResult(
                success=True,
                closed_ticket=ticket,
                new_ticket=new_ticket,
                closed_lot=close_lot,
                remaining_lot=remaining_lot,
                executed_price=executed_price,
            )
