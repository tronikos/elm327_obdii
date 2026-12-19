"""OBDb vehicle profile importer.

Translates OBDb signal definitions (from per-vehicle GitHub repo
``signalsets/v3/default.json`` or legacy ``matrix_data.json`` lists)
into our internal :class:`ProfileConfig`.

OBDb uses a structured ``fmt`` dict for formulas — this maps directly
to our internal representation with no translation loss. The importer
handles:

  - Unit translation (OBDb long names → standard abbreviations)
  - ``suggestedMetric`` and unit → ``device_class`` / ``state_class`` mapping
  - Year filtering via ``filter`` (repo) or ``modelYears`` (legacy matrix)
  - Receive address (``rax``) from the per-vehicle repo
  - Compact 29-bit CAN addresses with priority and tester overrides
  - ISO-TP extended addressing (``eax`` → ``ATCEA``)
  - Flow control (``fcm1``), emitting ``ATFCSH`` + ``ATFCSD`` + ``ATFCSM1``
  - Enumeration signals (``fmt.map``) → string-valued sensors
"""

import json
import logging
import math
import re
from typing import Any

from .._core.elm327_parsing import as_float, is_hex
from .._core.schema import CustomPid, ProfileConfig

_LOGGER = logging.getLogger(__name__)

# Strict canonical integer string for fmt.map keys (rejects "--1", "-0", "+1").
_INT_KEY_RE = re.compile(r"^(0|-?[1-9][0-9]*)$")

# CAN protocols supported by the ELM327 CAN parser. Non-CAN K-line
# protocols (9141-2, 14230) are skipped during import.
_SUPPORTED_CAN_PROTOS: frozenset[str | None] = frozenset(
    {None, "15765-4-11bit", "15765-4-29bit"}
)

# OBDb unit name → unit abbreviation (aligned with OBDb signals.json unitEnum).
OBDB_UNIT_MAP: dict[str, str] = {
    "ampereHours": "Ah",
    "amps": "A",
    "bars": "bar",
    "celsius": "°C",
    "centimeters": "cm",
    "coulombs": "C",
    "degrees": "°",
    "fahrenheit": "°F",
    "feet": "ft",
    "framesPerSecond": "fps",
    "gallons": "gal",
    "gallonsPerHour": "gal/h",
    "gigahertz": "GHz",
    "gramsPerLiter": "g/L",
    "gramsPerSecond": "g/s",
    "gravity": "g",
    "hertz": "Hz",
    "hours": "h",
    "inchPound": "in·lb",
    "inches": "in",
    "joules": "J",
    "kelvin": "K",
    "kiloampereHours": "kAh",
    "kiloamps": "kA",
    "kilogramsPerHour": "kg/h",
    "kilohertz": "kHz",
    "kilojoules": "kJ",
    "kilometers": "km",
    "kilometersPerHour": "km/h",
    "kiloohms": "kΩ",
    "kilopascal": "kPa",
    "kilovolts": "kV",
    "kilowattHours": "kWh",
    "kilowattHoursPer100Kilometers": "kWh/100km",
    "kilowattHoursPer100Miles": "kWh/100mi",
    "kilowatts": "kW",
    "kilowattsPerHour": "kW/h",
    "liters": "L",
    "litersPerHour": "L/h",
    "megahertz": "MHz",
    "megaohms": "MΩ",
    "meters": "m",
    "metersPerSecond": "m/s",
    "metersPerSecondSquared": "m/s²",
    "microhertz": "µHz",
    "microohms": "µΩ",
    "miles": "mi",
    "milesPerHour": "mph",
    "milesPerKilowattHour": "mi/kWh",
    "milliampereHours": "mAh",
    "milliamps": "mA",
    "milligramsPerDeciliter": "mg/dL",
    "milligramsPerStroke": "mg/stroke",
    "millihertz": "mHz",
    "millimeters": "mm",
    "milliohms": "mΩ",
    "milliseconds": "ms",
    "millivolts": "mV",
    "milliwatts": "mW",
    "minutes": "min",
    "nanohertz": "nHz",
    "newtonMeters": "N·m",
    "newtonmeters": "N·m",
    "ohms": "Ω",
    "percent": "%",
    "poundFoot": "lb·ft",
    "powerSteeringAngle": "°",
    "psi": "psi",
    "radians": "rad",
    "revolutionsPerMinute": "rpm",
    "rpm": "rpm",
    "seconds": "s",
    "terahertz": "THz",
    "volts": "V",
    "watts": "W",
    "yards": "yd",
}

# OBDb dimensionless / boolean / non-unit markers that map to None.
_OBDB_UNITLESS: frozenset[str] = frozenset(
    {
        "",
        "none",
        "None",
        "scalar",
        "unknown",
        "normal",
        "offon",
        "onoff",
        "noyes",
        "yesno",
        "hex",
        "ascii",
    }
)

# OBDb suggestedMetric → device_class string.
# Covers official OBDb suggestedMetricEnum values plus legacy aliases.
# Fuel level is intentionally omitted (not a battery).
OBDB_SUGGESTED_METRIC_MAP: dict[str, str] = {
    # Official OBDb suggestedMetricEnum values
    "absoluteBoostPressure": "pressure",
    "barometricPressure": "pressure",
    "boostPressure": "pressure",
    "cruiseSetSpeed": "speed",
    "daysToService": "duration",
    "distanceSinceDTCsCleared": "distance",
    "distanceToService": "distance",
    "electricRange": "distance",
    "engineCoolantTemperature": "temperature",
    "engineOilTemperature": "temperature",
    "frontLeftTirePressure": "pressure",
    "frontLeftTireTemperature": "temperature",
    "frontRightTirePressure": "pressure",
    "frontRightTireTemperature": "temperature",
    "fuelRange": "distance",
    "intakeAirTemperature": "temperature",
    "odometer": "distance",
    "rearLeftTirePressure": "pressure",
    "rearLeftTireTemperature": "temperature",
    "rearRightTirePressure": "pressure",
    "rearRightTireTemperature": "temperature",
    "speed": "speed",
    "starterBatteryStateOfCharge": "battery",
    "starterBatteryVoltage": "voltage",
    "stateOfCharge": "battery",
    "tractionBatteryCapacity": "energy_storage",
    "tractionBatteryCurrent": "current",
    "tractionBatteryVoltage": "voltage",
    "transmissionFluidTemperature": "temperature",
    # Legacy aliases
    "ambientTemperature": "temperature",
    "batteryCurrent": "current",
    "batteryTemperature": "temperature",
    "batteryVoltage": "voltage",
    "energy": "energy",
    "power": "power",
    "vehicleSpeed": "speed",
}

# Valid translated units per device_class (matching HA SensorDeviceClass rules).
# Notably excludes "kA" for "current" and non-"%" for "battery".
_DEVICE_CLASS_COMPATIBLE_UNITS: dict[str, frozenset[str]] = {
    "battery": frozenset({"%"}),
    "current": frozenset({"A", "mA", "μA", "µA"}),
    "distance": frozenset({"km", "m", "cm", "mm", "mi", "ft", "in", "yd", "nmi"}),
    "duration": frozenset({"d", "h", "min", "s", "ms", "μs", "µs"}),
    "energy": frozenset({"kWh", "Wh", "mWh", "MWh", "GWh", "J", "kJ", "MJ", "GJ"}),
    "energy_storage": frozenset(
        {"kWh", "Wh", "mWh", "MWh", "GWh", "J", "kJ", "MJ", "GJ"}
    ),
    "frequency": frozenset({"Hz", "kHz", "MHz", "GHz", "mHz"}),
    "power": frozenset({"W", "kW", "mW", "MW", "GW", "TW"}),
    "pressure": frozenset({"kPa", "bar", "psi", "Pa", "hPa", "mbar"}),
    "speed": frozenset({"km/h", "mph", "m/s"}),
    "temperature": frozenset({"°C", "°F", "K"}),
    "voltage": frozenset({"V", "mV", "kV", "MV", "μV", "µV"}),
    "volume": frozenset({"L", "mL", "gal", "m³", "ft³"}),
    "volume_storage": frozenset({"L", "mL", "gal", "m³", "ft³"}),
}

# Device classes that permit state_class="total_increasing".
_TOTAL_INCREASING_DEVICE_CLASSES: frozenset[str | None] = frozenset(
    {None, "distance", "duration", "energy", "volume"}
)

_CUMULATIVE_SUGGESTED_METRICS: frozenset[str] = frozenset(
    {"odometer", "distanceSinceDTCsCleared"}
)


def _strict_int(val: Any) -> int | None:
    """Return ``val`` if it is an ``int`` (excluding ``bool``), else ``None``."""
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def _extract_filter_years(cmd_filter: dict[str, Any]) -> list[int]:
    """Extract sorted candidate model years from a single command ``filter`` dict."""
    years: set[int] = set()
    years_list = cmd_filter.get("years")
    if isinstance(years_list, list):
        for y in years_list:
            year_int = _strict_int(y)
            if year_int is not None:
                years.add(year_int)
    from_year = _strict_int(cmd_filter.get("from"))
    to_year = _strict_int(cmd_filter.get("to"))
    if from_year is not None and to_year is not None:
        if from_year <= to_year and to_year - from_year <= 50:
            years.update(range(from_year, to_year + 1))
        else:
            years.add(from_year)
            years.add(to_year)
    elif from_year is not None:
        years.add(from_year)
    elif to_year is not None:
        years.add(to_year)
    return sorted(years)


def extract_obdb_model_years(repo_default: dict[str, Any] | None) -> list[int]:
    """Extract sorted candidate model years referenced by a repo ``default.json``.

    Inspects command ``filter`` objects to find model years where command
    definitions vary. Returns ``[]`` if no year filters are defined.
    """
    if not repo_default or not isinstance(repo_default.get("commands"), list):
        return []
    years: set[int] = set()
    for cmd in repo_default["commands"]:
        if not isinstance(cmd, dict):
            continue
        cmd_filter = cmd.get("filter")
        if not isinstance(cmd_filter, dict):
            continue
        years.update(_extract_filter_years(cmd_filter))
    return sorted(years)


def import_obdb_profile(
    matrix_signals: list[dict[str, Any]] | None = None,
    repo_default: dict[str, Any] | None = None,
    selected_year: int | None = None,
    *,
    make: str = "",
    model: str = "",
) -> ProfileConfig:
    """Translate OBDb signals into a :class:`ProfileConfig`.

    Args:
        matrix_signals: Optional list of signal dicts (legacy
            ``matrix_data.json`` shape). When empty or ``None``, signals
            are imported directly from ``repo_default``.
        repo_default: Optional dict from the per-vehicle repo's
            ``signalsets/v3/default.json``. Provides commands, signals,
            ``hdr``, ``rax``, ``eax``, ``fcm1``, and ``filter``.
        selected_year: If not ``None``, filter signals by model year
            using ``filter`` (repo) or ``modelYears`` (legacy matrix).
        make: Optional vehicle make (used for provenance when importing
            directly from ``repo_default``).
        model: Optional vehicle model (used for provenance when importing
            directly from ``repo_default``).

    Returns:
        A :class:`ProfileConfig` with standard_pids (always empty —
        OBDb signals are custom by definition) and custom_pids.
    """
    if not make and not model and matrix_signals:
        first = matrix_signals[0]
        if isinstance(first, dict):
            make = first.get("make", "")
            model = first.get("model", "")
    source = f"import:obdb:{make}:{model}" if (make or model) else "import:obdb"

    # Direct import from per-vehicle repo default.json when matrix_signals
    # is empty or omitted.
    if not matrix_signals:
        if not repo_default or not isinstance(repo_default.get("commands"), list):
            return ProfileConfig(standard_pids=[], custom_pids=[])
        return _import_from_repo_default(
            repo_default,
            selected_year=selected_year,
            source=source,
            make=make,
            model=model,
        )

    # Build a lookup from repo commands keyed by (hdr, mode, query) and (None, mode, query).
    repo_cmd_map: dict[tuple[str | None, str, str], list[dict[str, Any]]] = {}
    if repo_default and isinstance(repo_default.get("commands"), list):
        for cmd in repo_default["commands"]:
            if not isinstance(cmd, dict):
                continue
            key = _repo_cmd_key(cmd)
            if key is None:
                continue
            mode_k, query_k = key
            hdr_raw = cmd.get("hdr")
            hdr_k = (
                hdr_raw.strip().upper()
                if isinstance(hdr_raw, str) and hdr_raw.strip()
                else None
            )
            repo_cmd_map.setdefault((hdr_k, mode_k, query_k), []).append(cmd)
            if hdr_k is not None:
                repo_cmd_map.setdefault((None, mode_k, query_k), []).append(cmd)

    custom: list[CustomPid] = []
    for signal in matrix_signals:
        if not isinstance(signal, dict):
            continue
        try:
            # Year filter (matrix modelYears).
            if selected_year is not None and not _year_matches_matrix(
                signal, selected_year
            ):
                continue

            mode, query = _extract_mode_query(signal)
            if not mode:
                continue

            # Look up repo-level rax/eax/fcm1/filter/proto.
            sig_hdr = signal.get("hdr")
            repo_cmd = _find_repo_cmd(
                repo_cmd_map,
                sig_hdr if isinstance(sig_hdr, str) else None,
                mode,
                query,
                selected_year,
            )
            if repo_cmd:
                if repo_cmd.get("proto") not in _SUPPORTED_CAN_PROTOS:
                    _LOGGER.debug(
                        "Skipping non-CAN OBDb command %s %s (proto=%r)",
                        mode,
                        query,
                        repo_cmd.get("proto"),
                    )
                    continue
                if selected_year is not None and not _year_matches_repo(
                    repo_cmd, selected_year
                ):
                    continue

            pid = _build_custom_pid(
                signal=signal,
                mode=mode,
                query=query,
                can_header=sig_hdr if isinstance(sig_hdr, str) else None,
                can_filter=repo_cmd.get("rax") if repo_cmd else None,
                repo_cmd=repo_cmd,
                source=source,
            )
            if pid is not None:
                custom.append(pid)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Skipping malformed OBDb signal %r in %s %s: %s",
                signal.get("id", "?"),
                make,
                model,
                err,
            )

    return ProfileConfig(standard_pids=[], custom_pids=_deduplicate_pids(custom))


def _import_from_repo_default(
    repo_default: dict[str, Any],
    *,
    selected_year: int | None,
    source: str,
    make: str,
    model: str,
) -> ProfileConfig:
    """Import all signals directly from a repo ``signalsets/v3/default.json``."""
    custom: list[CustomPid] = []
    for cmd in repo_default.get("commands", []):
        if not isinstance(cmd, dict):
            continue
        if cmd.get("proto") not in _SUPPORTED_CAN_PROTOS:
            _LOGGER.debug(
                "Skipping non-CAN OBDb command in %s %s (proto=%r)",
                make,
                model,
                cmd.get("proto"),
            )
            continue
        if selected_year is not None and not _year_matches_repo(cmd, selected_year):
            continue
        mode, query = _extract_mode_query(cmd)
        if not mode:
            continue
        can_header = cmd.get("hdr")
        can_filter = cmd.get("rax")
        signals = cmd.get("signals")
        if not isinstance(signals, list):
            continue
        for signal in signals:
            if not isinstance(signal, dict):
                continue
            try:
                pid = _build_custom_pid(
                    signal=signal,
                    mode=mode,
                    query=query,
                    can_header=can_header if isinstance(can_header, str) else None,
                    can_filter=can_filter if isinstance(can_filter, str) else None,
                    repo_cmd=cmd,
                    source=source,
                )
                if pid is not None:
                    custom.append(pid)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Skipping malformed OBDb signal %r in %s %s: %s",
                    signal.get("id", "?"),
                    make,
                    model,
                    err,
                )

    return ProfileConfig(standard_pids=[], custom_pids=_deduplicate_pids(custom))


def _deduplicate_pids(pids: list[CustomPid]) -> list[CustomPid]:
    """Drop exact duplicate PIDs and disambiguate remaining duplicate IDs."""
    result: list[CustomPid] = []
    seen_signatures: set[tuple[Any, ...]] = set()
    used_ids: set[str] = set()

    for pid in pids:
        sig = (
            pid.id,
            pid.mode,
            pid.query,
            pid.can_header,
            pid.can_filter,
            pid.init_extra,
            json.dumps(pid.fmt, sort_keys=True),
        )
        if sig in seen_signatures:
            continue
        seen_signatures.add(sig)

        if pid.id in used_ids:
            base_id = pid.id
            suffix = 2
            while f"{base_id}_{suffix}" in used_ids:
                suffix += 1
            pid.id = f"{base_id}_{suffix}"
        used_ids.add(pid.id)
        result.append(pid)

    return result


def _build_custom_pid(
    *,
    signal: dict[str, Any],
    mode: str,
    query: str,
    can_header: str | None,
    can_filter: str | None,
    repo_cmd: dict[str, Any],
    source: str,
) -> CustomPid | None:
    """Build a :class:`CustomPid` from a single OBDb signal dict."""
    raw_fmt = signal.get("fmt")
    raw_unit = signal.get("unit") or (
        raw_fmt.get("unit") if isinstance(raw_fmt, dict) else None
    )

    fmt = _extract_fmt(signal)
    if fmt is None:
        return None

    can_header, can_filter, is_29bit = _resolve_can_addressing(
        can_header, can_filter, repo_cmd
    )
    init_extra = _build_init_extra(
        signal, repo_cmd, can_header=can_header, is_29bit=is_29bit
    )
    unit = _translate_unit(raw_unit if isinstance(raw_unit, str) else None)
    is_cumulative = _is_cumulative_signal(signal)
    device_class = _translate_device_class(
        signal, fmt, unit, is_cumulative=is_cumulative
    )
    state_class = _translate_state_class(
        signal, fmt, device_class, is_cumulative=is_cumulative
    )

    pid_id = signal.get("id") or f"{mode}:{query}:{signal.get('name', 'unnamed')}"
    return CustomPid(
        id=str(pid_id),
        name=str(signal.get("name") or pid_id),
        mode=mode,
        query=query,
        fmt=fmt,
        can_header=can_header,
        can_filter=can_filter,
        init_extra=init_extra,
        unit=unit,
        device_class=device_class,
        state_class=state_class,
        min_value=as_float(fmt.get("min")),
        max_value=as_float(fmt.get("max")),
        model_years=_extract_model_years(signal, repo_cmd),
        source=source,
    )


class ObdbImporter:
    """Protocol-conforming importer for runtime dispatch."""

    def can_handle(self, raw: object) -> bool:
        """Return True if ``raw`` looks like an OBDb repo signalset or signal list."""
        if isinstance(raw, dict):
            return isinstance(raw.get("commands"), list)
        return (
            isinstance(raw, list)
            and bool(raw)
            and isinstance(raw[0], dict)
            and "fmt" in raw[0]
        )

    def import_profile(self, raw: object) -> ProfileConfig:
        """Translate OBDb repo signalset or signal list into a :class:`ProfileConfig`."""
        if not self.can_handle(raw):
            raise ValueError(
                f"OBDb input must be a repo dict with 'commands' or a non-empty "
                f"signal list with 'fmt', got {type(raw).__name__}"
            )
        if isinstance(raw, dict):
            return import_obdb_profile(repo_default=raw)
        assert isinstance(raw, list)
        return import_obdb_profile(raw)


def _repo_cmd_key(cmd: dict[str, Any]) -> tuple[str, str] | None:
    """Extract normalized ``(mode, pid)`` lookup key from a repo command."""
    cmd_field = cmd.get("cmd")
    if not isinstance(cmd_field, dict) or not cmd_field:
        return None
    for mode, pid in sorted(cmd_field.items()):
        return (str(mode).strip().upper(), str(pid).strip().upper())
    return None


def _find_repo_cmd(
    repo_cmd_map: dict[tuple[str | None, str, str], list[dict[str, Any]]],
    hdr: str | None,
    mode: str,
    query: str,
    selected_year: int | None,
) -> dict[str, Any]:
    """Find the best matching repo command for a legacy matrix signal."""
    hdr_k = hdr.strip().upper() if isinstance(hdr, str) and hdr.strip() else None
    candidates = repo_cmd_map.get((hdr_k, mode, query)) or repo_cmd_map.get(
        (None, mode, query)
    )
    if not candidates:
        return {}
    if selected_year is not None:
        for candidate in candidates:
            if _year_matches_repo(candidate, selected_year):
                return candidate
    return candidates[0]


def _extract_fmt(signal: dict[str, Any]) -> dict[str, Any] | None:
    """Extract and normalize the fmt dict from an OBDb signal."""
    fmt = signal.get("fmt")
    if not isinstance(fmt, dict):
        return None
    result: dict[str, Any] = {}
    bix = fmt.get("bix")
    if bix is None:
        bix = signal.get("bitOffset")
    if bix is None:
        bix = 0
    length = fmt.get("len")
    if length is None:
        length = signal.get("bitLength", 0)

    if (
        not isinstance(bix, int)
        or isinstance(bix, bool)
        or bix < 0
        or not isinstance(length, int)
        or isinstance(length, bool)
    ):
        return None
    if length < 1 or length > 64:
        return None
    result["bix"] = bix
    result["len"] = length
    for key in ("mul", "div", "add", "min", "max", "nullmin", "nullmax"):
        val = fmt.get(key)
        if (
            isinstance(val, (int, float))
            and not isinstance(val, bool)
            and math.isfinite(val)
        ):
            result[key] = val
    if result.get("div") == 0:
        return None
    if "min" in result and "max" in result and result["min"] > result["max"]:
        return None
    for key in ("sign", "blsb"):
        if fmt.get(key):
            result[key] = True
    if isinstance(fmt.get("map"), dict):
        mapped: dict[str, str] = {}
        for k, v in fmt["map"].items():
            key_str = str(k)
            if _INT_KEY_RE.fullmatch(key_str) is None:
                continue
            if isinstance(v, dict):
                raw_val = v.get("value")
                mapped[key_str] = key_str if raw_val is None else str(raw_val)
            else:
                mapped[key_str] = str(v)
        if not mapped:
            return None
        result["map"] = mapped
    elif (
        "min" not in result
        and "max" in result
        and isinstance(result["max"], (int, float))
        and result["max"] > 0
    ):
        # OBDb's scaling schema defaults omitted min to 0 when a positive max
        # bound is present (negative ranges always specify min explicitly).
        result["min"] = 0
    return result


def _extract_mode_query(signal: dict[str, Any]) -> tuple[str, str]:
    """Extract mode and query from an OBDb signal's ``cmd`` field."""
    cmd = signal.get("cmd")
    if not isinstance(cmd, dict) or not cmd:
        return ("", "")
    # cmd is like {"22": "1E3B"} — one key-value pair.
    for mode, pid in cmd.items():
        return (str(mode).strip().upper(), str(pid).strip().upper())
    return ("", "")


def _translate_unit(obdb_unit: str | None) -> str | None:
    """Translate an OBDb unit name to a standard abbreviation."""
    if not obdb_unit or obdb_unit in _OBDB_UNITLESS:
        return None
    return OBDB_UNIT_MAP.get(obdb_unit, obdb_unit)


def _is_cumulative_signal(signal: dict[str, Any]) -> bool:
    """Return True if the OBDb signal represents a cumulative/total counter."""
    suggested = signal.get("suggestedMetric", "")
    if suggested in _CUMULATIVE_SUGGESTED_METRICS:
        return True
    path = str(signal.get("path") or "").lower()
    name = str(signal.get("name") or "").lower()
    combined = f"{path} {name}"
    return "cumulative" in combined or "total" in combined


def _unit_compatible_with_device_class(device_class: str, unit: str | None) -> bool:
    """Return True if ``unit`` is compatible with ``device_class``."""
    allowed = _DEVICE_CLASS_COMPATIBLE_UNITS.get(device_class)
    if allowed is None:
        return True
    return unit is not None and unit in allowed


def _translate_device_class(
    signal: dict[str, Any],
    fmt: dict[str, Any],
    translated_unit: str | None = None,
    *,
    is_cumulative: bool = False,
) -> str | None:
    """Map OBDb suggestedMetric or unit to a valid device_class string."""
    if "map" in fmt:
        return None  # enumerations have no numeric device_class

    suggested = signal.get("suggestedMetric", "")
    if suggested:
        mapped = OBDB_SUGGESTED_METRIC_MAP.get(suggested)
        if mapped:
            if mapped == "energy" and not is_cumulative:
                mapped = "energy_storage"
            if _unit_compatible_with_device_class(mapped, translated_unit):
                return mapped

    if translated_unit is None:
        return None

    # Unit-based fallback (strictly excludes "%" -> "battery" and "kA" -> "current").
    if translated_unit in ("V", "mV", "kV"):
        return "voltage"
    if translated_unit in ("A", "mA"):
        return "current"
    if translated_unit in ("°C", "°F", "K"):
        return "temperature"
    if translated_unit in ("km", "m", "cm", "mm", "mi", "ft", "in", "yd"):
        return "distance"
    if translated_unit in ("km/h", "mph", "m/s"):
        return "speed"
    if translated_unit in ("kPa", "bar", "psi"):
        return "pressure"
    if translated_unit in ("kW", "W", "mW"):
        return "power"
    if translated_unit in ("kWh", "J", "kJ"):
        return "energy" if is_cumulative else "energy_storage"
    if translated_unit in ("L", "gal"):
        return "volume" if is_cumulative else "volume_storage"
    if translated_unit in ("h", "min", "s", "ms"):
        return "duration"
    if translated_unit in ("Hz", "kHz", "MHz", "GHz", "mHz"):
        return "frequency"
    return None


def _translate_state_class(
    signal: dict[str, Any],
    fmt: dict[str, Any],
    device_class: str | None = None,
    *,
    is_cumulative: bool = False,
) -> str | None:
    """Map OBDb signal to a valid state_class string."""
    if "map" in fmt:
        return None  # enumerations have no state_class
    if device_class in ("energy", "volume"):
        return "total_increasing"
    if device_class in ("energy_storage", "volume_storage"):
        return "measurement"
    if is_cumulative and device_class in _TOTAL_INCREASING_DEVICE_CLASSES:
        return "total_increasing"
    return "measurement"


def _resolve_can_addressing(
    header: str | None, receive: str | None, command: dict[str, Any]
) -> tuple[str | None, str | None, bool]:
    """Normalize CAN addressing and expand OBDb's compact 29-bit headers/filters.

    Per OBDb's signalset schema, 4-character hex headers denote 29-bit CAN
    (unless ``proto`` specifies another protocol such as ``14230`` or
    ``9141-2``), expanded as ``<pri><hdr><tst>`` (defaulting to priority
    ``18`` and tester ``F1``). Receive addresses (``rax``) may be a 2-char
    ECU address (expanded to ``<pri>DA<tst><rax>``), up to 6 low hex digits
    under the command's priority, or a full 7-8 digit 29-bit CAN ID.
    """
    protocol = command.get("proto")
    hdr = header.strip().upper() if isinstance(header, str) and header.strip() else None
    rax_clean = (
        receive.strip().upper()
        if isinstance(receive, str) and receive.strip()
        else None
    )

    if not hdr or not is_hex(hdr):
        return hdr, rax_clean, False

    if protocol not in (None, "15765-4-29bit"):
        if rax_clean is not None and not is_hex(rax_clean):
            raise ValueError(f"Invalid hex receive address: {receive!r}")
        return hdr, rax_clean, False

    is_compact_29bit = len(hdr) == 4
    is_full_29bit = len(hdr) == 8
    if not (is_compact_29bit or is_full_29bit):
        if rax_clean is not None and not is_hex(rax_clean):
            raise ValueError(f"Invalid hex receive address: {receive!r}")
        return hdr, rax_clean, False

    pri_raw = command.get("pri")
    tst_raw = command.get("tst")

    if isinstance(pri_raw, str) and pri_raw.strip():
        pri_str = pri_raw.strip()
        if not is_hex(pri_str):
            raise ValueError(f"Invalid hex CAN priority: {pri_raw!r}")
        priority = int(pri_str, 16) & 0x1F
    else:
        priority = int(hdr[:2], 16) & 0x1F if is_full_29bit else 0x18

    if isinstance(tst_raw, str) and tst_raw.strip():
        tst_str = tst_raw.strip()
        if not is_hex(tst_str):
            raise ValueError(f"Invalid hex tester address: {tst_raw!r}")
        tester = int(tst_str, 16) & 0xFF
    else:
        tester = int(hdr[6:], 16) & 0xFF if is_full_29bit else 0xF1

    expanded_header = f"{priority:02X}{hdr}{tester:02X}" if is_compact_29bit else hdr

    expanded_receive: str | None = None
    if rax_clean is not None:
        if not is_hex(rax_clean):
            raise ValueError(f"Invalid hex receive address: {receive!r}")
        value = int(rax_clean, 16)
        if len(rax_clean) <= 2:
            expanded_receive = f"{priority:02X}DA{tester:02X}{value & 0xFF:02X}"
        elif value > 0xFFFFFF or len(rax_clean) >= 7:
            expanded_receive = f"{value & 0x1FFFFFFF:08X}"
        else:
            expanded_receive = f"{(priority << 24) | (value & 0xFFFFFF):08X}"

    return expanded_header, expanded_receive, True


def _build_init_extra(
    signal: dict[str, Any],
    repo_cmd: dict[str, Any],
    *,
    can_header: str | None = None,
    is_29bit: bool = False,
) -> str | None:
    """Build init_extra from protocol, extended addressing (eax), and fcm1."""
    del signal  # reserved for future signal-level init options
    extras: list[str] = []
    if is_29bit:
        extras.append("ATSP7")

    eax: str | None = None
    eax_raw = repo_cmd.get("eax")
    if isinstance(eax_raw, str) and eax_raw.strip():
        eax_clean = eax_raw.strip().upper()
        if not is_hex(eax_clean) or len(eax_clean) != 2:
            raise ValueError(f"Invalid hex extended address: {eax_raw!r}")
        eax = eax_clean
        extras.append(f"ATCEA{eax}")

    if repo_cmd.get("fcm1"):
        if can_header:
            fcsd = f"ATFCSD{eax}300000" if eax else "ATFCSD300000"
            extras.extend([f"ATFCSH{can_header}", fcsd, "ATFCSM1"])
        else:
            extras.append("ATFCSM1")

    return ";".join(extras) if extras else None


def _year_matches_matrix(signal: dict[str, Any], year: int) -> bool:
    """Check if a year falls within the signal's modelYears range."""
    model_years = signal.get("modelYears")
    if not model_years or not isinstance(model_years, list):
        return True  # no year filter → matches all
    valid = [y for y in (_strict_int(v) for v in model_years) if y is not None]
    if not valid:
        return True
    if len(valid) == 1:
        return year == valid[0]
    return valid[0] <= year <= valid[-1]


def _year_matches_repo(repo_cmd: dict[str, Any], year: int) -> bool:
    """Check if a year matches the repo command's ``filter`` specification."""
    cmd_filter = repo_cmd.get("filter")
    if not cmd_filter or not isinstance(cmd_filter, dict):
        return True
    years_list = cmd_filter.get("years")
    if isinstance(years_list, list):
        valid_years = [y for y in (_strict_int(v) for v in years_list) if y is not None]
        if year in valid_years:
            return True
    from_year = _strict_int(cmd_filter.get("from"))
    to_year = _strict_int(cmd_filter.get("to"))
    if from_year is not None and to_year is not None:
        if from_year <= to_year:
            return from_year <= year <= to_year
        return year >= from_year or year <= to_year
    if to_year is not None:
        return year <= to_year
    if from_year is not None:
        return year >= from_year
    return False


def _extract_model_years(
    signal: dict[str, Any], repo_cmd: dict[str, Any]
) -> list[int] | None:
    """Extract model_years from legacy matrix signal or repo filter."""
    model_years = signal.get("modelYears")
    if model_years and isinstance(model_years, list):
        valid = [y for y in (_strict_int(v) for v in model_years) if y is not None]
        if valid:
            return valid
    cmd_filter = repo_cmd.get("filter") if repo_cmd else None
    if cmd_filter and isinstance(cmd_filter, dict):
        extracted = _extract_filter_years(cmd_filter)
        if extracted:
            return extracted
    return None
