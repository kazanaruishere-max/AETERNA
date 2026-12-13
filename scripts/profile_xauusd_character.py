# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
# pyright: reportOperatorIssue=false
# pyright: reportAttributeAccessIssue=false
# pyright: reportArgumentType=false
# pyright: reportCallIssue=false
# pyright: reportUnknownLambdaType=false
# pyright: reportIndexIssue=false
# pyright: reportMissingTypeArgument=false
"""Runner offline InstrumentCharacterProfile XAUUSD (cetak tabel deskriptif)."""
from __future__ import annotations

from pathlib import Path

import pandas as pd

from instruments.xauusd.instrument_character import build_profile

M15_PATH = Path("data/historical/xauusdm_m15.parquet")


def main() -> None:
    m15 = pd.read_parquet(M15_PATH)
    prof = build_profile(m15)
    print(f"instrument={prof.instrument_id} bars={prof.n_bars} range={prof.start_utc}..{prof.end_utc} years={prof.years}")
    print("hour_utc n_bars median_range median_spread p90_spread fallback")
    for r in prof.hourly:
        print(f"{r.hour_utc:02d} {r.n_bars} {r.median_range:.3f} {r.median_spread_pts:.0f} {r.p90_spread_pts:.0f} {r.spread_fallback}")
    print("mark horizon n median_drift_atr mean_drift_atr frac_pos years_same/present")
    for d in prof.drifts:
        print(f"{d.mark_hour_utc:02d}:00 {d.horizon_min}m n={d.n_events} med={d.median_drift_atr:+.3f} mean={d.mean_drift_atr:+.3f} pos={d.frac_positive:.2f} {d.years_same_sign}/{d.years_present}")
    print("CATATAN: deskriptif saja; bukan strategi, bukan izin entry, tanpa klaim performa.")


if __name__ == "__main__":
    main()
