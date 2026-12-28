"""Guard tests ensuring FundingPips 50K risk profiles respect SSOT ceilings."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from engine.shared.cost_model import load_risk_profile

REPO_ROOT = Path(__file__).resolve().parent.parent
EXNESS_SSOT_YAML = REPO_ROOT / "config" / "cost_models.yaml"
FUNDINGPIPS_YAML = REPO_ROOT / "config" / "cost_models_fundingpips_50k.yaml"


def _load_yaml(path: Path) -> dict[str, Any]:
    doc: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return cast(dict[str, Any], doc)


def _read_watchdog_max_risk_pct() -> float:
    exness_doc = _load_yaml(EXNESS_SSOT_YAML)
    ceilings = exness_doc["global_safety_ceilings"]
    val = float(ceilings["risk_per_trade_pct_max"])
    assert 0.0 < val <= 0.01
    return val


def test_all_fundingpips_risk_profiles_respect_ssot_watchdog_ceiling() -> None:
    watchdog_cap = _read_watchdog_max_risk_pct()
    fp_doc = _load_yaml(FUNDINGPIPS_YAML)
    profiles: dict[str, dict[str, Any]] = fp_doc["baseline4_risk_profiles"]

    assert profiles, "baseline4_risk_profiles must not be empty"
    for profile_name, raw_profile in profiles.items():
        avg_risk = float(raw_profile["avg_risk_pct"])
        max_single = float(raw_profile["max_single_sleeve_risk_pct"])
        assert avg_risk <= watchdog_cap + 1e-12, (
            f"{profile_name}.avg_risk_pct={avg_risk} exceeds {watchdog_cap}"
        )
        assert max_single <= watchdog_cap + 1e-12, (
            f"{profile_name}.max_single_sleeve_risk_pct={max_single} exceeds {watchdog_cap}"
        )

        # Verify engine loader schema compatibility (read-only) and computed allocations.
        spec = load_risk_profile(profile_name, config_path=FUNDINGPIPS_YAML)
        assert spec.name == profile_name
        assert spec.max_single_sleeve_risk_pct <= watchdog_cap + 1e-12
        for sleeve_id, alloc in spec.allocations.items():
            assert alloc <= watchdog_cap + 1e-6, (
                f"{profile_name}[{sleeve_id}] computed risk={alloc} exceeds {watchdog_cap}"
            )


def test_no_magic_override_exceeds_ssot_watchdog_ceiling() -> None:
    watchdog_cap = _read_watchdog_max_risk_pct()
    fp_doc = _load_yaml(FUNDINGPIPS_YAML)
    profiles: dict[str, dict[str, Any]] = fp_doc["baseline4_risk_profiles"]

    for profile_name, raw_profile in profiles.items():
        raw_overrides: Any = raw_profile.get("risk_per_trade_magic_overrides")
        overrides: dict[str, Any] = (
            cast(dict[str, Any], raw_overrides) if isinstance(raw_overrides, dict) else {}
        )
        for magic, override_pct in overrides.items():
            val = float(override_pct)
            assert 0.0 < val <= watchdog_cap + 1e-12, (
                f"{profile_name} magic {magic} override={val} exceeds {watchdog_cap}"
            )


def test_eval_2step_and_master_profiles_expected_caps_and_structure() -> None:
    fp_doc = _load_yaml(FUNDINGPIPS_YAML)
    inv_meta = fp_doc["is_inverse_vol_meta"]
    assert inv_meta["scheme"] == "capped_inv_vol_125"
    assert sum(float(v) for v in inv_meta["multipliers"].values()) == pytest.approx(
        4.0, abs=1e-6
    )

    p040 = load_risk_profile("eval_2step_040", config_path=FUNDINGPIPS_YAML)
    assert max(p040.allocations.values()) == pytest.approx(0.0050, abs=1e-6)
    assert p040.dd_throttle_enabled is False

    p035 = load_risk_profile("eval_2step_035", config_path=FUNDINGPIPS_YAML)
    assert max(p035.allocations.values()) == pytest.approx(0.004375, abs=1e-6)
    assert p035.dd_throttle_enabled is False

    m15 = load_risk_profile("master_015", config_path=FUNDINGPIPS_YAML)
    assert m15.avg_risk_pct == pytest.approx(0.0015)
    assert m15.max_single_sleeve_risk_pct == pytest.approx(0.0050)
    assert m15.dd_throttle_enabled is False

    m18 = load_risk_profile("master_018_throttle", config_path=FUNDINGPIPS_YAML)
    assert m18.avg_risk_pct == pytest.approx(0.0018)
    assert m18.max_single_sleeve_risk_pct == pytest.approx(0.0050)
    assert m18.dd_throttle_enabled is True
