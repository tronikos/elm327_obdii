"""WiCAN vehicle profile importer.

Translates the upstream WiCAN JSON schema (used by the meatpiHQ/wican-fw
project) into our internal :class:`ProfileConfig`.

The WiCAN schema has this shape::

    {
      "car_model": "VW: e-Golf 2019 (Custom)",
      "init": "ATSP6;ATST96;",
      "pids": [
        {
          "pid": "22028C1",          # first 2 chars = mode, rest = pid hex
          "pid_init": "ATSH7E5;ATCRA7ED;",
          "parameters": [
            {"name": "SOC BMS", "expression": "B4/2.5", "unit": "%", "class": "battery"}
          ]
        }
      ]
    }

This importer is the ONLY place in the codebase that knows the WiCAN
shape. Reverse de-duplication runs here: any PID on default CAN
addressing whose ``(mode, query)`` maps to a known Mode 01 standard
command is promoted to ``standard_pids`` and dropped from
``custom_pids``.

Formula translation converts WiCAN linear expressions into structured
``fmt`` dicts. WiCAN formulas operate on the raw ELM327 "dirty array"
(including PCI, mode echo, PID echo, and ISO-TP Consecutive Frame PCI
bytes); ``fmt.bix`` is relative to the clean payload (data bytes only).
The translator handles both single-frame and multi-frame ISO-TP offsets,
converts WiCAN's LSB=0 bit numbering (``B<n>:<bit>``) to Motorola MSB=0
(``7 - bit``), and supports parenthesized linear expressions as well as
big-endian and little-endian multi-byte words.

Formulas that cannot be expressed as a single contiguous bit field with
linear scaling (e.g. multi-field products, non-contiguous bytes, or
non-linear math) are skipped with a warning.
"""

from dataclasses import dataclass
import logging
import math
import re
from typing import Any

from obdii import commands

from .._core.elm327_parsing import as_float, is_hex
from .._core.schema import CustomPid, ProfileConfig
from .._core.standard_pids import is_supported_pids_bitmap

_LOGGER = logging.getLogger(__name__)

# WiCAN dirty-array single-frame header size per mode.
# Mode 01/02/09/1A/21: dirty[0]=PCI, dirty[1]=mode echo, dirty[2]=PID → 3 bytes
# Mode 22: dirty[0]=PCI, dirty[1]=mode echo, dirty[2:4]=PID echo → 4 bytes
_DIRTY_HEADER_SIZE: dict[str, int] = {
    "01": 3,
    "02": 3,
    "09": 3,
    "1A": 3,
    "21": 3,
    "22": 4,
}

# Expected PID hex length per mode (used to detect trailing ELM327 frame counts).
_MODE_PID_HEX_LEN: dict[str, int] = {
    "01": 2,
    "02": 2,
    "09": 2,
    "1A": 2,
    "21": 2,
    "22": 4,
}

_RE_BYTE_INDEX = re.compile(r"[BS](\d+)")

# Tokenizer for WiCAN formula expressions.
_TOKEN_RE = re.compile(
    r"""
    (?P<SLICE>\[[BS]\d+:[BS]\d+\])
    | (?P<BIT>[BS]\d+:\d+)
    | (?P<BYTE>[BS]\d+)
    | (?P<SHIFT><<|>>)
    | (?P<NUM>\d+(?:\.\d+)?|\.\d+)
    | (?P<OP>[+\-*/()])
    """,
    re.VERBOSE,
)

# Unitless markers that normalize to None.
_WICAN_UNITLESS: frozenset[str] = frozenset({"", "none", "None"})

# Valid HA SensorDeviceClass values and compatible units for WiCAN normalization.
_WICAN_DEVICE_CLASS_UNITS: dict[str, frozenset[str]] = {
    "battery": frozenset({"%"}),
    "carbon_dioxide": frozenset({"ppm"}),
    "current": frozenset({"A", "mA", "μA", "µA"}),
    "distance": frozenset({"km", "m", "cm", "mm", "mi", "ft", "in", "yd", "nmi"}),
    "duration": frozenset({"d", "h", "min", "s", "ms", "μs", "µs"}),
    "energy": frozenset({"kWh", "Wh", "mWh", "MWh", "GWh", "J", "kJ", "MJ", "GJ"}),
    "energy_storage": frozenset(
        {"kWh", "Wh", "mWh", "MWh", "GWh", "J", "kJ", "MJ", "GJ"}
    ),
    "frequency": frozenset({"Hz", "kHz", "MHz", "GHz", "mHz"}),
    "humidity": frozenset({"%"}),
    "power": frozenset({"W", "kW", "mW", "MW", "GW", "TW"}),
    "pressure": frozenset({"kPa", "bar", "psi", "Pa", "hPa", "mbar"}),
    "speed": frozenset({"km/h", "mph", "m/s"}),
    "temperature": frozenset({"°C", "°F", "K"}),
    "voltage": frozenset({"V", "mV", "kV", "MV", "μV", "µV"}),
    "volume": frozenset({"L", "mL", "gal", "m³", "ft³"}),
    "volume_storage": frozenset({"L", "mL", "gal", "m³", "ft³"}),
}

_TOTAL_INCREASING_DEVICE_CLASSES: frozenset[str | None] = frozenset(
    {None, "distance", "duration", "energy", "volume"}
)


def import_wican_profile(raw: dict[str, Any]) -> ProfileConfig:
    """Translate a WiCAN profile dict into a :class:`ProfileConfig`.

    Never raises on a single bad PID or parameter — skips it and
    continues so one malformed entry doesn't lose the whole profile.
    Raises :class:`TypeError` only if ``raw`` is not a dict at all.
    """
    if not isinstance(raw, dict):
        raise TypeError(f"WiCAN profile must be a dict, got {type(raw).__name__}")

    raw_model = raw.get("car_model")
    car_model = raw_model if isinstance(raw_model, str) and raw_model else "unknown"
    standard: set[str] = set()
    custom: list[CustomPid] = []
    used_ids: set[str] = set()

    prof_init = _parse_init_commands(raw.get("init"))

    pids_raw = raw.get("pids")
    if not isinstance(pids_raw, list):
        return ProfileConfig(standard_pids=[], custom_pids=[])

    for block in pids_raw:
        try:
            if not isinstance(block, dict):
                continue
            mode, query = _split_wican_command(block.get("pid", ""))
            if not mode:
                continue

            blk_init = _parse_init_commands(block.get("pid_init"))
            header = (
                blk_init.header if blk_init.header is not None else prof_init.header
            )
            if blk_init.filter_specified:
                can_filter = blk_init.can_filter
            elif blk_init.header is not None and blk_init.header != prof_init.header:
                # pid_init switched to a different ECU without specifying ATCRA;
                # do not inherit the profile-level receive filter for another ECU.
                can_filter = None
            else:
                can_filter = prof_init.can_filter
            priority = (
                blk_init.priority
                if blk_init.priority is not None
                else prof_init.priority
            )

            extra_cmds = _merge_init_commands(
                list(prof_init.extras), list(blk_init.extras)
            )
            if priority is not None:
                if header is not None and len(header) == 6:
                    header = f"{priority}{header}"
                else:
                    extra_cmds = _merge_init_commands(extra_cmds, [f"ATCP{priority}"])

            extra_init = ";".join(extra_cmds) if extra_cmds else None

            # Promote Mode 01 standard PIDs only when using default addressing.
            if header is None and can_filter is None:
                std_name = _match_standard_pid(mode, query)
                if std_name:
                    standard.add(std_name)
                    continue

            params = _iter_parameters(block.get("parameters"))
            is_multiframe = _block_is_multiframe(mode, query, params)

            for param_idx, param in enumerate(params):
                try:
                    fmt = _parse_wican_formula_to_fmt(
                        param.get("expression", ""),
                        mode,
                        is_multiframe=is_multiframe,
                    )
                    if fmt is None:
                        _LOGGER.warning(
                            "Skipping WiCAN PID %s param %r in profile %r: "
                            "formula %r cannot be expressed as fmt (non-contiguous "
                            "or multi-field)",
                            mode + query,
                            param.get("name"),
                            car_model,
                            param.get("expression"),
                        )
                        continue
                    raw_name = param.get("name")
                    pid_name = (
                        raw_name
                        if isinstance(raw_name, str) and raw_name
                        else f"{mode}{query}"
                    )
                    pid_id = _unique_pid_id(
                        mode=mode,
                        query=query,
                        pid_name=pid_name,
                        param_idx=param_idx,
                        header=header,
                        used_ids=used_ids,
                    )
                    unit = _normalize_unit(param.get("unit"))
                    device_class, state_class = _normalize_metadata(
                        name=pid_name,
                        unit=unit,
                        raw_class=param.get("class"),
                        raw_state_class=param.get("state_class"),
                    )
                    custom.append(
                        CustomPid(
                            id=pid_id,
                            name=pid_name,
                            mode=mode,
                            query=query,
                            fmt=fmt,
                            can_header=header,
                            can_filter=can_filter,
                            init_extra=extra_init,
                            unit=unit,
                            device_class=device_class,
                            state_class=state_class,
                            min_value=as_float(param.get("min")),
                            max_value=as_float(param.get("max")),
                            source=f"import:wican:{car_model}",
                        )
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning(
                        "Skipping malformed WiCAN param %r in PID %s of %r: %s",
                        param.get("name"),
                        mode + query,
                        car_model,
                        err,
                    )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Skipping malformed WiCAN PID block in profile %r: %s", car_model, err
            )

    return ProfileConfig(
        standard_pids=sorted(standard),
        custom_pids=custom,
    )


class WicanImporter:
    """Protocol-conforming importer for runtime dispatch."""

    def can_handle(self, raw: object) -> bool:
        """Return True if ``raw`` looks like a WiCAN profile dict."""
        if not isinstance(raw, dict):
            return False
        if "pids" in raw:
            return isinstance(raw["pids"], list)
        return isinstance(raw.get("car_model"), str)

    def import_profile(self, raw: object) -> ProfileConfig:
        """Translate a WiCAN profile dict into a :class:`ProfileConfig`."""
        if not self.can_handle(raw):
            raise ValueError(
                f"WiCAN profile must be a dict with 'pids' list or 'car_model', "
                f"got {type(raw).__name__}"
            )
        assert isinstance(raw, dict)
        return import_wican_profile(raw)


def _unique_pid_id(
    *,
    mode: str,
    query: str,
    pid_name: str,
    param_idx: int,
    header: str | None,
    used_ids: set[str],
) -> str:
    """Build a unique CustomPid ID, disambiguating collisions across ECUs."""
    base_id = f"{mode}:{query}:{pid_name}:{param_idx}"
    if base_id not in used_ids:
        used_ids.add(base_id)
        return base_id
    if header:
        hdr_id = f"{header}:{base_id}"
        if hdr_id not in used_ids:
            used_ids.add(hdr_id)
            return hdr_id
    suffix = 2
    while f"{base_id}:{suffix}" in used_ids:
        suffix += 1
    candidate = f"{base_id}:{suffix}"
    used_ids.add(candidate)
    return candidate


def _normalize_unit(raw_unit: object) -> str | None:
    """Normalize a WiCAN unit string, turning unitless markers into None."""
    if not isinstance(raw_unit, str):
        return None
    stripped = raw_unit.strip()
    if stripped in _WICAN_UNITLESS:
        return None
    return stripped


def _normalize_metadata(
    *,
    name: str,
    unit: str | None,
    raw_class: object,
    raw_state_class: object,
) -> tuple[str | None, str | None]:
    """Normalize WiCAN class/state_class into valid device_class and state_class."""
    cls_str = raw_class.strip().lower() if isinstance(raw_class, str) else ""
    sc_str = raw_state_class.strip().lower() if isinstance(raw_state_class, str) else ""
    name_lower = name.lower()
    is_cumulative = (
        "odometer" in name_lower or "total" in name_lower or "cumulative" in name_lower
    )

    device_class: str | None = None
    if cls_str and cls_str not in ("none", "percentage", "battery_charging", "plug"):
        candidate = cls_str
        # WiCAN occasionally tags voltage sensors with class="battery" and unit="V".
        if candidate == "battery" and unit in ("V", "mV", "kV"):
            candidate = "voltage"
        elif candidate == "energy" and not is_cumulative:
            candidate = "energy_storage"
        elif candidate == "volume" and not is_cumulative:
            candidate = "volume_storage"

        allowed = _WICAN_DEVICE_CLASS_UNITS.get(candidate)
        if allowed is not None and unit is not None and unit in allowed:
            device_class = candidate

    state_class: str | None
    if sc_str and sc_str != "none":
        state_class = sc_str
    elif device_class in ("energy", "volume"):
        state_class = "total_increasing"
    elif device_class in ("energy_storage", "volume_storage"):
        state_class = "measurement"
    elif is_cumulative and device_class in _TOTAL_INCREASING_DEVICE_CLASSES:
        state_class = "total_increasing"
    else:
        state_class = "measurement"

    return device_class, state_class


def _split_wican_command(raw: Any) -> tuple[str, str]:
    """Split a WiCAN ``pid`` field like ``'22028C1'`` into ``('22', '028C1')``."""
    if not isinstance(raw, str):
        return ("", "")
    s = raw.strip().upper()
    if len(s) < 3 or not is_hex(s):
        return ("", "")
    return (s[:2], s[2:])


@dataclass(frozen=True)
class _ParsedInit:
    """Structured result of parsing a semicolon-delimited WiCAN AT init string."""

    header: str | None = None
    can_filter: str | None = None
    filter_specified: bool = False
    priority: str | None = None
    extras: tuple[str, ...] = ()


def _parse_init_commands(raw: object) -> _ParsedInit:
    """Parse a semicolon-delimited AT init string into structured fields.

    Splits on ``;`` and matches exact command prefixes (``ATSH``, ``ATCRA``,
    ``ATCP``, ``ATH0``, ``ATS0``) so hex arguments starting with ``A-F``
    (e.g. ``ATSHFC007B``, ``ATSHDA01F1``, ``ATTAF1``) are never mangled.
    Non-AT commands (e.g. STN ``STCAFCP``) and ``ATH0``/``ATS0`` are filtered.
    Tracks ``filter_specified`` so bare ``ATCRA`` (explicit filter clear) is
    distinguishable from omitting ``ATCRA`` altogether.
    """
    if not isinstance(raw, str) or not raw.strip():
        return _ParsedInit()

    header: str | None = None
    can_filter: str | None = None
    filter_specified = False
    priority: str | None = None
    extras: list[str] = []

    for part in raw.split(";"):
        stripped = part.strip()
        if not stripped:
            continue
        if "\r" in stripped or "\n" in stripped:
            _LOGGER.warning("Filtering init command with control characters: %r", part)
            continue
        compact = re.sub(r"\s+", "", stripped).upper()
        if not compact.startswith("AT") or len(compact) <= 2:
            _LOGGER.debug("Filtering non-AT init command: %r", stripped)
            continue
        if compact in ("ATH0", "ATS0"):
            _LOGGER.warning(
                "Filtering %s from init string (headers/spaces off break the "
                "response parser): %r",
                compact,
                raw,
            )
            continue
        if compact.startswith("ATSH"):
            arg = compact[4:]
            if arg and is_hex(arg):
                header = arg
            continue
        if compact.startswith("ATCRA"):
            arg = compact[5:]
            if not arg:
                can_filter = None
                filter_specified = True
            elif is_hex(arg):
                can_filter = arg
                filter_specified = True
            continue
        if compact.startswith("ATCP"):
            arg = compact[4:]
            if arg and is_hex(arg) and len(arg) <= 2:
                priority = arg.zfill(2)
            continue
        extras.append(compact)

    return _ParsedInit(
        header=header,
        can_filter=can_filter,
        filter_specified=filter_specified,
        priority=priority,
        extras=tuple(extras),
    )


def _parse_pid_init(raw: str | None) -> tuple[str | None, str | None, str | None]:
    """Parse a WiCAN ``pid_init`` string into ``(header, filter, extra_init)``."""
    parsed = _parse_init_commands(raw)
    header = parsed.header
    extras = list(parsed.extras)
    if parsed.priority is not None:
        if header is not None and len(header) == 6:
            header = f"{parsed.priority}{header}"
        else:
            extras = [*extras, f"ATCP{parsed.priority}"]
    return (header, parsed.can_filter, ";".join(extras) if extras else None)


def _merge_init_commands(base: list[str], override: list[str]) -> list[str]:
    """Merge two normalized AT command lists, letting overrides supersede protocol."""
    override_has_proto = any(cmd.startswith(("ATSP", "ATTP")) for cmd in override)
    seen: set[str] = set()
    merged: list[str] = []
    for cmd in base:
        if override_has_proto and cmd.startswith(("ATSP", "ATTP")):
            continue
        if cmd in seen:
            continue
        seen.add(cmd)
        merged.append(cmd)
    for cmd in override:
        if cmd in seen:
            continue
        seen.add(cmd)
        merged.append(cmd)
    return merged


def _merge_init_strings(a: str, b: str | None) -> str | None:
    """Merge two init strings, preserving order and dropping duplicates."""
    parsed_a = _parse_init_commands(a)
    parsed_b = _parse_init_commands(b)
    merged = _merge_init_commands(list(parsed_a.extras), list(parsed_b.extras))
    return ";".join(merged) if merged else None


def _iter_parameters(raw: object) -> list[dict[str, Any]]:
    """Normalize the ``parameters`` field to a list of dicts."""
    if isinstance(raw, list):
        return [p for p in raw if isinstance(p, dict)]
    if isinstance(raw, dict):
        return [
            {"name": k, "expression": v} for k, v in raw.items() if isinstance(v, str)
        ]
    return []


def _match_standard_pid(mode: str, query: str) -> str | None:
    """If ``(mode, query)`` is a known Mode 01 standard PID, return its name."""
    if mode != "01":
        return None
    pid_hex = query[:2]
    try:
        pid_int = int(pid_hex, 16)
    except ValueError:
        return None
    try:
        cmd = commands[1][pid_int]
    except KeyError:
        return None
    if cmd is None or cmd.name == "Unnamed":
        return None
    if is_supported_pids_bitmap(cmd.name):
        return None
    return cmd.name


def _block_is_multiframe(mode: str, query: str, params: list[dict[str, Any]]) -> bool:
    """Return True if a WiCAN PID block operates on a multi-frame ISO-TP response."""
    header_size = _DIRTY_HEADER_SIZE.get(mode, 4)
    has_high_index = False
    has_sf_first_byte = False
    for param in params:
        expr = param.get("expression")
        if not isinstance(expr, str):
            continue
        for match in _RE_BYTE_INDEX.finditer(expr):
            idx = int(match.group(1))
            if idx >= 8:
                has_high_index = True
            elif idx == header_size:
                has_sf_first_byte = True

    if has_high_index:
        return True
    if has_sf_first_byte:
        # In multi-frame ISO-TP the byte at header_size is the last PID echo byte,
        # never payload data; referencing it means a single-frame response (e.g.
        # multi-ECU Mode 01 "015B2" where trailing "2" is ECU reply count).
        return False

    pid_len = _MODE_PID_HEX_LEN.get(mode, 4)
    if len(query) == pid_len + 1 and is_hex(query[pid_len]):
        frame_count = int(query[pid_len], 16)
        if frame_count >= 2:
            return True
    return False


def _dirty_to_clean_byte(
    dirty_index: int, header_size: int, *, is_multiframe: bool
) -> int | None:
    """Convert a WiCAN dirty-array byte index to a clean-payload byte index.

    Returns ``None`` if ``dirty_index`` falls within the response header
    (PCI/mode/PID echo) or lands on an ISO-TP Consecutive Frame PCI byte
    (indices 8, 16, 24, ... in multi-frame responses).
    """
    if dirty_index < 0:
        return None
    if not is_multiframe:
        clean_index = dirty_index - header_size
        return clean_index if clean_index >= 0 else None

    # Multi-frame ISO-TP (8 bytes/CAN frame):
    #   Frame 0 (indices 0..7): [10, LL, mode_echo, pid..., data...]
    #     header occupies (header_size + 1) bytes due to the 2-byte FF PCI.
    #   Frame f >= 1 (indices 8*f .. 8*f+7): [2x, data...]
    #     index 8*f is the CF PCI byte; the remaining 7 bytes are data.
    ff_header = header_size + 1
    if dirty_index < 8:
        clean_index = dirty_index - ff_header
        return clean_index if clean_index >= 0 else None

    frame = dirty_index // 8
    pos = dirty_index % 8
    if pos == 0:
        return None  # CF PCI byte (0x21, 0x22, ...)
    ff_data_bytes = 8 - ff_header
    return ff_data_bytes + (frame - 1) * 7 + (pos - 1)


def _dirty_to_bix(
    dirty_index: int, header_size: int, *, is_multiframe: bool = False
) -> int | None:
    """Convert a dirty-array byte index to a clean-payload bit offset, or None."""
    clean_index = _dirty_to_clean_byte(
        dirty_index, header_size, is_multiframe=is_multiframe
    )
    return clean_index * 8 if clean_index is not None else None


# ---------------------------------------------------------------------------
# Affine expression parser for WiCAN formulas
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Const:
    """Constant numeric value."""

    value: float


@dataclass(frozen=True)
class _LinearField:
    """A single bitfield with exact linear scaling ``raw * mul / div + add``."""

    bix: int
    length: int
    signed: bool
    blsb: bool
    mul: float = 1.0
    div: float = 1.0
    add: float = 0.0
    # True while no scaling or offset has been applied yet (allows >> on bitfields).
    is_raw: bool = True


@dataclass(frozen=True)
class _ByteLinear:
    """Linear combination of clean-payload bytes: ``(sum w_i * B_i) * mul / div + add``."""

    weights: dict[int, float]
    signed_bytes: dict[int, bool]
    mul: float = 1.0
    div: float = 1.0
    add: float = 0.0


type _ExprVal = _Const | _LinearField | _ByteLinear


def _tokenize_expr(s: str) -> list[tuple[str, str]] | None:
    """Tokenize a whitespace-stripped WiCAN expression. Returns None on bad chars."""
    tokens: list[tuple[str, str]] = []
    pos = 0
    length = len(s)
    while pos < length:
        match = _TOKEN_RE.match(s, pos)
        if not match or match.lastgroup is None:
            return None
        tokens.append((match.lastgroup, match.group(0)))
        pos = match.end()
    return tokens


class _ExprParser:
    """Recursive-descent parser evaluating linear WiCAN expressions."""

    def __init__(
        self,
        tokens: list[tuple[str, str]],
        header_size: int,
        *,
        is_multiframe: bool,
    ) -> None:
        self._tokens = tokens
        self._pos = 0
        self._header_size = header_size
        self._is_multiframe = is_multiframe

    def parse(self) -> _ExprVal | None:
        """Parse the full token stream into an expression value, or None."""
        val = self._parse_add()
        if val is None or self._pos != len(self._tokens):
            return None
        return val

    def _peek(self) -> tuple[str, str] | None:
        if self._pos < len(self._tokens):
            return self._tokens[self._pos]
        return None

    def _consume(self) -> tuple[str, str]:
        tok = self._tokens[self._pos]
        self._pos += 1
        return tok

    def _parse_add(self) -> _ExprVal | None:
        left = self._parse_shift()
        if left is None:
            return None
        while (tok := self._peek()) is not None and tok in (("OP", "+"), ("OP", "-")):
            _, op = self._consume()
            right = self._parse_shift()
            if right is None:
                return None
            left = _combine_add_sub(left, right, op)
            if left is None:
                return None
        return left

    def _parse_shift(self) -> _ExprVal | None:
        left = self._parse_mul()
        if left is None:
            return None
        while (tok := self._peek()) is not None and tok[0] == "SHIFT":
            _, op = self._consume()
            right = self._parse_mul()
            if right is None:
                return None
            left = _combine_shift(left, right, op)
            if left is None:
                return None
        return left

    def _parse_mul(self) -> _ExprVal | None:
        left = self._parse_unary()
        if left is None:
            return None
        while (tok := self._peek()) is not None and tok in (("OP", "*"), ("OP", "/")):
            _, op = self._consume()
            right = self._parse_unary()
            if right is None:
                return None
            left = _combine_mul_div(left, right, op)
            if left is None:
                return None
        return left

    def _parse_unary(self) -> _ExprVal | None:
        tok = self._peek()
        if tok in (("OP", "+"), ("OP", "-")):
            _, op = self._consume()
            operand = self._parse_unary()
            if operand is None:
                return None
            return operand if op == "+" else _negate(operand)
        return self._parse_primary()

    def _parse_primary(self) -> _ExprVal | None:
        tok = self._peek()
        if tok is None:
            return None
        kind, text = tok
        if kind == "OP" and text == "(":
            self._consume()
            inner = self._parse_add()
            if inner is None:
                return None
            closing = self._peek()
            if closing != ("OP", ")"):
                return None
            self._consume()
            return inner

        self._consume()
        if kind == "NUM":
            try:
                num = float(text)
            except ValueError:
                return None
            return _Const(num) if math.isfinite(num) else None

        if kind == "SLICE":
            return self._parse_slice_token(text)

        if kind == "BIT":
            return self._parse_bit_token(text)

        if kind == "BYTE":
            return self._parse_byte_token(text)

        return None

    def _parse_slice_token(self, text: str) -> _LinearField | None:
        inner = text[1:-1]
        left_tok, right_tok = inner.split(":", 1)
        typ1, start = left_tok[0], int(left_tok[1:])
        typ2, end = right_tok[0], int(right_tok[1:])
        if typ1 != typ2 or end < start:
            return None
        clean_indices: list[int] = []
        for idx in range(start, end + 1):
            clean = _dirty_to_clean_byte(
                idx, self._header_size, is_multiframe=self._is_multiframe
            )
            if clean is None:
                return None
            clean_indices.append(clean)
        bit_len = len(clean_indices) * 8
        if bit_len < 1 or bit_len > 64:
            return None
        if clean_indices != list(
            range(clean_indices[0], clean_indices[0] + len(clean_indices))
        ):
            return None
        return _LinearField(
            bix=clean_indices[0] * 8,
            length=bit_len,
            signed=(typ1 == "S"),
            blsb=False,
        )

    def _parse_bit_token(self, text: str) -> _LinearField | None:
        byte_part, bit_part = text.split(":", 1)
        byte_idx = int(byte_part[1:])
        bit_idx = int(bit_part)
        if bit_idx < 0 or bit_idx > 7:
            return None
        clean = _dirty_to_clean_byte(
            byte_idx, self._header_size, is_multiframe=self._is_multiframe
        )
        if clean is None:
            return None
        # WiCAN uses LSB=0 (bit 0 = 0x01, bit 7 = 0x80);
        # fmt_evaluator uses Motorola MSB=0 (offset 0 = 0x80, offset 7 = 0x01).
        return _LinearField(
            bix=clean * 8 + (7 - bit_idx),
            length=1,
            signed=False,
            blsb=False,
        )

    def _parse_byte_token(self, text: str) -> _LinearField | None:
        typ = text[0]
        idx = int(text[1:])
        clean = _dirty_to_clean_byte(
            idx, self._header_size, is_multiframe=self._is_multiframe
        )
        if clean is None:
            return None
        return _LinearField(
            bix=clean * 8,
            length=8,
            signed=(typ == "S"),
            blsb=False,
        )


def _to_byte_linear(val: _LinearField | _ByteLinear) -> _ByteLinear | None:
    """Convert a byte-aligned big-endian field to a ``_ByteLinear`` for word merging."""
    if isinstance(val, _ByteLinear):
        return val
    if val.length < 8 or val.length % 8 != 0 or val.bix % 8 != 0 or val.blsb:
        return None
    start_byte = val.bix // 8
    byte_count = val.length // 8
    scale = val.mul / val.div
    weights: dict[int, float] = {}
    signed_bytes: dict[int, bool] = {}
    for j in range(byte_count):
        weights[start_byte + j] = scale * (256 ** (byte_count - 1 - j))
        signed_bytes[start_byte + j] = val.signed if j == 0 else False
    return _ByteLinear(
        weights=weights,
        signed_bytes=signed_bytes,
        mul=1.0,
        div=1.0,
        add=val.add,
    )


def _negate(val: _ExprVal) -> _ExprVal:
    if isinstance(val, _Const):
        return _Const(-val.value)
    if isinstance(val, _LinearField):
        return _LinearField(
            bix=val.bix,
            length=val.length,
            signed=val.signed,
            blsb=val.blsb,
            mul=-val.mul,
            div=val.div,
            add=-val.add,
            is_raw=False,
        )
    return _ByteLinear(
        weights=val.weights,
        signed_bytes=val.signed_bytes,
        mul=-val.mul,
        div=val.div,
        add=-val.add,
    )


def _add_const(
    val: _LinearField | _ByteLinear, offset: float
) -> _LinearField | _ByteLinear:
    if isinstance(val, _LinearField):
        return _LinearField(
            bix=val.bix,
            length=val.length,
            signed=val.signed,
            blsb=val.blsb,
            mul=val.mul,
            div=val.div,
            add=val.add + offset,
            is_raw=False,
        )
    return _ByteLinear(
        weights=val.weights,
        signed_bytes=val.signed_bytes,
        mul=val.mul,
        div=val.div,
        add=val.add + offset,
    )


def _combine_add_sub(left: _ExprVal, right: _ExprVal, op: str) -> _ExprVal | None:
    if op == "-":
        right = _negate(right)

    if isinstance(left, _Const):
        if isinstance(right, _Const):
            res = left.value + right.value
            return _Const(res) if math.isfinite(res) else None
        return _add_const(right, left.value)

    if isinstance(right, _Const):
        return _add_const(left, right.value)

    # Both sides reference payload bytes: merge into _ByteLinear (for multi-byte words).
    left_bl = _to_byte_linear(left)
    right_bl = _to_byte_linear(right)
    if left_bl is None or right_bl is None:
        return None

    scale_l = left_bl.mul / left_bl.div
    scale_r = right_bl.mul / right_bl.div
    merged_weights: dict[int, float] = {
        idx: w * scale_l for idx, w in left_bl.weights.items()
    }
    merged_signed: dict[int, bool] = dict(left_bl.signed_bytes)
    for idx, w in right_bl.weights.items():
        if idx in merged_weights:
            return None  # same byte referenced twice
        merged_weights[idx] = w * scale_r
        merged_signed[idx] = right_bl.signed_bytes[idx]

    return _ByteLinear(
        weights=merged_weights,
        signed_bytes=merged_signed,
        mul=1.0,
        div=1.0,
        add=left_bl.add + right_bl.add,
    )


def _combine_mul_div(left: _ExprVal, right: _ExprVal, op: str) -> _ExprVal | None:
    if isinstance(left, _Const) and isinstance(right, _Const):
        if op == "*":
            res = left.value * right.value
        else:
            if right.value == 0:
                return None
            res = left.value / right.value
        return _Const(res) if math.isfinite(res) else None

    if op == "*" and isinstance(left, _Const):
        left, right = right, left

    if not isinstance(right, _Const):
        return None  # non-linear (field * field or const / field)

    c = right.value
    if op == "/":
        if c == 0:
            return None
        if isinstance(left, _LinearField):
            return _LinearField(
                bix=left.bix,
                length=left.length,
                signed=left.signed,
                blsb=left.blsb,
                mul=left.mul,
                div=left.div * c,
                add=left.add / c,
                is_raw=False,
            )
        assert isinstance(left, _ByteLinear)
        return _ByteLinear(
            weights=left.weights,
            signed_bytes=left.signed_bytes,
            mul=left.mul,
            div=left.div * c,
            add=left.add / c,
        )

    # op == "*"
    if c == 0:
        return None  # constant zero expression is not a meaningful signal
    if isinstance(left, _LinearField):
        return _LinearField(
            bix=left.bix,
            length=left.length,
            signed=left.signed,
            blsb=left.blsb,
            mul=left.mul * c,
            div=left.div,
            add=left.add * c,
            is_raw=False,
        )
    assert isinstance(left, _ByteLinear)
    return _ByteLinear(
        weights=left.weights,
        signed_bytes=left.signed_bytes,
        mul=left.mul * c,
        div=left.div,
        add=left.add * c,
    )


def _combine_shift(left: _ExprVal, right: _ExprVal, op: str) -> _ExprVal | None:
    if not isinstance(right, _Const):
        return None
    shift_float = right.value
    if not shift_float.is_integer() or shift_float < 0 or shift_float > 56:
        return None
    shift = int(shift_float)
    if shift == 0:
        return left

    if isinstance(left, _Const):
        if not left.value.is_integer():
            return None
        iv = int(left.value)
        return _Const(float(iv << shift if op == "<<" else iv >> shift))

    if op == "<<":
        return _combine_mul_div(left, _Const(float(1 << shift)), "*")

    # Right shift on an unscaled, unsigned, big-endian bitfield drops the low bits.
    if (
        isinstance(left, _LinearField)
        and left.is_raw
        and not left.signed
        and not left.blsb
        and shift < left.length
    ):
        return _LinearField(
            bix=left.bix,
            length=left.length - shift,
            signed=False,
            blsb=False,
            is_raw=True,
        )
    return None


def _collapse_byte_linear(bl: _ByteLinear) -> _LinearField | None:
    """Collapse a ``_ByteLinear`` into a contiguous big- or little-endian bitfield."""
    count = len(bl.weights)
    if count < 1 or count > 8:
        return None

    sorted_bytes = sorted(bl.weights)
    min_byte = sorted_bytes[0]
    if sorted_bytes != list(range(min_byte, min_byte + count)):
        return None  # non-contiguous bytes

    # Check big-endian: weights[min_byte + j] == lsb_weight * 256^(count - 1 - j)
    be_base = bl.weights[min_byte + count - 1]
    if be_base != 0 and all(
        math.isclose(
            bl.weights[min_byte + j],
            be_base * (256 ** (count - 1 - j)),
            rel_tol=1e-9,
            abs_tol=0.0,
        )
        for j in range(count)
    ):
        if any(bl.signed_bytes[min_byte + j] for j in range(1, count)):
            return None
        return _LinearField(
            bix=min_byte * 8,
            length=count * 8,
            signed=bl.signed_bytes[min_byte],
            blsb=False,
            mul=bl.mul * be_base,
            div=bl.div,
            add=bl.add,
            is_raw=False,
        )

    # Check little-endian: weights[min_byte + j] == lsb_weight * 256^j
    le_base = bl.weights[min_byte]
    if (
        count >= 2
        and le_base != 0
        and all(
            math.isclose(
                bl.weights[min_byte + j],
                le_base * (256**j),
                rel_tol=1e-9,
                abs_tol=0.0,
            )
            for j in range(count)
        )
    ):
        if any(bl.signed_bytes[min_byte + j] for j in range(count - 1)):
            return None
        return _LinearField(
            bix=min_byte * 8,
            length=count * 8,
            signed=bl.signed_bytes[min_byte + count - 1],
            blsb=True,
            mul=bl.mul * le_base,
            div=bl.div,
            add=bl.add,
            is_raw=False,
        )

    return None


def _linear_field_to_fmt(field: _LinearField) -> dict[str, Any] | None:
    """Convert a resolved ``_LinearField`` into a normalized ``fmt`` dict."""
    if field.bix < 0 or field.length < 1 or field.length > 64:
        return None
    mul, div, add = field.mul, field.div, field.add
    if not (math.isfinite(mul) and math.isfinite(div) and math.isfinite(add)):
        return None
    if div == 0:
        return None
    if div < 0:
        mul = -mul
        div = -div
    if math.isclose(mul, div, rel_tol=1e-12, abs_tol=0.0):
        mul = 1.0
        div = 1.0

    fmt: dict[str, Any] = {
        "bix": field.bix,
        "len": field.length,
    }
    if field.signed:
        fmt["sign"] = True
    if field.blsb:
        fmt["blsb"] = True
    if mul != 1.0:
        fmt["mul"] = mul
    if div != 1.0:
        fmt["div"] = div
    if add != 0.0:
        fmt["add"] = add
    return fmt


def _parse_wican_formula_to_fmt(
    expr: Any,
    mode: str,
    *,
    is_multiframe: bool | None = None,
) -> dict[str, Any] | None:
    """Translate a WiCAN string expression to a ``fmt`` dict.

    Returns ``None`` if the formula cannot be expressed as a single
    contiguous bit field with linear scaling.
    """
    if not isinstance(expr, str):
        return None
    s = re.sub(r"\s+", "", expr)
    if not s:
        return None

    header_size = _DIRTY_HEADER_SIZE.get(mode, 4)
    if is_multiframe is None:
        is_multiframe = any(int(m.group(1)) >= 8 for m in _RE_BYTE_INDEX.finditer(s))

    tokens = _tokenize_expr(s)
    if not tokens:
        return None

    val = _ExprParser(tokens, header_size, is_multiframe=is_multiframe).parse()
    if val is None or isinstance(val, _Const):
        return None

    field = _collapse_byte_linear(val) if isinstance(val, _ByteLinear) else val
    if field is None:
        return None

    return _linear_field_to_fmt(field)
