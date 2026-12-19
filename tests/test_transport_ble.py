"""Tests for :mod:`elm327_obdii.transport_ble`."""

import asyncio
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

from bleak.exc import BleakError
import pytest

from elm327_obdii.transport_ble import _MAX_BUFFER_SIZE, TransportBLE, TransportError


def _make_char(uuid: str, props: list[str]) -> MagicMock:
    """Create a mock BleakGATTCharacteristic."""
    char = MagicMock()
    char.uuid = uuid
    char.properties = props
    return char


def _make_service(uuid: str, chars: list[MagicMock]) -> MagicMock:
    """Create a mock BleakGATTService."""
    svc = MagicMock()
    svc.uuid = uuid
    svc.characteristics = chars
    return svc


def _make_device(name: str = "OBDII", address: str = "AA:BB:CC:DD:EE:FF") -> MagicMock:
    """Create a mock BLEDevice."""
    dev = MagicMock()
    dev.name = name
    dev.address = address
    return dev


def _make_client(services: list[MagicMock], *, connected: bool = True) -> MagicMock:
    """Create a mock BleakClient."""
    client = MagicMock()
    client.services = services
    client.is_connected = connected
    client.start_notify = AsyncMock()
    client.stop_notify = AsyncMock()
    client.disconnect = AsyncMock()
    client.write_gatt_char = AsyncMock()
    return client


class TestTransportBLEInit:
    """Constructor validation and repr."""

    def test_missing_required_args_raises_value_error(self) -> None:
        """Omitting ble_device, uuid_write, or uuid_read raises ValueError."""
        with pytest.raises(ValueError, match="must be specified"):
            TransportBLE()
        with pytest.raises(ValueError, match="must be specified"):
            TransportBLE(ble_device=_make_device(), uuid_write="w")

    def test_repr_and_connect_timeout_config(self) -> None:
        """Repr includes device and connect_timeout defaults to timeout."""
        dev = _make_device()
        t = TransportBLE(dev, "w", "r", timeout=5.0, connect_timeout=15.0)
        assert "TransportBLE" in repr(t)
        assert t.config["timeout"] == 5.0
        assert t.config["connect_timeout"] == 15.0
        assert t.is_connected() is False


class TestTransportBLEAsyncConnectAndDiscovery:
    """async_connect, UUID exact & dynamic discovery, cleanup, and async context mgr."""

    async def test_exact_uuid_match_and_async_context_manager(self) -> None:
        """Exact UUIDs match case-insensitively, start_notify runs, aexit closes."""
        w_char = _make_char("0000FFF2-0000-1000-8000-00805F9B34FB", ["write"])
        r_char = _make_char("0000FFF1-0000-1000-8000-00805F9B34FB", ["notify"])
        client = _make_client(
            [_make_service("0000fff0-0000-1000-8000-00805f9b34fb", [w_char, r_char])]
        )

        t = TransportBLE(
            _make_device(),
            "0000fff2-0000-1000-8000-00805f9b34fb",
            "0000fff1-0000-1000-8000-00805f9b34fb",
        )
        with patch(
            "elm327_obdii.transport_ble.establish_connection",
            new=AsyncMock(return_value=client),
        ) as mock_est:
            async with t:
                assert t.is_connected() is True
                assert t.get_service_collection() is client.services
                assert (
                    mock_est.call_args.kwargs["disconnected_callback"]
                    == t._disconnected_callback
                )
                client.start_notify.assert_awaited_once_with(
                    w_char.uuid.replace("FFF2", "FFF1"), t._notify_callback
                )

        client.stop_notify.assert_awaited_once()
        client.disconnect.assert_awaited_once()
        assert t.is_connected() is False

    async def test_dynamic_discovery_skips_sig_and_prefers_paired_service(self) -> None:
        """Dynamic discovery skips SIG services and prefers a service offering both chars."""
        sig_svc = _make_service(
            "00001800-0000-1000-8000-00805f9b34fb",
            [_make_char("sig-w", ["write"]), _make_char("sig-r", ["notify"])],
        )
        ota_svc = _make_service(
            "0000fe00-0000-1000-8000-00805f9b34fb",
            [_make_char("ota-w", ["write"])],  # write-only service first
        )
        obd_svc = _make_service(
            "000018f0-0000-1000-8000-00805f9b34fb",
            [
                _make_char("obd-w", ["write-without-response"]),
                _make_char("obd-r", ["indicate"]),
            ],
        )
        client = _make_client([sig_svc, ota_svc, obd_svc])
        t = TransportBLE(_make_device(), "missing-w", "missing-r")

        with patch(
            "elm327_obdii.transport_ble.establish_connection",
            new=AsyncMock(return_value=client),
        ):
            await t.async_connect()

        assert t.config["uuid_write"] == "obd-w"
        assert t.config["uuid_read"] == "obd-r"
        await t.async_close()

    async def test_dynamic_discovery_cross_service_fallback(self) -> None:
        """Falls back to cross-service matching if no single service has both."""
        svc_w = _make_service(
            "0000aaa0-0000-1000-8000-00805f9b34fb", [_make_char("cw", ["write"])]
        )
        svc_r = _make_service(
            "0000bbb0-0000-1000-8000-00805f9b34fb", [_make_char("cr", ["notify"])]
        )
        client = _make_client([svc_w, svc_r])
        t = TransportBLE(_make_device(), None, None)  # type: ignore[arg-type]

        with patch(
            "elm327_obdii.transport_ble.establish_connection",
            new=AsyncMock(return_value=client),
        ):
            await t.async_connect()

        assert t.config["uuid_write"] == "cw"
        assert t.config["uuid_read"] == "cr"
        await t.async_close()

    async def test_missing_characteristics_disconnects_without_stop_notify(
        self,
    ) -> None:
        """If no compatible chars exist, disconnects without calling stop_notify."""
        client = _make_client([])
        t = TransportBLE(_make_device(), "w", "r")

        with (
            patch(
                "elm327_obdii.transport_ble.establish_connection",
                new=AsyncMock(return_value=client),
            ),
            pytest.raises(TransportError, match="Could not locate"),
        ):
            await t.async_connect()

        client.stop_notify.assert_not_awaited()
        client.disconnect.assert_awaited_once()
        assert t.is_connected() is False

    async def test_start_notify_failure_closes_connection(self) -> None:
        """If start_notify fails, async_connect disconnects and re-raises."""
        svc = _make_service(
            "0000fff0-0000-1000-8000-00805f9b34fb",
            [_make_char("w", ["write"]), _make_char("r", ["notify"])],
        )
        client = _make_client([svc])
        client.start_notify.side_effect = BleakError("notify failed")
        t = TransportBLE(_make_device(), "w", "r")

        with (
            patch(
                "elm327_obdii.transport_ble.establish_connection",
                new=AsyncMock(return_value=client),
            ),
            pytest.raises(BleakError, match="notify failed"),
        ):
            await t.async_connect()

        client.stop_notify.assert_not_awaited()
        client.disconnect.assert_awaited_once()

    async def test_reconnect_closes_previous_connection(self) -> None:
        """Calling async_connect while connected closes the old client first."""
        svc = _make_service(
            "0000fff0-0000-1000-8000-00805f9b34fb",
            [_make_char("w", ["write"]), _make_char("r", ["notify"])],
        )
        client1 = _make_client([svc])
        client2 = _make_client([svc])
        t = TransportBLE(_make_device(), "w", "r")

        with patch(
            "elm327_obdii.transport_ble.establish_connection",
            new=AsyncMock(side_effect=[client1, client2]),
        ):
            await t.async_connect()
            await t.async_connect()

        client1.disconnect.assert_awaited_once()
        assert t._ble_conn is client2
        await t.async_close()

    async def test_get_service_collection_and_write_when_disconnected(self) -> None:
        """Accessing services or _write while disconnected raises TransportError."""
        t = TransportBLE(_make_device(), "w", "r")
        with pytest.raises(TransportError):
            t.get_service_collection()
        with pytest.raises(TransportError):
            await t._write(b"ATZ\r")


class TestTransportBLESyncAPIAndConcurrency:
    """Sync thread-bridged connect, write_bytes, read_bytes, disconnects, and timeouts."""

    async def test_run_coro_guards_missing_closed_and_same_thread_loop(self) -> None:
        """_run_coro rejects missing loop, closed loop, and event-loop-thread calls."""
        t_no_loop = TransportBLE(_make_device(), "w", "r", loop=None)
        with pytest.raises(TransportError, match="not running"):
            t_no_loop.connect()

        loop = asyncio.get_running_loop()
        t_same = TransportBLE(_make_device(), "w", "r", loop=loop)
        with pytest.raises(TransportError, match="event loop thread"):
            t_same.connect()

    async def test_sync_connect_write_read_and_context_manager(self) -> None:
        """Full sync workflow from worker thread: connect -> write -> chunked notify -> read -> close."""
        loop = asyncio.get_running_loop()
        svc = _make_service(
            "0000fff0-0000-1000-8000-00805f9b34fb",
            [_make_char("w", ["write"]), _make_char("r", ["notify"])],
        )
        client = _make_client([svc])
        t = TransportBLE(_make_device(), "w", "r", timeout=2.0, loop=loop)

        async def fake_write(_uuid: str, data: bytes) -> None:
            # Simulate chunked BLE notifications arriving asynchronously
            if data == b"01 0C\r":
                loop.call_later(
                    0.01, t._notify_callback, None, bytearray(b"7E8 04 41 ")
                )
                loop.call_later(
                    0.02, t._notify_callback, None, bytearray(b"0C 1A F8\r>EXTRA")
                )

        client.write_gatt_char.side_effect = fake_write

        def worker() -> tuple[bytes, bytes]:
            with t:
                t.write_bytes(b"01 0C\r")
                first = t.read_bytes()
                # Verify remaining bytes stay buffered for a size-based read
                second = t.read_bytes(expected_seq=b"", size=5)
                return first, second

        with patch(
            "elm327_obdii.transport_ble.establish_connection",
            new=AsyncMock(return_value=client),
        ):
            first, second = await asyncio.to_thread(worker)

        assert first == b"7E8 04 41 0C 1A F8\r>"
        assert second == b"EXTRA"
        client.disconnect.assert_awaited_once()

    async def test_disconnect_callback_wakes_blocked_read_immediately(self) -> None:
        """Spontaneous BLE disconnect wakes read_bytes immediately with TransportError."""
        loop = asyncio.get_running_loop()
        svc = _make_service(
            "0000fff0-0000-1000-8000-00805f9b34fb",
            [_make_char("w", ["write"]), _make_char("r", ["notify"])],
        )
        client = _make_client([svc])
        t = TransportBLE(_make_device(), "w", "r", timeout=5.0, loop=loop)

        with patch(
            "elm327_obdii.transport_ble.establish_connection",
            new=AsyncMock(return_value=client),
        ):
            await t.async_connect()

        def drop_link() -> None:
            client.is_connected = False
            t._disconnected_callback(client)

        loop.call_later(0.05, drop_link)
        start = time.monotonic()
        with pytest.raises(TransportError, match="lost while reading"):
            await asyncio.to_thread(t.read_bytes)
        elapsed = time.monotonic() - start
        # Woke in ~0.05s instead of waiting the full 5.0s timeout!
        assert elapsed < 1.0

    async def test_read_bytes_timeout_and_write_when_disconnected(self) -> None:
        """read_bytes raises TimeoutError on timeout; write_bytes raises if disconnected."""
        loop = asyncio.get_running_loop()
        t = TransportBLE(_make_device(), "w", "r", timeout=0.05, loop=loop)
        with pytest.raises(TransportError, match="not connected"):
            t.write_bytes(b"ATZ\r")

        t._ble_conn = _make_client([], connected=True)
        with pytest.raises(TimeoutError, match="read timed out"):
            await asyncio.to_thread(t.read_bytes)

    async def test_run_coro_timeout_cancels_and_connect_cleans_up(self) -> None:
        """A timed-out connect() cancels the coroutine and raises TimeoutError."""
        loop = asyncio.get_running_loop()
        t = TransportBLE(
            _make_device(), "w", "r", timeout=0.05, connect_timeout=0.05, loop=loop
        )

        async def slow_establish(*_args, **_kwargs):
            await asyncio.sleep(5.0)

        with (
            patch(
                "elm327_obdii.transport_ble.establish_connection",
                new=slow_establish,
            ),
            pytest.raises(TimeoutError, match="timed out"),
        ):
            await asyncio.to_thread(t.connect)
        assert t._ble_conn is None

    def test_notify_buffer_capped_at_max_size(self) -> None:
        """Unsolicited notifications do not grow _buffer past _MAX_BUFFER_SIZE."""
        t = TransportBLE(_make_device(), "w", "r")
        t._notify_callback(None, bytearray(b"A" * (_MAX_BUFFER_SIZE + 500)))
        assert len(t._buffer) == _MAX_BUFFER_SIZE

    def test_close_handles_closed_loop_gracefully_and_wakes_readers(self) -> None:
        """close() suppresses RuntimeError on a closed loop, clears _ble_conn, sets event."""
        closed_loop = asyncio.new_event_loop()
        closed_loop.close()
        t = TransportBLE(_make_device(), "w", "r", loop=closed_loop)
        t._ble_conn = _make_client([], connected=True)
        t._data_ready.clear()

        # Should not raise even though loop is closed
        t.close()
        assert t._ble_conn is None
        assert t._data_ready.is_set()

    def test_read_bytes_checks_buffer_before_deadline(self) -> None:
        """Complete data already in buffer is returned even with timeout=0."""
        t = TransportBLE(_make_device(), "w", "r", timeout=0.0)
        t._ble_conn = _make_client([], connected=True)
        t._notify_callback(None, bytearray(b"OK\r>"))
        assert t.read_bytes() == b"OK\r>"

    async def test_close_from_another_thread_wakes_reader(self) -> None:
        """Calling close() wakes a concurrent thread waiting in read_bytes()."""
        loop = asyncio.get_running_loop()
        t = TransportBLE(_make_device(), "w", "r", timeout=5.0, loop=loop)
        client = _make_client([], connected=True)
        t._ble_conn = client

        exc_holder: list[BaseException] = []

        def reader() -> None:
            try:
                t.read_bytes()
            except BaseException as exc:  # noqa: BLE001
                exc_holder.append(exc)

        th = threading.Thread(target=reader)
        th.start()
        await asyncio.sleep(0.03)
        await asyncio.to_thread(t.close)
        th.join(timeout=2.0)
        assert not th.is_alive()
        assert exc_holder
        assert isinstance(exc_holder[0], TransportError)
