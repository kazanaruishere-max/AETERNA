"""
Module: instruments.eurusd.strategies
Responsibility: Empty fail-closed strategy registry for EURUSD scaffold.
Owner: aeterna-strategy
Tier: B

Note: ``eurusd_london_momentum_v0`` was rejected by EURUSD-03B walk-forward evidence
(REJECT_BASELINE) and must not be registered from this scaffold. No strategy classes
or performance claims are declared here.
"""

from __future__ import annotations

ACTIVE_STRATEGIES: tuple[str, ...] = ()

__all__ = ["ACTIVE_STRATEGIES"]
