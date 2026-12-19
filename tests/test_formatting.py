"""Tests for :mod:`elm327_obdii.formatting`."""

from elm327_obdii import format_sensor_value


class TestFormatSensorValue:
    """Formatting standard-PID resolver values for HA state display."""

    def test_none_and_empty_containers_return_none(self) -> None:
        """None, empty list, and empty tuple return None."""
        assert format_sensor_value(None) is None
        assert format_sensor_value([]) is None
        assert format_sensor_value(()) is None

    def test_scalar_numbers_and_strings_preserved(self) -> None:
        """Finite int, float, and str pass through verbatim."""
        assert format_sensor_value(0) == 0
        assert format_sensor_value(1500) == 1500
        assert format_sensor_value(14.25) == 14.25
        assert format_sensor_value("P0123") == "P0123"

    def test_non_finite_floats_return_none(self) -> None:
        """NaN and infinity return None instead of leaking invalid HA states."""
        assert format_sensor_value(float("nan")) is None
        assert format_sensor_value(float("inf")) is None
        assert format_sensor_value(float("-inf")) is None

    def test_bool_stringified_not_int(self) -> None:
        """Booleans are stringified rather than returned as int subclasses."""
        res_true = format_sensor_value(True)
        res_false = format_sensor_value(False)
        assert res_true == "True"
        assert isinstance(res_true, str)
        assert res_false == "False"
        assert isinstance(res_false, str)

    def test_enumerated_pids_renders_descriptions_with_fallback(self) -> None:
        """EnumeratedPIDS [(byte, desc), ...] renders human-readable labels."""
        assert format_sensor_value([(1, "Gasoline")]) == "Gasoline"
        assert format_sensor_value([(6, "EOBD (Europe)")]) == "EOBD (Europe)"
        assert (
            format_sensor_value(
                [
                    (2, "Closed loop"),
                    (0, "The motor is off"),
                ]
            )
            == "Closed loop, The motor is off"
        )
        # Unmapped byte where description is None falls back to raw byte string
        assert format_sensor_value([(99, None)]) == "99"
        assert (
            format_sensor_value([(2, "Closed loop"), (99, None)]) == "Closed loop, 99"
        )

    def test_single_element_tuples_and_plain_lists(self) -> None:
        """1-tuples and plain lists join with commas."""
        assert format_sensor_value([("A",), ("B",)]) == "A, B"
        assert format_sensor_value([0.45, 2.3]) == "0.45, 2.3"
        assert format_sensor_value((1, 2, 3)) == "1, 2, 3"

    def test_arbitrary_object_falls_back_to_str(self) -> None:
        """Unsupported objects stringify cleanly."""

        class _Custom:
            def __str__(self) -> str:
                return "custom-value"

        assert format_sensor_value(_Custom()) == "custom-value"
