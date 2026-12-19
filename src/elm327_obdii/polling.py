"""Polling state machine, voltage gate, and query-plan execution.

The :class:`Poller` façade owns the per-config query plan, the polling
state machine, the CAN-context cursor, and the BLE connection. Callers
(the HA coordinator) drive it via :meth:`Poller.connect`,
:meth:`Poller.poll_once`, :meth:`Poller.disconnect`,
:meth:`Poller.reset_state`, and :meth:`Poller.scan_supported_standard_pids`.

This collapses what used to be three separate library calls
(plan-building, voltage check, plan execution) plus a hand-threaded
CAN-context cursor into a single object that owns the cross-cycle
state internally.
"""

import asyncio
import contextlib
from dataclasses import dataclass, field
from enum import StrEnum
import logging
import re
import threading
from typing import Any, Final

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bluetooth_data_tools import monotonic_time_coarse
from obdii import Command, Connection, Mode, Protocol, Response
from obdii.errors import ResponseBaseError
from obdii.transports.transport_base import TransportBase

from ._core.can_context import CanContext, context_for_custom_pid
from ._core.elm327_parsing import extract_protocol_number, extract_voltage, is_hex
from ._core.fmt_evaluator import FmtValidationError, make_fmt_evaluator
from ._core.query_items import (
    CustomQueryItem,
    QueryItem,
    StandardQueryItem,
    build_query_plan,
)
from ._core.schema import ProfileConfig
from ._core.standard_pids import get_standard_command, scan_supported_pids
from .transport_ble import TransportBLE, TransportError

_LOGGER = logging.getLogger(__name__)

_TRANSPORT_ERRORS = (
    BleakError,
    TimeoutError,
    OSError,
    ConnectionError,
    TransportError,
)

# AT commands blocked in untrusted/profile extra_init because they break
# framing/parsing or mutate persistent adapter EEPROM/device IDs.
_BLOCKED_EXTRA_AT_EXACT: Final[frozenset[str]] = frozenset(
    {"ATH0", "ATS0", "ATE1", "ATZ", "ATD", "ATWS"}
)
_BLOCKED_EXTRA_AT_PREFIXES: Final[tuple[str, ...]] = ("ATPP", "AT@3")

# Matches ATSP/ATTP protocol commands with an optional 'A' auto prefix and
# single hex protocol digit (e.g. ATSP6, ATTP7, ATSPA6). Excludes ATSP00.
_PROTO_CMD_RE = re.compile(r"^AT([ST])P(A?)([0-9A-C])$")

_PROTOCOL_TO_CHAR: Final[dict[Protocol, str]] = {
    Protocol.SAE_J1850_PWM: "1",
    Protocol.SAE_J1850_VPW: "2",
    Protocol.ISO_9141_2: "3",
    Protocol.ISO_14230_4_KWP: "4",
    Protocol.ISO_14230_4_KWP_FAST: "5",
    Protocol.ISO_15765_4_CAN: "6",
    Protocol.ISO_15765_4_CAN_B: "7",
    Protocol.ISO_15765_4_CAN_C: "8",
    Protocol.ISO_15765_4_CAN_D: "9",
    Protocol.SAE_J1939_CAN: "A",
    Protocol.USER1_CAN: "B",
    Protocol.USER2_CAN: "C",
}


class PollingState(StrEnum):
    """States of the vehicle polling state machine."""

    OUT_OF_RANGE = "out_of_range"
    CAR_ON = "car_on"
    GRACE_PERIOD = "grace_period"
    CAR_OFF = "car_off"


@dataclass(frozen=True)
class PollerConfig:
    """Static configuration for a :class:`Poller`.

    Built once from a config entry's data + options; the Poller reads
    it on every cycle. Voltage thresholds protect the vehicle's 12V
    auxiliary battery - when voltage drops below ``voltage_off`` for
    longer than ``grace_seconds``, the poller transitions to
    :attr:`PollingState.CAR_OFF` and the coordinator slows its poll
    interval accordingly.
    """

    profile: ProfileConfig
    atrv_supported: bool
    voltage_check_enabled: bool
    voltage_on: float
    voltage_off: float
    grace_seconds: int


@dataclass
class PollResult:
    """One polling cycle's outcome.

    The coordinator reads ``state`` to decide the next poll interval
    and ``data`` to populate ``coordinator.data``. ``voltage`` is
    exposed for diagnostics.
    """

    state: PollingState
    data: dict[str, Any] = field(default_factory=dict)
    any_success: bool = False
    voltage: float | None = None


@dataclass
class _CanSessionState:
    """Mutable connection-scoped ELM327 addressing/protocol state."""

    base_protocol: str | None = None
    active_protocol: str | None = None
    cea_active: bool = False
    fcm_active: bool = False


class Poller:
    """Owns: query plan, CAN-context cursor, polling state machine, BLE connection.

    Thread-safe via an internal :class:`threading.Lock` - all public
    methods may be called from the executor pool while the event loop
    reads :attr:`state` and :attr:`is_connected` concurrently.
    """

    def __init__(self, config: PollerConfig) -> None:
        """Build the query plan and initialize state to OUT_OF_RANGE."""
        self._config = config
        self._query_plan = _build_query_plan_from_profile(config.profile)
        self._current_context: CanContext | None = None
        self._state: PollingState = PollingState.OUT_OF_RANGE
        self._grace_start: float | None = None
        self._api: Connection | None = None
        self._lock = threading.Lock()
        self._unsupported_at_commands: set[str] = set()
        self._base_protocol: str | None = None
        self._active_protocol: str | None = None
        self._cea_active: bool = False
        self._fcm_active: bool = False

    def _clear_connection_state(self) -> None:
        """Reset all connection-scoped fields while preserving ``self._state``."""
        self._api = None
        self._current_context = None
        self._unsupported_at_commands.clear()
        self._grace_start = None
        self._base_protocol = None
        self._active_protocol = None
        self._cea_active = False
        self._fcm_active = False

    def _make_session_state(self) -> _CanSessionState:
        """Snapshot Poller's connection-scoped CAN state for context helpers."""
        return _CanSessionState(
            base_protocol=self._base_protocol,
            active_protocol=self._active_protocol,
            cea_active=self._cea_active,
            fcm_active=self._fcm_active,
        )

    def _sync_session_state(self, state: _CanSessionState) -> None:
        """Write updated CAN state back onto the Poller."""
        self._base_protocol = state.base_protocol
        self._active_protocol = state.active_protocol
        self._cea_active = state.cea_active
        self._fcm_active = state.fcm_active

    @property
    def state(self) -> PollingState:
        """Current polling state. Lock-free read; safe from the event loop."""
        return self._state

    @property
    def is_connected(self) -> bool:
        """True if the BLE link to the adapter is up.

        Lock-free read; safe from the event loop. May lag the executor
        thread's view by up to one poll cycle.
        """
        api = self._api
        return api is not None and api.is_connected()

    def connect(
        self,
        ble_device: BLEDevice,
        loop: asyncio.AbstractEventLoop,
        uuid_write: str,
        uuid_read: str,
        timeout: float = 4.0,
        *,
        connect_timeout: float | None = None,
    ) -> bool:
        """Open (or reuse) the BLE connection to the adapter. Returns success.

        Idempotent: if a connection is already alive, returns True
        immediately. On failure, closes any stale handle and returns
        False (no exception raised - the caller decides what to do).

        ``timeout`` governs per-command reads/writes; ``connect_timeout``
        (defaulting to ``max(timeout, 15.0)``) governs initial GATT
        connection establishment across retries.
        """
        with self._lock:
            if self._api is not None and self._api.is_connected():
                return True
            if self._api is not None:
                with contextlib.suppress(BleakError, OSError, TransportError):
                    self._api.close()
                self._clear_connection_state()
            effective_connect_timeout = (
                max(timeout, 15.0) if connect_timeout is None else connect_timeout
            )
            self._api = _create_connection(
                ble_device,
                loop,
                uuid_write,
                uuid_read,
                timeout,
                connect_timeout=effective_connect_timeout,
            )
            if self._api is None:
                return False
            self._current_context = CanContext()
            self._unsupported_at_commands.clear()
            self._cea_active = False
            self._fcm_active = False
            detected = _protocol_char_from_api(self._api)
            self._base_protocol = detected
            self._active_protocol = detected
            return True

    def disconnect(self) -> None:
        """Close the BLE connection and clear connection-scoped state.

        Preserves :attr:`state` so callers (such as the HA coordinator
        entering ``CAR_OFF``) can close the BLE link without losing the
        current vehicle state. Call :meth:`reset_state` to explicitly
        return to :attr:`PollingState.OUT_OF_RANGE`.
        """
        with self._lock:
            if self._api is not None:
                with contextlib.suppress(BleakError, OSError, TransportError):
                    self._api.close()
            self._clear_connection_state()

    def reset_state(self) -> None:
        """Reset the polling state machine back to ``OUT_OF_RANGE``."""
        with self._lock:
            self._state = PollingState.OUT_OF_RANGE
            self._grace_start = None

    def poll_once(self) -> PollResult:
        """Run one polling cycle. Caller must have connected first.

        On transport failure, resets the connection and returns a
        :class:`PollResult` preserving the previous state. Does NOT
        raise - the coordinator decides whether to surface this as
        :class:`UpdateFailed` (which keeps ``last_update_success``
        accurate in the base coordinator).
        """
        with self._lock:
            if self._api is None or not self._api.is_connected():
                _LOGGER.debug("poll_once: not connected, returning empty result")
                return PollResult(state=self._state)

            try:
                new_state, voltage = self._check_voltage()
                self._state = new_state
                _LOGGER.debug(
                    "poll_once: voltage=%s, new_state=%s", voltage, new_state.value
                )

                data: dict[str, Any] = {}
                any_success = False
                if new_state != PollingState.CAR_OFF:
                    session_state = self._make_session_state()
                    try:
                        data, any_success, self._current_context = _run_query_plan(
                            self._api,
                            self._query_plan,
                            self._current_context,
                            self._unsupported_at_commands,
                            session_state=session_state,
                        )
                    finally:
                        self._sync_session_state(session_state)
                    _LOGGER.debug(
                        "poll_once: query plan done — any_success=%s, keys=%s",
                        any_success,
                        list(data.keys()),
                    )
                else:
                    _LOGGER.debug("poll_once: skipping query plan (CAR_OFF)")

                return PollResult(
                    state=new_state, data=data, any_success=any_success, voltage=voltage
                )

            except _TRANSPORT_ERRORS as err:
                _LOGGER.warning(
                    "Error during polling cycle, resetting connection: %s", err
                )
                with contextlib.suppress(BleakError, OSError, TransportError):
                    self._api.close()
                self._clear_connection_state()
                return PollResult(state=self._state)

    def scan_supported_standard_pids(self) -> list[str]:
        """Walk the ECU's Mode 01 PID bitmaps and return supported command names.

        Caller must have connected first. Resets CAN addressing back to
        the default context if custom PIDs left a non-default header/filter
        active. Raises :class:`TransportError` (a :class:`RuntimeError`
        subclass) if disconnected or if the BLE transport fails mid-scan
        (resetting the connection on transport error).
        """
        with self._lock:
            if self._api is None or not self._api.is_connected():
                raise RuntimeError("Adapter not connected - cannot scan supported PIDs")

            default_ctx = CanContext()
            try:
                if self._current_context != default_ctx:
                    session_state = self._make_session_state()
                    try:
                        _apply_can_context(
                            self._api.transport,
                            default_ctx,
                            self._api,
                            self._unsupported_at_commands,
                            previous_context=self._current_context,
                            session_state=session_state,
                        )
                        self._current_context = default_ctx
                    finally:
                        self._sync_session_state(session_state)
                return scan_supported_pids(self._api)
            except _TRANSPORT_ERRORS as err:
                _LOGGER.warning(
                    "Transport error during supported-PID scan, resetting connection: %s",
                    err,
                )
                with contextlib.suppress(BleakError, OSError, TransportError):
                    self._api.close()
                self._clear_connection_state()
                raise TransportError(
                    f"Transport error during supported-PID scan: {err}"
                ) from err

    def _check_voltage(self) -> tuple[PollingState, float | None]:
        """Query battery voltage via AT RV and advance the state machine.

        Assumes ``self._api`` is connected. Returns the new state plus
        the parsed voltage (None if the response was unreadable or the
        voltage check is disabled).
        """
        cfg = self._config
        if not (cfg.atrv_supported and cfg.voltage_check_enabled):
            self._grace_start = None
            return PollingState.CAR_ON, None

        assert self._api is not None
        rv_resp: Response[Any] = self._api.query(Command(Mode.AT, "RV"))
        if not rv_resp or not rv_resp.raw:
            _LOGGER.debug("Empty or invalid RV response received")
            self._grace_start = None
            return PollingState.CAR_ON, None

        voltage = extract_voltage(rv_resp.raw)
        if voltage is None:
            _LOGGER.debug(
                "Could not parse numeric voltage from RV response: %r",
                rv_resp.raw.decode(errors="ignore"),
            )
            self._grace_start = None
            return PollingState.CAR_ON, None

        # Hysteresis: use the higher on_threshold to transition out of
        # CAR_OFF, the lower off_threshold otherwise. On the first poll
        # after init the state is OUT_OF_RANGE, so the lower threshold
        # applies - a single dip below on_threshold won't keep us
        # classified as out of range indefinitely.
        is_running = (
            voltage >= cfg.voltage_on
            if self._state == PollingState.CAR_OFF
            else voltage >= cfg.voltage_off
        )

        if is_running:
            self._grace_start = None
            return PollingState.CAR_ON, voltage

        if self._state == PollingState.CAR_OFF:
            return PollingState.CAR_OFF, voltage

        if cfg.grace_seconds <= 0:
            self._grace_start = None
            return PollingState.CAR_OFF, voltage

        now = monotonic_time_coarse()
        if self._grace_start is None:
            self._grace_start = now

        if now - self._grace_start >= cfg.grace_seconds:
            return PollingState.CAR_OFF, voltage

        return PollingState.GRACE_PERIOD, voltage


def _build_query_plan_from_profile(
    profile: ProfileConfig,
) -> list[tuple[CanContext, list[QueryItem]]]:
    """Combine standard + custom PIDs into a context-grouped query plan."""
    items: list[QueryItem] = []

    for name in profile.standard_pids:
        command = get_standard_command(name)
        if command is None:
            _LOGGER.warning(
                "Standard PID %s not found in obdii registry - skipping", name
            )
            continue
        items.append(StandardQueryItem(command_name=name, command=command))

    for pid in profile.custom_pids:
        mode_norm = (pid.mode or "").strip().upper()
        query_norm = (pid.query or "").strip().upper()
        if (
            "\r" in (pid.mode or "")
            or "\n" in (pid.mode or "")
            or not is_hex(mode_norm)
            or len(mode_norm) != 2
        ):
            _LOGGER.warning(
                "Custom PID %s has invalid mode %r - skipping",
                pid.name,
                pid.mode,
            )
            continue
        if (
            "\r" in (pid.query or "")
            or "\n" in (pid.query or "")
            or (query_norm and not is_hex(query_norm))
        ):
            _LOGGER.warning(
                "Custom PID %s has invalid query %r - skipping",
                pid.name,
                pid.query,
            )
            continue

        try:
            # Pass integer mode so hex "10" is transmitted as 0x10 ("10"),
            # working around py-obdii's Mode.get_from("10") -> Mode.PERMANENT_DTC (0x0A).
            command = Command(
                int(mode_norm, 16),
                query_norm,
                expected_bytes=pid.expected_bytes or 0,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Could not build obdii.Command for custom PID %s (mode=%s query=%s): %s",
                pid.name,
                pid.mode,
                pid.query,
                err,
            )
            continue

        try:
            context = context_for_custom_pid(pid)
        except ValueError as err:
            _LOGGER.warning(
                "Custom PID %s has invalid CAN addressing - skipping: %s",
                pid.name,
                err,
            )
            continue

        try:
            evaluator = make_fmt_evaluator(pid.fmt)
        except (FmtValidationError, Exception) as err:  # noqa: BLE001
            _LOGGER.error(
                "Custom PID %s has invalid fmt %r - skipping: %s",
                pid.name,
                pid.fmt,
                err,
            )
            continue

        items.append(
            CustomQueryItem(
                pid=pid,
                command=command,
                evaluator=evaluator,
                context=context,
            )
        )

    return build_query_plan(items)


def _create_connection(
    ble_dev: BLEDevice,
    loop: asyncio.AbstractEventLoop,
    uuid_write: str,
    uuid_read: str,
    timeout: float = 4.0,
    *,
    connect_timeout: float | None = None,
) -> Connection | None:
    """Create a TransportBLE + Connection. Returns None on failure."""
    transport: TransportBLE | None = None
    try:
        transport = TransportBLE(
            ble_device=ble_dev,
            loop=loop,
            uuid_write=uuid_write,
            uuid_read=uuid_read,
            timeout=timeout,
            connect_timeout=connect_timeout,
        )
        return Connection(transport)
    except (BleakError, TimeoutError, OSError, TransportError) as e:
        _LOGGER.warning("Connection failed: %s", e)
        if transport is not None:
            with contextlib.suppress(BleakError, OSError, TransportError):
                transport.close()
        return None


def _protocol_char_from_api(api: Connection) -> str | None:
    """Map ``api.protocol`` to its single-char ELM327 protocol digit, or None."""
    proto = getattr(api, "protocol", None)
    if isinstance(proto, Protocol):
        return _PROTOCOL_TO_CHAR.get(proto)
    return None


def _normalize_at(cmd: str) -> str:
    """Normalize an AT command for comparison (uppercase, no whitespace)."""
    return "".join(cmd.split()).upper()


def _is_allowed_extra_at(cmd: str) -> bool:
    """Validate that an extra_init segment is a safe AT command without CR/LF."""
    if "\r" in cmd or "\n" in cmd:
        return False
    norm = _normalize_at(cmd)
    if not norm.startswith("AT") or len(norm) < 3:
        return False
    if norm in _BLOCKED_EXTRA_AT_EXACT:
        return False
    return not norm.startswith(_BLOCKED_EXTRA_AT_PREFIXES)


def _extract_protocol_digit(cmd: str) -> str | None:
    """Return the target protocol hex digit from an ATSP/ATTP command, or None."""
    match = _PROTO_CMD_RE.fullmatch(_normalize_at(cmd))
    return match.group(3) if match else None


def _split_extra_init(
    extra_init: str | None,
) -> tuple[list[str], list[str], list[str]]:
    """Split ``extra_init`` into ``(protocol_cmds, cp_cmds, other_cmds)``.

    Protocol selection commands (``ATSP*`` / ``ATTP*``) must run before
    ``ATCP``/``ATSH``/``ATCRA`` because changing the active protocol resets
    or reinterprets header and filter settings on ELM327 adapters.
    Explicit ``ATCP*`` commands must run before ``ATSH``. Remaining commands
    preserve their original order (e.g. ``ATFCSH`` -> ``ATFCSD`` -> ``ATFCSM1``).
    Non-AT or unsafe segments are logged and skipped.
    """
    if not extra_init:
        return [], [], []
    proto_cmds: list[str] = []
    cp_cmds: list[str] = []
    other_cmds: list[str] = []
    for raw_cmd in extra_init.split(";"):
        cmd = raw_cmd.strip()
        if not cmd:
            continue
        if not _is_allowed_extra_at(cmd):
            _LOGGER.warning("Ignoring disallowed/non-AT extra_init command: %r", cmd)
            continue
        norm = _normalize_at(cmd)
        if norm.startswith(("ATSP", "ATTP")):
            proto_cmds.append(cmd)
        elif norm.startswith("ATCP"):
            cp_cmds.append(cmd)
        else:
            other_cmds.append(cmd)
    return proto_cmds, cp_cmds, other_cmds


def _has_custom_flow_control(cmds: list[str]) -> bool:
    """Return True if any AT command enables non-default CAN flow control."""
    for cmd in cmds:
        norm = _normalize_at(cmd)
        if norm.startswith("ATFCSM") and norm != "ATFCSM0":
            return True
    return False


def _has_can_ext_addressing(cmds: list[str]) -> bool:
    """Return True if any AT command enables CAN extended addressing (``ATCEA<hh>``)."""
    for cmd in cmds:
        norm = _normalize_at(cmd)
        if norm.startswith("ATCEA") and len(norm) > 5:
            return True
    return False


def _send_can_header(transport: TransportBase, header: str) -> None:
    """Set the CAN transmit header, using ATCP + 6-char ATSH for 29-bit IDs.

    Genuine ELM327 adapters (v1.4b-v2.3) and many v1.5 clones only accept
    3-hex (11-bit) or 6-hex (29-bit) arguments to ``ATSH``, with ``ATCP``
    setting the upper 5 priority bits. Splitting 7- or 8-hex-char 29-bit
    IDs into ``ATCP`` + 6-char ``ATSH`` works across both genuine ELM327
    and STN/Vgate adapters.
    """
    normalized = header.strip().upper()
    if not is_hex(normalized):
        raise ValueError(f"CAN header must be valid hex, got {header!r}")
    if len(normalized) in (7, 8):
        padded = normalized.zfill(8)
        _send_at(transport, f"ATCP{padded[:2]}")
        _send_at(transport, f"ATSH{padded[2:]}")
    else:
        _send_at(transport, f"ATSH{normalized}")


def _send_extra_at(
    transport: TransportBase,
    cmd: str,
    unsupported: set[str] | None,
) -> bytes:
    """Send an optional AT command, caching commands rejected with ``?``."""
    norm = _normalize_at(cmd)
    if unsupported and norm in unsupported:
        _LOGGER.debug("AT %s skipped (unsupported by adapter)", cmd)
        return b""
    resp = _send_at(transport, cmd)
    if b"?" in resp and unsupported is not None:
        _LOGGER.warning(
            "Adapter does not support %s — skipping on future polls",
            cmd,
        )
        unsupported.add(norm)
    return resp


def _send_protocol_switch(
    transport: TransportBase,
    cmd: str,
    unsupported: set[str] | None,
) -> str | None:
    """Switch protocol preferring ``ATTP`` (RAM-only) over ``ATSP`` (EEPROM write).

    Returns the target protocol hex digit if switched, else ``None``.
    """
    norm = _normalize_at(cmd)
    match = _PROTO_CMD_RE.fullmatch(norm)
    if not match:
        _send_extra_at(transport, cmd, unsupported)
        return None

    auto_flag = match.group(2)
    digit = match.group(3)
    tp_cmd = f"ATTP{auto_flag}{digit}"
    resp = _send_at(transport, tp_cmd)
    if b"?" in resp:
        # Rare clone that lacks ATTP: fall back to ATSP.
        _send_extra_at(transport, f"ATSP{auto_flag}{digit}", unsupported)
    return digit


def _reset_header_for_protocol(
    transport: TransportBase,
    api: Connection,
    active_protocol: str | None,
) -> None:
    """Restore the default functional broadcast header for the active protocol."""
    protocol = active_protocol or _detect_protocol(api)
    if protocol in ("6", "8"):
        _send_at(transport, "ATSH7DF")
    elif protocol in ("7", "9"):
        _send_can_header(transport, "18DB33F1")
    else:
        _LOGGER.warning(
            "Unknown ELM327 protocol %r - issuing ATD and re-enabling ATE0/ATH1/ATS1",
            protocol,
        )
        _send_at(transport, "ATD")
        _reinit_adapter_framing(transport)


def _reinit_adapter_framing(transport: TransportBase) -> None:
    """Re-apply required ELM327 framing commands after ``ATD``."""
    _send_at(transport, "ATE0")
    _send_at(transport, "ATH1")
    _send_at(transport, "ATS1")


def _apply_protocol_transition(
    transport: TransportBase,
    api: Connection,
    proto_cmds: list[str],
    header: str | None,
    *,
    current_proto: str | None,
    state: _CanSessionState,
    unsupported: set[str] | None,
) -> str | None:
    """Switch ELM327 protocol if required by ``proto_cmds`` or header bit-width."""
    if proto_cmds:
        if state.base_protocol is None:
            detected = _detect_protocol(api)
            state.base_protocol = detected or "0"
            if current_proto is None and detected is not None:
                current_proto = detected
                state.active_protocol = detected
        for cmd in proto_cmds:
            target_digit = _extract_protocol_digit(cmd)
            if target_digit is not None and target_digit == current_proto:
                continue
            if target_digit == "7" and current_proto == "9":
                # Adapter already locked onto 250 kbps 29-bit CAN; keep Protocol 9.
                state.active_protocol = "9"
                continue
            switched = _send_protocol_switch(transport, cmd, unsupported)
            if switched is not None:
                current_proto = switched
                state.active_protocol = switched
        return current_proto

    if current_proto in ("7", "9") and header is not None and len(header) == 3:
        if state.base_protocol is None:
            state.base_protocol = _detect_protocol(api) or "0"
        fallback_digit = "8" if current_proto == "9" else "6"
        _send_protocol_switch(transport, f"ATTP{fallback_digit}", unsupported)
        state.active_protocol = fallback_digit
        return fallback_digit

    if current_proto in ("6", "8") and header is not None and len(header) in (7, 8):
        if state.base_protocol is None:
            state.base_protocol = _detect_protocol(api) or "0"
        target_29 = "9" if current_proto == "8" else "7"
        _send_protocol_switch(transport, f"ATTP{target_29}", unsupported)
        state.active_protocol = target_29
        return target_29

    return current_proto


def _apply_can_context(
    transport: TransportBase,
    context: CanContext,
    api: Connection,
    unsupported: set[str] | None = None,
    *,
    previous_context: CanContext | None = None,
    session_state: _CanSessionState | None = None,
) -> None:
    """Send the AT commands needed to transition to ``context``.

    The default :class:`CanContext()` (all fields None) means "adapter
    default addressing" - which must actively clear any previously-set
    ATSH/ATCRA/ATCEA/ATFCSM and restore the base protocol if a custom
    context switched away from it.
    """
    state = session_state if session_state is not None else _CanSessionState()
    api_proto = _protocol_char_from_api(api)
    if state.base_protocol is None and api_proto is not None:
        state.base_protocol = api_proto

    prev_proto_cmds, _, prev_other_cmds = _split_extra_init(
        previous_context.extra_init if previous_context else None
    )
    prev_proto_digit = (
        _extract_protocol_digit(prev_proto_cmds[-1]) if prev_proto_cmds else None
    )
    current_proto = state.active_protocol or prev_proto_digit or api_proto
    prev_had_custom_fc = state.fcm_active or _has_custom_flow_control(prev_other_cmds)
    prev_had_cea = state.cea_active or _has_can_ext_addressing(prev_other_cmds)

    if context.header is None and context.filter is None and not context.extra_init:
        if prev_had_custom_fc:
            _send_extra_at(transport, "ATFCSM0", unsupported)
            state.fcm_active = False
        if prev_had_cea:
            _send_extra_at(transport, "ATCEA", unsupported)
            state.cea_active = False
        if (
            state.base_protocol is not None
            and current_proto is not None
            and current_proto != state.base_protocol
        ):
            _send_protocol_switch(transport, f"ATTP{state.base_protocol}", unsupported)
            state.active_protocol = state.base_protocol
        _reset_to_default_addressing(transport, api)
        return

    proto_cmds, cp_cmds, other_cmds = _split_extra_init(context.extra_init)
    current_proto = _apply_protocol_transition(
        transport,
        api,
        proto_cmds,
        context.header,
        current_proto=current_proto,
        state=state,
        unsupported=unsupported,
    )

    # Ensure explicit ATCP (if present in extra_init) runs before ATSH.
    for cmd in cp_cmds:
        _send_extra_at(transport, cmd, unsupported)

    if context.header is not None:
        _send_can_header(transport, context.header)
    elif previous_context is not None and previous_context.header is not None:
        _reset_header_for_protocol(transport, api, current_proto)

    if context.filter is not None:
        _send_at(transport, f"ATCRA{context.filter}")
    elif previous_context is not None and previous_context.filter is not None:
        _send_at(transport, "ATCRA")

    has_cea = _has_can_ext_addressing(other_cmds)
    if prev_had_cea and not has_cea:
        _send_extra_at(transport, "ATCEA", unsupported)
        state.cea_active = False

    has_fc_mode = any(_normalize_at(c).startswith("ATFCSM") for c in other_cmds)
    if prev_had_custom_fc and not has_fc_mode:
        _send_extra_at(transport, "ATFCSM0", unsupported)
        state.fcm_active = False

    for cmd in other_cmds:
        _send_extra_at(transport, cmd, unsupported)

    if has_cea:
        state.cea_active = True
    if _has_custom_flow_control(other_cmds):
        state.fcm_active = True
    elif has_fc_mode:
        state.fcm_active = False


def _reset_to_default_addressing(transport: TransportBase, api: Connection) -> None:
    """Clear any custom ATSH/ATCRA so standard Mode 01 queries work again.

    ``ATCRA`` with no argument clears the receive filter (protocol-
    agnostic). The header reset depends on the active protocol because
    the ELM327 interprets ``ATSH<n>`` differently on 11-bit vs 29-bit
    CAN - sending ``ATSH7DF`` on a 29-bit protocol (e.g. ``ATSP7``)
    silently sets the 29-bit header to ``000007DF``, not the broadcast
    address, so the ECU never sees the query.

    Protocol numbers (from ``ATDPN``, probed lazily here so the value
    reflects whatever the last group's init left active):
      6, 8 = 11-bit CAN  -> ``ATSH7DF``  (functional broadcast)
      7, 9 = 29-bit CAN  -> ``ATCP18`` + ``ATSHDB33F1``  (functional broadcast)
      others (1-5, A-C, None)  = ``ATD`` followed by ``ATE0``/``ATH1``/``ATS1``
    """
    _send_at(transport, "ATCRA")
    protocol = _detect_protocol(api)
    if protocol in ("6", "8"):
        _send_at(transport, "ATSH7DF")
    elif protocol in ("7", "9"):
        _send_can_header(transport, "18DB33F1")
    else:
        _LOGGER.warning(
            "Unknown ELM327 protocol %r - issuing ATD and re-enabling ATE0/ATH1/ATS1",
            protocol,
        )
        _send_at(transport, "ATD")
        _reinit_adapter_framing(transport)


def _detect_protocol(api: Connection) -> str | None:
    """Query ``ATDPN`` and return the protocol number as a single-char string.

    Returns None if the adapter returns an unparsable value. Transport
    errors propagate so the poller can reset the connection.
    """
    resp: Response[Any] = api.query(Command(Mode.AT, "DPN"))
    raw = getattr(resp, "raw", None)
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        return None
    return extract_protocol_number(bytes(raw))


def _send_at(transport: TransportBase, command: str) -> bytes:
    """Write a single AT command + CR, then drain the response. Returns raw response.

    Transport errors (``BleakError``, ``TimeoutError``, ``OSError``,
    ``ConnectionError``, ``TransportError``) propagate so callers never
    treat a failed addressing change as succeeded.
    """
    if "\r" in command or "\n" in command:
        raise ValueError(f"AT command must not contain CR/LF: {command!r}")
    transport.write_bytes(command.encode() + b"\r")
    resp = transport.read_bytes()
    _LOGGER.debug("AT %s -> %s", command, resp.decode(errors="ignore").strip())
    return resp


def _run_query_plan(
    api: Connection,
    plan: list[tuple[CanContext, list[QueryItem]]],
    current_context: CanContext | None,
    unsupported: set[str] | None = None,
    *,
    session_state: _CanSessionState | None = None,
) -> tuple[dict[str, Any], bool, CanContext | None]:
    """Walk the query plan, switching CAN context only between groups.

    Batches multiple :class:`CustomQueryItem` instances in the same
    context group that share ``(mode, query, expected_bytes)`` into a
    single wire query per poll cycle.

    Transport errors propagate immediately so :meth:`Poller.poll_once`
    can close and reset the broken link instead of hammering every
    remaining item in the plan. Per-PID OBD/parse errors are logged and
    skipped.
    """
    res_data: dict[str, Any] = {}
    any_success = False
    ctx = current_context

    for context, items in plan:
        if context != ctx:
            _LOGGER.debug(
                "query_plan: switching context (header=%s, filter=%s, extra=%s)",
                context.header,
                context.filter,
                context.extra_init,
            )
            _apply_can_context(
                api.transport,
                context,
                api,
                unsupported,
                previous_context=ctx,
                session_state=session_state,
            )
            ctx = context

        # Per-context cache so multiple CustomPids decoded from the same
        # (mode, query, expected_bytes) wire command only query the ECU once.
        clean_cache: dict[tuple[str, str, int], list[int]] = {}

        for item in items:
            try:
                if (
                    isinstance(item, CustomQueryItem)
                    and type(item).execute is CustomQueryItem.execute
                ):
                    cache_key = item.batch_key
                    if cache_key not in clean_cache:
                        clean_cache[cache_key] = item.fetch_clean_payload(api)
                    value = item.evaluate_clean(clean_cache[cache_key])
                else:
                    value = item.execute(api)
            except _TRANSPORT_ERRORS:
                raise
            except (
                ResponseBaseError,
                ValueError,
                TypeError,
                KeyError,
                IndexError,
            ) as err:
                _LOGGER.debug("Query %s failed: %s", item.key, err)
                continue
            if value is not None:
                res_data[item.key] = value
                any_success = True
                _LOGGER.debug("Query %s = %s", item.key, value)
            else:
                _LOGGER.debug("Query %s returned None", item.key)

    return res_data, any_success, ctx
