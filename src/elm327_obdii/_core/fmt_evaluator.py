"""Structured ``fmt`` dict evaluator for custom PID formulas.

Replaces the former AST-based string evaluator (``formula.py``). No
``eval()``, no AST, no string fallback. Each custom PID carries a
``fmt`` dict with bit-extraction and linear-scaling fields matching
OBDb's signal definition format.

Bit numbering is **Motorola (big-endian bit, MSB-first within each
byte)** — verified against OBDb test case ``7E0.0101.yaml`` where
``CCM_SUP`` at ``bix=13`` correctly extracts bit 5 (``0x04``) of byte 1.

The ``blsb`` flag switches to **Intel (little-endian)** byte/bit
extraction: bytes are interpreted least-significant byte first and
shifted right by ``bix % 8``.
"""

from collections.abc import Callable
import math
import re
from typing import Any

__all__ = [
    "FmtValidationError",
    "evaluate_fmt",
    "make_fmt_evaluator",
    "validate_fmt",
]

# Strict canonical integer strings ("0", "1", "-1", "42"), rejecting
# "-0", leading zeros ("01"), multiple signs ("--5"), and non-ASCII digits.
_CANONICAL_INT_RE = re.compile(r"^-?(?:0|[1-9][0-9]*)$")


class FmtValidationError(ValueError):
    """Raised when a ``fmt`` dict fails structural validation."""


def _is_valid_map_key(key: Any) -> bool:
    """Return True if ``key`` is a canonical integer string (not '-0')."""
    if not isinstance(key, str) or key == "-0":
        return False
    return _CANONICAL_INT_RE.fullmatch(key) is not None


def validate_fmt(fmt: dict[str, Any]) -> None:
    """Validate that ``fmt`` has the required fields with correct types.

    Raises :class:`FmtValidationError` on any problem. Does not modify
    the dict.
    """
    if not isinstance(fmt, dict):
        raise FmtValidationError(f"fmt must be a dict, got {type(fmt).__name__}")

    if "bix" not in fmt:
        raise FmtValidationError("fmt is missing required field 'bix'")
    if "len" not in fmt:
        raise FmtValidationError("fmt is missing required field 'len'")

    bix = fmt["bix"]
    length = fmt["len"]
    if not isinstance(bix, int) or isinstance(bix, bool) or bix < 0:
        raise FmtValidationError(f"fmt.bix must be a non-negative int, got {bix!r}")
    if not isinstance(length, int) or isinstance(length, bool) or length < 1:
        raise FmtValidationError(f"fmt.len must be a positive int, got {length!r}")
    if length > 64:
        raise FmtValidationError(f"fmt.len must be <= 64, got {length}")

    for key in ("mul", "div", "add", "min", "max", "nullmin", "nullmax"):
        if key in fmt and fmt[key] is not None:
            val = fmt[key]
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                raise FmtValidationError(
                    f"fmt.{key} must be a number or None, got {val!r}"
                )
            if not math.isfinite(val):
                raise FmtValidationError(
                    f"fmt.{key} must be a finite number, got {val!r}"
                )

    div_val = fmt.get("div")
    if div_val is not None and div_val == 0:
        raise FmtValidationError("fmt.div must not be zero")

    min_val = fmt.get("min")
    max_val = fmt.get("max")
    if min_val is not None and max_val is not None and min_val > max_val:
        raise FmtValidationError(f"fmt.min ({min_val}) must be <= fmt.max ({max_val})")

    for key in ("sign", "blsb"):
        if key in fmt and fmt[key] is not None:
            if not isinstance(fmt[key], bool):
                raise FmtValidationError(f"fmt.{key} must be a bool, got {fmt[key]!r}")

    if "map" in fmt and fmt["map"] is not None:
        if not isinstance(fmt["map"], dict):
            raise FmtValidationError("fmt.map must be a dict")
        for k, v in fmt["map"].items():
            if not _is_valid_map_key(k):
                raise FmtValidationError(
                    f"fmt.map key {k!r} must be a canonical integer string"
                )
            if not isinstance(v, str):
                raise FmtValidationError(f"fmt.map[{k!r}] must be a string, got {v!r}")


def _copy_fmt(fmt: dict[str, Any]) -> dict[str, Any]:
    """Return a defensive copy of ``fmt`` (including its ``map`` dict if any)."""
    copied = dict(fmt)
    if isinstance(copied.get("map"), dict):
        copied["map"] = dict(copied["map"])
    return copied


def evaluate_fmt(payload: list[int], fmt: dict[str, Any]) -> float | str | None:
    """Evaluate a ``fmt`` dict against a clean-payload byte list.

    ``payload`` is the **clean payload** — data bytes only, after the
    CAN header, PCI byte, mode echo, and PID echo have been stripped.
    The caller is responsible for stripping those bytes (see
    :func:`elm327_obdii._core.elm327_parsing.extract_clean_payload`).

    Returns:
        - ``str`` if ``fmt.map`` is present and the raw value is in the map
        - ``float`` for numeric results (including clamped)
        - ``None`` if the bit field is out of bounds, inputs are invalid,
          ``nullmin``/``nullmax`` excludes the scaled value, or the map
          has no entry for the raw value
    """
    try:
        bix = fmt["bix"]
        length = fmt["len"]
    except KeyError as exc:
        raise FmtValidationError(f"fmt is missing required field {exc}") from exc

    if (
        not isinstance(bix, int)
        or isinstance(bix, bool)
        or bix < 0
        or not isinstance(length, int)
        or isinstance(length, bool)
        or length < 1
        or length > 64
    ):
        return None

    start_byte = bix // 8
    end_byte = (bix + length - 1) // 8

    if end_byte >= len(payload):
        return None

    target_bytes = [b & 0xFF for b in payload[start_byte : end_byte + 1]]
    local_offset = bix % 8
    mask = (1 << length) - 1

    if fmt.get("blsb"):
        # Intel (little-endian) byte/bit extraction: byte 0 is least-significant,
        # bit 0 is LSB of start_byte. Matches byte reversal for byte-aligned
        # fields and avoids leaking out-of-window bits for sub-byte/unaligned fields.
        le_chunk = int.from_bytes(target_bytes, "little")
        raw = (le_chunk >> local_offset) & mask
    else:
        # Motorola (big-endian) bit extraction: MSB-first within each byte.
        be_chunk = int.from_bytes(target_bytes, "big")
        chunk_bits = len(target_bytes) * 8
        shift = chunk_bits - local_offset - length
        raw = (be_chunk >> shift) & mask

    # Two's complement signed interpretation.
    if fmt.get("sign") and (raw >> (length - 1)) & 1:
        raw -= 1 << length

    # Enumeration: return the mapped string, or None if not in map.
    mapping = fmt.get("map")
    if mapping is not None:
        mapped: str | None = mapping.get(str(raw))
        return mapped

    # Linear scaling: raw * mul / div + add (None treated as default).
    mul = fmt.get("mul")
    if mul is None:
        mul = 1
    div = fmt.get("div")
    if div is None:
        div = 1
    add = fmt.get("add")
    if add is None:
        add = 0

    if (
        isinstance(mul, bool)
        or isinstance(div, bool)
        or isinstance(add, bool)
        or not isinstance(mul, (int, float))
        or not isinstance(div, (int, float))
        or not isinstance(add, (int, float))
        or not (math.isfinite(mul) and math.isfinite(div) and math.isfinite(add))
        or div == 0
    ):
        return None

    try:
        result = float(raw * mul / div + add)
    except (TypeError, ZeroDivisionError, OverflowError):
        return None

    if not math.isfinite(result):
        return None

    # Null-range sentinels (OBDb fmt nullmin/nullmax are inclusive bounds
    # in scaled units — e.g. 0x00 or 0xFF "not available" byte values).
    nullmin = fmt.get("nullmin")
    if nullmin is not None and result <= nullmin:
        return None
    nullmax = fmt.get("nullmax")
    if nullmax is not None and result >= nullmax:
        return None

    # Clamping.
    min_val = fmt.get("min")
    if min_val is not None and result < min_val:
        result = float(min_val)
    max_val = fmt.get("max")
    if max_val is not None and result > max_val:
        result = float(max_val)

    return result if math.isfinite(result) else None


def make_fmt_evaluator(
    fmt: dict[str, Any],
) -> Callable[[list[int]], float | str | None]:
    """Validate ``fmt`` once, then return a closure that evaluates it.

    Defensively copies ``fmt`` so subsequent caller mutations cannot
    bypass validation. Validation runs once at call time; the returned
    closure returns ``None`` on runtime evaluation errors.
    """
    validate_fmt(fmt)
    frozen_fmt = _copy_fmt(fmt)

    def evaluate(payload: list[int]) -> float | str | None:
        try:
            return evaluate_fmt(payload, frozen_fmt)
        except (KeyError, TypeError, IndexError, ValueError):
            return None

    return evaluate
