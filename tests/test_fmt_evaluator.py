"""Tests for :mod:`elm327_obdii._core.fmt_evaluator`.

Covers the structured ``fmt`` dict evaluator: bit extraction (Motorola
numbering), Intel little-endian extraction (blsb), linear scaling,
signed interpretation, clamping, null sentinels, enumerations, and
strict validation.
"""

import pytest

from elm327_obdii import (
    FmtValidationError,
    evaluate_fmt,
    make_fmt_evaluator,
    validate_fmt,
)


class TestValidateFmt:
    """Schema validation of the fmt dict."""

    def test_minimal_valid(self) -> None:
        """A fmt with only bix and len is valid."""
        validate_fmt({"bix": 0, "len": 8})

    def test_missing_bix(self) -> None:
        """Missing bix raises."""
        with pytest.raises(FmtValidationError, match="bix"):
            validate_fmt({"len": 8})

    def test_missing_len(self) -> None:
        """Missing len raises."""
        with pytest.raises(FmtValidationError, match="len"):
            validate_fmt({"bix": 0})

    def test_negative_bix(self) -> None:
        """Negative bix raises."""
        with pytest.raises(FmtValidationError, match="non-negative"):
            validate_fmt({"bix": -1, "len": 8})

    def test_bool_bix_or_len_rejected(self) -> None:
        """Boolean bix or len is rejected."""
        with pytest.raises(FmtValidationError, match="bix"):
            validate_fmt({"bix": True, "len": 8})
        with pytest.raises(FmtValidationError, match="len"):
            validate_fmt({"bix": 0, "len": True})

    def test_zero_len(self) -> None:
        """Zero len raises."""
        with pytest.raises(FmtValidationError, match="positive"):
            validate_fmt({"bix": 0, "len": 0})

    def test_len_over_64(self) -> None:
        """Len > 64 raises."""
        with pytest.raises(FmtValidationError, match="<= 64"):
            validate_fmt({"bix": 0, "len": 65})

    def test_div_zero(self) -> None:
        """Zero div raises."""
        with pytest.raises(FmtValidationError, match="zero"):
            validate_fmt({"bix": 0, "len": 8, "div": 0})

    def test_none_optional_scaling_allowed(self) -> None:
        """Explicit None for optional numeric fields is valid."""
        validate_fmt(
            {
                "bix": 0,
                "len": 8,
                "mul": None,
                "div": None,
                "add": None,
                "min": None,
                "max": None,
            }
        )

    @pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_numeric_fields_rejected(self, bad_val: float) -> None:
        """NaN and infinity are rejected in numeric fields."""
        with pytest.raises(FmtValidationError, match="finite"):
            validate_fmt({"bix": 0, "len": 8, "mul": bad_val})
        with pytest.raises(FmtValidationError, match="finite"):
            validate_fmt({"bix": 0, "len": 8, "add": bad_val})

    def test_non_numeric_or_bool_scaling_rejected(self) -> None:
        """Strings or booleans in scaling fields are rejected."""
        with pytest.raises(FmtValidationError, match="number"):
            validate_fmt({"bix": 0, "len": 8, "mul": True})
        with pytest.raises(FmtValidationError, match="number"):
            validate_fmt({"bix": 0, "len": 8, "add": "5"})

    def test_min_greater_than_max_rejected(self) -> None:
        """Min > max raises FmtValidationError."""
        with pytest.raises(FmtValidationError, match="min"):
            validate_fmt({"bix": 0, "len": 8, "min": 100, "max": 50})

    def test_non_bool_sign_or_blsb_rejected(self) -> None:
        """Non-bool sign/blsb raises."""
        with pytest.raises(FmtValidationError, match="sign"):
            validate_fmt({"bix": 0, "len": 8, "sign": 1})
        with pytest.raises(FmtValidationError, match="blsb"):
            validate_fmt({"bix": 0, "len": 8, "blsb": "true"})

    def test_not_a_dict(self) -> None:
        """Non-dict raises."""
        with pytest.raises(FmtValidationError, match="dict"):
            validate_fmt("not a dict")  # type: ignore[arg-type]

    def test_map_must_be_dict(self) -> None:
        """Non-dict map raises."""
        with pytest.raises(FmtValidationError, match="map"):
            validate_fmt({"bix": 0, "len": 8, "map": "not a dict"})

    @pytest.mark.parametrize("bad_key", ["--5", "-0", "01", "²", "abc", "", 5])
    def test_map_invalid_keys_rejected(self, bad_key: object) -> None:
        """Non-canonical integer strings and raw int keys are rejected."""
        with pytest.raises(FmtValidationError, match="canonical integer"):
            validate_fmt({"bix": 0, "len": 8, "map": {bad_key: "Bad"}})

    def test_map_non_string_value_rejected(self) -> None:
        """Non-string map values raise."""
        with pytest.raises(FmtValidationError, match="string"):
            validate_fmt({"bix": 0, "len": 8, "map": {"0": 123}})

    def test_valid_full_fmt(self) -> None:
        """A fully-populated fmt is valid."""
        validate_fmt(
            {
                "bix": 32,
                "len": 16,
                "mul": 1.5,
                "div": 4,
                "add": -511,
                "sign": True,
                "blsb": True,
                "min": -200,
                "max": 200,
                "map": {"-1": "Unknown", "0": "Off", "1": "On"},
            }
        )


class TestEvaluateFmtBasic:
    """Basic bit extraction and scaling."""

    @pytest.mark.parametrize(
        ("payload", "fmt", "expected"),
        [
            ([0x41], {"bix": 0, "len": 8}, 0x41),
            ([0xFF], {"bix": 0, "len": 8, "div": 2.55}, 100.0),
            ([0x05, 0x31], {"bix": 0, "len": 16, "div": 4}, 332.25),
            ([0x05, 0x31], {"bix": 0, "len": 16, "div": 4, "max": 100}, 100.0),
            ([0x00], {"bix": 0, "len": 8, "min": 10}, 10.0),
            ([0x00, 0x01, 0x00, 0x00], {"bix": 0, "len": 32}, 65536.0),
            ([0x0A], {"bix": 0, "len": 8, "mul": 1.8}, 18.0),
            ([0x0A], {"bix": 0, "len": 8, "add": -40}, -30.0),
            ([0x64], {"bix": 0, "len": 8, "mul": 1.8, "add": -40}, 140.0),
            ([0x41], {"bix": 0, "len": 8, "mul": None, "div": None, "add": None}, 65.0),
        ],
        ids=[
            "single-byte",
            "scaled-soc",
            "egolf-voltage",
            "clamped-max",
            "clamped-min",
            "32bit",
            "multiply",
            "add-offset",
            "combined",
            "explicit-none-scaling",
        ],
    )
    def test_evaluate(self, payload: list[int], fmt: dict, expected: float) -> None:
        """The evaluator returns the expected value."""
        result = evaluate_fmt(payload, fmt)
        assert result is not None
        assert pytest.approx(result) == expected

    def test_returns_float(self) -> None:
        """Numeric results are always float."""
        result = evaluate_fmt([42], {"bix": 0, "len": 8})
        assert isinstance(result, float)
        assert result == 42.0


class TestEvaluateFmtBitOffset:
    """Bit offset extraction (Motorola numbering)."""

    def test_ccm_sup_signal(self) -> None:
        """SAE J1979 CCM_SUP at bix=13, len=1 (from OBDb test case)."""
        result = evaluate_fmt([0x00, 0x04], {"bix": 13, "len": 1})
        assert result == 1.0

    def test_mil_signal(self) -> None:
        """SAE J1979 MIL at bix=0, len=1 (MSB of byte 0)."""
        assert evaluate_fmt([0x80], {"bix": 0, "len": 1}) == 1.0
        assert evaluate_fmt([0x00], {"bix": 0, "len": 1}) == 0.0

    def test_sub_byte_field(self) -> None:
        """A 5-bit field at bix=3 (bits 3-7 of byte 0)."""
        result = evaluate_fmt([0xF8], {"bix": 3, "len": 5})
        assert result == 24.0

    def test_cross_byte_field(self) -> None:
        """A 13-bit field at bix=11 (spans bytes 1-2)."""
        result = evaluate_fmt([0x00, 0x07, 0xFF], {"bix": 11, "len": 13})
        assert result == 2047.0


class TestEvaluateFmtSigned:
    """Signed (two's complement) interpretation."""

    def test_signed_byte_negative(self) -> None:
        """0xFF as signed byte = -1."""
        assert evaluate_fmt([0xFF], {"bix": 0, "len": 8, "sign": True}) == -1.0

    def test_signed_byte_positive(self) -> None:
        """0x7F as signed byte = 127."""
        assert evaluate_fmt([0x7F], {"bix": 0, "len": 8, "sign": True}) == 127.0

    def test_signed_16bit_negative(self) -> None:
        """0xFFFF as signed 16-bit = -1."""
        assert evaluate_fmt([0xFF, 0xFF], {"bix": 0, "len": 16, "sign": True}) == -1.0

    def test_signed_with_offset(self) -> None:
        """Signed value with additive offset (e-Golf current: div=4, add=-511)."""
        result = evaluate_fmt(
            [0x07, 0xEB],
            {"bix": 0, "len": 16, "div": 4, "add": -511, "sign": True},
        )
        assert pytest.approx(result) == -4.25


class TestEvaluateFmtBlsb:
    """Intel (little-endian) byte/bit extraction via blsb flag."""

    def test_blsb_swaps_bytes(self) -> None:
        """blsb=true extracts 16-bit little-endian integer."""
        assert evaluate_fmt([0x12, 0x34], {"bix": 0, "len": 16}) == 4660.0
        assert (
            evaluate_fmt([0x12, 0x34], {"bix": 0, "len": 16, "blsb": True}) == 13330.0
        )

    def test_blsb_4byte(self) -> None:
        """Blsb on a 32-bit field reverses all 4 bytes."""
        result = evaluate_fmt(
            [0x01, 0x02, 0x03, 0x04],
            {"bix": 0, "len": 32, "blsb": True},
        )
        assert result == 0x04030201

    def test_blsb_non_byte_aligned_12bit(self) -> None:
        """Non-byte-aligned blsb uses Intel bit numbering without leaking bits."""
        # Little-endian bytes [0x34, 0x12] => le_chunk = 0x1234.
        # bix=0, len=12 => low 12 bits = 0x234 (564)
        assert evaluate_fmt([0x34, 0x12], {"bix": 0, "len": 12, "blsb": True}) == 0x234
        # bix=4, len=12 => (0x1234 >> 4) & 0xFFF = 0x123 (291)
        assert evaluate_fmt([0x34, 0x12], {"bix": 4, "len": 12, "blsb": True}) == 0x123


class TestEvaluateFmtEnumeration:
    """Enumeration (map) support."""

    def test_map_returns_string(self) -> None:
        """A fmt with map returns the mapped string."""
        result = evaluate_fmt(
            [0x80],
            {"bix": 0, "len": 1, "map": {"0": "Off", "1": "On"}},
        )
        assert result == "On"

    def test_map_missing_key_returns_none(self) -> None:
        """A raw value not in the map returns None."""
        result = evaluate_fmt(
            [0x80],
            {"bix": 0, "len": 1, "map": {"0": "Off"}},
        )
        assert result is None

    def test_map_ignores_scaling(self) -> None:
        """When map is present, mul/div/add are ignored."""
        result = evaluate_fmt(
            [0x80],
            {"bix": 0, "len": 1, "map": {"1": "On"}, "mul": 100, "div": 2},
        )
        assert result == "On"


class TestEvaluateFmtNullSentinels:
    """nullmin/nullmax sentinel support."""

    def test_nullmin_excludes(self) -> None:
        """Value <= nullmin returns None."""
        assert evaluate_fmt([0x05], {"bix": 0, "len": 8, "nullmin": 10}) is None

    def test_nullmax_excludes(self) -> None:
        """Value >= nullmax returns None."""
        assert evaluate_fmt([0xFF], {"bix": 0, "len": 8, "nullmax": 200}) is None

    def test_nullmin_boundary_inclusive(self) -> None:
        """Scaled value == nullmin is excluded; just above is kept."""
        assert evaluate_fmt([0x0A], {"bix": 0, "len": 8, "nullmin": 10}) is None
        assert evaluate_fmt([0x0B], {"bix": 0, "len": 8, "nullmin": 10}) == 11.0

    def test_nullmin_scaled_with_offset(self) -> None:
        """nullmin/nullmax are evaluated in scaled units (after mul/div/add)."""
        fmt = {
            "bix": 0,
            "len": 8,
            "add": -50,
            "min": -50,
            "max": 205,
            "nullmin": -50,
            "nullmax": 205,
        }
        assert evaluate_fmt([0x00], fmt) is None
        assert evaluate_fmt([0xFF], fmt) is None
        assert evaluate_fmt([0x46], fmt) == 20.0


class TestEvaluateFmtEdgeCases:
    """Edge cases and error handling."""

    def test_out_of_bounds(self) -> None:
        """Bit field beyond payload returns None."""
        assert evaluate_fmt([0x01], {"bix": 8, "len": 8}) is None

    def test_empty_payload(self) -> None:
        """Empty payload returns None."""
        assert evaluate_fmt([], {"bix": 0, "len": 8}) is None

    def test_missing_required_fields_raises(self) -> None:
        """Missing bix/len raises FmtValidationError."""
        with pytest.raises(FmtValidationError):
            evaluate_fmt([0x01], {"bix": 0})

    def test_negative_bix_returns_none(self) -> None:
        """Direct call with negative bix returns None instead of ValueError."""
        assert evaluate_fmt([0x10, 0x20], {"bix": -8, "len": 8}) is None

    def test_invalid_len_or_non_finite_scaling_returns_none(self) -> None:
        """Direct call with bad len or NaN scaling returns None."""
        assert evaluate_fmt([0x01], {"bix": 0, "len": 0}) is None
        assert evaluate_fmt([0x01], {"bix": 0, "len": 8, "mul": float("nan")}) is None

    def test_zero_division_returns_none(self) -> None:
        """Zero div in fmt returns None."""
        assert evaluate_fmt([0x01], {"bix": 0, "len": 8, "div": 0}) is None


class TestMakeFmtEvaluator:
    """The closure factory."""

    def test_returns_callable(self) -> None:
        """make_fmt_evaluator returns a callable."""
        evaluator = make_fmt_evaluator({"bix": 0, "len": 8, "div": 2})
        assert callable(evaluator)

    def test_validates_on_creation(self) -> None:
        """Invalid fmt raises on creation."""
        with pytest.raises(FmtValidationError):
            make_fmt_evaluator({"bix": -1, "len": 8})

    def test_closure_evaluates(self) -> None:
        """The closure evaluates payloads."""
        evaluator = make_fmt_evaluator({"bix": 0, "len": 16, "div": 4})
        assert pytest.approx(evaluator([0x05, 0x31])) == 332.25

    def test_defensive_copy_isolates_external_mutation(self) -> None:
        """Mutating the input dict after creation does not affect the closure."""
        fmt = {"bix": 0, "len": 8, "div": 2, "map": {"1": "On"}}
        evaluator = make_fmt_evaluator(fmt)
        fmt["div"] = 0
        fmt["bix"] = -8
        fmt["map"]["1"] = "Mutated"
        assert evaluator([0x01]) == "On"

    def test_closure_returns_none_on_error(self) -> None:
        """The closure returns None on runtime errors."""
        evaluator = make_fmt_evaluator({"bix": 0, "len": 8})
        assert evaluator([]) is None
