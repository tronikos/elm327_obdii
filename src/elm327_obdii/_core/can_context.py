"""CAN addressing context.

A :class:`CanContext` is a unique ELM327 addressing state - the
combination of CAN header (ATSH), receive filter (ATCRA), and any
extra init commands a custom PID needs. The query scheduler groups
items by context so ATSH/ATCRA are only re-issued when the context
actually changes between groups.
"""

from dataclasses import dataclass

from .elm327_parsing import is_hex
from .schema import CustomPid


def _normalize_hex_field(value: str | None, field_name: str) -> str | None:
    """Strip/uppercase a CAN hex field, mapping empty strings to None."""
    if value is None:
        return None
    if "\r" in value or "\n" in value:
        raise ValueError(f"CanContext.{field_name} must not contain CR/LF: {value!r}")
    normalized = value.strip().upper()
    if not normalized:
        return None
    if not is_hex(normalized):
        raise ValueError(f"CanContext.{field_name} must be valid hex, got {value!r}")
    return normalized


def _normalize_extra_init(value: str | None) -> str | None:
    """Strip ``extra_init``, map empty strings to None, and reject CR/LF."""
    if value is None:
        return None
    if "\r" in value or "\n" in value:
        raise ValueError(f"CanContext.extra_init must not contain CR/LF: {value!r}")
    normalized = value.strip()
    return normalized or None


@dataclass(frozen=True)
class CanContext:
    """A unique ELM327 addressing state.

    ``header=None`` is an explicit, real value meaning "adapter default
    addressing" (no ATSH issued). It is NOT the absence of a value -
    the scheduler treats it as a context the poller must actively
    transition back to, so no stale header from a custom PID survives
    into the next cycle's standard-PID pass.

    Fields are normalized on construction: empty/whitespace strings
    become ``None``, ``header`` and ``filter`` are stripped, uppercased,
    and validated as hex, and CR/LF characters are rejected in all fields
    to prevent ELM327 command injection.

    Frozen so it can be used as a dict key for grouping.
    """

    header: str | None = None
    filter: str | None = None
    extra_init: str | None = None

    def __post_init__(self) -> None:
        """Normalize and validate CAN context fields."""
        object.__setattr__(self, "header", _normalize_hex_field(self.header, "header"))
        object.__setattr__(self, "filter", _normalize_hex_field(self.filter, "filter"))
        object.__setattr__(self, "extra_init", _normalize_extra_init(self.extra_init))


def context_for_custom_pid(pid: CustomPid) -> CanContext:
    """Derive the CAN context for a custom PID from its schema fields."""
    return CanContext(
        header=pid.can_header,
        filter=pid.can_filter,
        extra_init=pid.init_extra,
    )
