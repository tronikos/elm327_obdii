"""Tests for :mod:`elm327_obdii.forms`.

Covers the config-flow form helpers including standard PID pickers,
the structured ``fmt`` editor, and the shorthand string parser.
"""

import pytest

from elm327_obdii import (
    CustomPid,
    all_known_standard_pid_names,
    empty_form_defaults,
    fmt_to_string,
    form_input_to_fmt,
    form_input_to_fmt_from_hybrid,
    parse_formula_string,
    pid_to_form_defaults,
    standard_pid_options,
    user_input_to_form_defaults,
)
from elm327_obdii._core.standard_pids import (
    get_standard_command,
    has_standard_resolver,
    is_supported_pids_bitmap,
)


class TestStandardPidHelpers:
    """Standard Mode 01 PID listing and multiselect formatting."""

    def test_all_known_standard_pid_names_excludes_unresolved_and_bitmaps(self) -> None:
        """Every returned name is sorted, non-bitmap, and backed by a resolver."""
        names = all_known_standard_pid_names()
        assert names == sorted(names)
        assert "ENGINE_SPEED" in names
        assert "FUEL_LEVEL" in names
        assert "STATUS_DTC" not in names  # resolver=MISSING
        assert "SUPPORTED_PIDS_A" not in names
        for name in names:
            assert not is_supported_pids_bitmap(name)
            cmd = get_standard_command(name)
            assert cmd is not None
            assert has_standard_resolver(cmd)

    def test_standard_pid_options_formats_hex_mode_and_pid(self) -> None:
        """Labels show 2-digit uppercase hex mode and PID, sorted by name."""
        opts = standard_pid_options(["FUEL_LEVEL", "ENGINE_SPEED", "NONEXISTENT"])
        assert opts == [
            {"value": "ENGINE_SPEED", "label": "ENGINE_SPEED (01 0C)"},
            {"value": "FUEL_LEVEL", "label": "FUEL_LEVEL (01 2F)"},
        ]


class TestParseFormulaString:
    """Shorthand string -> fmt dict parser."""

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            ("B(0)", {"bix": 0, "len": 8}),
            ("b(4)", {"bix": 32, "len": 8}),
            ("B(4)/2.55", {"bix": 32, "len": 8, "div": 2.55}),
            ("B(4)*1.8", {"bix": 32, "len": 8, "mul": 1.8}),
            ("B(0)*1", {"bix": 0, "len": 8}),
            ("B(0)/1", {"bix": 0, "len": 8}),
            ("S(3)", {"bix": 24, "len": 8, "sign": True}),
            ("s(0, 1)", {"bix": 0, "len": 16, "sign": True}),
            ("B(4, 5)", {"bix": 32, "len": 16}),
            ("B(4, 5)/4", {"bix": 32, "len": 16, "div": 4.0}),
            ("BIT(2, 0)", {"bix": 16, "len": 1}),
            ("bit(2, 3)", {"bix": 19, "len": 1}),
            ("BIT(2, 3)*10", {"bix": 19, "len": 1, "mul": 10.0}),
        ],
        ids=[
            "single-byte",
            "lowercase-offset",
            "divide",
            "multiply",
            "identity-mul",
            "identity-div",
            "signed",
            "lowercase-signed-two-byte",
            "two-byte",
            "two-byte-divide",
            "bit",
            "lowercase-bit-offset",
            "bit-scaled",
        ],
    )
    def test_valid_patterns(self, source: str, expected: dict) -> None:
        """Valid shorthand patterns parse to the expected fmt dict."""
        assert parse_formula_string(source) == expected

    def test_empty_returns_none(self) -> None:
        """An empty string returns None."""
        assert parse_formula_string("") is None

    def test_complex_returns_none(self) -> None:
        """Multi-field formulas return None (no string fallback)."""
        assert parse_formula_string("B(0) + B(1)") is None
        assert parse_formula_string("B(0) ** 2") is None
        assert parse_formula_string("(B(0)-40)*1.8+32") is None

    def test_invalid_range_or_zero_div_returns_none(self) -> None:
        """Reversed range, >64 bits, zero division, bad float, or bit > 7 returns None."""
        assert parse_formula_string("B(5, 4)") is None
        assert parse_formula_string("B(0, 8)") is None
        assert parse_formula_string("B(0)/0") is None
        assert parse_formula_string("B(0)/1.2.3") is None
        assert parse_formula_string("BIT(2, 8)") is None
        assert parse_formula_string("BIT(2, 0)/0") is None

    def test_whitespace_normalized(self) -> None:
        """Whitespace is stripped before matching."""
        assert parse_formula_string("  B(4) / 2.55  ") == {
            "bix": 32,
            "len": 8,
            "div": 2.55,
        }


class TestFormInputToFmt:
    """Config-flow form input -> fmt dict."""

    def test_minimal(self) -> None:
        """Minimal form input produces a minimal fmt."""
        assert form_input_to_fmt({"bix": 0, "len": 8}) == {"bix": 0, "len": 8}

    def test_blank_bix_and_len_use_defaults(self) -> None:
        """Empty strings for bix/len default cleanly."""
        assert form_input_to_fmt({"bix": "", "len": ""}) == {"bix": 0, "len": 8}

    def test_float_whole_numbers_accepted(self) -> None:
        """Whole-number floats from HA NumberSelector are accepted."""
        assert form_input_to_fmt({"bix": 32.0, "len": "16.0"}) == {"bix": 32, "len": 16}

    def test_fractional_or_bool_bix_raises(self) -> None:
        """Fractional floats and booleans raise ValueError."""
        with pytest.raises(ValueError, match="bix"):
            form_input_to_fmt({"bix": 32.5, "len": 8})
        with pytest.raises(ValueError, match="bix"):
            form_input_to_fmt({"bix": True, "len": 8})
        with pytest.raises(ValueError, match="len"):
            form_input_to_fmt({"bix": 0, "len": "abc"})

    def test_with_scaling_and_null_sentinels(self) -> None:
        """Scaling and nullmin/nullmax fields are included when provided."""
        fmt = form_input_to_fmt(
            {
                "bix": 0,
                "len": 16,
                "mul": 1.8,
                "div": 4,
                "add": -40,
                "nullmin": -50,
                "nullmax": 205,
            }
        )
        assert fmt == {
            "bix": 0,
            "len": 16,
            "mul": 1.8,
            "div": 4.0,
            "add": -40.0,
            "nullmin": -50.0,
            "nullmax": 205.0,
        }

    def test_default_scaling_omitted(self) -> None:
        """Default mul=1, div=1, add=0 are omitted."""
        assert form_input_to_fmt(
            {"bix": 0, "len": 8, "mul": 1, "div": 1, "add": 0}
        ) == {
            "bix": 0,
            "len": 8,
        }

    def test_sign_and_blsb(self) -> None:
        """Sign and blsb are included when True."""
        assert form_input_to_fmt({"bix": 0, "len": 16, "sign": True, "blsb": True}) == {
            "bix": 0,
            "len": 16,
            "sign": True,
            "blsb": True,
        }

    def test_min_max_and_invalid_bounds(self) -> None:
        """min/max are included; min > max raises ValueError."""
        assert form_input_to_fmt({"bix": 0, "len": 8, "min": -200, "max": 200}) == {
            "bix": 0,
            "len": 8,
            "min": -200.0,
            "max": 200.0,
        }
        with pytest.raises(ValueError, match="min"):
            form_input_to_fmt({"bix": 0, "len": 8, "min": 100, "max": 50})

    def test_map_text_parsed_and_malformed_rejected(self) -> None:
        """Valid map_text parses; malformed lines raise ValueError."""
        fmt = form_input_to_fmt({"bix": 0, "len": 1, "map_text": "0=Off\n1=On"})
        assert fmt["map"] == {"0": "Off", "1": "On"}

        with pytest.raises(ValueError, match="missing '='"):
            form_input_to_fmt({"bix": 0, "len": 1, "map_text": "not_a_pair"})
        with pytest.raises(ValueError, match="Invalid map key"):
            form_input_to_fmt({"bix": 0, "len": 1, "map_text": "--5=Bad"})
        with pytest.raises(ValueError, match="Invalid map key"):
            form_input_to_fmt({"bix": 0, "len": 1, "map_text": "²=Unicode"})

    def test_invalid_bix_len_div_raise(self) -> None:
        """Negative bix, zero len, or zero div raises ValueError."""
        with pytest.raises(ValueError, match="bix"):
            form_input_to_fmt({"bix": -1, "len": 8})
        with pytest.raises(ValueError, match="len"):
            form_input_to_fmt({"bix": 0, "len": 0})
        with pytest.raises(ValueError, match="div"):
            form_input_to_fmt({"bix": 0, "len": 8, "div": 0})


class TestFormDefaults:
    """Form default helpers."""

    def test_empty_form_defaults(self) -> None:
        """empty_form_defaults returns all expected keys including nullmin/nullmax."""
        defaults = empty_form_defaults()
        assert defaults["bix"] == 0
        assert defaults["len"] == 8
        assert defaults["mul"] == 1
        assert defaults["div"] == 1
        assert defaults["nullmin"] is None
        assert defaults["nullmax"] is None

    def test_pid_to_form_defaults(self) -> None:
        """pid_to_form_defaults extracts fmt fields including nullmin/nullmax and map."""
        pid = CustomPid(
            id="test",
            name="Test",
            mode="22",
            query="028C",
            fmt={
                "bix": 32,
                "len": 16,
                "mul": None,
                "div": 4,
                "sign": True,
                "nullmin": -50,
                "nullmax": 205,
                "map": {"1": "On", "0": "Off", "bad": "Fallback"},
            },
            min_value=-40.0,
            max_value=215.0,
        )
        defaults = pid_to_form_defaults(pid)
        assert defaults["bix"] == 32
        assert defaults["len"] == 16
        assert defaults["mul"] == 1
        assert defaults["div"] == 4
        assert defaults["sign"] is True
        assert defaults["nullmin"] == -50
        assert defaults["nullmax"] == 205
        assert defaults["map_text"] == "0=Off\n1=On\nbad=Fallback"
        assert defaults["min_value"] == -40.0
        assert defaults["max_value"] == 215.0

    def test_user_input_to_form_defaults_handles_floats_and_garbage(self) -> None:
        """user_input_to_form_defaults normalizes types without crashing on bad input."""
        defaults = user_input_to_form_defaults(
            {
                "bix": "32.0",
                "len": "not-a-number",
                "mul": "1.8",
                "nullmin": "-50",
                "expected_bytes": "bad",
            }
        )
        assert defaults["bix"] == 32
        assert defaults["len"] == 8  # fallback default on unparsable string
        assert defaults["mul"] == 1.8
        assert defaults["nullmin"] == -50.0
        assert defaults["expected_bytes"] == 0


class TestFmtToString:
    """fmt -> formula string rendering for display."""

    @pytest.mark.parametrize(
        ("fmt", "expected"),
        [
            ({"bix": 0, "len": 8}, "B(0)"),
            ({"bix": 32, "len": 8}, "B(4)"),
            ({"bix": 32, "len": 8, "div": 2.55}, "B(4)/2.55"),
            ({"bix": 0, "len": 8, "mul": 1.8}, "B(0)*1.8"),
            ({"bix": 0, "len": 8, "mul": None, "div": None, "add": None}, "B(0)"),
            ({"bix": 24, "len": 8, "sign": True}, "S(3)"),
            ({"bix": 0, "len": 16}, "B(0, 1)"),
            ({"bix": 0, "len": 16, "div": 4}, "B(0, 1)/4"),
            ({"bix": 32, "len": 16, "sign": True}, "S(4, 5)"),
        ],
        ids=[
            "single-byte",
            "offset-byte",
            "divide",
            "multiply",
            "none-scaling",
            "signed",
            "two-byte",
            "two-byte-divide",
            "signed-two-byte",
        ],
    )
    def test_expressible(self, fmt: dict, expected: str) -> None:
        """Expressible fmts render back to the shorthand string."""
        assert fmt_to_string(fmt) == expected

    @pytest.mark.parametrize(
        "fmt",
        [
            {"bix": 3, "len": 5},
            {"bix": 11, "len": 13},
            {"bix": 0, "len": 8, "map": {"0": "Off"}},
            {"bix": 0, "len": 16, "blsb": True},
            {"bix": 0, "len": 8, "mul": 1.8, "add": -40},
            {"bix": 0, "len": 8, "mul": -2},
            {"bix": 0, "len": 8, "div": -4},
            {"bix": 0, "len": 8, "nullmin": 10},
        ],
        ids=[
            "sub-byte",
            "cross-byte",
            "enum",
            "blsb",
            "complex-scaling",
            "negative-mul",
            "negative-div",
            "nullmin",
        ],
    )
    def test_not_expressible(self, fmt: dict) -> None:
        """Non-string-expressible fmts return empty string."""
        assert fmt_to_string(fmt) == ""

    def test_empty_fmt(self) -> None:
        """An empty fmt renders to an empty string."""
        assert fmt_to_string({}) == ""


class TestFormInputToFmtFromHybrid:
    """The hybrid form: string field + structured fields."""

    def test_string_takes_priority(self) -> None:
        """When formula string parses, it's used (structured ignored)."""
        fmt = form_input_to_fmt_from_hybrid(
            {"formula": "B(4)/2.55", "bix": 0, "len": 8}
        )
        assert fmt == {"bix": 32, "len": 8, "div": 2.55}

    def test_structured_fallback(self) -> None:
        """When formula string is empty, structured fields are used."""
        fmt = form_input_to_fmt_from_hybrid(
            {"formula": "", "bix": 32, "len": 16, "div": 4}
        )
        assert fmt == {"bix": 32, "len": 16, "div": 4.0}

    def test_unparseable_string_returns_none(self) -> None:
        """When formula string is non-empty and invalid, None is returned."""
        assert (
            form_input_to_fmt_from_hybrid(
                {"formula": "B(0) + B(1)", "bix": 0, "len": 8}
            )
            is None
        )

    def test_existing_fmt_structured_edits_and_null_sentinels_preserved(self) -> None:
        """Unchanged formula defers to structured edits and preserves nullmin/nullmax."""
        existing = {
            "bix": 32,
            "len": 8,
            "div": 2.55,
            "nullmin": -50,
            "nullmax": 205,
        }
        # nullmin/nullmax omitted from user_input (as in current HA UI) -> preserved!
        fmt = form_input_to_fmt_from_hybrid(
            {"formula": "", "bix": 16, "len": 8, "div": 4},
            existing_fmt=existing,
        )
        assert fmt == {
            "bix": 16,
            "len": 8,
            "div": 4.0,
            "nullmin": -50,
            "nullmax": 205,
        }

    def test_existing_fmt_negative_mul_round_trip(self) -> None:
        """A PID with negative mul renders empty formula and stays editable."""
        existing = {"bix": 0, "len": 8, "mul": -2}
        assert fmt_to_string(existing) == ""
        fmt = form_input_to_fmt_from_hybrid(
            {"formula": "", "bix": 0, "len": 8, "mul": -2, "add": 10},
            existing_fmt=existing,
        )
        assert fmt == {"bix": 0, "len": 8, "mul": -2.0, "add": 10.0}

    def test_string_with_extras_merged(self) -> None:
        """add, blsb, min, max, nullmin, nullmax, map_text merge into parsed fmt."""
        fmt = form_input_to_fmt_from_hybrid(
            {
                "formula": "B(4)/2.55",
                "add": -40,
                "blsb": True,
                "min": 0,
                "max": 100,
                "nullmin": -10,
                "nullmax": 110,
                "map_text": "0=Off\n1=On",
            }
        )
        assert fmt == {
            "bix": 32,
            "len": 8,
            "div": 2.55,
            "add": -40.0,
            "blsb": True,
            "min": 0.0,
            "max": 100.0,
            "nullmin": -10.0,
            "nullmax": 110.0,
            "map": {"0": "Off", "1": "On"},
        }

    def test_string_with_invalid_map_or_min_gt_max_returns_none(self) -> None:
        """Malformed map_text or min > max with shorthand formula returns None."""
        assert (
            form_input_to_fmt_from_hybrid({"formula": "B(0)", "map_text": "bad"})
            is None
        )
        assert (
            form_input_to_fmt_from_hybrid({"formula": "B(0)", "min": 50, "max": 10})
            is None
        )

    def test_both_empty_returns_default_fmt(self) -> None:
        """Empty formula and omitted structured fields default to bix=0, len=8."""
        assert form_input_to_fmt_from_hybrid({"formula": ""}) == {"bix": 0, "len": 8}

    def test_invalid_structured_returns_none(self) -> None:
        """Invalid structured input returns None."""
        assert (
            form_input_to_fmt_from_hybrid({"formula": "", "bix": -1, "len": 8}) is None
        )
