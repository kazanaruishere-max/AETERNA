"""Signal-only runtime dependency composition and bundle factory.

Module: engine.runtime.bootstrap
Responsibility: Compose all runtime dependencies (ExnessClient, DatabaseManager,
    SpreadFilter, NewsCalendarFilter, NewsStateMachine, KronosH4RegimeEngine,
    strategy adapter, Loop A/B, VirtualSignalTracker, SignalOnlyDashboard,
    RuntimeService) into an immutable RuntimeBundle via build_runtime_bundle().
Owner: aeterna-architect
Tier: Tier A
"""

# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false

from __future__ import annotations

import asyncio
import inspect
import logging
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import pandas as pd

from engine.analysis_engine.python.indicators import (
    calculate_adx,
    calculate_ema,
    classify_h4_regime,
)
from engine.analysis_engine.python.interfaces import (
    KronosInferenceEngine,
    StrategyEvaluator,
)
from engine.analysis_engine.python.types import CandleDict
from engine.execution.broker_bridge import ExnessBrokerBridge
from engine.execution.position_manager import PositionManager
from engine.ingestion.python.exness_client import ExnessClient
from engine.models import InstrumentContext
from engine.models.kronos.inference import KronosH4RegimeEngine
from engine.runtime.dashboard import PremiumCopyTradePublisher, SignalOnlyDashboard
from engine.runtime.loop_a import FastTickLoopA
from engine.runtime.loop_b import AnalysisLoopB
from engine.runtime.news_sources import load_calendar_snapshot_result
from engine.runtime.restart_replay import (
    ReplaySummary,
    RestartReplayConfig,
    RestartReplayEngine,
)
from engine.runtime.runtime_service import RuntimeService
from engine.runtime.virtual_tracker import VirtualSignalTracker
from engine.shared.cost_model import (
    IntradayFlatSchedule,
    load_cost_model,
    resolve_cost_config_path,
)
from engine.shared.db.database import DatabaseManager
from engine.state_machine.news_filter import NewsCalendarFilter
from engine.state_machine.spread_filter import SpreadFilter
from engine.state_machine.state_machine import NewsStateMachine
from engine.telegram_bot.client import TelegramControlBot

logger = logging.getLogger("aeterna.runtime.bootstrap")

_REQUIRED_DF_COLUMNS = ["timestamp_utc", "open", "high", "low", "close", "tick_volume"]
_SPREAD_FILTER_MIN_STD_DEV = 0.5  # ADR-016
_SPREAD_FILTER_FX_MIN_STD_DEV = 0.1
_REGIME_NORMALIZATION: dict[str, str] = {
    "BULLISH_TRENDING": "TRENDING_BULLISH",
    "BEARISH_TRENDING": "TRENDING_BEARISH",
}


def _resolve_spread_min_std_dev(
    instrument: InstrumentContext | None, symbol: str
) -> float:
    """Resolve Z-score spread floor per instrument class (FX vs Metals/Index/Crypto)."""
    if instrument is not None:
        return (
            _SPREAD_FILTER_FX_MIN_STD_DEV
            if instrument.pip_size < 0.01
            else _SPREAD_FILTER_MIN_STD_DEV
        )
    if "EUR" in symbol.upper():
        return _SPREAD_FILTER_FX_MIN_STD_DEV
    return _SPREAD_FILTER_MIN_STD_DEV


def _resolve_price_digits(tick_size: float) -> int:
    """Derive decimal price precision from instrument tick_size."""
    exp = Decimal(str(tick_size)).normalize().as_tuple().exponent
    if isinstance(exp, int) and exp < 0:
        return -exp
    return 0


# ---------------------------------------------------------------------------
# Strategy adapter
# ---------------------------------------------------------------------------


class DataFrameStrategyAdapter:
    """Adapts CandleDict lists to a DataFrame-based strategy.evaluate_signal()."""

    def __init__(self, strategy: Any) -> None:
        self._strategy = strategy

    def evaluate_signals(
        self,
        m15_candles: list[CandleDict],
        h4_candles: list[CandleDict],
        macro: Any = None,
        sentiment: Any = None,
    ) -> list[Any]:
        """Convert CandleDict -> DataFrame, call evaluate_signal, filter NO_SIGNAL."""
        try:
            m15_df = _candle_dicts_to_df(m15_candles)
            h4_df = _candle_dicts_to_df(h4_candles)
            sig_params = inspect.signature(self._strategy.evaluate_signal).parameters
            if "closed_only" in sig_params:
                signal = self._strategy.evaluate_signal(m15_df, h4_df, closed_only=True)
            else:
                signal = self._strategy.evaluate_signal(m15_df, h4_df)
            signal_type = getattr(signal, "signal_type", None)
            signal_value = getattr(signal_type, "value", signal_type)
            if signal_value == "NO_SIGNAL":
                return []
            return [signal]
        except Exception:
            logger.exception("strategy_adapter: evaluate_signal failed; returning []")
            return []


def _candle_dicts_to_df(candles: list[CandleDict]) -> pd.DataFrame:
    """Convert a list of CandleDict to a pandas DataFrame with canonical columns."""
    rows = [
        {
            "timestamp_utc": c["timestamp_utc"],
            "open": float(c["open"]),
            "high": float(c["high"]),
            "low": float(c["low"]),
            "close": float(c["close"]),
            "tick_volume": float(c["tick_volume"]),
        }
        for c in candles
    ]
    df = pd.DataFrame(rows, columns=_REQUIRED_DF_COLUMNS)
    return df.reset_index(drop=True)


def _iso_utc(epoch_seconds: int) -> str:
    """Format epoch seconds as canonical UTC candle timestamp."""
    return datetime.fromtimestamp(epoch_seconds, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_candle_dict(candle: Any) -> CandleDict:
    """Adapt a CandleRecord or mapping into a CandleDict."""
    if isinstance(candle, dict):
        return CandleDict(
            timestamp_utc=str(candle["timestamp_utc"]),
            open=float(candle["open"]),
            high=float(candle["high"]),
            low=float(candle["low"]),
            close=float(candle["close"]),
            tick_volume=int(candle["tick_volume"]),
        )
    return CandleDict(
        timestamp_utc=str(candle.timestamp_utc),
        open=float(candle.open),
        high=float(candle.high),
        low=float(candle.low),
        close=float(candle.close),
        tick_volume=int(candle.tick_volume),
    )


def _build_chart_candle_provider(
    exness_client: Any,
) -> Callable[[int], list[CandleDict]]:
    """Build chart candle provider querying ExnessClient up to closed bar_ts."""

    def _provider(bar_ts: int) -> list[CandleDict]:
        cutoff_str = _iso_utc(bar_ts)
        lock = getattr(exness_client, "lock", None)
        if lock is not None:
            with lock:
                records = exness_client.fetch_recent_candles("M15", 121)
        else:
            records = exness_client.fetch_recent_candles("M15", 121)

        if not records:
            return []

        closed = [
            _to_candle_dict(c)
            for c in records
            if (
                c.get("timestamp_utc", "")
                if isinstance(c, dict)
                else getattr(c, "timestamp_utc", "")
            )
            <= cutoff_str
        ]
        return closed[-120:]

    return _provider


# ---------------------------------------------------------------------------
# Kronos regime memo wrapper
# ---------------------------------------------------------------------------


class _KronosRegimeMemoWrapper:
    """Memoizes the latest regime inferred by Kronos for downstream consumers."""

    def __init__(
        self,
        inner: KronosInferenceEngine,
        initial_regime: str = "RANGING",
    ) -> None:
        self._inner = inner
        self._last_regime: str = initial_regime

    @property
    def last_regime(self) -> str:
        return self._last_regime

    def get_regime(self) -> str:
        return self._last_regime

    def infer_regime(self, context_candles: list[CandleDict]) -> Any:
        result = self._inner.infer_regime(context_candles)
        raw_regime = str(result.regime)
        normalized = _REGIME_NORMALIZATION.get(raw_regime, raw_regime)
        self._last_regime = normalized
        return result

    def validate_context_window(self, candles: list[CandleDict]) -> bool:
        return self._inner.validate_context_window(candles)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


# ---------------------------------------------------------------------------
# Replay Gated Loops
# ---------------------------------------------------------------------------


class ReplayGatedLoopA(FastTickLoopA):
    """FastTickLoopA wrapper ensuring Loop A does not bypass replay gating."""

    def __init__(
        self,
        *args: Any,
        replay_gate: asyncio.Event | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.replay_gate = replay_gate

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        if self.replay_gate is not None:
            while not stop_event.is_set() and not self.replay_gate.is_set():
                await asyncio.sleep(0.05)
            if stop_event.is_set():
                return
        await super().run_forever(stop_event)


class ReplayGatedLoopB(AnalysisLoopB):
    """AnalysisLoopB wrapper executing STRATEGY_ONLY replay recovery before live Loop B."""

    def __init__(
        self,
        *args: Any,
        replay_engine: RestartReplayEngine | None = None,
        replay_gate: asyncio.Event | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.replay_engine = replay_engine
        self.replay_gate = replay_gate
        self.replay_summary: ReplaySummary | None = None

    async def run_forever(
        self, m15_event: asyncio.Event, stop_event: asyncio.Event
    ) -> None:
        if self.replay_engine is not None:
            summary = await asyncio.to_thread(self.replay_engine.run_recovery)
            self.replay_summary = summary
            if summary.status == "GAP_TOO_LARGE":
                logger.warning(
                    "LOOP_B_GAP_TOO_LARGE_RESUMED symbol=%s missed_count=%d error=%s",
                    self.symbol,
                    summary.missed_count,
                    summary.error_text,
                )
            elif summary.status in (
                "BLOCKED",
                "INTERRUPTED",
                "CONFIG_DRIFT",
                "MISSING_CANDLES",
                "NEGATIVE_GAP",
            ):
                logger.error(
                    "LOOP_B_STARTUP_BLOCKED reason=%s error=%s",
                    summary.status,
                    summary.error_text,
                )
                stop_event.set()
                raise RuntimeError(
                    f"Loop B startup blocked by restart replay: status={summary.status}"
                )
            if self.replay_gate is not None:
                self.replay_gate.set()
        elif self.replay_gate is not None:
            self.replay_gate.set()

        await super().run_forever(m15_event, stop_event)


# ---------------------------------------------------------------------------
# RuntimeBundle
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RuntimeBundle:
    """Immutable composition of all runtime components."""

    runtime: RuntimeService
    loop_a: FastTickLoopA
    loop_b: AnalysisLoopB
    tracker: VirtualSignalTracker
    dashboard: SignalOnlyDashboard
    db_manager: DatabaseManager
    state_machine: NewsStateMachine
    news_filter: NewsCalendarFilter
    instrument: InstrumentContext | None = None
    position_manager: PositionManager | None = None
    execution_enabled: bool = False
    replay_engine: RestartReplayEngine | None = None
    replay_summary: ReplaySummary | None = None


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


class _DeterministicH4RegimeMemo:
    """Deterministic H4 ADX(14)[3] + EMA50/200 regime provider for VirtualSignalTracker.

    Deprecates KronosH4RegimeEngine from VirtualSignalTracker exit decisions until
    Kronos is retrained on true ADX labels and calibrated without <0.60 RANGING skew.
    """

    def __init__(
        self,
        inner: _KronosRegimeMemoWrapper,
        initial_regime: str = "RANGING",
    ) -> None:
        self._inner = inner
        self._last_regime: str = initial_regime

    def get_regime(self) -> str:
        return self._last_regime

    def infer_regime(self, context_candles: list[CandleDict]) -> Any:
        result = self._inner.infer_regime(context_candles)
        self._last_regime = self._classify_deterministic(context_candles)
        return result

    def _classify_deterministic(self, candles: list[CandleDict]) -> str:
        if len(candles) < 200 or not all(
            "high" in c and "low" in c and "close" in c for c in candles
        ):
            return self._inner.get_regime()
        highs = pd.Series([float(c["high"]) for c in candles], dtype=float)
        lows = pd.Series([float(c["low"]) for c in candles], dtype=float)
        closes = pd.Series([float(c["close"]) for c in candles], dtype=float)
        _, _, _, adx_series = calculate_adx(highs, lows, closes, period=14)
        ema50 = calculate_ema(closes, period=50)
        ema200 = calculate_ema(closes, period=200)
        adx_val = float(adx_series.iloc[-1])
        ef_val = float(ema50.iloc[-1])
        es_val = float(ema200.iloc[-1])
        if any(pd.isna(v) for v in (adx_val, ef_val, es_val)):
            return self._inner.get_regime()
        regime = classify_h4_regime(adx=adx_val, ema_fast=ef_val, ema_slow=es_val).value
        return _REGIME_NORMALIZATION.get(regime, regime)

    def validate_context_window(self, candles: list[CandleDict]) -> bool:
        return self._inner.validate_context_window(candles)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _BypassKronosRegimeEngine:
    """Explicit Kronos bypass for BASELINE_4 deterministic sleeves.

    Certifies chronological ordering without loading ``kronos_h4.onnx`` and without
    enforcing the 512-bar H4 context window requirement. Non-BASELINE_4 paths keep
    ``KronosH4RegimeEngine`` unchanged.
    """

    model_id = "bypass-baseline4"

    def validate_context_window(self, candles: list[CandleDict]) -> bool:
        for i in range(len(candles) - 1):
            t_curr = candles[i].get("timestamp_utc")
            t_next = candles[i + 1].get("timestamp_utc")
            if not t_curr or not t_next or t_curr >= t_next:
                return False
        return True

    def infer_regime(self, context_candles: list[CandleDict]) -> Any:
        from engine.analysis_engine.python.types import ModelInferenceResult

        ts = context_candles[-1]["timestamp_utc"] if context_candles else ""
        return ModelInferenceResult(
            model_id=self.model_id,
            timestamp_utc=ts,
            regime="RANGING",
            confidence=1.0,
            probabilities={
                "BULLISH_TRENDING": 0.0,
                "BEARISH_TRENDING": 0.0,
                "RANGING": 1.0,
            },
            context_candles_count=len(context_candles),
            temporal_assertion_passed=self.validate_context_window(context_candles),
        )


def _build_loops_and_tracker(
    exness_client: ExnessClient,
    state_machine: NewsStateMachine,
    db_manager: DatabaseManager,
    effective_kronos: KronosInferenceEngine,
    effective_evaluator: StrategyEvaluator,
    symbol: str,
    poll_interval_seconds: float,
    instrument: InstrumentContext | None = None,
    replay_engine: RestartReplayEngine | None = None,
    replay_gate: asyncio.Event | None = None,
    regime_memo: _DeterministicH4RegimeMemo | None = None,
    intraday_flat_schedule: IntradayFlatSchedule | None = None,
    primary_timeframe: Literal["M15", "H1"] = "M15",
    bar_lookback_h1: int = 100,
    dedup_timeframe: Literal["M15", "H1", "H4"] | None = None,
    allow_no_tp: bool = False,
    bypass_kronos: bool = False,
) -> tuple[FastTickLoopA, AnalysisLoopB, VirtualSignalTracker]:
    """Instantiate Loop A, Loop B, and VirtualSignalTracker with Kronos memo."""
    m15_event = asyncio.Event()
    if regime_memo is None:
        kronos_memo = _KronosRegimeMemoWrapper(effective_kronos)
        regime_memo = _DeterministicH4RegimeMemo(kronos_memo)
        logger.info("REGIME_SOURCE=DETERMINISTIC_ADX14_EMA50_200")

    loop_a = ReplayGatedLoopA(
        exness_client=exness_client,
        state_machine=state_machine,
        db_manager=db_manager,
        m15_event=m15_event,
        symbol=symbol,
        poll_interval_seconds=poll_interval_seconds,
        instrument=instrument,
        replay_gate=replay_gate,
    )
    loop_b = ReplayGatedLoopB(
        exness_client=exness_client,
        kronos_engine=regime_memo,
        strategy_evaluator=effective_evaluator,
        state_machine=state_machine,
        db_manager=db_manager,
        symbol=symbol,
        instrument=instrument,
        replay_engine=replay_engine,
        replay_gate=replay_gate,
        intraday_flat_schedule=intraday_flat_schedule,
        primary_timeframe=primary_timeframe,
        bar_lookback_h1=bar_lookback_h1,
        dedup_timeframe=dedup_timeframe,
        allow_no_tp=allow_no_tp,
        bypass_kronos=bypass_kronos,
    )
    loop_b.last_closed_bar_ts_provider = lambda: loop_a.last_closed_bar_ts
    tracker = VirtualSignalTracker(
        exness_client=exness_client,
        db_manager=db_manager,
        regime_provider=regime_memo.get_regime,
        symbol=symbol,
        poll_interval_seconds=poll_interval_seconds,
        instrument=instrument,
    )
    return loop_a, loop_b, tracker


_DEFAULT_PROVIDER: Any = object()


def build_runtime_bundle(
    *,
    exness_client: ExnessClient,
    control_bot: TelegramControlBot,
    admin_chat_id: int,
    db_path: str = "data/trading.db",
    symbol: str | None = None,
    model_path: str = "data/models/kronos_h4.onnx",
    poll_interval_seconds: float = 2.0,
    publish_interval_seconds: float = 5.0,
    news_events: Sequence[datetime] | None = None,
    calendar_snapshot_path: str | None = None,
    reasoning_enabled: bool = True,
    strategy_evaluator: StrategyEvaluator | None = None,
    strategy_factory: Callable[[], StrategyEvaluator] | None = None,
    kronos_engine: KronosInferenceEngine | None = None,
    chart_candle_provider: Callable[[int], list[CandleDict]] | None = _DEFAULT_PROVIDER,
    position_manager: PositionManager | None = None,
    execution_enabled: bool = False,
    replay_config: RestartReplayConfig | None = None,
    replay_engine: RestartReplayEngine | None = None,
    instrument: InstrumentContext | None = None,
    execution_pipeline: Any | None = None,
    premium_publisher: PremiumCopyTradePublisher | None = None,
    ledger_provider: Callable[[], Any] | None = None,
    cost_config_path: str | Path | None = None,
    primary_timeframe: Literal["M15", "H1"] = "M15",
    bar_lookback_h1: int = 100,
    dedup_timeframe: Literal["M15", "H1", "H4"] | None = None,
    allow_no_tp: bool = False,
    bypass_kronos: bool = False,
) -> RuntimeBundle:
    """Compose and return the immutable signal-only RuntimeBundle.

    All dependencies are injected; tests can pass mocks for every component.
    No real order is ever sent; mode is strictly SIGNAL_ONLY.
    """
    if instrument is not None:
        symbol = instrument.venue_symbol
    elif symbol is not None and symbol.strip():
        symbol = symbol.strip()
    else:
        client_symbol = getattr(exness_client, "symbol", None)
        if not isinstance(client_symbol, str) or not client_symbol.strip():
            raise ValueError("instrument, symbol, or client symbol is required")
        symbol = client_symbol.strip()

    logger.info(
        "POSITION_MANAGER_WIRING=%s",
        "ENABLED" if execution_enabled else "DISABLED",
    )
    effective_cost_path = resolve_cost_config_path(cost_config_path)
    resolved_intraday_flat: IntradayFlatSchedule | None = None
    resolved_exit_profile: tuple[str, float, int] | None = None
    if instrument is not None:
        resolved_exit_profile = PositionManager.resolve_exit_profile_from_config(
            symbol, config_path=effective_cost_path
        )
        resolved_intraday_flat = load_cost_model(
            symbol, config_path=effective_cost_path
        ).execution_profile.intraday_flat
    news_filter = _build_news_filter(
        events=news_events,
        calendar_snapshot_path=calendar_snapshot_path,
    )
    spread_filter = SpreadFilter(
        min_std_dev=_resolve_spread_min_std_dev(instrument, symbol)
    )
    db_manager = DatabaseManager(db_path=db_path)
    db_manager.init_db()

    state_machine = NewsStateMachine(
        spread_filter=spread_filter,
        news_filter=news_filter,
        db_manager=db_manager,
    )
    if bypass_kronos:
        effective_kronos: KronosInferenceEngine = _BypassKronosRegimeEngine()
        logger.info("KRONOS_GATE=BYPASSED_BASELINE4")
    else:
        effective_kronos = _build_kronos(kronos_engine, model_path)
    kronos_memo = _KronosRegimeMemoWrapper(effective_kronos)
    regime_memo = _DeterministicH4RegimeMemo(kronos_memo)
    logger.info("REGIME_SOURCE=DETERMINISTIC_ADX14_EMA50_200")
    effective_evaluator = _resolve_strategy_evaluator(
        strategy_evaluator=strategy_evaluator,
        strategy_factory=strategy_factory,
        instrument=instrument,
        symbol=symbol,
    )

    effective_replay_engine = replay_engine
    if effective_replay_engine is None:
        cfg = replay_config
        if cfg is None and "RESTART_REPLAY_MODE" in os.environ:
            cfg = RestartReplayConfig.from_env()
        if cfg is not None:
            adapter_cfg_path: Path | None = None
            if instrument is not None:
                candidate_path = Path(
                    f"instruments/{instrument.instrument_id.lower()}/adapter.yaml"
                )
                if candidate_path.is_file():
                    adapter_cfg_path = candidate_path
            effective_replay_engine = RestartReplayEngine(
                exness_client=exness_client,
                db_manager=db_manager,
                kronos_engine=regime_memo,
                strategy_evaluator=effective_evaluator,
                config=cfg,
                symbol=symbol,
                config_path=adapter_cfg_path,
            )

    replay_gate = asyncio.Event() if effective_replay_engine is not None else None

    loop_a, loop_b, tracker = _build_loops_and_tracker(
        exness_client=exness_client,
        state_machine=state_machine,
        db_manager=db_manager,
        effective_kronos=effective_kronos,
        effective_evaluator=effective_evaluator,
        symbol=symbol,
        poll_interval_seconds=poll_interval_seconds,
        instrument=instrument,
        replay_engine=effective_replay_engine,
        replay_gate=replay_gate,
        regime_memo=regime_memo,
        intraday_flat_schedule=resolved_intraday_flat,
        primary_timeframe=primary_timeframe,
        bar_lookback_h1=bar_lookback_h1,
        dedup_timeframe=dedup_timeframe,
        allow_no_tp=allow_no_tp,
        bypass_kronos=bypass_kronos,
    )

    dashboard = SignalOnlyDashboard(
        client=control_bot,
        admin_chat_id=admin_chat_id,
        reasoning_enabled=reasoning_enabled,
        state_machine=state_machine,
        db_manager=db_manager,
        regime_provider=tracker.regime_provider,
    )
    effective_candle_provider: Callable[[int], list[CandleDict]] | None
    if chart_candle_provider is _DEFAULT_PROVIDER:
        effective_candle_provider = _build_chart_candle_provider(exness_client)
    else:
        effective_candle_provider = chart_candle_provider

    effective_position_manager: PositionManager
    if position_manager is not None:
        effective_position_manager = position_manager
    else:
        bridge = ExnessBrokerBridge(client=exness_client)
        if instrument is not None and resolved_exit_profile is not None:
            exit_mode, trail_atr_mult, max_hold_m15 = resolved_exit_profile
            effective_position_manager = PositionManager(
                bridge=bridge,
                price_digits=_resolve_price_digits(instrument.tick_size),
                min_lot=instrument.min_lot,
                lot_step=instrument.lot_step,
                pip_size=instrument.pip_size,
                time_invalidation_bars=max_hold_m15,
                exit_mode=exit_mode,
                trail_atr_mult=trail_atr_mult,
                news_filter=news_filter,
                intraday_flat_schedule=resolved_intraday_flat,
                symbol=symbol,
            )
        else:
            effective_position_manager = PositionManager(
                bridge=bridge,
                news_filter=news_filter,
                symbol=symbol,
            )

    runtime = RuntimeService(
        loop_a=loop_a,
        loop_b=loop_b,
        virtual_tracker=tracker,
        dashboard=dashboard,
        db_manager=db_manager,
        symbol=symbol,
        publish_interval_seconds=publish_interval_seconds,
        chart_candle_provider=effective_candle_provider,
        position_manager=effective_position_manager,
        execution_enabled=execution_enabled,
        instrument=instrument,
        execution_pipeline=execution_pipeline,
        premium_publisher=premium_publisher,
        ledger_provider=ledger_provider,
        cost_config_path=effective_cost_path,
    )

    return RuntimeBundle(
        runtime=runtime,
        loop_a=loop_a,
        loop_b=loop_b,
        tracker=tracker,
        dashboard=dashboard,
        db_manager=db_manager,
        state_machine=state_machine,
        news_filter=news_filter,
        instrument=instrument,
        position_manager=effective_position_manager,
        execution_enabled=execution_enabled,
        replay_engine=effective_replay_engine,
    )


def run_restart_recovery(
    bundle: RuntimeBundle, now_utc: float | None = None
) -> ReplaySummary | None:
    """Manually invoke restart recovery on a bundle if replay_engine is configured."""
    if bundle.replay_engine is not None:
        return bundle.replay_engine.run_recovery(now_utc=now_utc)
    return None


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _resolve_strategy_evaluator(
    *,
    strategy_evaluator: StrategyEvaluator | None,
    strategy_factory: Callable[[], StrategyEvaluator] | None,
    instrument: InstrumentContext | None,
    symbol: str,
) -> StrategyEvaluator:
    """Resolve explicit evaluator/factory, failing closed when binding is missing."""
    if strategy_evaluator is not None:
        return strategy_evaluator
    if strategy_factory is not None:
        return strategy_factory()
    if instrument is not None:
        raise ValueError(
            "strategy_evaluator or strategy_factory is required when instrument is provided"
        )
    raise ValueError(
        f"strategy_evaluator or strategy_factory is required for symbol={symbol!r}"
    )


def _build_news_filter(
    events: Sequence[datetime] | None = None,
    calendar_snapshot_path: str | None = None,
) -> NewsCalendarFilter:
    """Create NewsCalendarFilter; fail closed when snapshot is invalid/stale/expired."""
    all_events: list[datetime] = []
    has_snapshot = False
    fail_closed = False
    fail_closed_reason: str | None = None

    if calendar_snapshot_path is not None:
        snapshot_res = load_calendar_snapshot_result(calendar_snapshot_path)
        all_events.extend(snapshot_res.events)
        has_snapshot = True
        if snapshot_res.is_fail_closed:
            fail_closed = True
            fail_closed_reason = snapshot_res.reason

    if events is not None:
        all_events.extend(events)
        if all_events and fail_closed_reason == "all_events_expired":
            fail_closed = False
            fail_closed_reason = None

    if not all_events and not has_snapshot and events is None:
        logger.info("NEWS_SOURCE=NONE NEWS_EVENT_COUNT=0")
        return NewsCalendarFilter(events=None)

    news_filter = NewsCalendarFilter(
        events=all_events,
        fail_closed=fail_closed,
        fail_closed_reason=fail_closed_reason,
    )
    count = len(news_filter.scheduled_events)
    if fail_closed:
        logger.warning(
            "NEWS_SOURCE=FAIL_CLOSED NEWS_EVENT_COUNT=%d reason=%s",
            count,
            fail_closed_reason,
        )
    elif has_snapshot:
        if count > 0:
            logger.info("NEWS_SOURCE=MQL5_SNAPSHOT NEWS_EVENT_COUNT=%d", count)
        else:
            logger.info("NEWS_SOURCE=NONE NEWS_EVENT_COUNT=0")
    elif events is not None:
        logger.info("NEWS_SOURCE=INJECTED NEWS_EVENT_COUNT=%d", count)
    else:
        logger.info("NEWS_SOURCE=NONE NEWS_EVENT_COUNT=0")
    return news_filter


def _build_kronos(
    kronos_engine: KronosInferenceEngine | None,
    model_path: str,
) -> KronosInferenceEngine:
    """Return injected engine or build KronosH4RegimeEngine with fallback heuristic."""
    if kronos_engine is not None:
        return kronos_engine

    model_file = Path(model_path)
    if not model_file.is_file():
        logger.info(
            "MODEL_FALLBACK=HEURISTIC reason=model_file_not_found path=%s", model_path
        )
        return KronosH4RegimeEngine(model_path=None)

    try:
        engine = KronosH4RegimeEngine(model_path=str(model_file))
        logger.info("KronosH4RegimeEngine loaded model_path=%s", model_path)
        return engine
    except (FileNotFoundError, RuntimeError) as exc:
        logger.info("MODEL_FALLBACK=HEURISTIC reason=%s", exc)
        return KronosH4RegimeEngine(model_path=None)
