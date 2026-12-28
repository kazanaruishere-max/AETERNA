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
    {
        "BE_TRAIL_1_5",
        "BE_TRAIL_2_0",
        "FIXED",
        "FIXED_TP3_MH4",
        "INTRADAY_FLAT",
        "LEGACY_PARTIAL",
        "NO_TP_EOD_FLAT",
        "NO_TP_MH8",
    }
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


@dataclass(frozen=True)
class ServerGuardPolicy:
    """Fail-closed MT5 broker server guard & live server-time conversion policy."""

    allowed_servers: tuple[str, ...]
    fail_closed: bool
    sizing_loss_basis: str
    server_time_mode: str = "utc"
    server_time_broker_tz: str = "America/New_York"
    server_time_base_offset_hours: int = 7


@dataclass(frozen=True)
class ConcurrencyPolicy:
    """Account-wide, per-symbol (with overrides), and per-magic concurrency quotas."""

    max_concurrent_positions: int
    max_positions_per_symbol: int
    max_positions_per_magic: int
    max_positions_per_symbol_overrides: dict[str, int]

    def max_positions_for_symbol(self, symbol: str) -> int:
        norm = symbol.strip().upper()
        return self.max_positions_per_symbol_overrides.get(
            norm, self.max_positions_per_symbol
        )


@dataclass(frozen=True)
class SizingPolicy:
    """Static/compounding sizing basis & DST-aware daily-loss reset definition."""

    sizing_basis: str
    static_equity_usd: float
    daily_loss_reset_timezone: str
    daily_loss_reset_hour: int
    daily_loss_reset_minute: int
    daily_loss_base: str


@dataclass(frozen=True)
class RiskProfileSpec:
    """Named BASELINE_4 risk profile computed from avg_risk_pct * is_inverse_vol."""

    name: str
    avg_risk_pct: float
    max_single_sleeve_risk_pct: float
    dd_throttle_enabled: bool
    dd_throttle_trigger_pct: float
    dd_throttle_recover_pct: float
    dd_throttle_multiplier: float
    multipliers: dict[str, float]
    allocations: dict[str, float]


@dataclass(frozen=True)
class DDThrottleState:
    """Immutable causal drawdown throttle state (hysteresis trigger -> recover)."""

    active: bool = False


@dataclass(frozen=True)
class Baseline4SleeveSpec:
    """Per-sleeve SSOT specification loaded from `baseline4_sleeves` YAML."""

    sleeve_id: str
    instrument_id: str
    broker_symbol: str
    magic_number: int
    strategy_id: str
    timeframe: str
    primary_timeframe: str
    dedup_timeframe: str
    exit_policy: str
    allow_no_tp: bool
    overnight_allowed: bool
    weekend_hold_allowed: bool
    max_hold_bars: int
    max_trades_per_day: int
    sl_atr_mult: float
    tp_atr_mult: float | None
    intraday_flat: IntradayFlatSchedule | None
    slippage_assumption_source: str
    params: dict[str, Any]


@dataclass(frozen=True)
class QuantizationCheckRow:
    """Dry-run min_lot quantization diagnostic row for one sleeve."""

    risk_profile: str
    sleeve_id: str
    symbol: str
    equity_usd: float
    target_risk_pct: float
    target_risk_usd: float
    sl_dist_price: float
    loss_per_lot_usd: float
    lot_raw: float
    lot_final: float
    quantization_skip: bool
    actual_risk_pct: float
    oversize_ratio: float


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
    """Load per-instrument/sleeve risk weights (fractions) from SSOT YAML."""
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
    if not selected:
        raise ConfigurationError(
            f"Active portfolio allocation profile missing in {path}"
        )
    b4_profiles = doc.get("baseline4_risk_profiles")
    if (
        selected not in allocs
        and isinstance(b4_profiles, dict)
        and selected in b4_profiles
    ):
        return load_risk_profile(selected, config_path=path).allocations
    if selected not in allocs:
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


def load_server_guard_policy(
    *, config_path: Path | str | None = None
) -> ServerGuardPolicy:
    """Load fail-closed MT5 server guard policy from SSOT YAML."""
    path = resolve_cost_config_path(config_path)
    doc = _load_yaml(path)
    raw_obj: Any = _require_key(doc, "mt5_server_guard", str(path))
    if not isinstance(raw_obj, dict):
        raise ConfigurationError(f"mt5_server_guard must be a mapping in {path}")
    raw = cast(dict[str, Any], raw_obj)
    ctx = f"{path}#mt5_server_guard"
    servers_raw: Any = _require_key(raw, "allowed_servers", ctx)
    if not isinstance(servers_raw, list) or not servers_raw:
        raise ConfigurationError(f"allowed_servers must be a non-empty list in {ctx}")
    servers = tuple(
        str(s).strip() for s in cast(list[Any], servers_raw) if str(s).strip()
    )
    if not servers:
        raise ConfigurationError(f"allowed_servers contains no valid names in {ctx}")
    sizing_basis = str(_require_key(raw, "sizing_loss_basis", ctx)).strip().lower()
    if sizing_basis not in ALLOWED_SIZING_LOSS_BASES:
        raise ConfigurationError(
            f"Unsupported sizing_loss_basis '{sizing_basis}' in {ctx}"
        )
    broker_tz = str(raw.get("server_time_broker_tz", "America/New_York")).strip()
    try:
        ZoneInfo(broker_tz)
    except ZoneInfoNotFoundError as exc:
        raise ConfigurationError(
            f"Unknown server_time_broker_tz '{broker_tz}' in {ctx}"
        ) from exc
    return ServerGuardPolicy(
        allowed_servers=servers,
        fail_closed=bool(_require_key(raw, "fail_closed", ctx)),
        sizing_loss_basis=sizing_basis,
        server_time_mode=str(raw.get("server_time_mode", "utc")).strip().lower(),
        server_time_broker_tz=broker_tz,
        server_time_base_offset_hours=int(raw.get("server_time_base_offset_hours", 7)),
    )


def validate_server_guard(
    server_name: str | None, *, config_path: Path | str | None = None
) -> None:
    """Fail-closed check: reject any MT5 server outside SSOT `allowed_servers`."""
    policy = load_server_guard_policy(config_path=config_path)
    if not policy.fail_closed:
        return
    clean = str(server_name or "").strip()
    allowed_lower = {s.lower() for s in policy.allowed_servers}
    if not clean or clean.lower() not in allowed_lower:
        raise ConfigurationError(
            f"MT5 server {server_name!r} rejected by fail-closed guard; "
            f"allowed={list(policy.allowed_servers)}"
        )


def load_concurrency_policy(
    *, config_path: Path | str | None = None
) -> ConcurrencyPolicy:
    """Load portfolio/symbol/magic concurrency quotas from SSOT YAML (fail-fast)."""
    path = resolve_cost_config_path(config_path)
    doc = _load_yaml(path)
    raw_obj: Any = _require_key(doc, "concurrency", str(path))
    if not isinstance(raw_obj, dict):
        raise ConfigurationError(f"concurrency must be a mapping in {path}")
    raw = cast(dict[str, Any], raw_obj)
    ctx = f"{path}#concurrency"
    max_conc = int(_require_key(raw, "max_concurrent_positions", ctx))
    max_sym = int(_require_key(raw, "max_positions_per_symbol", ctx))
    max_magic = int(_require_key(raw, "max_positions_per_magic", ctx))
    if max_conc <= 0 or max_sym <= 0 or max_magic <= 0:
        raise ConfigurationError(f"Concurrency limits must be > 0 in {ctx}")
    if max_sym > max_conc or max_magic > max_conc:
        raise ConfigurationError(
            f"Per-symbol/per-magic limits cannot exceed max_concurrent_positions={max_conc} in {ctx}"
        )
    overrides_raw: Any = raw.get("max_positions_per_symbol_overrides") or {}
    if not isinstance(overrides_raw, dict):
        raise ConfigurationError(
            f"max_positions_per_symbol_overrides must be a mapping in {ctx}"
        )
    overrides: dict[str, int] = {}
    for sym, lim_raw in cast(dict[str, Any], overrides_raw).items():
        lim = int(lim_raw)
        if lim <= 0 or lim > max_conc:
            raise ConfigurationError(
                f"Override limit {lim} for '{sym}' must be in [1, {max_conc}] in {ctx}"
            )
        overrides[str(sym).strip().upper()] = lim
    return ConcurrencyPolicy(
        max_concurrent_positions=max_conc,
        max_positions_per_symbol=max_sym,
        max_positions_per_magic=max_magic,
        max_positions_per_symbol_overrides=overrides,
    )


def load_sizing_policy(*, config_path: Path | str | None = None) -> SizingPolicy:
    """Load sizing_basis, static equity, and DST-aware daily reset policy from SSOT YAML."""
    path = resolve_cost_config_path(config_path)
    doc = _load_yaml(path)
    raw_obj: Any = _require_key(doc, "sizing_config", str(path))
    if not isinstance(raw_obj, dict):
        raise ConfigurationError(f"sizing_config must be a mapping in {path}")
    raw = cast(dict[str, Any], raw_obj)
    ctx = f"{path}#sizing_config"
    basis = str(_require_key(raw, "sizing_basis", ctx)).strip().lower()
    if basis not in ("static", "compounding"):
        raise ConfigurationError(f"Unsupported sizing_basis '{basis}' in {ctx}")
    eq = float(_require_key(raw, "static_equity_usd", ctx))
    if not math.isfinite(eq) or eq <= 0.0:
        raise ConfigurationError(f"static_equity_usd must be finite and > 0 in {ctx}")
    tz_name = str(_require_key(raw, "daily_loss_reset_timezone", ctx)).strip()
    try:
        ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ConfigurationError(f"Unknown timezone '{tz_name}' in {ctx}") from exc
    hh = int(_require_key(raw, "daily_loss_reset_hour", ctx))
    mm = int(_require_key(raw, "daily_loss_reset_minute", ctx))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ConfigurationError(f"Out-of-range reset time {hh:02d}:{mm:02d} in {ctx}")
    return SizingPolicy(
        sizing_basis=basis,
        static_equity_usd=eq,
        daily_loss_reset_timezone=tz_name,
        daily_loss_reset_hour=hh,
        daily_loss_reset_minute=mm,
        daily_loss_base=str(_require_key(raw, "daily_loss_base", ctx)).strip(),
    )


def load_risk_profile(
    profile_name: str | None = None,
    *,
    config_path: Path | str | None = None,
) -> RiskProfileSpec:
    """Load named BASELINE_4 risk profile computing `avg_risk_pct * is_inverse_vol`."""
    path = resolve_cost_config_path(config_path)
    doc = _load_yaml(path)
    inv_meta_obj: Any = _require_key(doc, "is_inverse_vol_meta", str(path))
    if not isinstance(inv_meta_obj, dict):
        raise ConfigurationError(f"is_inverse_vol_meta must be a mapping in {path}")
    inv_meta = cast(dict[str, Any], inv_meta_obj)
    mults_raw_obj: Any = _require_key(
        inv_meta, "multipliers", f"{path}#is_inverse_vol_meta"
    )
    if not isinstance(mults_raw_obj, dict) or not mults_raw_obj:
        raise ConfigurationError(f"is_inverse_vol multipliers missing in {path}")
    multipliers: dict[str, float] = {}
    for sid, raw_m in cast(dict[str, Any], mults_raw_obj).items():
        m = float(raw_m)
        if not math.isfinite(m) or m <= 0.0:
            raise ConfigurationError(f"Invalid multiplier {m} for '{sid}' in {path}")
        multipliers[str(sid).strip()] = m

    selected = (
        profile_name.strip()
        if profile_name is not None and profile_name.strip()
        else str(_require_key(doc, "active_risk_profile", str(path))).strip()
    )
    profiles_obj: Any = _require_key(doc, "baseline4_risk_profiles", str(path))
    if not isinstance(profiles_obj, dict) or selected not in profiles_obj:
        raise ConfigurationError(
            f"Risk profile '{selected}' missing from baseline4_risk_profiles in {path}"
        )
    profiles = cast(dict[str, Any], profiles_obj)
    raw = cast(dict[str, Any], profiles[selected])
    ctx = f"{path}#baseline4_risk_profiles.{selected}"
    avg_risk = float(_require_key(raw, "avg_risk_pct", ctx))
    max_single = float(_require_key(raw, "max_single_sleeve_risk_pct", ctx))
    if not math.isfinite(avg_risk) or avg_risk <= 0.0 or avg_risk > 0.005:
        raise ConfigurationError(
            f"avg_risk_pct {avg_risk} must be in (0, 0.005] in {ctx}"
        )
    if not math.isfinite(max_single) or max_single <= 0.0 or max_single > 0.01:
        raise ConfigurationError(
            f"max_single_sleeve_risk_pct {max_single} must be in (0, 0.01] in {ctx}"
        )
    allocations: dict[str, float] = {}
    for sid, mult in multipliers.items():
        alloc = avg_risk * mult
        if alloc > max_single + 1e-6:
            raise ConfigurationError(
                f"Sleeve '{sid}' computed risk {alloc:.6f} exceeds profile cap {max_single:.6f} in {ctx}"
            )
        allocations[sid] = round(alloc, 8)
    trigger = float(_require_key(raw, "dd_throttle_trigger_pct", ctx))
    recover = float(_require_key(raw, "dd_throttle_recover_pct", ctx))
    t_mult = float(_require_key(raw, "dd_throttle_multiplier", ctx))
    if not (0.0 <= recover < trigger < 0.10):
        raise ConfigurationError(
            f"Invalid DD throttle thresholds recover={recover}, trigger={trigger} in {ctx}"
        )
    if not (0.0 < t_mult <= 1.0):
        raise ConfigurationError(f"Invalid dd_throttle_multiplier={t_mult} in {ctx}")
    return RiskProfileSpec(
        name=selected,
        avg_risk_pct=avg_risk,
        max_single_sleeve_risk_pct=max_single,
        dd_throttle_enabled=bool(_require_key(raw, "dd_throttle_enabled", ctx)),
        dd_throttle_trigger_pct=trigger,
        dd_throttle_recover_pct=recover,
        dd_throttle_multiplier=t_mult,
        multipliers=multipliers,
        allocations=allocations,
    )


def step_dd_throttle(
    state: DDThrottleState, drawdown_pct: float, profile: RiskProfileSpec
) -> tuple[DDThrottleState, float]:
    """Causal hysteresis DD-throttle: off by default; trigger cuts to `multiplier`, recover restores 1.0x."""
    if not profile.dd_throttle_enabled:
        return DDThrottleState(active=False), 1.0
    dd = max(0.0, float(drawdown_pct))
    if not math.isfinite(dd):
        return DDThrottleState(active=True), profile.dd_throttle_multiplier
    if state.active:
        if dd < profile.dd_throttle_recover_pct:
            return DDThrottleState(active=False), 1.0
        return DDThrottleState(active=True), profile.dd_throttle_multiplier
    if dd >= profile.dd_throttle_trigger_pct:
        return DDThrottleState(active=True), profile.dd_throttle_multiplier
    return DDThrottleState(active=False), 1.0


def load_baseline4_sleeve_spec(
    sleeve_id: str, *, config_path: Path | str | None = None
) -> Baseline4SleeveSpec:
    """Load one active BASELINE_4 sleeve specification from SSOT YAML (fail-fast)."""
    path = resolve_cost_config_path(config_path)
    doc = _load_yaml(path)
    sleeves_obj: Any = _require_key(doc, "baseline4_sleeves", str(path))
    if not isinstance(sleeves_obj, dict) or sleeve_id not in sleeves_obj:
        raise ConfigurationError(
            f"Sleeve '{sleeve_id}' missing from baseline4_sleeves in {path}"
        )
    sleeves = cast(dict[str, Any], sleeves_obj)
    raw = cast(dict[str, Any], sleeves[sleeve_id])
    ctx = f"{path}#baseline4_sleeves.{sleeve_id}"
    exit_policy = str(_require_key(raw, "exit_policy", ctx)).strip().upper()
    if exit_policy not in ALLOWED_EXIT_POLICIES:
        raise ConfigurationError(f"Unsupported exit_policy '{exit_policy}' in {ctx}")
    flat_sched: IntradayFlatSchedule | None = None
    if raw.get("intraday_flat") is not None:
        flat_sched = parse_intraday_flat_schedule(
            cast(dict[str, Any], raw["intraday_flat"]), f"{ctx}.intraday_flat"
        )
    magic = int(_require_key(raw, "magic_number", ctx))
    if magic <= 0:
        raise ConfigurationError(f"magic_number must be > 0 in {ctx}")
    tp_raw = raw.get("tp_atr_mult")
    tp_val = float(tp_raw) if tp_raw is not None else None
    return Baseline4SleeveSpec(
        sleeve_id=sleeve_id,
        instrument_id=str(_require_key(raw, "instrument_id", ctx)).strip(),
        broker_symbol=str(_require_key(raw, "broker_symbol", ctx)).strip(),
        magic_number=magic,
        strategy_id=str(_require_key(raw, "strategy_id", ctx)).strip(),
        timeframe=str(_require_key(raw, "timeframe", ctx)).strip().upper(),
        primary_timeframe=str(_require_key(raw, "primary_timeframe", ctx))
        .strip()
        .upper(),
        dedup_timeframe=str(_require_key(raw, "dedup_timeframe", ctx)).strip().upper(),
        exit_policy=exit_policy,
        allow_no_tp=bool(_require_key(raw, "allow_no_tp", ctx)),
        overnight_allowed=bool(_require_key(raw, "overnight_allowed", ctx)),
        weekend_hold_allowed=bool(_require_key(raw, "weekend_hold_allowed", ctx)),
        max_hold_bars=int(_require_key(raw, "max_hold_bars", ctx)),
        max_trades_per_day=int(_require_key(raw, "max_trades_per_day", ctx)),
        sl_atr_mult=float(_require_key(raw, "sl_atr_mult", ctx)),
        tp_atr_mult=tp_val,
        intraday_flat=flat_sched,
        slippage_assumption_source=str(
            raw.get("slippage_assumption_source", "ASSUMPTION_EXNESS_BASELINE")
        ).strip(),
        params=dict(raw),
    )


def load_all_baseline4_sleeves(
    *, config_path: Path | str | None = None
) -> dict[str, Baseline4SleeveSpec]:
    """Load all active BASELINE_4 sleeves and verify unique magic numbers (fail-fast)."""
    path = resolve_cost_config_path(config_path)
    doc = _load_yaml(path)
    sleeves_raw: Any = _require_key(doc, "baseline4_sleeves", str(path))
    if not isinstance(sleeves_raw, dict) or not sleeves_raw:
        raise ConfigurationError(f"baseline4_sleeves missing or empty in {path}")
    out: dict[str, Baseline4SleeveSpec] = {}
    seen_magics: dict[int, str] = {}
    for sid in cast(dict[str, Any], sleeves_raw):
        spec = load_baseline4_sleeve_spec(str(sid), config_path=path)
        if spec.magic_number in seen_magics:
            raise ConfigurationError(
                f"Duplicate magic_number {spec.magic_number} across "
                f"{seen_magics[spec.magic_number]} and {spec.sleeve_id}"
            )
        seen_magics[spec.magic_number] = spec.sleeve_id
        out[spec.sleeve_id] = spec
    return out


def convert_mt5_server_epoch_to_utc(
    server_epoch: int,
    *,
    broker_tz: str = "America/New_York",
    base_offset_hours: int = 7,
    extra_hour: int = 0,
) -> datetime:
    """Convert one FundingPips/MT5 server-encoded epoch timestamp to true UTC (IANA DST-safe).

    FundingPips-Trial encodes broker server local clock (NY + 7h normal, or +8h on EU/US DST
    mismatch weeks) directly as a Unix integer. Never uses a static +2h/+3h UTC offset.
    """
    tz = ZoneInfo(broker_tz)
    server_naive = datetime.fromtimestamp(int(server_epoch), tz=UTC).replace(
        tzinfo=None
    )
    ny_naive = server_naive - timedelta(hours=int(base_offset_hours) + int(extra_hour))
    dt_fold0 = ny_naive.replace(tzinfo=tz, fold=0)
    dt_fold1 = ny_naive.replace(tzinfo=tz, fold=1)
    # Check whether local naive time is nonexistent (spring-forward gap)
    if dt_fold0.astimezone(UTC).astimezone(tz).replace(tzinfo=None) != ny_naive:
        # Advance by 1h through the spring-forward gap to the valid wall time.
        return (ny_naive + timedelta(hours=1)).replace(tzinfo=tz).astimezone(UTC)
    # For ambiguous fall-back hour, preserve monotonic offset using fold=0 (EDT) unless extra_hour requested.
    chosen = (
        dt_fold1
        if int(extra_hour) > 0 and dt_fold0.utcoffset() != dt_fold1.utcoffset()
        else dt_fold0
    )
    return chosen.astimezone(UTC)


def compute_min_lot_quantization_row(
    *,
    risk_profile: str,
    sleeve_id: str,
    symbol: str,
    equity_usd: float,
    target_risk_pct: float,
    sl_dist_price: float,
    loss_per_lot_usd: float,
    min_lot: float = 0.01,
    lot_step: float = 0.01,
) -> QuantizationCheckRow:
    """Compute raw vs floored lot (`lot_step`), quantization skip flag, and actual risk %."""
    if equity_usd <= 0.0 or loss_per_lot_usd <= 0.0 or lot_step <= 0.0:
        raise ConfigurationError(
            "equity_usd, loss_per_lot_usd, and lot_step must be > 0"
        )
    target_usd = equity_usd * target_risk_pct
    lot_raw = target_usd / loss_per_lot_usd
    steps = math.floor((lot_raw + 1e-12) / lot_step)
    lot_final = round(steps * lot_step, 8)
    skipped = lot_final < min_lot
    if skipped:
        lot_final = 0.0
    actual_risk_pct = (lot_final * loss_per_lot_usd) / equity_usd
    oversize_ratio = (
        (actual_risk_pct / target_risk_pct) if target_risk_pct > 0.0 else 0.0
    )
    return QuantizationCheckRow(
        risk_profile=risk_profile,
        sleeve_id=sleeve_id,
        symbol=symbol,
        equity_usd=equity_usd,
        target_risk_pct=target_risk_pct,
        target_risk_usd=target_usd,
        sl_dist_price=sl_dist_price,
        loss_per_lot_usd=loss_per_lot_usd,
        lot_raw=lot_raw,
        lot_final=lot_final,
        quantization_skip=skipped,
        actual_risk_pct=actual_risk_pct,
        oversize_ratio=oversize_ratio,
    )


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
