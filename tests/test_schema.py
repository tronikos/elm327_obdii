"""Tests for :mod:`elm327_obdii._core.schema` and top-level public exports."""

import pytest

import elm327_obdii
from elm327_obdii import CustomPid, ProfileConfig


class TestCustomPidSchema:
    """Serialization, deserialization, forward-compat, and defensive copying."""

    def test_round_trip_to_dict_and_from_dict(self) -> None:
        """CustomPid survives to_dict -> from_dict unchanged."""
        pid = CustomPid(
            id="egolf-soc",
            name="HV Battery SOC",
            mode="22",
            query="028C",
            fmt={"bix": 0, "len": 8, "div": 2.55, "map": {"0": "Empty"}},
            can_header="7E5",
            can_filter="7ED",
            init_extra="ATST64",
            unit="%",
            device_class="battery",
            state_class="measurement",
            min_value=0.0,
            max_value=100.0,
            model_years=[2019, 2020],
            expected_bytes=1,
            source="import:obdb:Volkswagen:e-Golf",
        )
        as_dict = pid.to_dict()
        restored = CustomPid.from_dict(as_dict)
        assert restored == pid

    def test_from_dict_ignores_unknown_keys_and_defensively_copies(self) -> None:
        """Unknown keys are ignored; mutating source dict does not mutate CustomPid."""
        raw = {
            "id": "p1",
            "name": "Test",
            "mode": "22",
            "query": "028C",
            "fmt": {"bix": 0, "len": 8, "map": {"0": "Off"}},
            "model_years": [2020],
            "future_field": "ignored",
        }
        pid = CustomPid.from_dict(raw)
        raw["fmt"]["bix"] = 99
        raw["fmt"]["map"]["0"] = "Mutated"
        raw["model_years"].append(2025)

        assert pid.fmt == {"bix": 0, "len": 8, "map": {"0": "Off"}}
        assert pid.model_years == [2020]

    def test_from_dict_rejects_non_dict(self) -> None:
        """Non-dict input raises TypeError."""
        with pytest.raises(TypeError, match="dict"):
            CustomPid.from_dict("bad")  # type: ignore[arg-type]


class TestProfileConfigSchema:
    """ProfileConfig serialization and null-list resilience."""

    def test_round_trip(self) -> None:
        """ProfileConfig round-trips standard and custom PIDs."""
        cfg = ProfileConfig(
            standard_pids=["FUEL_LEVEL", "ENGINE_SPEED"],
            custom_pids=[
                CustomPid(
                    id="c1",
                    name="SOC",
                    mode="22",
                    query="028C",
                    fmt={"bix": 0, "len": 8},
                )
            ],
        )
        assert ProfileConfig.from_dict(cfg.to_dict()) == cfg

    def test_from_dict_handles_missing_or_null_lists(self) -> None:
        """Missing or null standard_pids/custom_pids deserialize to empty lists."""
        assert ProfileConfig.from_dict({}) == ProfileConfig()
        assert (
            ProfileConfig.from_dict({"standard_pids": None, "custom_pids": None})
            == ProfileConfig()
        )

    def test_from_dict_rejects_non_dict(self) -> None:
        """Non-dict input raises TypeError."""
        with pytest.raises(TypeError, match="dict"):
            ProfileConfig.from_dict([])  # type: ignore[arg-type]


class TestPublicExports:
    """Verify top-level __all__ completeness."""

    def test_all_exports_resolvable_and_include_form_helpers(self) -> None:
        """Every symbol in __all__ exists, including newly exported form helpers."""
        for name in elm327_obdii.__all__:
            assert hasattr(elm327_obdii, name), f"Missing export {name}"
        for expected in (
            "fmt_to_string",
            "form_input_to_fmt",
            "form_input_to_fmt_from_hybrid",
            "parse_formula_string",
            "obdb_repo_name",
        ):
            assert expected in elm327_obdii.__all__
