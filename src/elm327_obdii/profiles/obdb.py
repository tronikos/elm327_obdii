"""OBDb vehicle profile importer.

Translates OBDb signal definitions (from per-vehicle GitHub repo
``signalsets/v3/default.json`` or legacy ``matrix_data.json`` lists)
into our internal :class:`ProfileConfig`.

OBDb uses a structured ``fmt`` dict for formulas — this maps directly
to our internal representation with no translation loss. The importer
handles:

  - Unit translation (OBDb long names → HA abbreviations)
  - ``suggestedMetric`` → ``device_class`` mapping
  - Year filtering via ``filter`` (repo) or ``modelYears`` (legacy matrix)
  - Receive address (``rax``) from the per-vehicle repo
  - Compact 29-bit CAN addresses with priority and tester overrides
  - Flow control (``fcm1``), including explicit flow-control headers on 29-bit CAN
  - Enumeration signals (``fmt.map``) → string-valued sensors
"""

import logging
from typing import Any

from .._core.elm327_parsing import as_float, is_hex
from .._core.schema import CustomPid, ProfileConfig

_LOGGER = logging.getLogger(__name__)

# OBDb unit name → HA unit abbreviation.
OBDB_UNIT_MAP: dict[str, str] = {
    "ampereHours": "Ah",
    "amps": "A",
    "bars": "bar",
    "celsius": "°C",
    "centimeters": "cm",
    "degrees": "°",
    "fahrenheit": "°F",
    "gallons": "gal",
    "gallonsPerHour": "gal/h",
    "gramsPerLiter": "g/L",
    "gramsPerSecond": "g/s",
    "gravity": "g",
    "hertz": "Hz",
    "hours": "h",
    "joules": "J",
    "kelvin": "K",
    "kiloamps": "kA",
    "kilogramsPerHour": "kg/h",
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
    "megaohms": "MΩ",
    "meters": "m",
    "metersPerSecond": "m/s",
    "metersPerSecondSquared": "m/s²",
    "miles": "mi",
    "milesPerHour": "mph",
    "milesPerKilowattHour": "mi/kWh",
    "milliampereHours": "mAh",
    "milliamps": "mA",
    "millimeters": "mm",
    "milliohms": "mΩ",
    "milliseconds": "ms",
    "millivolts": "mV",
    "milliwatts": "mW",
    "minutes": "min",
    "newtonMeters": "N·m",
    "newtonmeters": "N·m",
    "ohms": "Ω",
    "percent": "%",
    "powerSteeringAngle": "°",
    "psi": "psi",
    "revolutionsPerMinute": "rpm",
    "rpm": "rpm",
    "seconds": "s",
    "volts": "V",
    "watts": "W",
}

# OBDb dimensionless / non-unit markers that map to None in HA.
_OBDB_UNITLESS: frozenset[str] = frozenset(
    {"", "none", "None", "scalar", "unknown", "normal"}
)

# OBDb suggestedMetric → our device_class string.
OBDB_SUGGESTED_METRIC_MAP: dict[str, str] = {
    "stateOfCharge": "battery",
    "odometer": "distance",
    "electricRange": "distance",
    "vehicleSpeed": "speed",
    "fuelLevel": "battery",
    "batteryVoltage": "voltage",
    "starterBatteryVoltage": "voltage",
    "batteryCurrent": "current",
    "batteryTemperature": "temperature",
    "ambientTemperature": "temperature",
    "engineCoolantTemperature": "temperature",
    "power": "power",
    "energy": "energy",
}


def _strict_int(val: Any) -> int | None:
    """Return ``val`` if it is an ``int`` (excluding ``bool``), else ``None``."""
    return val if isinstance(val, int) and not isinstance(val, bool) else None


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
        years_list = cmd_filter.get("years")
        if isinstance(years_list, list):
            for y in years_list:
                year_int = _strict_int(y)
                if year_int is not None:
                    years.add(year_int)
        from_year = _strict_int(cmd_filter.get("from"))
        to_year = _strict_int(cmd_filter.get("to"))
        if from_year is not None and to_year is not None:
            if from_year < to_year and to_year - from_year <= 50:
                years.update(range(from_year, to_year + 1))
            else:
                years.add(from_year)
                years.add(to_year)
        elif from_year is not None:
            years.add(from_year)
        elif to_year is not None:
            years.add(to_year)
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
            ``hdr``, ``rax``, ``fcm1``, and ``filter``.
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
        make = matrix_signals[0].get("make", "")
        model = matrix_signals[0].get("model", "")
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

    # Build a lookup from repo commands for rax/fcm1/filter.
    repo_cmd_map: dict[str, dict[str, Any]] = {}
    if repo_default and isinstance(repo_default.get("commands"), list):
        for cmd in repo_default["commands"]:
            if not isinstance(cmd, dict):
                continue
            key = _repo_cmd_key(cmd)
            if key:
                repo_cmd_map[key] = cmd

    custom: list[CustomPid] = []
    for signal in matrix_signals:
        try:
            # Year filter (matrix modelYears).
            if selected_year is not None and not _year_matches_matrix(
                signal, selected_year
            ):
                continue

            mode, query = _extract_mode_query(signal)
            if not mode:
                continue

            # Look up repo-level rax/fcm1/filter.
            repo_cmd = repo_cmd_map.get(f"{mode}{query}", {})
            if repo_cmd:
                if selected_year is not None and not _year_matches_repo(
                    repo_cmd, selected_year
                ):
                    continue

            pid = _build_custom_pid(
                signal=signal,
                mode=mode,
                query=query,
                can_header=signal.get("hdr"),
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

    return ProfileConfig(standard_pids=[], custom_pids=custom)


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
                    can_header=can_header,
                    can_filter=can_filter,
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

    return ProfileConfig(standard_pids=[], custom_pids=custom)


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
    device_class = _translate_device_class(
        signal, fmt, raw_unit if isinstance(raw_unit, str) else ""
    )
    state_class = _translate_state_class(signal, fmt)

    pid_id = signal.get("id") or f"{mode}:{query}:{signal.get('name', 'unnamed')}"
    return CustomPid(
        id=pid_id,
        name=signal.get("name") or pid_id,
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
            and "fmt" in (raw[0] if isinstance(raw[0], dict) else {})
        )

    def import_profile(self, raw: object) -> ProfileConfig:
        """Translate OBDb repo signalset or signal list into a :class:`ProfileConfig`."""
        if isinstance(raw, dict):
            return import_obdb_profile(repo_default=raw)
        if isinstance(raw, list):
            return import_obdb_profile(raw)
        raise TypeError(
            f"OBDb input must be a repo dict or signal list, got {type(raw).__name__}"
        )


def _repo_cmd_key(cmd: dict[str, Any]) -> str | None:
    """Build a lookup key from a repo command's ``cmd`` field."""
    cmd_field = cmd.get("cmd")
    if not isinstance(cmd_field, dict):
        return None
    parts = []
    for mode, pid in sorted(cmd_field.items()):
        parts.append(f"{mode}{pid}")
    return parts[0] if parts else None


def _extract_fmt(signal: dict[str, Any]) -> dict[str, Any] | None:
    """Extract and normalize the fmt dict from an OBDb signal."""
    fmt = signal.get("fmt")
    if not isinstance(fmt, dict):
        return None
    result: dict[str, Any] = {}
    bix = fmt.get("bix", signal.get("bitOffset", 0))
    length = fmt.get("len", signal.get("bitLength", 0))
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
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            result[key] = val
    if result.get("div") == 0:
        return None
    for key in ("sign", "blsb"):
        if fmt.get(key):
            result[key] = True
    if isinstance(fmt.get("map"), dict):
        mapped: dict[str, str] = {}
        for k, v in fmt["map"].items():
            key_str = str(k)
            if not key_str.lstrip("-").isdigit():
                continue
            mapped[key_str] = (
                str(v.get("value", key_str)) if isinstance(v, dict) else str(v)
            )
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
        return (str(mode).upper(), str(pid).upper())
    return ("", "")


def _translate_unit(obdb_unit: str | None) -> str | None:
    """Translate an OBDb unit name to an HA abbreviation."""
    if not obdb_unit or obdb_unit in _OBDB_UNITLESS:
        return None
    return OBDB_UNIT_MAP.get(obdb_unit, obdb_unit)


def _translate_device_class(
    signal: dict[str, Any], fmt: dict[str, Any], raw_unit: str = ""
) -> str | None:
    """Map OBDb suggestedMetric or unit to our device_class string."""
    if "map" in fmt:
        return None  # enumerations have no device_class
    suggested = signal.get("suggestedMetric", "")
    if suggested:
        mapped = OBDB_SUGGESTED_METRIC_MAP.get(suggested)
        if mapped:
            return mapped
    # Fall back to unit-based heuristic.
    unit = raw_unit or signal.get("unit", "")
    if unit in ("volts", "millivolts", "kilovolts"):
        return "voltage"
    if unit in ("amps", "milliamps", "kiloamps"):
        return "current"
    if unit in ("celsius", "fahrenheit", "kelvin"):
        return "temperature"
    if unit in ("kilometers", "miles"):
        return "distance"
    if unit in ("kilometersPerHour", "milesPerHour"):
        return "speed"
    if unit == "percent":
        return "battery"
    if unit == "kilowattHours":
        return "energy"
    if unit in ("kilowatts", "watts", "milliwatts"):
        return "power"
    return None


def _translate_state_class(signal: dict[str, Any], fmt: dict[str, Any]) -> str | None:
    """Map OBDb signal to our state_class string."""
    if "map" in fmt:
        return None  # enumerations have no state_class
    suggested = signal.get("suggestedMetric", "")
    if suggested == "odometer":
        return "total_increasing"
    path = signal.get("path", "")
    if (
        "Cumulative" in path
        or "cumulative" in path
        or "Total" in path
        or "total" in path
    ):
        return "total_increasing"
    return "measurement"


def _resolve_can_addressing(
    header: str | None, receive: str | None, command: dict[str, Any]
) -> tuple[str | None, str | None, bool]:
    """Expand OBDb's compact 29-bit CAN header and receive filter.

    Per OBDb's signalset schema, 4-character hex headers denote 29-bit CAN
    (unless ``proto`` specifies another protocol such as ``14230`` or
    ``9141-2``), expanded as ``<pri><hdr><tst>`` (defaulting to priority
    ``18`` and tester ``F1``). Receive addresses (``rax``) may be a 2-char
    ECU address (expanded to ``<pri>DA<tst><rax>``), up to 6 low hex digits
    under the command's priority, or a full 7-8 digit 29-bit CAN ID.
    """
    protocol = command.get("proto")
    hdr = header.strip().upper() if isinstance(header, str) else None
    if not hdr or not is_hex(hdr):
        return header, receive, False

    if protocol not in (None, "15765-4-29bit"):
        return header, receive, False

    is_compact_29bit = len(hdr) == 4
    is_full_29bit = len(hdr) == 8
    if not (is_compact_29bit or is_full_29bit):
        return header, receive, False

    pri_raw = command.get("pri")
    tst_raw = command.get("tst")
    priority = (
        int(pri_raw.strip(), 16) & 0x1F
        if isinstance(pri_raw, str) and pri_raw.strip()
        else (int(hdr[:2], 16) & 0x1F if is_full_29bit else 0x18)
    )
    tester = (
        int(tst_raw.strip(), 16) & 0xFF
        if isinstance(tst_raw, str) and tst_raw.strip()
        else (int(hdr[6:], 16) & 0xFF if is_full_29bit else 0xF1)
    )
    expanded_header = f"{priority:02X}{hdr}{tester:02X}" if is_compact_29bit else hdr

    expanded_receive: str | None = receive
    if isinstance(receive, str):
        rax = receive.strip().upper()
        if not rax:
            expanded_receive = None
        else:
            value = int(rax, 16)
            if len(rax) <= 2:
                expanded_receive = f"{priority:02X}DA{tester:02X}{value & 0xFF:02X}"
            elif value > 0xFFFFFF or len(rax) >= 7:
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
    """Build init_extra from protocol, repo-level fcm1, and other flags."""
    extras: list[str] = []
    if is_29bit:
        extras.append("ATSP7")
    if repo_cmd.get("fcm1"):
        if is_29bit and can_header:
            extras.extend([f"ATFCSH{can_header}", "ATFCSD300000", "ATFCSM1"])
        else:
            extras.append("ATFCSM1")
    # Could add more repo-level init here in the future.
    return ";".join(extras) if extras else None


def _year_matches_matrix(signal: dict[str, Any], year: int) -> bool:
    """Check if a year falls within the signal's modelYears range."""
    model_years = signal.get("modelYears")
    if not model_years or not isinstance(model_years, list):
        return True  # no year filter → matches all
    if len(model_years) == 1:
        return year == int(model_years[0])
    if len(model_years) >= 2:
        return int(model_years[0]) <= year <= int(model_years[-1])
    return True


def _year_matches_repo(repo_cmd: dict[str, Any], year: int) -> bool:
    """Check if a year matches the repo command's ``filter`` specification."""
    cmd_filter = repo_cmd.get("filter")
    if not cmd_filter or not isinstance(cmd_filter, dict):
        return True
    years_list = cmd_filter.get("years")
    if isinstance(years_list, list) and year in years_list:
        return True
    from_year = _strict_int(cmd_filter.get("from"))
    to_year = _strict_int(cmd_filter.get("to"))
    if from_year is not None and to_year is not None:
        if from_year < to_year:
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
        return [int(y) for y in model_years if isinstance(y, int)]
    cmd_filter = repo_cmd.get("filter") if repo_cmd else None
    if cmd_filter and isinstance(cmd_filter, dict):
        years = cmd_filter.get("years")
        if years and isinstance(years, list):
            return [int(y) for y in years if isinstance(y, int)]
    return None
