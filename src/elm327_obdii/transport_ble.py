"""Bluetooth Low Energy transport for the ELM327 OBD-II adapter.

Subclasses :class:`obdii.transports.transport_base.TransportBase` to
provide a :mod:`bleak`-backed sync+async transport with GATT
notify-based reads, dynamic UUID fallback discovery, and context
manager support.

The sync API (``connect``, ``close``, ``write_bytes``, ``read_bytes``)
is called from the poller on the executor thread. The async API
(``async_connect``, ``async_close``, ``_write``) runs on the event
loop, dispatched via :meth:`_run_coro` which uses
:func:`asyncio.run_coroutine_threadsafe`.
"""

import asyncio
from collections.abc import Coroutine
import concurrent.futures
import contextlib
import logging
from threading import Event, Lock
from time import monotonic
from types import TracebackType
from typing import Any, Final, Self, override

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.backends.service import BleakGATTServiceCollection
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from obdii.basetypes import MISSING
from obdii.transports.transport_base import TransportBase

_LOGGER = logging.getLogger(__name__)

# Cap buffered unsolicited BLE notifications while idle (well above the
# 4095-byte ISO 15765-2 multi-frame maximum).
_MAX_BUFFER_SIZE: Final[int] = 65536

# Standard BLE SIG services known to cause false-positive matches during
# dynamic fallback discovery: Generic Access (0x1800), Generic Attribute
# (0x1801), Device Information (0x180A), Battery Service (0x180F).
# Do NOT skip 0x18F0 - that's a common OBD-II adapter service UUID.
_IGNORED_SIG_SERVICES: Final[frozenset[str]] = frozenset(
    {
        "00001800-0000-1000-8000-00805f9b34fb",  # Generic Access
        "00001801-0000-1000-8000-00805f9b34fb",  # Generic Attribute
        "0000180a-0000-1000-8000-00805f9b34fb",  # Device Information
        "0000180f-0000-1000-8000-00805f9b34fb",  # Battery Service
    }
)


class TransportError(RuntimeError):
    """Raised by :class:`TransportBLE` for connection/state failures.

    Subclasses :class:`RuntimeError` for backward compatibility, but
    callers should catch :class:`TransportError` specifically to avoid
    swallowing unrelated RuntimeErrors from the obdii library or Python.
    """


class TransportBLE(TransportBase):
    """Bluetooth Low Energy transport implementation."""

    def __init__(
        self,
        ble_device: BLEDevice = MISSING,
        uuid_write: str = MISSING,
        uuid_read: str = MISSING,
        timeout: float = 10.0,
        loop: asyncio.AbstractEventLoop | None = None,
        *,
        connect_timeout: float | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize the BLE transport."""
        if ble_device is MISSING or uuid_write is MISSING or uuid_read is MISSING:
            raise ValueError(
                f"ble_device ({ble_device}), uuid_write ({uuid_write}) and "
                f"uuid_read ({uuid_read}) must be specified for TransportBLE."
            )

        self.config: dict[str, Any] = {
            "uuid_write": uuid_write,
            "uuid_read": uuid_read,
            "timeout": timeout,
            "connect_timeout": timeout if connect_timeout is None else connect_timeout,
            **kwargs,
        }

        self._ble_device = ble_device
        self._ble_conn: BleakClient | None = None
        self._notifying = False
        self._buffer = bytearray()
        self._lock = Lock()
        self._data_ready = Event()
        self._loop = loop

    @override
    def __repr__(self) -> str:
        """Return representation of TransportBLE."""
        return f"<TransportBLE {self._ble_device}>"

    def _run_coro(
        self,
        coro: Coroutine[Any, Any, Any],
        *,
        timeout: float | None = None,
    ) -> Any:
        """Run a coroutine thread-safely in the specified loop."""
        if self._loop is None or self._loop.is_closed() or not self._loop.is_running():
            coro.close()
            raise TransportError("Event loop is not running.")
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is self._loop:
            coro.close()
            raise TransportError(
                "Cannot call blocking TransportBLE method from the event loop thread."
            )

        op_timeout = self.config["timeout"] if timeout is None else timeout
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout=op_timeout)
        except (TimeoutError, concurrent.futures.TimeoutError) as exc:
            future.cancel()
            raise TimeoutError("BLE operation timed out") from exc

    def _notify_callback(self, _sender: Any, data: bytearray) -> None:
        """Handle incoming notify notifications from BLE device."""
        with self._lock:
            self._buffer.extend(data)
            if len(self._buffer) > _MAX_BUFFER_SIZE:
                overflow = len(self._buffer) - _MAX_BUFFER_SIZE
                del self._buffer[:overflow]
                _LOGGER.warning(
                    "BLE receive buffer exceeded %d bytes; dropped %d oldest bytes",
                    _MAX_BUFFER_SIZE,
                    overflow,
                )
            self._data_ready.set()

    def _disconnected_callback(self, _client: BleakClient) -> None:
        """Wake any blocked reader immediately when the BLE link drops."""
        _LOGGER.debug(
            "BLE device %s (%s) disconnected",
            self._ble_device.name,
            self._ble_device.address,
        )
        with self._lock:
            self._notifying = False
            self._data_ready.set()

    @staticmethod
    def _discover_characteristics(
        services: BleakGATTServiceCollection,
        configured_write: str,
        configured_read: str,
    ) -> tuple[str | None, str | None]:
        """Find write and read characteristic UUIDs (exact match, then fallback)."""
        write_char: str | None = None
        read_char: str | None = None

        # 1. Try the configured UUIDs first (exact match, case-insensitive).
        if configured_write or configured_read:
            for service in services:
                for char in service.characteristics:
                    char_uuid_lower = char.uuid.lower()
                    if configured_write and char_uuid_lower == configured_write:
                        write_char = char.uuid
                    if configured_read and char_uuid_lower == configured_read:
                        read_char = char.uuid

        if write_char and read_char:
            return write_char, read_char

        # 2. Dynamic discovery fallback for adapters with non-standard UUIDs.
        _LOGGER.debug(
            "Configured characteristics not found - attempting dynamic discovery"
        )
        non_sig_services = [
            service
            for service in services
            if service.uuid.lower() not in _IGNORED_SIG_SERVICES
        ]

        # 2a. Prefer a single non-SIG service offering BOTH write and notify/indicate.
        for service in non_sig_services:
            svc_write: str | None = None
            svc_read: str | None = None
            for char in service.characteristics:
                props = char.properties
                if not svc_write and (
                    "write" in props or "write-without-response" in props
                ):
                    svc_write = char.uuid
                if not svc_read and ("notify" in props or "indicate" in props):
                    svc_read = char.uuid
            if svc_write and svc_read:
                write_char = write_char or svc_write
                read_char = read_char or svc_read
                _LOGGER.debug(
                    "Auto-discovered paired characteristics in service %s: "
                    "write=%s, read=%s",
                    service.uuid,
                    write_char,
                    read_char,
                )
                return write_char, read_char

        # 2b. Cross-service fallback if no single service provides both.
        for service in non_sig_services:
            for char in service.characteristics:
                props = char.properties
                if not write_char and (
                    "write" in props or "write-without-response" in props
                ):
                    write_char = char.uuid
                    _LOGGER.debug(
                        "Auto-discovered write characteristic: %s", write_char
                    )
                if not read_char and ("notify" in props or "indicate" in props):
                    read_char = char.uuid
                    _LOGGER.debug("Auto-discovered read characteristic: %s", read_char)

        return write_char, read_char

    def _resolve_and_store_uuids(self, services: BleakGATTServiceCollection) -> None:
        """Locate GATT read/write characteristics and persist their UUIDs."""
        configured_write = str(self.config.get("uuid_write") or "").lower()
        configured_read = str(self.config.get("uuid_read") or "").lower()
        write_char, read_char = self._discover_characteristics(
            services, configured_write, configured_read
        )
        if not write_char or not read_char:
            raise TransportError(
                "Could not locate compatible Read/Write GATT characteristics. "
                "Verify the adapter UUIDs or try a different BLE serial profile."
            )
        # Persist discovered UUIDs so subsequent connect() calls skip re-discovery.
        self.config["uuid_write"] = write_char
        self.config["uuid_read"] = read_char

    async def async_connect(self) -> None:
        """Establish BLE connection and enable notify descriptors."""
        _LOGGER.debug(
            "Attempting to connect to BLE device %s (%s)",
            self._ble_device.name,
            self._ble_device.address,
        )

        # Clean up any previously open connection before reconnecting.
        if self._ble_conn is not None:
            await self.async_close()

        # Explicitly clear old buffer state to prevent bleeding cross-sessions.
        with self._lock:
            self._buffer.clear()
            self._data_ready.clear()

        client = await establish_connection(
            BleakClientWithServiceCache,
            self._ble_device,
            self._ble_device.name or "Unknown Device",
            disconnected_callback=self._disconnected_callback,
            max_attempts=3,
        )
        self._ble_conn = client

        try:
            self._resolve_and_store_uuids(client.services)
            await client.start_notify(self.config["uuid_read"], self._notify_callback)
            self._notifying = True
        except BaseException:
            await self.async_close()
            raise

    async def async_close(self) -> None:
        """Gracefully disconnect from BLE peripheral."""
        conn = self._ble_conn
        was_notifying = self._notifying
        if conn is None:
            return
        try:
            if conn.is_connected:
                try:
                    if was_notifying:
                        with contextlib.suppress(BleakError, OSError, TransportError):
                            await conn.stop_notify(self.config["uuid_read"])
                finally:
                    with contextlib.suppress(BleakError, OSError, TransportError):
                        await conn.disconnect()
        finally:
            self._ble_conn = None
            with self._lock:
                self._notifying = False
                self._data_ready.set()

    async def _write(self, query: bytes) -> None:
        """Write query bytes to GATT character representation."""
        if self._ble_conn is None:
            raise TransportError("BLE connection is not established.")
        await self._ble_conn.write_gatt_char(self.config["uuid_write"], query)

    def get_service_collection(self) -> BleakGATTServiceCollection:
        """Return discovered GATT service collection."""
        if self._ble_conn is None:
            raise TransportError("BLE connection is not established.")
        return self._ble_conn.services

    @override
    def connect(
        self, loop: asyncio.AbstractEventLoop | None = None, **kwargs: Any
    ) -> None:
        """Connect to BLE device blocking-wise."""
        self.config.update(kwargs)

        if loop is not None:
            self._loop = loop

        try:
            self._run_coro(
                self.async_connect(),
                timeout=self.config.get("connect_timeout", self.config["timeout"]),
            )
        except BaseException:
            self.close()  # Cleanup on failure or interruption
            raise

    @override
    def close(self) -> None:
        """Disconnect from BLE transport."""
        try:
            if self._ble_conn is not None:
                with contextlib.suppress(
                    BleakError,
                    OSError,
                    TransportError,
                    RuntimeError,
                    concurrent.futures.CancelledError,
                ):
                    self._run_coro(self.async_close())
        finally:
            self._ble_conn = None
            with self._lock:
                self._notifying = False
                # Wake up any reader threads currently blocked in read_bytes.
                self._data_ready.set()

    @override
    def is_connected(self) -> bool:
        """Verify GATT connection status."""
        conn = self._ble_conn
        if conn is None:
            return False
        return conn.is_connected

    @override
    def write_bytes(self, query: bytes) -> None:
        """Write raw bytes to target write characteristic."""
        if not self.is_connected():
            raise TransportError("BLE is not connected.")
        with self._lock:
            self._buffer.clear()
            self._data_ready.clear()
        self._run_coro(self._write(query))

    @override
    def read_bytes(self, expected_seq: bytes = b">", size: Any = MISSING) -> bytes:
        """Read bytes until the terminal sequence or size limit is satisfied.

        Consuming (deleting) matched bytes from the internal buffer prevents
        stale data from an earlier AT init response bleeding into the next
        query when back-to-back commands arrive faster than write_bytes can
        issue its buffer-clear.
        """
        lenterm = len(expected_seq)
        deadline = monotonic() + self.config["timeout"]

        while True:
            # Always inspect the buffer before checking the deadline so a
            # complete frame arriving near timeout is never discarded.
            with self._lock:
                consumed_len: int | None = None
                if lenterm > 0:
                    idx = self._buffer.find(expected_seq)
                    if idx != -1:
                        consumed_len = idx + lenterm
                if (
                    consumed_len is None
                    and size is not MISSING
                    and isinstance(size, int)
                    and not isinstance(size, bool)
                    and size >= 0
                    and len(self._buffer) >= size
                ):
                    consumed_len = size

                if consumed_len is not None:
                    ret_bytes = bytes(self._buffer[:consumed_len])
                    del self._buffer[:consumed_len]
                    return ret_bytes

                self._data_ready.clear()

            if not self.is_connected():
                raise TransportError("BLE connection lost while reading.")

            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("read timed out.")

            self._data_ready.wait(timeout=remaining)

    def __enter__(self) -> Self:
        """Enter context manager block."""
        self.connect()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit context manager block."""
        self.close()

    async def __aenter__(self) -> Self:
        """Enter async context manager block."""
        await self.async_connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit async context manager block."""
        await self.async_close()
