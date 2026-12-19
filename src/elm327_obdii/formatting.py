"""Value formatting for the HA sensor platform.

The sensor platform calls :func:`format_sensor_value` on the raw
resolver return value before storing it as the entity's
``native_value``.
"""

import math
from typing import Any


def format_sensor_value(value: Any) -> str | int | float | None:
    """Format a standard-PID resolver value for HA state display.

    - ``None``, empty lists/tuples, and non-finite floats (``NaN``/``inf``)
      return ``None``.
    - ``py-obdii`` :class:`EnumeratedPIDS` results (list of
      ``(raw_byte, description)`` tuples) render the human-readable
      description ``x[1]``, falling back to ``str(x[0])`` when unmapped.
    - Other lists/tuples are joined into comma-separated strings.
    - ``bool`` is stringified rather than returned as an ``int``.
    - Finite ``int``, ``float``, and ``str`` values are returned as-is.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (int, str)):
        return value
    if isinstance(value, list | tuple):
        if not value:
            return None
        if all(isinstance(x, tuple) and len(x) >= 2 for x in value):
            return ", ".join(
                str(x[1]) if x[1] is not None else str(x[0]) for x in value
            )
        if all(isinstance(x, tuple) and len(x) == 1 for x in value):
            return ", ".join(str(x[0]) for x in value)
        return ", ".join(str(item) for item in value)
    return str(value)
