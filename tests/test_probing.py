"""Tests for :mod:`elm327_obdii.probing`."""

from unittest.mock import AsyncMock, MagicMock, patch

from bleak.exc import BleakError
from obdii.errors import MissingDataError, ProtocolConnectionError

from elm327_obdii import ConnectionTestResult, async_get_characteristics, probe_adapter
from elm327_obdii.transport_ble import TransportError


class TestProbeAdapter:
    """Adapter connectivity probe, UUID capture, AT RV check, and PID scan."""

    def test_probe_success_with_discovered_uuids_and_scanned_pids(self) -> None:
        """Successful probe returns success=True, discovered UUIDs, and PID list."""
        mock_transport = MagicMock()
        mock_transport.config = {
            "uuid_write": "discovered-write",
            "uuid_read": "discovered-read",
        }
        mock_conn = MagicMock()
        mock_conn.query.return_value = MagicMock(raw=b"13.8V\r>")

        with (
            patch("elm327_obdii.probing.TransportBLE", return_value=mock_transport),
            patch("elm327_obdii.probing.Connection", return_value=mock_conn),
            patch(
                "elm327_obdii.probing.scan_supported_pids",
                return_value=["ENGINE_SPEED", "FUEL_LEVEL"],
            ),
        ):
            res = probe_adapter(MagicMock(), MagicMock(), "old-w", "old-r", 5.0)

        assert res == ConnectionTestResult(
            success=True,
            uuid_write="discovered-write",
            uuid_read="discovered-read",
            scanned_supported=["ENGINE_SPEED", "FUEL_LEVEL"],
        )
        mock_conn.close.assert_called_once()

    def test_probe_connected_but_atrv_unparsable_or_none_raw(self) -> None:
        """Unparsable or None raw AT RV returns success=False (connected)."""
        mock_transport = MagicMock()
        mock_transport.config = {"uuid_write": "w", "uuid_read": "r"}
        mock_conn = MagicMock()
        mock_conn.query.return_value = MagicMock(raw=None)

        with (
            patch("elm327_obdii.probing.TransportBLE", return_value=mock_transport),
            patch("elm327_obdii.probing.Connection", return_value=mock_conn),
            patch("elm327_obdii.probing.scan_supported_pids", return_value=[]),
        ):
            res = probe_adapter(MagicMock(), MagicMock(), "w", "r", 5.0)

        assert res.success is False
        assert res.scanned_supported == []
        mock_conn.close.assert_called_once()

    def test_probe_handles_response_base_error_during_pid_scan(self) -> None:
        """ResponseBaseError during scan_supported_pids does not crash probe_adapter."""
        mock_transport = MagicMock()
        mock_transport.config = {"uuid_write": "w", "uuid_read": "r"}
        mock_conn = MagicMock()
        mock_conn.query.return_value = MagicMock(raw=b"12.6V\r>")

        for exc in (
            MissingDataError(b"NO DATA\r>"),
            ProtocolConnectionError(b"UNABLE TO CONNECT\r>"),
            TimeoutError("timeout"),
        ):
            with (
                patch("elm327_obdii.probing.TransportBLE", return_value=mock_transport),
                patch("elm327_obdii.probing.Connection", return_value=mock_conn),
                patch(
                    "elm327_obdii.probing.scan_supported_pids",
                    side_effect=exc,
                ),
            ):
                res = probe_adapter(MagicMock(), MagicMock(), "w", "r", 5.0)
            assert res.success is True
            assert res.scanned_supported is None

    def test_probe_preserves_discovered_uuids_when_atrv_times_out(self) -> None:
        """If AT RV times out after connecting, discovered UUIDs are still returned."""
        mock_transport = MagicMock()
        mock_transport.config = {"uuid_write": "real-w", "uuid_read": "real-r"}
        mock_conn = MagicMock()
        mock_conn.query.side_effect = TimeoutError("AT RV timeout")

        with (
            patch("elm327_obdii.probing.TransportBLE", return_value=mock_transport),
            patch("elm327_obdii.probing.Connection", return_value=mock_conn),
        ):
            res = probe_adapter(
                MagicMock(), MagicMock(), "placeholder-w", "placeholder-r", 5.0
            )

        assert res == ConnectionTestResult(
            success=None,
            uuid_write="real-w",
            uuid_read="real-r",
            scanned_supported=None,
        )
        mock_conn.close.assert_called_once()

    def test_probe_connection_failure_returns_success_none(self) -> None:
        """Connection errors return success=None and close nothing if conn wasn't built."""
        with (
            patch(
                "elm327_obdii.probing.TransportBLE", side_effect=TransportError("bad")
            ),
        ):
            res = probe_adapter(MagicMock(), MagicMock(), "w", "r", 5.0)
        assert res == ConnectionTestResult(None, "w", "r", None)


class TestAsyncGetCharacteristics:
    """GATT characteristic enumeration helper."""

    async def test_returns_all_characteristics_and_disconnects(self) -> None:
        """Enumerates characteristics across services and always disconnects."""
        c1, c2 = MagicMock(), MagicMock()
        svc1 = MagicMock(characteristics=[c1])
        svc2 = MagicMock(characteristics=[c2])
        client = MagicMock(services=[svc1, svc2])
        client.disconnect = AsyncMock()
        dev = MagicMock()
        dev.name = "OBDII"

        with patch(
            "elm327_obdii.probing.establish_connection",
            new=AsyncMock(return_value=client),
        ):
            chars = await async_get_characteristics(dev)

        assert chars == [c1, c2]
        client.disconnect.assert_awaited_once()

    async def test_returns_empty_on_ble_error(self) -> None:
        """BleakError / TimeoutError / OSError returns an empty list cleanly."""
        dev = MagicMock()
        dev.name = "OBDII"
        with patch(
            "elm327_obdii.probing.establish_connection",
            new=AsyncMock(side_effect=BleakError("unreachable")),
        ):
            assert await async_get_characteristics(dev) == []
