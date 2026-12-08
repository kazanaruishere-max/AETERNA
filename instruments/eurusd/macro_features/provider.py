"""
Module: instruments.eurusd.macro_features.provider
Responsibility: Fail-closed unknown macro feature provider stub for EURUSD (no fabricated data).
Owner: aeterna-strategy
Tier: B

Note: Potential EURUSD macro drivers (DXY index, real/nominal interest rate spreads,
ECB-Fed policy rate differentials) are marked as future evidence questions (UNKNOWN),
not current facts. No FRED/network calls or XAUUSD baseline fallbacks are permitted here.
"""

from __future__ import annotations

from engine.analysis_engine.python.types import MacroFeatures


class UnknownMacroFeatureProvider:
    """Fail-closed MacroFeatureProvider for EURUSD until macro evidence is wired.

    Structurally implements ``engine.analysis_engine.python.interfaces.MacroFeatureProvider``
    and raises ``RuntimeError`` on every query so no fabricated macro values can enter
    signal evaluation.
    """

    def get_latest_macro_features(self) -> MacroFeatures:
        """Fail closed because EURUSD macro evidence is not wired."""
        raise RuntimeError(
            "EURUSD macro evidence is not wired (UNKNOWN): "
            "UnknownMacroFeatureProvider refuses to fabricate macro features."
        )

    def get_historical_macro_features(
        self,
        start_utc: str,
        end_utc: str,
    ) -> list[MacroFeatures]:
        """Fail closed because EURUSD historical macro evidence is not wired."""
        del start_utc, end_utc
        raise RuntimeError(
            "EURUSD historical macro evidence is not wired (UNKNOWN): "
            "UnknownMacroFeatureProvider refuses to fabricate macro history."
        )
