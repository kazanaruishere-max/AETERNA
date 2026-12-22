"""Unified SSOT cost, proportional swap & execution profile loader.

Fixes two structural backtest biases audited in docs/aeterna/HARDCODE_AUDIT_INVENTORY.md:
  1. Fixed-point swap distortion over 9-11 yr histories (XAU 5.27x, NAS 8.10x, BTC 42.96x)
     -> uses proportional ``swap_bps_per_night`` applied to actual entry price.
  2. Weekend triple-swap double-counting (5 units instead of 3 across Fri->Mon)
     -> skips Sat/Sun rollovers for non-24/7 venues when applying MT5 triple-swap day.

Fail-fast: raises ``ConfigurationError`` when any required field is missing or invalid.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import yaml

DEFAULT_COST_CONFIG = Path("config/cost_models.yaml")
DEFAULT_GATES_CONFIG = Path("config/validation_gates.yaml")
ALLOWED_EXIT_POLICIES: frozenset[str] = frozenset(
    {"BE_TRAIL_1_5", "BE_TRAIL_2_0", "FIXED", "INTRADAY_FLAT", "LEGACY_PARTIAL"}
)
ALLOWED_TIMEFRAMES: frozenset[str] = frozenset(
    {"TIMEFRAME_M15", "TIMEFRAME_H1", "TIMEFRAME_H4", "TIMEFRAME_D1"}
)


class ConfigurationError(ValueError):
    """Raised when a required SSOT instrument/cost/exit config field is missing or invalid."""


@dataclass(frozen=True)
class ExecutionProfile:
    """Per-instrument execution & exit parameters loaded strictly from SSOT config."""

    exit_policy: str
    trail_atr_mult: float
    min_rr: float
    max_hold_bars: int
    time_invalidation_bars: int
    atr_trailing_timeframe: str
    max_positions_per_instrument: int
    risk_per_trade_pct: float


@dataclass(frozen=True)
class InstrumentCostModel:
    """Symmetrical proportional cost & swap specification per instrument."""

    symbol: str
    instrument_id: str
    asset_class: str
    tick_size: float
    contract_size: float
    is_24_7: bool
    spread_bps: float
    slippage_bps: float
    swap_long_bps_per_night: float
    swap_short_bps_per_night: float
    swap_triple_day: int  # MT5 convention: 1=Mon..3=Wed..5=Fri
    execution_profile: ExecutionProfile

    @property
    def triple_python_weekday(self) -> int:
        return self.swap_triple_day - 1

    @property
    def total_roundtrip_bps(self) -> float:
        return self.spread_bps + self.slippage_bps


@dataclass(frozen=True)
class ValidationGateSpec:
    """Thresholds for STANDALONE_GATE vs PORTFOLIO_SLEEVE_GATE."""

    mode: str
    min_trades: int
    min_trades_per_year: float
    min_mean_r: float
    min_annual_pos_frac: float
    require_ci95_low_gt_zero: bool
    require_3x_positive: bool
    max_daily_corr: float


def _require_key(mapping: dict[str, Any], key: str, ctx: str) -> Any:
    if key not in mapping or mapping[key] is None:
        raise ConfigurationError(f"Missing required SSOT key '{key}' in {ctx}")
    return mapping[key]


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ConfigurationError(f"SSOT config file not found: {path}")
    raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ConfigurationError(f"SSOT config must be a YAML mapping: {path}")
    return cast(dict[str, Any], raw)


def parse_execution_profile(raw: dict[str, Any], ctx: str) -> ExecutionProfile:
    """Validate and construct an immutable ExecutionProfile (fail-fast)."""
    exit_policy = str(_require_key(raw, "exit_policy", ctx)).strip().upper()
    if exit_policy not in ALLOWED_EXIT_POLICIES:
        raise ConfigurationError(f"Unsupported exit_policy '{exit_policy}' in {ctx}")
    tf = str(_require_key(raw, "atr_trailing_timeframe", ctx)).strip().upper()
    if tf not in ALLOWED_TIMEFRAMES:
        raise ConfigurationError(f"Unsupported atr_trailing_timeframe '{tf}' in {ctx}")
    min_rr = float(_require_key(raw, "min_rr", ctx))
    max_hold = int(_require_key(raw, "max_hold_bars", ctx))
    time_inv = int(_require_key(raw, "time_invalidation_bars", ctx))
    max_pos = int(_require_key(raw, "max_positions_per_instrument", ctx))
    risk_pct = float(_require_key(raw, "risk_per_trade_pct", ctx))
    if min_rr <= 0 or max_hold <= 0 or time_inv <= 0 or max_pos <= 0:
        raise ConfigurationError(f"Non-positive execution parameter in {ctx}")
    if risk_pct <= 0.0 or risk_pct > 0.005:
        raise ConfigurationError(f"risk_per_trade_pct {risk_pct} violates global ceiling (0, 0.005] in {ctx}")
    return ExecutionProfile(
        exit_policy=exit_policy,
        trail_atr_mult=float(_require_key(raw, "trail_atr_mult", ctx)),
        min_rr=min_rr,
        max_hold_bars=max_hold,
        time_invalidation_bars=time_inv,
        atr_trailing_timeframe=tf,
        max_positions_per_instrument=max_pos,
        risk_per_trade_pct=risk_pct,
    )


def load_cost_model(symbol: str, *, config_path: Path | None = None) -> InstrumentCostModel:
    """Load and validate an InstrumentCostModel by exact venue symbol (fail-fast)."""
    path = config_path if config_path is not None else DEFAULT_COST_CONFIG
    doc = _load_yaml(path)
    instruments_raw: Any = doc.get("instruments")
    if not isinstance(instruments_raw, dict) or symbol not in instruments_raw:
        raise ConfigurationError(f"Instrument '{symbol}' missing from {path}")
    instruments = cast(dict[str, Any], instruments_raw)
    raw_obj: Any = instruments[symbol]
    if not isinstance(raw_obj, dict):
        raise ConfigurationError(f"Invalid instrument block for '{symbol}' in {path}")
    raw = cast(dict[str, Any], raw_obj)
    ctx = f"{path}#instruments.{symbol}"
    prof_raw = _require_key(raw, "execution_profile", ctx)
    if not isinstance(prof_raw, dict):
        raise ConfigurationError(f"execution_profile must be a mapping in {ctx}")
    prof_dict = cast(dict[str, Any], prof_raw)
    triple_day = int(_require_key(raw, "swap_triple_day", ctx))
    if not (1 <= triple_day <= 7):
        raise ConfigurationError(f"swap_triple_day must be 1..7 in {ctx}")
    return InstrumentCostModel(
        symbol=symbol,
        instrument_id=str(_require_key(raw, "instrument_id", ctx)),
        asset_class=str(_require_key(raw, "asset_class", ctx)),
        tick_size=float(_require_key(raw, "tick_size", ctx)),
        contract_size=float(_require_key(raw, "contract_size", ctx)),
        is_24_7=bool(_require_key(raw, "is_24_7", ctx)),
        spread_bps=float(_require_key(raw, "spread_bps", ctx)),
        slippage_bps=float(_require_key(raw, "slippage_bps", ctx)),
        swap_long_bps_per_night=float(_require_key(raw, "swap_long_bps_per_night", ctx)),
        swap_short_bps_per_night=float(_require_key(raw, "swap_short_bps_per_night", ctx)),
        swap_triple_day=triple_day,
        execution_profile=parse_execution_profile(prof_dict, f"{ctx}.execution_profile"),
    )


def load_validation_gate(mode: str = "STANDALONE_GATE", *, config_path: Path | None = None) -> ValidationGateSpec:
    """Load validation gate thresholds for STANDALONE_GATE or PORTFOLIO_SLEEVE_GATE."""
    path = config_path if config_path is not None else DEFAULT_GATES_CONFIG
    doc = _load_yaml(path)
    modes_raw: Any = doc.get("modes")
    if not isinstance(modes_raw, dict) or mode not in modes_raw:
        raise ConfigurationError(f"Gate mode '{mode}' missing from {path}")
    modes = cast(dict[str, Any], modes_raw)
    raw_obj: Any = modes[mode]
    if not isinstance(raw_obj, dict):
        raise ConfigurationError(f"Invalid gate block for '{mode}' in {path}")
    raw = cast(dict[str, Any], raw_obj)
    ctx = f"{path}#modes.{mode}"
    return ValidationGateSpec(
        mode=mode,
        min_trades=int(_require_key(raw, "min_trades", ctx)),
        min_trades_per_year=float(_require_key(raw, "min_trades_per_year", ctx)),
        min_mean_r=float(_require_key(raw, "min_mean_r", ctx)),
        min_annual_pos_frac=float(_require_key(raw, "min_annual_pos_frac", ctx)),
        require_ci95_low_gt_zero=bool(_require_key(raw, "require_ci95_low_gt_zero", ctx)),
        require_3x_positive=bool(_require_key(raw, "require_3x_positive", ctx)),
        max_daily_corr=float(_require_key(raw, "max_daily_corr", ctx)),
    )


def count_business_rollovers(
    entry_epoch: int,
    exit_epoch: int,
    triple_python_weekday: int,
    *,
    is_24_7: bool,
) -> int:
    """Count effective swap units avoiding Sat/Sun double-counting on non-24/7 venues.

    For non-24/7 markets (FX, Gold, Indices), Fri->Mon charges 3x on Friday (NOT 3+1+1=5).
    For 24/7 crypto markets, Sat/Sun are real trading days and incur normal 1x rollover.
    """
    if exit_epoch <= entry_epoch:
        return 0
    d0 = datetime.fromtimestamp(entry_epoch, tz=UTC).date()
    d1 = datetime.fromtimestamp(exit_epoch, tz=UTC).date()
    nights = (d1 - d0).days
    if nights <= 0:
        return 0
    units = 0
    for offset in range(nights):
        wd = (d0 + timedelta(days=offset)).weekday()
        if not is_24_7 and wd in (5, 6):
            continue
        units += 3 if wd == triple_python_weekday else 1
    return units


def compute_symmetrical_cost_r(
    *,
    entry_px: float,
    sl_dist: float,
    entry_epoch: int,
    exit_epoch: int,
    direction: int,
    model: InstrumentCostModel,
    cost_mult: float = 1.0,
) -> tuple[float, float, float]:
    """Return ``(spread_slip_r, swap_r, total_cost_r)`` with proportional bps costs.

    ``swap_r`` is negative when swap is a cost (matching MT5 convention).
    ``total_cost_r`` is positive cost deducted from gross R: ``net_r = gross_r - total_cost_r``.
    """
    if entry_px <= 0.0 or sl_dist <= 0.0:
        raise ConfigurationError("entry_px and sl_dist must be strictly positive")
    rt_cost_px = entry_px * (model.total_roundtrip_bps / 10_000.0) * cost_mult
    spread_slip_r = rt_cost_px / sl_dist
    units = count_business_rollovers(
        entry_epoch, exit_epoch, model.triple_python_weekday, is_24_7=model.is_24_7
    )
    bps_per_unit = model.swap_long_bps_per_night if direction >= 0 else model.swap_short_bps_per_night
    swap_px = entry_px * (bps_per_unit / 10_000.0) * units
    swap_r = swap_px / sl_dist  # negative = cost
    total_cost_r = spread_slip_r - swap_r
    return spread_slip_r, swap_r, total_cost_r
