"""Config- and spec-driven instrument runtime binding registry.

Module: engine.runtime.instrument_registry
Responsibility: Resolve an explicit instrument_id (or environment selection) into an
    immutable InstrumentContext and StrategyEvaluator factory without hardcoding
    instrument bindings inside engine.main.
Owner: aeterna-architect
Tier: Tier A
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from engine.analysis_engine.python.interfaces import StrategyEvaluator
from engine.analysis_engine.python.types import CandleDict
from engine.models import InstrumentContext
from engine.monitoring.decay_monitor import (
    DecayBaseline,
    RegimePermission,
    RegimePermissionMatrix,
)
from engine.runtime.bootstrap import DataFrameStrategyAdapter

DEFAULT_INSTRUMENT_ID = "XAUUSD"
INSTRUMENT_ENV_VAR = "AETERNA_INSTRUMENT_ID"


BASELINE4_SLEEVE_IDS: tuple[str, ...] = (
    "XAUUSD_H4",
    "USDJPY_H4_VOL_COMP_EXP",
    "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD",
    "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8",
)


@dataclass(frozen=True)
class InstrumentRuntimeBinding:
    """Immutable binding pairing an InstrumentContext with its evaluator factory."""

    context: InstrumentContext
    evaluator_factory: Callable[[], StrategyEvaluator]
    runtime_ready: bool
    binding_note: str
    primary_timeframe: Literal["M15", "H1"] = "M15"
    dedup_timeframe: Literal["M15", "H1", "H4"] = "M15"
    sleeve_id: str | None = None
    magic_number: int | None = None
    exit_policy: str | None = None
    allow_no_tp: bool = False
    max_hold_bars: int | None = None
    max_trades_per_day: int | None = None


class _FailClosedPlaceholderEvaluator:
    """Fail-closed placeholder evaluator for unverified instrument specs (NO_ENTRY)."""

    def __init__(self, instrument_id: str) -> None:
        self._instrument_id = instrument_id

    def evaluate_signals(
        self,
        m15_candles: list[CandleDict],
        h4_candles: list[CandleDict],
        macro: Any = None,
        sentiment: Any = None,
    ) -> list[Any]:
        """Return empty signals (fail-closed NO_ENTRY; no performance claim)."""
        return []


def _build_xauusd_evaluator() -> StrategyEvaluator:
    """Construct the calibrated XAUUSD H4 Donchian-16 BE+ATR trail evaluator."""
    from instruments.xauusd.strategies.h4_calibrated import (
        XauusdH4CalibratedStrategy,
    )

    return DataFrameStrategyAdapter(XauusdH4CalibratedStrategy())  # type: ignore[return-value]


def _build_eurusd_placeholder_evaluator() -> StrategyEvaluator:
    """Construct a fail-closed EURUSD placeholder evaluator for factory tests."""
    return _FailClosedPlaceholderEvaluator("EURUSD")  # type: ignore[return-value]


def _build_nas100_evaluator() -> StrategyEvaluator:
    """Construct the calibrated NAS100 H1 NY-session Donchian-20 evaluator."""
    from instruments.nas100.strategies.ny_donchian_h1 import (
        Nas100H1NyDonchianStrategy,
    )

    return DataFrameStrategyAdapter(Nas100H1NyDonchianStrategy())  # type: ignore[return-value]


def _build_btcusd_evaluator() -> StrategyEvaluator:
    """Construct the BTCUSD H4 BTC_SQUEEZE_EXPANSION_V1 evaluator."""
    from instruments.btcusd.strategies.squeeze_expansion_h4 import (
        BtcusdH4SqueezeExpansionStrategy,
    )

    return DataFrameStrategyAdapter(BtcusdH4SqueezeExpansionStrategy())  # type: ignore[return-value]


def _build_usdjpy_evaluator() -> StrategyEvaluator:
    """Construct the USDJPY H4 ARCH06_LS_BE_TRAIL (TSMOM) evaluator."""
    from instruments.usdjpy.strategies.tsmom_h4 import UsdjpyH4TsmomStrategy

    return DataFrameStrategyAdapter(UsdjpyH4TsmomStrategy())  # type: ignore[return-value]


_XAUUSD_CONTEXT = InstrumentContext(
    instrument_id="XAUUSD",
    venue_id="exness_standard_mt5_local",
    venue_symbol="XAUUSDm",
    display_name="Gold vs US Dollar",
    strategy_id="xauusd_h4_donchian16_be_trail_v1",
    contract_size=100.0,
    tick_size=0.001,
    tick_value=0.1,
    min_lot=0.01,
    lot_step=0.01,
    pip_size=0.1,
    config_hash="sha256:xauusd_h4_calibrated_v1",
)

_NAS100_CONTEXT = InstrumentContext(
    instrument_id="NAS100",
    venue_id="exness_standard_mt5_local",
    venue_symbol="USTECm",
    display_name="US Tech 100 Index",
    strategy_id="nas100_h1_donchian20_ny_be_trail_v1",
    contract_size=1.0,
    tick_size=0.01,
    tick_value=0.01,
    min_lot=0.05,
    lot_step=0.01,
    pip_size=0.1,
    config_hash="sha256:nas100_ustecm_calibrated_v1",
)

_BTCUSD_CONTEXT = InstrumentContext(
    instrument_id="BTCUSD",
    venue_id="exness_standard_mt5_local",
    venue_symbol="BTCUSDm",
    display_name="Bitcoin vs US Dollar",
    strategy_id="btcusd_h4_squeeze_expansion_v1",
    contract_size=1.0,
    tick_size=0.01,
    tick_value=0.01,
    min_lot=0.01,
    lot_step=0.01,
    pip_size=0.01,
    config_hash="sha256:btcusd_h4_squeeze_expansion_v1",
)

_USDJPY_CONTEXT = InstrumentContext(
    instrument_id="USDJPY",
    venue_id="exness_standard_mt5_local",
    venue_symbol="USDJPYm",
    display_name="US Dollar vs Japanese Yen",
    strategy_id="usdjpy_h4_arch06_ls_be_trail_v1",
    contract_size=100000.0,
    tick_size=0.001,
    tick_value=0.618582,
    min_lot=0.01,
    lot_step=0.01,
    pip_size=0.01,
    config_hash="sha256:usdjpy_h4_arch06_ls_be_trail_v1",
)

_EURUSD_CONTEXT = InstrumentContext(
    instrument_id="EURUSD",
    venue_id="exness_standard_mt5_local",
    venue_symbol="EURUSDm",
    display_name="Euro vs US Dollar",
    strategy_id="eurusd_placeholder_fail_closed_v1",
    contract_size=100000.0,
    tick_size=0.00001,
    tick_value=1.0,
    min_lot=0.01,
    lot_step=0.01,
    pip_size=0.0001,
    config_hash="sha256:eurusd_v1_placeholder",
)

_DEFAULT_REGISTRY: dict[str, InstrumentRuntimeBinding] = {
    "XAUUSD": InstrumentRuntimeBinding(
        context=_XAUUSD_CONTEXT,
        evaluator_factory=_build_xauusd_evaluator,
        runtime_ready=True,
        binding_note="CALIBRATED_PASS: XAUUSD H4 Donchian-16 BE_TRAIL_1_5 (SSOT allocation)",
        primary_timeframe="M15",
        dedup_timeframe="H4",
    ),
    "NAS100": InstrumentRuntimeBinding(
        context=_NAS100_CONTEXT,
        evaluator_factory=_build_nas100_evaluator,
        runtime_ready=True,
        binding_note="CALIBRATED_PASS: NAS100 H1 NY-session Donchian-20 BE_TRAIL_1_5 (SSOT allocation)",
        primary_timeframe="H1",
        dedup_timeframe="H1",
    ),
    "EURUSD": InstrumentRuntimeBinding(
        context=_EURUSD_CONTEXT,
        evaluator_factory=_build_eurusd_placeholder_evaluator,
        runtime_ready=False,
        binding_note=(
            "HYPOTHESIS_ONLY: fail-closed EURUSD placeholder; field evidence pending"
        ),
        primary_timeframe="M15",
        dedup_timeframe="M15",
    ),
    "BTCUSD": InstrumentRuntimeBinding(
        context=_BTCUSD_CONTEXT,
        evaluator_factory=_build_btcusd_evaluator,
        runtime_ready=True,
        binding_note="PORTFOLIO_SLEEVE_PASS: BTCUSD H4 BTC_SQUEEZE_EXPANSION_V1 FIXED (SSOT allocation)",
        primary_timeframe="M15",
        dedup_timeframe="H4",
    ),
    "USDJPY": InstrumentRuntimeBinding(
        context=_USDJPY_CONTEXT,
        evaluator_factory=_build_usdjpy_evaluator,
        runtime_ready=True,
        binding_note="PORTFOLIO_SLEEVE_PASS: USDJPY H4 ARCH06_LS_BE_TRAIL TSMOM (SSOT allocation)",
        primary_timeframe="M15",
        dedup_timeframe="H4",
    ),
}


def resolve_instrument_id(
    env_vars: Mapping[str, str] | None = None,
) -> str:
    """Resolve instrument_id from environment mapping with XAUUSD default parity."""
    raw = (
        env_vars.get(INSTRUMENT_ENV_VAR)
        if env_vars is not None
        else os.getenv(INSTRUMENT_ENV_VAR)
    )
    if raw is not None and raw.strip():
        return raw.strip()
    return DEFAULT_INSTRUMENT_ID


def resolve_instrument_binding(
    instrument_id: str | None = None,
    *,
    registry: Mapping[str, InstrumentRuntimeBinding] | None = None,
    env_vars: Mapping[str, str] | None = None,
    cost_config_path: Path | str | None = None,
) -> InstrumentRuntimeBinding:
    """Resolve an exact instrument_id to its InstrumentRuntimeBinding or fail closed."""
    if instrument_id is None:
        effective_id = resolve_instrument_id(env_vars=env_vars)
    else:
        effective_id = instrument_id.strip()
        if not effective_id:
            raise ValueError("instrument_id must be a non-empty string (NO_ENTRY)")

    active_registry = _DEFAULT_REGISTRY if registry is None else registry
    binding = active_registry.get(effective_id)
    if binding is None:
        raise ValueError(f"Unsupported instrument_id: {effective_id!r} (NO_ENTRY)")
    if binding.runtime_ready and (
        cost_config_path is not None
        or (
            env_vars is not None
            and bool(env_vars.get("AETERNA_COST_MODELS_PATH", "").strip())
        )
        or (
            env_vars is None and bool(os.getenv("AETERNA_COST_MODELS_PATH", "").strip())
        )
    ):
        from engine.shared.cost_model import (
            resolve_broker_symbol,
            resolve_cost_config_path,
        )

        eff_cfg = resolve_cost_config_path(cost_config_path, env_vars=env_vars)
        venue_sym = resolve_broker_symbol(effective_id, config_path=eff_cfg)
        if venue_sym != binding.context.venue_symbol:
            binding = replace(
                binding,
                context=replace(binding.context, venue_symbol=venue_sym),
            )
    return binding


@dataclass(frozen=True)
class CalibratedRiskProfile:
    """Calibrated funded risk cap, decay baseline, and regime matrix for an active asset."""

    instrument_id: str
    risk_cap_pct: Decimal
    decay_baseline: DecayBaseline
    regime_matrix: RegimePermissionMatrix


def load_calibrated_runtime_risk_profile(
    instrument_id: str,
    *,
    data_dir: Path | None = None,
    cost_config_path: Path | str | None = None,
    allocation_profile: str | None = None,
) -> CalibratedRiskProfile:
    """Load SSOT portfolio risk cap, LiveDecayMonitor baseline, and RegimePermissionMatrix."""
    from engine.shared.cost_model import load_portfolio_risk_allocations

    base_dir = data_dir if data_dir is not None else Path("data")
    allocations = load_portfolio_risk_allocations(
        allocation_profile, config_path=cost_config_path
    )
    if instrument_id not in allocations:
        raise ValueError(
            f"No calibrated runtime risk profile for {instrument_id!r} (NO_ENTRY)"
        )
    risk_cap = Decimal(str(allocations[instrument_id]))

    if instrument_id == "XAUUSD":
        mu_bt, sigma_bt = 0.1296, 1.1125
        matrix_raw: dict[str, RegimePermission] = {}
        p = base_dir / "calibrated_profiles_xau_btc.json"
        if p.is_file():
            raw = json.loads(p.read_text(encoding="utf-8")).get("XAUUSD", {})
            db = raw.get("decay_baseline", {})
            mu_bt = float(db.get("mu_bt", mu_bt))
            sigma_bt = float(db.get("sigma_bt", sigma_bt))
            matrix_raw = {
                str(k): v
                for k, v in raw.get("latest_regime_matrix", {}).items()
                if v in ("ALLOW_1X", "HALF_SIZE_0_5X", "BLOCK_0X")
            }
        return CalibratedRiskProfile(
            instrument_id="XAUUSD",
            risk_cap_pct=risk_cap,
            decay_baseline=DecayBaseline(
                instrument_id="XAUUSD",
                strategy_id="xauusd_h4_donchian16_be_trail_v1",
                mean_r=mu_bt,
                std_r=sigma_bt,
            ),
            regime_matrix=RegimePermissionMatrix(matrix_raw),
        )

    if instrument_id == "NAS100":
        mu_bt, sigma_bt = 0.0770, 1.1420
        matrix_raw = {}
        p = base_dir / "eur_nas_calibration_report.json"
        if p.is_file():
            raw = json.loads(p.read_text(encoding="utf-8")).get("NAS100", {})
            db = raw.get("decay_baseline", {})
            mu_bt = float(db.get("mu_bt", mu_bt))
            sigma_bt = float(db.get("sigma_bt", sigma_bt))
            matrix_raw = {
                str(k): v
                for k, v in raw.get("stage3_walkforward", {})
                .get("latest_regime_matrix", {})
                .items()
                if v in ("ALLOW_1X", "HALF_SIZE_0_5X", "BLOCK_0X")
            }
        return CalibratedRiskProfile(
            instrument_id="NAS100",
            risk_cap_pct=risk_cap,
            decay_baseline=DecayBaseline(
                instrument_id="NAS100",
                strategy_id="nas100_h1_donchian20_ny_be_trail_v1",
                mean_r=mu_bt,
                std_r=sigma_bt,
            ),
            regime_matrix=RegimePermissionMatrix(matrix_raw),
        )

    if instrument_id == "BTCUSD":
        mu_bt, sigma_bt = 0.1389, 1.6473
        matrix_raw = {}
        p = base_dir / "btcusd_alpha_report.json"
        if p.is_file():
            raw_doc = json.loads(p.read_text(encoding="utf-8"))
            db = raw_doc.get("decay_baseline", {})
            mu_bt = float(db.get("mu_bt", mu_bt))
            sigma_bt = float(db.get("sigma_bt", sigma_bt))
            matrix_raw = {
                str(k): v
                for k, v in raw_doc.get("stage3_walkforward", {})
                .get("latest_regime_matrix", {})
                .items()
                if v in ("ALLOW_1X", "HALF_SIZE_0_5X", "BLOCK_0X")
            }
        return CalibratedRiskProfile(
            instrument_id="BTCUSD",
            risk_cap_pct=risk_cap,
            decay_baseline=DecayBaseline(
                instrument_id="BTCUSD",
                strategy_id="btcusd_h4_squeeze_expansion_v1",
                mean_r=mu_bt,
                std_r=sigma_bt,
            ),
            regime_matrix=RegimePermissionMatrix(matrix_raw),
        )

    if instrument_id == "USDJPY":
        mu_bt, sigma_bt = 0.0579, 1.25
        p = base_dir / "usdjpy_h4_falsification.json"
        if p.is_file():
            raw_doc = json.loads(p.read_text(encoding="utf-8"))
            for var in raw_doc.get("variants", []):
                if var.get("variant_id") == "ARCH06_LONG_SHORT_BE_TRAIL_1_5":
                    oos_m = (
                        var.get("oos_2020_2026", {})
                        .get("after_swap_1x", {})
                        .get("mean_r")
                    )
                    if isinstance(oos_m, (int, float)):
                        mu_bt = float(oos_m)
                    break
        return CalibratedRiskProfile(
            instrument_id="USDJPY",
            risk_cap_pct=risk_cap,
            decay_baseline=DecayBaseline(
                instrument_id="USDJPY",
                strategy_id="usdjpy_h4_arch06_ls_be_trail_v1",
                mean_r=mu_bt,
                std_r=sigma_bt,
            ),
            regime_matrix=RegimePermissionMatrix({}),
        )

    raise ValueError(
        f"No calibrated runtime risk profile for {instrument_id!r} (NO_ENTRY)"
    )


def _build_usdjpy_vol_comp_exp_evaluator(
    cost_config_path: Path | str | None = None,
) -> StrategyEvaluator:
    """Construct the BASELINE_4 USDJPY H4 VOL_COMP_EXP evaluator strictly from SSOT."""
    from instruments.usdjpy.strategies.vol_comp_exp_h4 import (
        UsdjpyH4VolCompExpStrategy,
    )

    return DataFrameStrategyAdapter(
        UsdjpyH4VolCompExpStrategy.from_ssot_config(cost_config_path)
    )  # type: ignore[return-value]


def _build_usdjpy_session_momentum_evaluator(
    cost_config_path: Path | str | None = None,
) -> StrategyEvaluator:
    """Construct the BASELINE_4 USDJPY H1 London Session Momentum evaluator from SSOT."""
    from instruments.usdjpy.strategies.session_momentum_h1 import (
        UsdjpyH1SessionMomentumNoTpEodStrategy,
    )

    return DataFrameStrategyAdapter(
        UsdjpyH1SessionMomentumNoTpEodStrategy.from_ssot_config(cost_config_path)
    )  # type: ignore[return-value]


def _build_ndx100_vol_comp_exp_evaluator(
    cost_config_path: Path | str | None = None,
) -> StrategyEvaluator:
    """Construct the BASELINE_4 NDX100 H1 VOL_COMP_EXP NO_TP MH8 evaluator from SSOT."""
    from instruments.nas100.strategies.vol_comp_exp_h1 import (
        Nas100H1VolCompExpNoTpMh8Strategy,
    )

    return DataFrameStrategyAdapter(
        Nas100H1VolCompExpNoTpMh8Strategy.from_ssot_config(cost_config_path)
    )  # type: ignore[return-value]


def resolve_baseline4_sleeve_binding(
    sleeve_id: str,
    *,
    cost_config_path: Path | str | None = None,
) -> InstrumentRuntimeBinding:
    """Resolve one active BASELINE_4 sleeve strictly from SSOT YAML (fail-closed)."""
    from engine.shared.cost_model import (
        load_baseline4_sleeve_spec,
        load_cost_model,
        resolve_cost_config_path,
    )

    eff_cfg = resolve_cost_config_path(cost_config_path)
    spec = load_baseline4_sleeve_spec(sleeve_id, config_path=eff_cfg)
    cost_model = load_cost_model(spec.instrument_id, config_path=eff_cfg)
    base_binding = resolve_instrument_binding(
        spec.instrument_id, cost_config_path=eff_cfg
    )
    base_ctx = base_binding.context
    ctx = replace(
        base_ctx,
        venue_symbol=cost_model.symbol,
        strategy_id=spec.strategy_id,
        contract_size=cost_model.contract_size,
        tick_size=cost_model.tick_size,
        config_hash=f"sha256:baseline4_{spec.sleeve_id.lower()}",
    )

    def _factory() -> StrategyEvaluator:
        if spec.sleeve_id == "XAUUSD_H4":
            return _build_xauusd_evaluator()
        if spec.sleeve_id == "USDJPY_H4_VOL_COMP_EXP":
            return _build_usdjpy_vol_comp_exp_evaluator(eff_cfg)
        if spec.sleeve_id == "USDJPY_H1_SESSION_MOMENTUM_NO_TP_EOD":
            return _build_usdjpy_session_momentum_evaluator(eff_cfg)
        if spec.sleeve_id == "NDX100_H1_VOL_COMP_EXP_NO_TP_MH8":
            return _build_ndx100_vol_comp_exp_evaluator(eff_cfg)
        raise ValueError(f"Unsupported BASELINE_4 sleeve_id: {spec.sleeve_id!r}")

    p_tf: Literal["M15", "H1"] = "H1" if spec.primary_timeframe == "H1" else "M15"
    d_tf: Literal["M15", "H1", "H4"] = (
        "H4"
        if spec.dedup_timeframe == "H4"
        else ("H1" if spec.dedup_timeframe == "H1" else "M15")
    )
    return InstrumentRuntimeBinding(
        context=ctx,
        evaluator_factory=_factory,
        runtime_ready=True,
        binding_note=(
            f"BASELINE_4_ACTIVE: {spec.sleeve_id} magic={spec.magic_number} "
            f"symbol={cost_model.symbol} exit={spec.exit_policy}"
        ),
        primary_timeframe=p_tf,
        dedup_timeframe=d_tf,
        sleeve_id=spec.sleeve_id,
        magic_number=spec.magic_number,
        exit_policy=spec.exit_policy,
        allow_no_tp=spec.allow_no_tp,
        max_hold_bars=spec.max_hold_bars,
        max_trades_per_day=spec.max_trades_per_day,
    )


def resolve_baseline4_bindings(
    *, cost_config_path: Path | str | None = None
) -> list[InstrumentRuntimeBinding]:
    """Resolve all active BASELINE_4 sleeve bindings verifying unique magic numbers."""
    from engine.shared.cost_model import (
        load_all_baseline4_sleeves,
        resolve_cost_config_path,
    )

    eff_cfg = resolve_cost_config_path(cost_config_path)
    sleeves = load_all_baseline4_sleeves(config_path=eff_cfg)
    return [
        resolve_baseline4_sleeve_binding(sid, cost_config_path=eff_cfg)
        for sid in sleeves
    ]


def resolve_atr_trailing_timeframe(
    venue_symbol: str, *, config_path: Path | str | None = None
) -> str:
    """Resolve MT5 ATR trailing timeframe attribute strictly from active venue cost_models YAML."""
    from engine.shared.cost_model import load_cost_model, resolve_cost_config_path

    eff_path = resolve_cost_config_path(config_path)
    return load_cost_model(
        venue_symbol, config_path=eff_path
    ).execution_profile.atr_trailing_timeframe
