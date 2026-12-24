"""Unified SSOT cost, proportional swap & execution profile loader.

Fixes two structural backtest biases audited in docs/aeterna/HARDCODE_AUDIT_INVENTORY.md:
  1. Fixed-point swap distortion over 9-11 yr histories (XAU 5.27x, NAS 8.10x, BTC 42.96x)
     -> uses proportional ``swap_bps_per_night`` applied to actual entry price.
  2. Weekend triple-swap double-counting (5 units instead of 3 across Fri->Mon)
     -> skips Sat/Sun rollovers for non-24/7 venues when applying MT5 triple-swap day.

Fail-fast: raises ``ConfigurationError`` when any required field is missing or invalid.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

DEFAULT_COST_CONFIG = Path("config/cost_models.yaml")
COST_MODELS_ENV_VAR = "AETERNA_COST_MODELS_PATH"
DEFAULT_GATES_CONFIG = Path("config/validation_gates.yaml")
ALLOWED_EXIT_POLICIES: frozenset[str] = frozenset(
    {"BE_TRAIL_1_5", "BE_TRAIL_2_0", "FIXED", "INTRADAY_FLAT", "LEGACY_PARTIAL"}
)
ALLOWED_TIMEFRAMES: frozenset[str] = frozenset(
    {"TIMEFRAME_M15", "TIMEFRAME_H1", "TIMEFRAME_H4", "TIMEFRAME_D1"}
)
DEFAULT_SIZING_LOSS_BASIS: str = "formula_crosscheck"
ALLOWED_SIZING_LOSS_BASES: frozenset[str] = frozenset(
    {"formula_crosscheck", "mt5_order_calc_profit"}
)


_TIMEFRAME_SECONDS: dict[str, int] = {
    "TIMEFRAME_M15": 900,
    "TIMEFRAME_H1": 3600,
    "TIMEFRAME_H4": 14400,
    "TIMEFRAME_D1": 86400,
}


class ConfigurationError(ValueError):
    """Raised when a required SSOT instrument/cost/exit config field is missing or invalid."""


@dataclass(frozen=True)
class IntradayFlatSchedule:
    """DST- and Friday-early-close-aware pre-rollover flat cutoff loaded from SSOT YAML."""

    timezone: str
    weekday_cutoff_edt_hour: int
    weekday_cutoff_edt_minute: int
    weekday_cutoff_est_hour: int
    weekday_cutoff_est_minute: int
    friday_early_close_minutes: int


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
    intraday_flat: IntradayFlatSchedule | None = None
    sizing_loss_basis: str = DEFAULT_SIZING_LOSS_BASIS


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


def _parse_hhmm(raw_val: Any, ctx: str) -> tuple[int, int]:
    text = str(raw_val).strip()
    parts = text.split(":")
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        raise ConfigurationError(f"Invalid HH:MM value '{text}' in {ctx}")
    hh, mm = int(parts[0]), int(parts[1])
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ConfigurationError(f"Out-of-range HH:MM value '{text}' in {ctx}")
    return hh, mm


def parse_intraday_flat_schedule(raw: dict[str, Any], ctx: str) -> IntradayFlatSchedule:
    """Validate and construct an immutable IntradayFlatSchedule (fail-fast)."""
    tz_name = str(_require_key(raw, "timezone", ctx)).strip()
    try:
        ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ConfigurationError(f"Unknown timezone '{tz_name}' in {ctx}") from exc
    edt_h, edt_m = _parse_hhmm(
        _require_key(raw, "weekday_cutoff_edt_utc", ctx),
        f"{ctx}.weekday_cutoff_edt_utc",
    )
    est_h, est_m = _parse_hhmm(
        _require_key(raw, "weekday_cutoff_est_utc", ctx),
        f"{ctx}.weekday_cutoff_est_utc",
    )
    fri_min = int(_require_key(raw, "friday_early_close_minutes", ctx))
    if fri_min < 0 or fri_min > 360:
        raise ConfigurationError(f"friday_early_close_minutes must be 0..360 in {ctx}")
    return IntradayFlatSchedule(
        timezone=tz_name,
        weekday_cutoff_edt_hour=edt_h,
        weekday_cutoff_edt_minute=edt_m,
        weekday_cutoff_est_hour=est_h,
        weekday_cutoff_est_minute=est_m,
        friday_early_close_minutes=fri_min,
    )


def timeframe_seconds(timeframe: str) -> int:
    """Return duration in seconds for a canonical MT5 timeframe label."""
    tf = timeframe.strip().upper()
    if tf not in _TIMEFRAME_SECONDS:
        raise ConfigurationError(f"Unsupported timeframe '{timeframe}'")
    return _TIMEFRAME_SECONDS[tf]


def intraday_flat_cutoff_epoch(
    bar_open_epoch: int, schedule: IntradayFlatSchedule
) -> int:
    """Return UTC epoch for causal pre-rollover flat cutoff on the bar's UTC date.

    Mon-Thu use ``weekday_cutoff_edt_utc`` / ``weekday_cutoff_est_utc`` based on DST
    in ``schedule.timezone``. Friday (``weekday == 4``) shifts earlier by
    ``schedule.friday_early_close_minutes`` so intraday positions close before the
    weekend market close and avoid 3x Friday triple-swap. Zero lookahead.
    """
    dt_utc = datetime.fromtimestamp(bar_open_epoch, tz=UTC)
    dt_local = dt_utc.astimezone(ZoneInfo(schedule.timezone))
    if dt_local.dst():
        hh, mm = schedule.weekday_cutoff_edt_hour, schedule.weekday_cutoff_edt_minute
    else:
        hh, mm = schedule.weekday_cutoff_est_hour, schedule.weekday_cutoff_est_minute
    cutoff_dt = datetime(dt_utc.year, dt_utc.month, dt_utc.day, hh, mm, 0, tzinfo=UTC)
    if dt_utc.weekday() == 4 and schedule.friday_early_close_minutes > 0:
        cutoff_dt -= timedelta(minutes=schedule.friday_early_close_minutes)
    return int(cutoff_dt.timestamp())


def is_intraday_flat_bar_close(
    bar_open_epoch: int, bar_seconds: int, schedule: IntradayFlatSchedule
) -> bool:
    """True when the bar's close UTC reaches or passes the causal intraday-flat cutoff."""
    return (bar_open_epoch + bar_seconds) >= intraday_flat_cutoff_epoch(
        bar_open_epoch, schedule
    )


def is_at_or_after_intraday_flat_open(
    bar_open_epoch: int, schedule: IntradayFlatSchedule
) -> bool:
    """True when the bar itself opens at or after the causal intraday-flat cutoff."""
    return bar_open_epoch >= intraday_flat_cutoff_epoch(bar_open_epoch, schedule)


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
        raise ConfigurationError(
            f"risk_per_trade_pct {risk_pct} violates global ceiling (0, 0.005] in {ctx}"
        )
    flat_sched: IntradayFlatSchedule | None = None
    if "intraday_flat" in raw and raw["intraday_flat"] is not None:
        flat_raw: Any = raw["intraday_flat"]
        if not isinstance(flat_raw, dict):
            raise ConfigurationError(f"intraday_flat must be a mapping in {ctx}")
        flat_sched = parse_intraday_flat_schedule(
            cast(dict[str, Any], flat_raw), f"{ctx}.intraday_flat"
        )
    raw_basis = raw.get("sizing_loss_basis")
    sizing_loss_basis = (
        DEFAULT_SIZING_LOSS_BASIS
        if raw_basis is None
        else str(raw_basis).strip().lower()
    )
    if sizing_loss_basis not in ALLOWED_SIZING_LOSS_BASES:
        raise ConfigurationError(
            f"Unsupported sizing_loss_basis '{sizing_loss_basis}' in {ctx}"
        )
    return ExecutionProfile(
        exit_policy=exit_policy,
        trail_atr_mult=float(_require_key(raw, "trail_atr_mult", ctx)),
        min_rr=min_rr,
        max_hold_bars=max_hold,
        time_invalidation_bars=time_inv,
        atr_trailing_timeframe=tf,
        max_positions_per_instrument=max_pos,
        risk_per_trade_pct=risk_pct,
        intraday_flat=flat_sched,
        sizing_loss_basis=sizing_loss_basis,
    )


def resolve_cost_config_path(
    config_path: Path | str | None = None,
    *,
    env_vars: Mapping[str, str] | None = None,
) -> Path:
    """Resolve active venue cost_models YAML path from explicit arg, env var, or default."""
    if config_path is not None:
        raw_path = str(config_path).strip()
        if not raw_path:
            raise ConfigurationError("cost_config_path must not be empty")
        return Path(raw_path)
    env_val = (
        env_vars.get(COST_MODELS_ENV_VAR)
        if env_vars is not None
        else os.getenv(COST_MODELS_ENV_VAR)
    )
    if env_val is not None and env_val.strip():
        return Path(env_val.strip())
    if DEFAULT_COST_CONFIG.is_file():
        return DEFAULT_COST_CONFIG
    repo_default = Path(__file__).resolve().parents[2] / DEFAULT_COST_CONFIG
    return repo_default if repo_default.is_file() else DEFAULT_COST_CONFIG


def _resolve_instrument_entry(
    instruments: dict[str, Any], symbol: str, path: Path
) -> tuple[str, dict[str, Any]]:
    """Find an instrument block by YAML key, ``broker_symbol``, or ``instrument_id``."""
    if symbol in instruments:
        raw_obj: Any = instruments[symbol]
        if not isinstance(raw_obj, dict):
            raise ConfigurationError(
                f"Invalid instrument block for '{symbol}' in {path}"
            )
        return symbol, cast(dict[str, Any], raw_obj)

    for field in ("broker_symbol", "instrument_id"):
        matches: list[tuple[str, dict[str, Any]]] = []
        for key, raw_obj in instruments.items():
            if not isinstance(raw_obj, dict):
                continue
            raw_dict = cast(dict[str, Any], raw_obj)
            candidate = raw_dict.get(field)
            if isinstance(candidate, str) and candidate.strip() == symbol:
                matches.append((key, raw_dict))
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            keys = [k for k, _ in matches]
            raise ConfigurationError(
                f"Ambiguous {field} '{symbol}' matched {keys} in {path}"
            )

    raise ConfigurationError(f"Instrument '{symbol}' missing from {path}")


def load_broker_symbol_map(
    config_path: Path | str | None = None,
) -> dict[str, str]:
    """Load canonical ``instrument_id -> broker_symbol`` mapping from active venue YAML."""
    path = resolve_cost_config_path(config_path)
    doc = _load_yaml(path)
    instruments_raw: Any = doc.get("instruments")
    if not isinstance(instruments_raw, dict):
        raise ConfigurationError(f"Missing 'instruments' mapping in {path}")
    instruments = cast(dict[str, Any], instruments_raw)
    mapping: dict[str, str] = {}
    for key, raw_obj in instruments.items():
        if not isinstance(raw_obj, dict):
            raise ConfigurationError(f"Invalid instrument block for '{key}' in {path}")
        raw = cast(dict[str, Any], raw_obj)
        ctx = f"{path}#instruments.{key}"
        canonical_id = str(_require_key(raw, "instrument_id", ctx)).strip()
        broker_sym_raw = raw.get("broker_symbol")
        broker_sym = (
            broker_sym_raw.strip()
            if isinstance(broker_sym_raw, str) and broker_sym_raw.strip()
            else str(key).strip()
        )
        if not canonical_id or not broker_sym:
            raise ConfigurationError(f"Empty canonical/broker symbol in {ctx}")
        if canonical_id in mapping:
            raise ConfigurationError(
                f"Duplicate instrument_id '{canonical_id}' in {path}"
            )
        mapping[canonical_id] = broker_sym
    return mapping


def resolve_broker_symbol(
    canonical_id: str, *, config_path: Path | str | None = None
) -> str:
    """Resolve canonical instrument_id to exact broker symbol from active venue YAML."""
    sym_map = load_broker_symbol_map(config_path)
    key = canonical_id.strip()
    if key not in sym_map:
        path = resolve_cost_config_path(config_path)
        raise ConfigurationError(
            f"Canonical instrument '{key}' missing from venue config {path}"
        )
    return sym_map[key]


def load_cost_model(
    symbol: str, *, config_path: Path | str | None = None
) -> InstrumentCostModel:
    """Load and validate an InstrumentCostModel by YAML key or ``broker_symbol`` (fail-fast)."""
    path = resolve_cost_config_path(config_path)
    doc = _load_yaml(path)
    instruments_raw: Any = doc.get("instruments")
    if not isinstance(instruments_raw, dict):
        raise ConfigurationError(f"Instrument '{symbol}' missing from {path}")
    instruments = cast(dict[str, Any], instruments_raw)
    entry_key, raw = _resolve_instrument_entry(instruments, symbol, path)
    ctx = f"{path}#instruments.{entry_key}"
    prof_raw = _require_key(raw, "execution_profile", ctx)
    if not isinstance(prof_raw, dict):
        raise ConfigurationError(f"execution_profile must be a mapping in {ctx}")
    prof_dict = cast(dict[str, Any], prof_raw)
    triple_day = int(_require_key(raw, "swap_triple_day", ctx))
    if not (1 <= triple_day <= 7):
        raise ConfigurationError(f"swap_triple_day must be 1..7 in {ctx}")
    broker_sym_raw = raw.get("broker_symbol")
    resolved_symbol = (
        broker_sym_raw.strip()
        if isinstance(broker_sym_raw, str) and broker_sym_raw.strip()
        else entry_key
    )
    return InstrumentCostModel(
        symbol=resolved_symbol,
        instrument_id=str(_require_key(raw, "instrument_id", ctx)),
        asset_class=str(_require_key(raw, "asset_class", ctx)),
        tick_size=float(_require_key(raw, "tick_size", ctx)),
        contract_size=float(_require_key(raw, "contract_size", ctx)),
        is_24_7=bool(_require_key(raw, "is_24_7", ctx)),
        spread_bps=float(_require_key(raw, "spread_bps", ctx)),
        slippage_bps=float(_require_key(raw, "slippage_bps", ctx)),
        swap_long_bps_per_night=float(
            _require_key(raw, "swap_long_bps_per_night", ctx)
        ),
        swap_short_bps_per_night=float(
            _require_key(raw, "swap_short_bps_per_night", ctx)
        ),
        swap_triple_day=triple_day,
        execution_profile=parse_execution_profile(
            prof_dict, f"{ctx}.execution_profile"
        ),
    )


def load_portfolio_risk_allocations(
    profile_name: str | None = None,
    *,
    config_path: Path | str | None = None,
) -> dict[str, float]:
    """Load per-instrument portfolio risk weights (fractions in (0, 0.005]) from SSOT YAML."""
    path = resolve_cost_config_path(config_path)
    doc = _load_yaml(path)
    allocs_raw: Any = doc.get("portfolio_allocations")
    if not isinstance(allocs_raw, dict):
        raise ConfigurationError(f"Missing 'portfolio_allocations' mapping in {path}")
    allocs = cast(dict[str, Any], allocs_raw)
    selected = (
        profile_name.strip()
        if profile_name is not None and profile_name.strip()
        else str(allocs.get("active_profile") or "").strip()
    )
    if not selected or selected not in allocs:
        raise ConfigurationError(
            f"Portfolio allocation profile '{selected}' missing from {path}"
        )
    weights_raw: Any = allocs[selected]
    if not isinstance(weights_raw, dict):
        raise ConfigurationError(
            f"Portfolio allocation '{selected}' must be a mapping in {path}"
        )
    weights = cast(dict[str, Any], weights_raw)
    out: dict[str, float] = {}
    for inst_id, raw_val in weights.items():
        if isinstance(raw_val, bool):
            raise ConfigurationError(
                f"Invalid risk weight for '{inst_id}' in {path}#{selected}"
            )
        try:
            val = float(raw_val)
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(
                f"Non-numeric risk weight for '{inst_id}' in {path}#{selected}"
            ) from exc
        if not math.isfinite(val) or val <= 0.0 or val > 0.005:
            raise ConfigurationError(
                f"risk_per_trade_pct {val} for '{inst_id}' violates global ceiling (0, 0.005] in {path}#{selected}"
            )
        out[str(inst_id).strip()] = val
    return out


def load_validation_gate(
    mode: str = "STANDALONE_GATE", *, config_path: Path | None = None
) -> ValidationGateSpec:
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
        require_ci95_low_gt_zero=bool(
            _require_key(raw, "require_ci95_low_gt_zero", ctx)
        ),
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
    bps_per_unit = (
        model.swap_long_bps_per_night
        if direction >= 0
        else model.swap_short_bps_per_night
    )
    swap_px = entry_px * (bps_per_unit / 10_000.0) * units
    swap_r = swap_px / sl_dist  # negative = cost
    total_cost_r = spread_slip_r - swap_r
    return spread_slip_r, swap_r, total_cost_r
