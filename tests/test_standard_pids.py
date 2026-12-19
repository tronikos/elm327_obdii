"""Tests for :mod:`elm327_obdii._core.standard_pids`.

Covers the heuristic entity-metadata mappers (icon, device_class,
state_class), unit normalization, the supported-PID bitmap scan,
and RECOMMENDED_DEFAULTS validation against the live obdii registry.
"""

from unittest.mock import MagicMock

from obdii import commands
from obdii.errors import MissingDataError, ProtocolConnectionError
import pytest

from elm327_obdii import RECOMMENDED_DEFAULTS
from elm327_obdii._core.standard_pids import (
    get_list_of_units,
    get_standard_command,
    has_standard_resolver,
    is_supported_pids_bitmap,
    propose_device_class,
    propose_icon,
    propose_state_class,
    scan_supported_pids,
)

# Valid Home Assistant SensorDeviceClass -> accepted native units.
_HA_VALID_DEVICE_CLASS_UNITS: dict[str, set[str]] = {
    "temperature": {"°C", "°F", "K"},
    "voltage": {"V", "mV"},
    "pressure": {"Pa", "hPa", "kPa", "bar", "psi"},
    "speed": {"km/h", "mph", "m/s"},
    "battery": {"%"},
    "volume": {"L", "mL", "gal"},
    "duration": {"s", "min", "h", "ms"},
    "distance": {"km", "mi", "m"},
}


class TestRecommendedDefaults:
    """RECOMMENDED_DEFAULTS must reference real obdii commands."""

    def test_all_defaults_exist_in_registry(self) -> None:
        """Every name in RECOMMENDED_DEFAULTS is a real Mode 01 command."""
        for name in RECOMMENDED_DEFAULTS:
            cmd = get_standard_command(name)
            assert cmd is not None, f"{name} not in obdii registry"
            assert has_standard_resolver(cmd)

    def test_defaults_are_non_empty(self) -> None:
        """The defaults list is populated."""
        assert len(RECOMMENDED_DEFAULTS) >= 1

    def test_defaults_are_unique(self) -> None:
        """No duplicate entries."""
        assert len(RECOMMENDED_DEFAULTS) == len(set(RECOMMENDED_DEFAULTS))

    def test_defaults_include_fuel_level(self) -> None:
        """FUEL_LEVEL is the most useful PID for a parked car."""
        assert "FUEL_LEVEL" in RECOMMENDED_DEFAULTS

    def test_defaults_exclude_transient_engine_pids(self) -> None:
        """PIDs that read 0 when parked (rpm, speed, load) are not defaulted."""
        assert "ENGINE_SPEED" not in RECOMMENDED_DEFAULTS
        assert "VEHICLE_SPEED" not in RECOMMENDED_DEFAULTS
        assert "ENGINE_LOAD" not in RECOMMENDED_DEFAULTS
        assert "MAF_RATE" not in RECOMMENDED_DEFAULTS
        assert "ENGINE_RUN_TIME" not in RECOMMENDED_DEFAULTS


class TestGetStandardCommand:
    """Lookup of standard commands by canonical name."""

    def test_known_name(self) -> None:
        """A known name returns the command."""
        cmd = get_standard_command("ENGINE_SPEED")
        assert cmd is not None
        assert cmd.name == "ENGINE_SPEED"

    def test_unknown_name_returns_none(self) -> None:
        """An unknown name returns None, not an exception."""
        assert get_standard_command("NONEXISTENT_PID") is None


class TestIsSupportedPidsBitmap:
    """Bitmap PID detection (metadata, not user-trackable)."""

    @pytest.mark.parametrize(
        "name",
        [
            "SUPPORTED_PIDS_A",
            "SUPPORTED_PIDS_B",
            "SUPPORTED_PIDS_C",
            "SUPPORTED_PIDS_D",
            "SUPPORTED_PIDS_E",
            "SUPPORTED_PIDS_F",
            "SUPPORTED_PIDS_G",
        ],
    )
    def test_bitmap_names(self, name: str) -> None:
        """All SUPPORTED_PIDS_* names are recognized as bitmaps."""
        assert is_supported_pids_bitmap(name) is True

    def test_non_bitmap_name(self) -> None:
        """A regular PID name is not a bitmap."""
        assert is_supported_pids_bitmap("ENGINE_SPEED") is False


class TestProposeDeviceClass:
    """Heuristic device-class mapping validated against HA constraints."""

    def test_temperature_pid(self) -> None:
        """Temperature PIDs with °C unit map to 'temperature'."""
        cmd = get_standard_command("ENGINE_COOLANT_TEMP")
        assert cmd is not None
        assert propose_device_class(cmd) == "temperature"

    def test_voltage_pid(self) -> None:
        """Voltage PIDs with V unit map to 'voltage'."""
        cmd = get_standard_command("VEHICLE_VOLTAGE")
        assert cmd is not None
        assert propose_device_class(cmd) == "voltage"

    def test_speed_pid(self) -> None:
        """Speed PIDs map to 'speed', but ENGINE_SPEED (rpm) does not."""
        cmd = get_standard_command("VEHICLE_SPEED")
        assert cmd is not None
        assert propose_device_class(cmd) == "speed"
        rpm_cmd = get_standard_command("ENGINE_SPEED")
        assert rpm_cmd is not None
        assert propose_device_class(rpm_cmd) is None

    def test_pressure_pid(self) -> None:
        """Pressure PIDs with kPa unit map to 'pressure'."""
        cmd = get_standard_command("FUEL_PRESSURE")
        assert cmd is not None
        assert propose_device_class(cmd) == "pressure"

    def test_fuel_level_does_not_map_to_battery(self) -> None:
        """FUEL_LEVEL has no device_class and uses mdi:gas-station icon."""
        cmd = get_standard_command("FUEL_LEVEL")
        assert cmd is not None
        assert propose_device_class(cmd) is None
        assert propose_icon(cmd) == "mdi:gas-station"

    def test_hybrid_battery_remaining_maps_to_battery(self) -> None:
        """HYBRID_BATTERY_REMAINING (%) maps to 'battery'."""
        cmd = get_standard_command("HYBRID_BATTERY_REMAINING")
        assert cmd is not None
        assert propose_device_class(cmd) == "battery"

    def test_percentage_pid_not_power_factor(self) -> None:
        """Percentage PIDs (ENGINE_LOAD) do NOT map to power_factor."""
        cmd = get_standard_command("ENGINE_LOAD")
        assert cmd is not None
        assert propose_device_class(cmd) is None

    def test_duration_pids(self) -> None:
        """Duration PIDs with s or min units map to 'duration'."""
        for name in ("ENGINE_RUN_TIME", "MIL_RUN_TIME", "CLEARED_DTC_SINCE"):
            cmd = get_standard_command(name)
            assert cmd is not None
            assert propose_device_class(cmd) == "duration"

    def test_distance_pids(self) -> None:
        """Distance PIDs with km unit map to 'distance'."""
        for name in ("ODOMETER", "MIL_DISTANCE", "CLEARED_DTC_DISTANCE"):
            cmd = get_standard_command(name)
            assert cmd is not None
            assert propose_device_class(cmd) == "distance"

    def test_multiformula_and_unitless_pids_never_get_device_class(self) -> None:
        """MultiFormula, EnumeratedPIDS, and unitless commands return None."""
        for name in (
            "OXYGEN_SENSOR_1",
            "OXYGEN_SENSOR_1_LAMBDA_VOLTAGE",
            "MAX_FUEL_AIR_RATIO_O2_VOLT_CURR_PRESSURE",
            "SHORT_OXYGEN_TRIM_BANK_1",
            "HYBRID_BATTERY_VOLTAGE",
            "TURBO_SPEED",
            "EGR_TEMP",
            "FUEL_TYPE",
        ):
            cmd = get_standard_command(name)
            assert cmd is not None
            assert propose_device_class(cmd) is None, name

    def test_every_mode01_emitted_device_class_unit_pair_is_ha_valid(self) -> None:
        """Every Mode 01 command emits an HA-valid (device_class, unit) pair."""
        for cmd in commands[1]:
            if cmd.name == "Unnamed" or is_supported_pids_bitmap(cmd.name):
                continue
            dc = propose_device_class(cmd)
            units = get_list_of_units(cmd)
            if dc is not None:
                assert units, f"{cmd.name} emitted dc={dc} with no units"
                assert units[0] in _HA_VALID_DEVICE_CLASS_UNITS[dc], (
                    f"{cmd.name}: unit {units[0]!r} invalid for device_class={dc!r}"
                )


class TestProposeStateClass:
    """Heuristic state-class mapping."""

    def test_engine_speed_is_measurement(self) -> None:
        """ENGINE_SPEED is an instantaneous measurement."""
        cmd = get_standard_command("ENGINE_SPEED")
        assert cmd is not None
        assert propose_state_class(cmd) == "measurement"

    @pytest.mark.parametrize(
        "name",
        [
            "ENGINE_RUN_TIME",
            "ENGINE_RUN_TIME_ALT",
            "ODOMETER",
            "MIL_DISTANCE",
            "MIL_RUN_TIME",
            "CLEARED_DTC_DISTANCE",
            "CLEARED_DTC_WARM_UPS",
            "CLEARED_DTC_SINCE",
        ],
    )
    def test_monotonic_counters_are_total_increasing(self, name: str) -> None:
        """Odometer, runtime, and cleared-DTC counters are total_increasing."""
        cmd = get_standard_command(name)
        assert cmd is not None
        assert propose_state_class(cmd) == "total_increasing"

    @pytest.mark.parametrize(
        "name",
        [
            "STATUS_DTC",
            "FREEZE_DTC",
            "FUEL_STATUS",
            "FUEL_TYPE",
            "OBD_STANDARDS",
            "OXYGEN_SENSOR_1",
            "OXYGEN_SENSOR_1_LAMBDA_VOLTAGE",
            "ENGINE_TORQUE_DATA",
        ],
    )
    def test_non_numeric_or_multi_value_returns_none(self, name: str) -> None:
        """Status, enum, unresolved, and MultiFormula PIDs return None state_class."""
        cmd = get_standard_command(name)
        assert cmd is not None
        assert propose_state_class(cmd) is None


class TestProposeIcon:
    """Heuristic icon mapping."""

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("ENGINE_COOLANT_TEMP", "mdi:thermometer"),
            ("VEHICLE_SPEED", "mdi:speedometer"),
            ("ENGINE_SPEED", "mdi:engine"),
            ("VEHICLE_VOLTAGE", "mdi:flash"),
            ("FUEL_LEVEL", "mdi:gas-station"),
            ("ENGINE_LOAD", "mdi:gauge"),
            ("INTAKE_PRESSURE", "mdi:gauge"),
            ("ENGINE_RUN_TIME", "mdi:timer"),
            ("ODOMETER", "mdi:map-marker-distance"),
            ("IGNITION_TIMING_ADVANCE", "mdi:angle-acute"),
        ],
    )
    def test_icons(self, name: str, expected: str) -> None:
        """Heuristic icon mapping matches expected mdi icons."""
        cmd = get_standard_command(name)
        assert cmd is not None
        assert propose_icon(cmd) == expected

    def test_unmatched_returns_none(self) -> None:
        """Unmatched command returns None."""
        cmd = MagicMock()
        cmd.name = "UNKNOWN_METRIC"
        cmd.units = None
        assert propose_icon(cmd) is None


class TestGetListOfUnits:
    """Normalize command.units to a list."""

    def test_string_unit(self) -> None:
        """A string unit becomes a single-element list."""
        cmd = get_standard_command("ENGINE_SPEED")
        assert cmd is not None
        assert get_list_of_units(cmd) == ["rpm"]

    def test_multiformula_returns_empty_units(self) -> None:
        """MultiFormula commands return [] so HA does not expect numeric state."""
        for name in ("OXYGEN_SENSOR_1", "SHORT_OXYGEN_TRIM_BANK_1"):
            cmd = get_standard_command(name)
            assert cmd is not None
            assert get_list_of_units(cmd) == []

    def test_list_and_none_units(self) -> None:
        """List units are copied; None returns []."""
        cmd_list = MagicMock(units=["kPa", "bar"])
        assert get_list_of_units(cmd_list) == ["kPa", "bar"]
        cmd_none = MagicMock(units=None)
        assert get_list_of_units(cmd_none) == []


class TestScanSupportedPids:
    """The Mode 01 PID bitmap scan."""

    def test_scan_returns_supported_names_and_filters_unresolved(self) -> None:
        """A scan filters out bitmaps and resolver=MISSING PIDs (like STATUS_DTC)."""

        def fake_query(cmd):
            resp = MagicMock()
            resp.value = None
            if cmd.name == "SUPPORTED_PIDS_A":
                # 0x01=STATUS_DTC (no resolver), 0x0C=ENGINE_SPEED, 0x0D=VEHICLE_SPEED
                resp.value = [0x01, 0x0C, 0x0D]
            return resp

        conn = MagicMock()
        conn.query = fake_query
        result = scan_supported_pids(conn)
        assert result == ["ENGINE_SPEED", "VEHICLE_SPEED"]
        assert "STATUS_DTC" not in result

    def test_scan_stops_on_empty_response(self) -> None:
        """An empty value stops the bitmap chain."""
        conn = MagicMock()
        conn.query.return_value = MagicMock(value=None)
        assert scan_supported_pids(conn) == []

    def test_scan_handles_response_base_error_cleanly(self) -> None:
        """NO DATA / UNABLE TO CONNECT returns partial/empty list instead of raising."""
        conn = MagicMock()
        conn.query.side_effect = MissingDataError(b"NO DATA\r>")
        assert scan_supported_pids(conn) == []

        # Partial scan: block A succeeds with next-block bit, block B fails
        def partial_query(cmd):
            if cmd.name == "SUPPORTED_PIDS_A":
                return MagicMock(value=[0x0C, 0x20])
            raise ProtocolConnectionError(b"UNABLE TO CONNECT\r>")

        conn.query.side_effect = partial_query
        assert scan_supported_pids(conn) == ["ENGINE_SPEED"]

    def test_scan_stops_on_no_next_block(self) -> None:
        """If the next-block bit is clear, the scan stops without querying block B."""
        queried: list[str] = []

        def fake_query(cmd):
            queried.append(cmd.name)
            return MagicMock(value=[0x0C])

        conn = MagicMock()
        conn.query = fake_query
        assert scan_supported_pids(conn) == ["ENGINE_SPEED"]
        assert queried == ["SUPPORTED_PIDS_A"]

    def test_scan_deduplicates(self) -> None:
        """Duplicate PIDs across bitmap blocks are deduplicated."""

        def fake_query(cmd):
            resp = MagicMock()
            if cmd.name == "SUPPORTED_PIDS_A":
                resp.value = [0x0C, 0x20]
            elif cmd.name == "SUPPORTED_PIDS_B":
                resp.value = [0x0C]
            else:
                resp.value = None
            return resp

        conn = MagicMock()
        conn.query = fake_query
        assert scan_supported_pids(conn) == ["ENGINE_SPEED"]
