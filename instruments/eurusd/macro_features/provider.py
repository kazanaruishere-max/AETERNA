"""Module: instruments.eurusd.macro_features.provider
Responsibility: EURUSD policy-rate differential provider from local verified CSV
    (`data/macro/eurusd/fed_ecb_policy_rates.csv`) + fail-closed fallback stub.
Owner: aeterna-strategy
Tier: B
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from engine.analysis_engine.python.types import MacroFeatures

DEFAULT_RATES_CSV_PATH = Path("data/macro/eurusd/fed_ecb_policy_rates.csv")


@dataclass(frozen=True)
class EurusdPolicyRateSnapshot:
    """Point-in-time Fed vs ECB policy rate snapshot (zero lookahead)."""

    as_of_utc: str
    fed_midpoint_pct: float
    ecb_deposit_pct: float
    fed_ecb_spread_pct: float


class UnknownMacroFeatureProvider:
    """Fail-closed MacroFeatureProvider for EURUSD when macro evidence is absent."""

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


class CsvBackedEurusdMacroProvider:
    """Deterministic, zero-lookahead EURUSD policy-rate provider backed by local CSV."""

    def __init__(self, csv_path: Path | str = DEFAULT_RATES_CSV_PATH) -> None:
        self.csv_path = Path(csv_path)
        if not self.csv_path.is_file():
            raise FileNotFoundError(
                f"EURUSD policy rates CSV not found: {self.csv_path}"
            )
        self._fed_events: list[tuple[str, float]] = []
        self._ecb_events: list[tuple[str, float]] = []
        self._load()

    def _load(self) -> None:
        with self.csv_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                dt = (row.get("effective_date_utc") or "").strip()
                cb = (row.get("central_bank") or "").strip().upper()
                if not dt or cb not in ("FED", "ECB"):
                    continue
                if cb == "FED":
                    lo = float(row["lower_pct"])
                    hi = float(row["upper_pct"])
                    self._fed_events.append((dt, 0.5 * (lo + hi)))
                else:
                    rate = float(row["rate_pct"])
                    self._ecb_events.append((dt, rate))
        self._fed_events.sort(key=lambda x: x[0])
        self._ecb_events.sort(key=lambda x: x[0])
        if not self._fed_events or not self._ecb_events:
            raise ValueError(
                f"Incomplete FED/ECB policy rate series in {self.csv_path}"
            )

    def get_rate_differential(self, as_of_utc: str) -> EurusdPolicyRateSnapshot:
        """Return latest FED midpoint, ECB deposit rate, and spread on/before as_of_utc."""
        as_of_date = as_of_utc[:10]
        fed_val: float | None = None
        for dt, val in self._fed_events:
            if dt <= as_of_date:
                fed_val = val
            else:
                break
        ecb_val: float | None = None
        for dt, val in self._ecb_events:
            if dt <= as_of_date:
                ecb_val = val
            else:
                break
        if fed_val is None or ecb_val is None:
            raise ValueError(
                f"No FED/ECB policy rate baseline available on or before {as_of_date}"
            )
        return EurusdPolicyRateSnapshot(
            as_of_utc=as_of_utc,
            fed_midpoint_pct=fed_val,
            ecb_deposit_pct=ecb_val,
            fed_ecb_spread_pct=fed_val - ecb_val,
        )

    def get_latest_macro_features(self) -> MacroFeatures:
        """Return latest Fed-ECB spread packaged in MacroFeatures contract."""
        now_iso = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        snap = self.get_rate_differential(now_iso)
        return MacroFeatures(
            timestamp_utc=now_iso,
            tips_10y_yield=snap.fed_midpoint_pct,
            dxy_index=snap.ecb_deposit_pct,
            real_yield_change_20d=snap.fed_ecb_spread_pct,
        )

    def get_historical_macro_features(
        self,
        start_utc: str,
        end_utc: str,
    ) -> list[MacroFeatures]:
        """Return policy rate changes within [start_utc, end_utc] without lookahead."""
        start_d, end_d = start_utc[:10], end_utc[:10]
        dates = sorted(
            {
                dt
                for dt, _ in (*self._fed_events, *self._ecb_events)
                if start_d <= dt <= end_d
            }
        )
        out: list[MacroFeatures] = []
        for dt in dates:
            ts = f"{dt}T00:00:00Z"
            snap = self.get_rate_differential(ts)
            out.append(
                MacroFeatures(
                    timestamp_utc=ts,
                    tips_10y_yield=snap.fed_midpoint_pct,
                    dxy_index=snap.ecb_deposit_pct,
                    real_yield_change_20d=snap.fed_ecb_spread_pct,
                )
            )
        return out
