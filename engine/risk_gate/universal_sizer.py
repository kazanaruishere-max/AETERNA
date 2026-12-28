"""Universal deterministic ProbabilitySizer core (adapter-driven, fail-closed).

Scope: golden-math only. This module does not generate scores, read MT5,
place/modify orders, or wire runtime. Callers must supply an already-approved
probability multiplier and a validated adapter/ledger snapshot.

Invariants enforced here are ceilings, not targets:
- effective risk never exceeds adapter risk cap (and adapter cap must be <= 0.5%)
- never rounds lot up; floored lot below min_lot is a hard reject
- remaining daily-loss budget is checked before sizing
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal, InvalidOperation

_ALLOWED_MULTIPLIERS = {Decimal(0), Decimal("0.25"), Decimal("0.5"), Decimal(1)}
_ALLOWED_LIQUIDITY = {Decimal(0), Decimal("0.5"), Decimal(1)}


@dataclass(frozen=True)
class AdapterContract:
    """Normalized venue/contract/risk fields required by the sizer."""

    instrument_id: str
    venue_symbol: str
    contract_size: Decimal | None
    tick_size: Decimal | None
    tick_value: Decimal | None
    min_lot: Decimal | None
    lot_step: Decimal | None
    max_lot: Decimal | None
    risk_cap_pct: Decimal = Decimal("0.005")
    max_daily_loss_pct: Decimal = Decimal("0.02")
    max_drawdown_pct: Decimal = Decimal("0.10")
    max_concurrent_positions: int = 1
    max_trades_per_day: int = 5
    min_rr: Decimal = Decimal("2.0")
    session_verified: bool = False
    cost_model_complete: bool = False
    allow_no_tp: bool = False
    max_risk_ceiling_pct: Decimal = Decimal("0.005")


@dataclass(frozen=True)
class LedgerSnapshot:
    """Global risk-ledger snapshot supplied by the caller."""

    equity_usd: Decimal | None
    day_open_equity_usd: Decimal | None
    realized_loss_usd_today: Decimal = Decimal(0)
    unrealized_loss_usd: Decimal = Decimal(0)
    active_positions: int = 0
    trades_today: int = 0
    drawdown_pct: Decimal = Decimal(0)


@dataclass(frozen=True)
class SizingRequest:
    """One candidate sizing request. All fields explicit; no hidden defaults."""

    adapter: AdapterContract
    ledger: LedgerSnapshot
    entry_price: Decimal | None
    sl_price: Decimal | None
    tp_price: Decimal | None
    multiplier: Decimal | None
    liquidity_scale: Decimal = Decimal(1)
    news_state: str = "UNKNOWN"
    spread_state: str = "UNKNOWN"


@dataclass(frozen=True)
class SizingDecision:
    """Immutable sizing outcome with audit fields."""

    allowed: bool
    reason_code: str
    lot_size: Decimal = Decimal(0)
    raw_lot: Decimal = Decimal(0)
    scaled_lot: Decimal = Decimal(0)
    floored_lot: Decimal = Decimal(0)
    loss_per_lot_usd: Decimal = Decimal(0)
    budget_usd: Decimal = Decimal(0)
    risk_usd: Decimal = Decimal(0)
    risk_pct: Decimal = Decimal(0)
    multiplier: Decimal = Decimal(0)


def _reject(reason: str, *, multiplier: Decimal = Decimal(0)) -> SizingDecision:
    return SizingDecision(allowed=False, reason_code=reason, multiplier=multiplier)


def _dec(value: object) -> Decimal | None:
    if value is None:
        return None
    out: Decimal | None = None
    try:
        parsed = Decimal(str(value))
        if parsed.is_finite():
            out = parsed
    except (InvalidOperation, ValueError):
        out = None
    return out


def _positive(value: Decimal | None) -> bool:
    return value is not None and value > 0


def _validate_adapter(a: AdapterContract) -> str | None:
    if not a.instrument_id or not a.venue_symbol:
        return "adapter_missing_or_symbol_mismatch"
    if a.session_verified is not True:
        return "session_unverified"
    if a.cost_model_complete is not True:
        return "cost_model_incomplete"
    fields = (
        a.contract_size,
        a.tick_size,
        a.tick_value,
        a.min_lot,
        a.lot_step,
        a.max_lot,
    )
    if any(not _positive(v) for v in fields):
        return "adapter_contract_invalid"
    assert a.max_lot is not None and a.min_lot is not None
    if a.max_lot < a.min_lot:
        return "adapter_contract_invalid"
    if (
        a.risk_cap_pct <= Decimal(0)
        or a.max_daily_loss_pct <= Decimal(0)
        or a.max_drawdown_pct <= Decimal(0)
        or a.max_concurrent_positions <= 0
        or a.max_trades_per_day <= 0
        or a.min_rr <= Decimal(0)
    ):
        return "adapter_contract_invalid"
    if a.max_risk_ceiling_pct <= Decimal(0) or a.max_risk_ceiling_pct > Decimal("0.01"):
        return "adapter_contract_invalid"
    if (
        a.risk_cap_pct > a.max_risk_ceiling_pct
        or a.max_daily_loss_pct > Decimal("0.02")
        or a.max_drawdown_pct > Decimal("0.10")
    ):
        return "adapter_cap_exceeds_invariant"
    return None


def _validate_ledger(
    a: AdapterContract, led: LedgerSnapshot
) -> tuple[str | None, Decimal, Decimal]:
    equity = _dec(led.equity_usd)
    day_open = _dec(led.day_open_equity_usd)
    realized = _dec(led.realized_loss_usd_today) or Decimal(0)
    unrealized = _dec(led.unrealized_loss_usd) or Decimal(0)
    if not _positive(equity) or not _positive(day_open):
        return "ledger_invalid", Decimal(0), Decimal(0)
    assert equity is not None and day_open is not None
    if led.active_positions >= a.max_concurrent_positions:
        return "max_concurrent_exceeded", Decimal(0), Decimal(0)
    if led.trades_today >= a.max_trades_per_day:
        return "max_trades_reached", Decimal(0), Decimal(0)
    dd = _dec(led.drawdown_pct) or Decimal(0)
    if dd >= a.max_drawdown_pct:
        return "risk_cap_breached", Decimal(0), Decimal(0)
    remaining = day_open * a.max_daily_loss_pct - realized - unrealized
    if remaining <= 0:
        return "daily_loss_budget_exhausted", Decimal(0), Decimal(0)
    return None, equity, remaining


def _floor_to_step(
    raw: Decimal, step: Decimal, anchor: Decimal = Decimal(0)
) -> Decimal:
    if step <= 0:
        return Decimal(0)
    if anchor > Decimal(0) and (anchor % step) != Decimal(0):
        if raw < anchor:
            return Decimal(0)
        return (
            anchor
            + ((raw - anchor) / step).to_integral_value(rounding=ROUND_FLOOR) * step
        )
    return (raw / step).to_integral_value(rounding=ROUND_FLOOR) * step


def calculate_lot(req: SizingRequest) -> SizingDecision:
    """Return a deterministic sizing decision or a fail-closed rejection."""
    mult = _dec(req.multiplier)
    if mult is None or mult not in _ALLOWED_MULTIPLIERS:
        return _reject("score_missing_or_invalid_multiplier")
    if mult == 0:
        return _reject("probability_bucket_no_trade")
    liq_raw = _dec(req.liquidity_scale)
    liq = Decimal(-1) if liq_raw is None else liq_raw
    if liq not in _ALLOWED_LIQUIDITY:
        return _reject("liquidity_scale_invalid", multiplier=mult)
    if liq == 0:
        return _reject("liquidity_extreme_or_rollover", multiplier=mult)
    if req.news_state != "NORMAL":
        return _reject("news_not_normal_or_unknown", multiplier=mult)
    if req.spread_state != "NORMAL":
        return _reject("spread_not_normal_or_unknown", multiplier=mult)

    reason = _validate_adapter(req.adapter)
    if reason:
        return _reject(reason, multiplier=mult)
    reason, equity, remaining_daily = _validate_ledger(req.adapter, req.ledger)
    if reason:
        return _reject(reason, multiplier=mult)

    a = req.adapter
    assert a.tick_size is not None and a.tick_value is not None
    assert a.min_lot is not None and a.lot_step is not None and a.max_lot is not None
    entry = _dec(req.entry_price)
    sl = _dec(req.sl_price)
    tp = _dec(req.tp_price)
    if entry is None or sl is None or entry == sl or sl <= 0:
        return _reject("invalid_risk_geometry", multiplier=mult)
    sl_dist = abs(entry - sl)
    if a.allow_no_tp and (tp is None or tp == 0):
        if sl_dist <= 0:
            return _reject("invalid_risk_geometry", multiplier=mult)
    else:
        if tp is None or tp <= 0:
            return _reject("invalid_risk_geometry", multiplier=mult)
        tp_dist = abs(tp - entry)
        if sl_dist <= 0 or tp_dist / sl_dist < a.min_rr:
            return _reject("invalid_risk_geometry", multiplier=mult)

    loss_per_lot = (sl_dist / a.tick_size) * a.tick_value
    if not _positive(loss_per_lot):
        return _reject("adapter_contract_invalid", multiplier=mult)
    base_raw = (equity * a.risk_cap_pct) / loss_per_lot
    scaled = base_raw * mult * liq
    daily_capped = remaining_daily / loss_per_lot
    scaled = min(scaled, daily_capped)
    budget = min(equity * a.risk_cap_pct * mult * liq, remaining_daily)
    floored = _floor_to_step(scaled, a.lot_step, anchor=a.min_lot)
    floored = min(floored, a.max_lot)
    if floored < a.min_lot:
        return SizingDecision(
            allowed=False,
            reason_code="insufficient_equity_for_min_lot",
            lot_size=Decimal(0),
            raw_lot=base_raw,
            scaled_lot=scaled,
            floored_lot=floored,
            loss_per_lot_usd=loss_per_lot,
            budget_usd=budget,
            multiplier=mult,
        )
    risk_usd = floored * loss_per_lot
    risk_pct = risk_usd / equity if equity > 0 else Decimal(0)
    if risk_usd > budget or risk_pct > a.risk_cap_pct:
        return _reject("risk_cap_breached", multiplier=mult)
    return SizingDecision(
        allowed=True,
        reason_code="ok",
        lot_size=floored,
        raw_lot=base_raw,
        scaled_lot=scaled,
        floored_lot=floored,
        loss_per_lot_usd=loss_per_lot,
        budget_usd=budget,
        risk_usd=risk_usd,
        risk_pct=risk_pct,
        multiplier=mult,
    )
