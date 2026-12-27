"""Deterministic Stage A E2E canary through the real AETERNA execution pipeline.

Module: scripts.run_e2e_canary
Responsibility: Send ONE minimum-lot demo order via ExecutionPipeline.execute_candidate
    (sizer -> Go watchdog gate -> broker bridge -> PositionManager -> trades ledger),
    labelled CANARY_E2E so it is excluded from Stage B statistics.
Owner: aeterna-execution
Tier: A

Usage:
    uv run python scripts/run_e2e_canary.py --instrument XAUUSD --dry-run
    uv run python scripts/run_e2e_canary.py --instrument XAUUSD
"""

# pyright: reportMissingTypeStubs=false, reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false, reportUnknownVariableType=false
# pyright: reportArgumentType=false, reportGeneralTypeIssues=false

from __future__ import annotations

import argparse
import json
import sys
import uuid
from typing import Any

import pandas as pd

from engine.analysis_engine.python.indicators import calculate_atr
from engine.execution.broker_bridge import ExnessBrokerBridge
from engine.execution.pipeline import (
    ExecutionCandidate,
    build_calibrated_execution_pipeline,
    http_watchdog_validator,
)
from engine.execution.position_manager import PositionManager
from engine.ingestion.python.exness_client import ExnessClient
from engine.main import build_ledger_snapshot
from engine.runtime.instrument_registry import resolve_instrument_binding
from engine.security.dpapi import DEFAULT_SECRETS_PATH, load_trading_secrets_with_source
from engine.shared.db.database import DatabaseManager

ATR_PERIOD = 14
SL_ATR_MULT = 2.25
TP_R = 3.0
WATCHDOG_STATUS_URL = "http://127.0.0.1:20129/v1/status"
# DEFECT (recorded, not fixed here - engine/** is out of scope for this packet):
# engine/execution/pipeline.py:47 DEFAULT_WATCHDOG_URL points at port 20130 while
# the Go watchdog binds 127.0.0.1:20129 (engine/watchdog/config.go:40). The canary
# therefore passes the runtime URL explicitly so it exercises the live gate.
WATCHDOG_VALIDATE_URL = "http://127.0.0.1:20129/v1/validate_order"


class CanaryAbort(RuntimeError):
    """Raised when a fail-closed pre-condition is not met."""


def clamp_stop_distance(distance: float, stops_level_pts: float, point: float) -> float:
    """Ensure SL/TP distance clears the broker minimum stop level."""
    minimum = (float(stops_level_pts) + 1.0) * float(point)
    return max(float(distance), minimum)


def assert_flat(open_positions: list[Any]) -> None:
    """Fail closed: never stack a canary on top of an existing position."""
    if open_positions:
        tickets = ", ".join(str(getattr(p, "ticket", "?")) for p in open_positions)
        raise CanaryAbort(f"open_position_exists: {tickets}")


def assert_lot_is_minimum(lot: float, min_lot: float) -> None:
    """Fail closed: canary must be the broker minimum lot, never larger."""
    if lot <= 0.0:
        raise CanaryAbort("lot_must_be_positive")
    if abs(lot - float(min_lot)) > 1e-9:
        raise CanaryAbort(f"lot_must_equal_min_lot: got {lot} expected {min_lot}")


def assert_min_rr(entry: float, sl: float, tp: float, minimum_rr: float = 2.0) -> None:
    """Fail closed: TP must satisfy the 2.0R invariant."""
    risk = abs(entry - sl)
    reward = abs(tp - entry)
    if risk <= 0.0 or reward / risk < minimum_rr:
        raise CanaryAbort(f"min_rr_violated: rr={reward / risk:.3f}")


def atr_from_h4(mt5: Any, symbol: str, bars: int = 200) -> float:
    """Compute Wilder ATR14 on closed H4 bars straight from the terminal."""
    rates = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_H4, 0, bars)
    if rates is None or len(rates) < ATR_PERIOD + 2:
        raise CanaryAbort("insufficient_h4_bars")
    frame = pd.DataFrame(rates)
    atr = calculate_atr(
        frame["high"].astype(float),
        frame["low"].astype(float),
        frame["close"].astype(float),
        period=ATR_PERIOD,
    )
    value = float(atr.iloc[-1])
    if not value > 0.0:
        raise CanaryAbort("atr_non_positive")
    return value


def watchdog_reachable() -> bool:
    """Fail closed: no canary unless the Go watchdog answers."""
    import urllib.request

    try:
        with urllib.request.urlopen(WATCHDOG_STATUS_URL, timeout=2.0) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return payload.get("status") == "RUNNING"
    except (OSError, ValueError):
        return False


def build_canary_prices(
    *,
    ask: float,
    atr: float,
    digits: int,
    stops_level_pts: float,
    point: float,
    sl_atr_mult: float = SL_ATR_MULT,
    tp_r: float = TP_R,
) -> tuple[float, float, float]:
    """Return (entry, sl, tp) for a BUY canary respecting broker stop level."""
    distance = clamp_stop_distance(sl_atr_mult * atr, stops_level_pts, point)
    entry = round(float(ask), digits)
    sl = round(entry - distance, digits)
    tp = round(entry + tp_r * distance, digits)
    return entry, sl, tp


def main() -> int:
    parser = argparse.ArgumentParser(description="AETERNA Stage A E2E canary (one min-lot demo order)")
    parser.add_argument("--instrument", default="XAUUSD", choices=["XAUUSD", "NAS100"])
    parser.add_argument("--lot", type=float, default=0.01)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--sl-atr",
        type=float,
        default=SL_ATR_MULT,
        help="SL distance in ATR14 units (default: production 2.25; use 0.2 to prove BE_TRAIL fast)",
    )
    args = parser.parse_args()

    secrets, _source = load_trading_secrets_with_source(DEFAULT_SECRETS_PATH)
    binding = resolve_instrument_binding(args.instrument)
    ctx = binding.context
    if not binding.runtime_ready:
        print(json.dumps({"executed": False, "reason": "instrument_not_runtime_ready"}))
        return 1

    exness = ExnessClient(
        login=int(secrets.get("mt5_login") or 0) or None,
        password=secrets.get("mt5_password"),
        server=str(secrets.get("mt5_server") or "") or None,
        symbol=ctx.venue_symbol,
    )
    if not exness.connect():
        print(json.dumps({"executed": False, "reason": "mt5_not_connected"}))
        return 1
    mt5 = exness.mt5

    info = mt5.symbol_info(ctx.venue_symbol)
    account = mt5.account_info()
    positions = list(mt5.positions_get() or [])
    assert_flat(positions)
    assert_lot_is_minimum(args.lot, float(info.volume_min))
    if not watchdog_reachable():
        print(json.dumps({"executed": False, "reason": "watchdog_unreachable"}))
        return 1

    entry, sl, tp = build_canary_prices(
        ask=float(info.ask),
        atr=atr_from_h4(mt5, ctx.venue_symbol),
        digits=int(info.digits),
        stops_level_pts=float(info.trade_stops_level),
        point=float(info.point),
        sl_atr_mult=args.sl_atr,
    )
    assert_min_rr(entry, sl, tp)

    candidate = ExecutionCandidate(
        signal_id=f"canary-{uuid.uuid4()}",
        symbol=ctx.venue_symbol,
        direction="BUY",
        entry_price=entry,
        sl_price=sl,
        tp_price=tp,
        strategy_id=ctx.strategy_id,
        regime_detected="CANARY",
        confidence_score=70.0,
        hypothesis="CANARY_E2E",
        spread_at_entry=float(info.spread) * float(info.point),
        # Registered in model_registry; the pipeline default ("deterministic-quant-v1")
        # violates the trades.model_version_id foreign key (recorded defect).
        model_version_id="v1.0.0-rulebased",
    )
    preview = {
        "instrument": ctx.instrument_id,
        "symbol": ctx.venue_symbol,
        "lot": args.lot,
        "entry": entry,
        "sl": sl,
        "tp": tp,
        "equity": float(account.equity) if account else 0.0,
        "dry_run": bool(args.dry_run),
    }
    if args.dry_run:
        print(json.dumps(preview, indent=2))
        return 0

    db_manager = DatabaseManager("data/trading.db")
    db_manager.init_db()
    bridge = ExnessBrokerBridge(client=exness)
    exit_mode, trail_mult, max_hold_m15 = PositionManager.resolve_exit_profile(ctx.strategy_id)
    position_manager = PositionManager(
        bridge=bridge,
        price_digits=int(info.digits),
        min_lot=float(info.volume_min),
        lot_step=float(info.volume_step),
        pip_size=float(ctx.pip_size),
        time_invalidation_bars=max_hold_m15,
        exit_mode=exit_mode,
        trail_atr_mult=trail_mult,
    )
    pipeline = build_calibrated_execution_pipeline(
        ctx.instrument_id,
        bridge=bridge,
        position_manager=position_manager,
        db_manager=db_manager,
        execution_enabled=True,
        watchdog_validator=lambda payload: http_watchdog_validator(
            payload, url=WATCHDOG_VALIDATE_URL
        ),
    )
    ledger = build_ledger_snapshot(account, positions)
    outcome = pipeline.execute_candidate(candidate, ledger)
    print(
        json.dumps(
            {
                **preview,
                "executed": outcome.executed,
                "reason": outcome.reason,
                "ticket": outcome.ticket,
                "filled_lot": outcome.lot_size,
                "trade_id": outcome.trade_id,
            },
            indent=2,
        )
    )
    return 0 if outcome.executed else 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except CanaryAbort as exc:
        print(json.dumps({"executed": False, "reason": str(exc)}))
        sys.exit(3)
