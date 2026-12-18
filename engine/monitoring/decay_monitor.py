"""Live Performance Decay Monitor (2-Sigma Circuit Breaker) & Regime Permission Matrix.

Module: engine.monitoring.decay_monitor
Responsibility: Compare rolling realized live/demo trade R-multiples against the
    OOS walk-forward backtest distribution (mu_bt, sigma_bt) and emit deterministic
    sizing actions (OK 1.0x, CUT_SIZE 0.5x at -1.5sigma, PAUSE_STRATEGY 0.0x at -2.0sigma).
    Also evaluates zero-lookahead RegimePermissionMatrix multipliers.
Owner: aeterna-monitoring
Tier: Tier A
"""

from __future__ import annotations

import json
import math
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

DecayAction = Literal["OK", "CUT_SIZE", "PAUSE_STRATEGY"]
RegimePermission = Literal["ALLOW_1X", "HALF_SIZE_0_5X", "BLOCK_0X"]

_PERMISSION_MULTIPLIER: dict[str, float] = {
    "ALLOW_1X": 1.0,
    "HALF_SIZE_0_5X": 0.5,
    "BLOCK_0X": 0.0,
}


@dataclass(frozen=True)
class DecayBaseline:
    """Calibrated OOS backtest distribution parameters for one instrument/strategy."""

    instrument_id: str
    strategy_id: str
    mean_r: float
    std_r: float
    min_samples: int = 20
    window_size: int = 30

    def __post_init__(self) -> None:
        if not math.isfinite(self.mean_r) or not math.isfinite(self.std_r) or self.std_r <= 0.0:
            raise ValueError("DecayBaseline requires finite mean_r and std_r > 0")
        if self.min_samples <= 0 or self.window_size < self.min_samples:
            raise ValueError("window_size must be >= min_samples > 0")


@dataclass(frozen=True)
class DecayDecision:
    """Auditable live decay check result."""

    action: DecayAction
    multiplier: float
    sample_count: int
    rolling_mean_r: float
    z_score: float
    reason: str


class LiveDecayMonitor:
    """Rolling 2-sigma live performance decay circuit breaker."""

    def __init__(self, baseline: DecayBaseline) -> None:
        self.baseline = baseline
        self._window: deque[float] = deque(maxlen=baseline.window_size)

    def record_trade_r(self, realized_r: float) -> DecayDecision:
        """Append one closed trade net R and return updated decay decision."""
        if not math.isfinite(realized_r):
            raise ValueError(f"realized_r must be finite, got {realized_r}")
        self._window.append(float(realized_r))
        return self.evaluate()

    def evaluate(self) -> DecayDecision:
        """Evaluate current rolling window against backtest distribution."""
        n = len(self._window)
        if n == 0:
            return DecayDecision(
                action="OK",
                multiplier=1.0,
                sample_count=0,
                rolling_mean_r=0.0,
                z_score=0.0,
                reason="no_live_trades_yet",
            )
        mean_live = sum(self._window) / float(n)
        if n < self.baseline.min_samples:
            return DecayDecision(
                action="OK",
                multiplier=1.0,
                sample_count=n,
                rolling_mean_r=mean_live,
                z_score=0.0,
                reason=f"warmup_n={n}_lt_{self.baseline.min_samples}",
            )

        se = self.baseline.std_r / math.sqrt(float(n))
        z = (mean_live - self.baseline.mean_r) / se if se > 0.0 else 0.0

        if z <= -2.0:
            return DecayDecision(
                action="PAUSE_STRATEGY",
                multiplier=0.0,
                sample_count=n,
                rolling_mean_r=mean_live,
                z_score=z,
                reason=f"decay_breach_2sigma:z={z:.2f}",
            )
        if z <= -1.5:
            return DecayDecision(
                action="CUT_SIZE",
                multiplier=0.5,
                sample_count=n,
                rolling_mean_r=mean_live,
                z_score=z,
                reason=f"decay_warning_1_5sigma:z={z:.2f}",
            )
        return DecayDecision(
            action="OK",
            multiplier=1.0,
            sample_count=n,
            rolling_mean_r=mean_live,
            z_score=z,
            reason=f"healthy:z={z:.2f}",
        )


class RegimePermissionMatrix:
    """Zero-lookahead regime permission lookup (ALLOW_1X / HALF_SIZE_0_5X / BLOCK_0X)."""

    def __init__(self, matrix: Mapping[str, RegimePermission]) -> None:
        self._matrix: dict[str, RegimePermission] = dict(matrix)

    @staticmethod
    def key(vol_state: str, trend_state: str) -> str:
        """Build canonical regime key '<VOL>|<TREND>'."""
        return f"{vol_state.strip().upper()}|{trend_state.strip().upper()}"

    def multiplier_for(self, vol_state: str, trend_state: str) -> float:
        """Return 1.0, 0.5, or 0.0 multiplier for current live regime."""
        perm = self._matrix.get(self.key(vol_state, trend_state), "ALLOW_1X")
        return _PERMISSION_MULTIPLIER.get(perm, 1.0)

    def to_dict(self) -> dict[str, RegimePermission]:
        """Return immutable copy of permission dictionary."""
        return dict(self._matrix)

    @classmethod
    def from_json_file(
        cls, path: Path | str, instrument_id: str
    ) -> RegimePermissionMatrix:
        """Load per-instrument matrix from data/long_horizon_baselines.json."""
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        inst_block = raw.get("instruments", {}).get(instrument_id, {})
        mat = inst_block.get("regime_matrix", {})
        return cls(mat)
