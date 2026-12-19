"""Canonical Mode 01 PID catalog, entity heuristics, and supported-PID scan.

``RECOMMENDED_DEFAULTS`` is validated against the live obdii registry
at import time so a typo fails loudly instead of silently at runtime.
"""

import logging
from typing import Any, Final

from obdii import Command, Connection, commands
from obdii.errors import ResponseBaseError
from obdii.parsers.formula import MultiFormula
from obdii.parsers.pids import EnumeratedPIDS

_LOGGER = logging.getLogger(__name__)

RECOMMENDED_DEFAULTS: Final[list[str]] = [
    "FUEL_LEVEL",
]

for _name in RECOMMENDED_DEFAULTS:
    if _name not in commands[1]:
        raise RuntimeError(
            f"RECOMMENDED_DEFAULTS references {_name!r} which is not a real "
            f"obdii Mode 01 command - check _core/standard_pids.py against "
            f"the pinned py-obdii version"
        )
del _name


# The bitmap chain: PID 0x00 covers PIDs 0x01..0x20, PID 0x20 covers
# 0x21..0x40, etc. The next block must be requested only if the MSB
# of the current block's bitmap is set (bit 31 of the 4-byte response
# = next-block request indicator).
_BITMAP_PID_INTS: Final[list[int]] = [0x00, 0x20, 0x40, 0x60, 0x80, 0xA0, 0xC0]
_BITMAP_COMMAND_NAMES: Final[list[str]] = [
    "SUPPORTED_PIDS_A",
    "SUPPORTED_PIDS_B",
    "SUPPORTED_PIDS_C",
    "SUPPORTED_PIDS_D",
    "SUPPORTED_PIDS_E",
    "SUPPORTED_PIDS_F",
    "SUPPORTED_PIDS_G",
]

_TEMP_UNITS: Final[frozenset[str]] = frozenset({"°c", "°f", "c", "f", "k"})
_VOLT_UNITS: Final[frozenset[str]] = frozenset({"v", "mv"})
_PRESSURE_UNITS: Final[frozenset[str]] = frozenset({"kpa", "pa", "bar", "psi", "hpa"})
_SPEED_UNITS: Final[frozenset[str]] = frozenset({"km/h", "mph", "m/s"})
_DURATION_UNITS: Final[frozenset[str]] = frozenset({"s", "min", "h", "ms"})
_DISTANCE_UNITS: Final[frozenset[str]] = frozenset({"km", "mi", "m"})
_VOLUME_UNITS: Final[frozenset[str]] = frozenset({"l", "ml", "gal"})

# Numeric monotonic counters whose names contain "DTC" or otherwise don't
# match ODOMETER/DISTANCE/RUN_TIME.
_MONOTONIC_PID_NAMES: Final[frozenset[str]] = frozenset(
    {"CLEARED_DTC_WARM_UPS", "CLEARED_DTC_SINCE"}
)


def is_supported_pids_bitmap(name: str) -> bool:
    """True if ``name`` is one of the SUPPORTED_PIDS_A..G bitmap commands.

    These are metadata - not user-trackable parameters - so they're
    filtered out of every list that feeds into the UI or the query plan.
    """
    return name.startswith("SUPPORTED_PIDS")


def has_standard_resolver(command: Command[Any]) -> bool:
    """True if ``command`` has a py-obdii resolver that decodes values.

    Over 70 Mode 01 commands in py-obdii have ``resolver=MISSING`` and
    always return ``None`` at runtime; filtering them out keeps pickers
    and supported-PID scans limited to commands that can actually produce
    sensor values.
    """
    return bool(getattr(command, "resolver", None))


def _is_multi_value_command(command: Command[Any]) -> bool:
    """True if ``command`` uses ``MultiFormula`` (returns a list of values)."""
    return isinstance(getattr(command, "resolver", None), MultiFormula)


def _is_enumerated_command(command: Command[Any]) -> bool:
    """True if ``command`` uses ``EnumeratedPIDS`` (returns enum tuples)."""
    return isinstance(getattr(command, "resolver", None), EnumeratedPIDS)


def get_standard_command(name: str) -> Command[Any] | None:
    """Look up a standard Mode 01 command by canonical name.

    Returns None if the name is unknown, so callers can skip unknown
    entries instead of raising. Useful when a user has stale entries
    in their config after upgrading the obdii library.
    """
    try:
        return commands[1][name]
    except KeyError:
        return None


def propose_icon(command: Command[Any]) -> str | None:
    """Heuristic mdi:icon suggestion for a standard PID.

    Returns the mdi: string (e.g. "mdi:thermometer") or None if no
    good guess. The sensor platform can still fall back to a default
    icon when this returns None.
    """
    name = (command.name or "").upper()
    units = _first_unit(command)

    if "TEMP" in name or units in _TEMP_UNITS:
        return "mdi:thermometer"
    if "VOLT" in name or units in _VOLT_UNITS:
        return "mdi:flash"
    if "RPM" in name or name == "ENGINE_SPEED":
        return "mdi:engine"
    if "SPEED" in name or units in _SPEED_UNITS:
        return "mdi:speedometer"
    if "FUEL" in name or "LEVEL" in name:
        return "mdi:gas-station"
    if "LOAD" in name:
        return "mdi:gauge"
    if "PRESSURE" in name or units in _PRESSURE_UNITS:
        return "mdi:gauge"
    if "TIME" in name or units in _DURATION_UNITS:
        return "mdi:timer"
    if "DISTANCE" in name or "ODOMETER" in name or units in _DISTANCE_UNITS:
        return "mdi:map-marker-distance"
    if "ANGLE" in name or "TIMING" in name or units == "degree" or "°" in units:
        return "mdi:angle-acute"
    return None


def propose_device_class(command: Command[Any]) -> str | None:
    """Heuristic SensorDeviceClass suggestion for a standard PID.

    Returns the string name (e.g. "temperature") so this module has no
    HA dependency. The sensor platform maps the string to the
    SensorDeviceClass enum.

    Never emits a ``device_class`` for ``MultiFormula`` (formatted as
    comma-separated strings), ``EnumeratedPIDS``, or unitless commands
    (whose ``units`` is empty), ensuring every emitted
    ``(device_class, unit)`` pair is valid in Home Assistant.
    """
    if (
        _is_multi_value_command(command)
        or _is_enumerated_command(command)
        or not has_standard_resolver(command)
    ):
        return None

    name = (command.name or "").upper()
    units = _first_unit(command)
    if not units:
        return None

    if units in _TEMP_UNITS:
        return "temperature"
    if units in _VOLT_UNITS:
        return "voltage"
    if units in _PRESSURE_UNITS:
        return "pressure"
    if units in _SPEED_UNITS:
        return "speed"
    if units == "%" and "BATTERY" in name:
        return "battery"
    if units in _VOLUME_UNITS:
        return "volume"
    if units in _DURATION_UNITS:
        return "duration"
    if units in _DISTANCE_UNITS:
        return "distance"
    return None


def propose_state_class(command: Command[Any]) -> str | None:
    """Heuristic StateClass suggestion - 'measurement' or 'total_increasing'.

    Odometer, runtime, and monotonic counter PIDs return
    ``"total_increasing"``. Non-numeric commands (enumerations,
    multi-value commands formatted as strings, unresolved commands,
    DTC bitmasks, status/ID/type/standards PIDs) return ``None`` so
    Home Assistant never receives a numeric state class for a string
    sensor. Everything else is instantaneous (``"measurement"``).
    """
    if (
        _is_multi_value_command(command)
        or _is_enumerated_command(command)
        or not has_standard_resolver(command)
    ):
        return None

    name = (command.name or "").upper()
    if (
        name in ("STATUS_DTC", "FREEZE_DTC")
        or "STATUS" in name
        or "_ID" in name
        or "TYPE" in name
        or "STANDARDS" in name
    ):
        return None
    if (
        "ODOMETER" in name
        or "DISTANCE" in name
        or "RUN_TIME" in name
        or name in _MONOTONIC_PID_NAMES
    ):
        return "total_increasing"
    return "measurement"


def get_list_of_units(command: Command[Any]) -> list[str]:
    """Return the unit options for a command's native_unit_of_measurement.

    obdii Command.units can be a string, a list of strings (for PIDs
    that return multiple values), or None. This normalizes to a list,
    returning ``[]`` for ``MultiFormula`` commands whose formatted value
    is a comma-separated string rather than a single numeric quantity.
    """
    if _is_multi_value_command(command):
        return []
    if not command.units:
        return []
    if isinstance(command.units, str):
        return [command.units]
    return list(command.units)


def scan_supported_pids(connection: Connection) -> list[str]:
    """Walk Mode 01 PID 00/20/40/.../C0 bitmaps and return supported command names.

    ``connection`` is an obdii.Connection. The caller is responsible
    for opening and closing it.

    Returns a sorted list of canonical command names (e.g.
    ``["ENGINE_SPEED", "VEHICLE_SPEED", ...]``) that have a py-obdii
    resolver. Stops cleanly on ``NO DATA`` / ``UNABLE TO CONNECT``
    (:class:`obdii.errors.ResponseBaseError`) or empty responses,
    returning whatever PIDs were discovered before the stop (empty list
    if the first block failed).
    """
    supported: list[str] = []

    for pid_int, name in zip(_BITMAP_PID_INTS, _BITMAP_COMMAND_NAMES, strict=True):
        try:
            cmd = commands[1][name]
        except KeyError:
            break

        try:
            resp = connection.query(cmd)
        except ResponseBaseError as err:
            _LOGGER.debug("Supported-PID query %s returned OBD error: %s", name, err)
            break

        if resp is None or resp.value is None:
            break

        supported_pid_ints = resp.value
        if not supported_pid_ints:
            break

        for pid_int_supported in supported_pid_ints:
            try:
                cmd_obj = commands[1][pid_int_supported]
            except KeyError:
                continue
            if (
                cmd_obj
                and cmd_obj.name != "Unnamed"
                and not is_supported_pids_bitmap(cmd_obj.name)
                and has_standard_resolver(cmd_obj)
            ):
                supported.append(cmd_obj.name)

        next_block = pid_int + 0x20
        if next_block not in supported_pid_ints:
            break

    seen: set[str] = set()
    deduped: list[str] = []
    for name in supported:
        if name in seen:
            continue
        seen.add(name)
        deduped.append(name)
    return sorted(deduped)


def _first_unit(command: Command[Any]) -> str:
    """Return the first unit string from a command, lowercased."""
    units = command.units
    if not units:
        return ""
    if isinstance(units, str):
        return units.lower()
    if isinstance(units, (list, tuple)) and units:
        return str(units[0]).lower()
    return ""
