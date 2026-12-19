"""Tests for :mod:`elm327_obdii.polling`.

Covers the polling state machine, voltage-gate hysteresis, Poller lifecycle
(connect/disconnect/reset_state/scan_supported_standard_pids), CAN-context
transitions, security validation, multi-signal query batching, and error
propagation.
"""

from unittest.mock import MagicMock, patch

from bleak.exc import BleakError
from obdii import Protocol
from obdii.errors import MissingDataError
import pytest

from elm327_obdii._core.can_context import CanContext
from elm327_obdii._core.schema import CustomPid, ProfileConfig
from elm327_obdii.polling import (
    Poller,
    PollerConfig,
    PollingState,
    PollResult,
    _apply_can_context,
    _build_query_plan_from_profile,
    _CanSessionState,
    _create_connection,
    _detect_protocol,
    _reset_to_default_addressing,
    _run_query_plan,
    _send_at,
    _send_extra_at,
)
from elm327_obdii.transport_ble import TransportError


def _make_config(  # noqa: PLR0917
    profile: ProfileConfig | None = None,
    atrv_supported: bool = True,
    voltage_check: bool = True,
    voltage_on: float = 12.5,
    voltage_off: float = 11.8,
    grace_seconds: int = 30,
) -> PollerConfig:
    """Build a PollerConfig with sensible defaults."""
    return PollerConfig(
        profile=profile or ProfileConfig(),
        atrv_supported=atrv_supported,
        voltage_check_enabled=voltage_check,
        voltage_on=voltage_on,
        voltage_off=voltage_off,
        grace_seconds=grace_seconds,
    )


class TestPollingStateAndLifecycle:
    """Poller state, connect, disconnect, and reset_state lifecycle contract."""

    def test_initial_state_is_out_of_range(self) -> None:
        """A new Poller starts in OUT_OF_RANGE."""
        poller = Poller(_make_config())
        assert poller.state == PollingState.OUT_OF_RANGE
        assert poller.is_connected is False

    def test_connect_success_idempotent_and_disconnect_preserves_state(self) -> None:
        """connect() is idempotent; disconnect() clears connection state, keeps _state."""
        poller = Poller(_make_config())
        fake_conn = MagicMock()
        fake_conn.is_connected.return_value = True
        fake_conn.protocol = Protocol.ISO_15765_4_CAN

        with patch(
            "elm327_obdii.polling._create_connection", return_value=fake_conn
        ) as mock_create:
            assert poller.connect(MagicMock(), MagicMock(), "w", "r") is True
            assert poller.is_connected is True
            assert poller._base_protocol == "6"
            assert poller._active_protocol == "6"
            # Idempotent second call
            assert poller.connect(MagicMock(), MagicMock(), "w", "r") is True
            mock_create.assert_called_once()
            # Separate connect_timeout defaults to max(timeout=4.0, 15.0)
            assert mock_create.call_args.kwargs["connect_timeout"] == 15.0

        poller._state = PollingState.CAR_OFF
        poller._grace_start = 100.0
        poller._unsupported_at_commands.add("ATFCSM1")
        poller._cea_active = True
        poller._fcm_active = True

        poller.disconnect()
        fake_conn.close.assert_called_once()
        assert poller.is_connected is False
        assert poller._current_context is None
        assert poller._unsupported_at_commands == set()
        assert poller._grace_start is None
        assert poller._base_protocol is None
        assert poller._active_protocol is None
        assert poller._cea_active is False
        assert poller._fcm_active is False
        # State preserved on disconnect
        assert poller.state == PollingState.CAR_OFF

        poller.reset_state()
        assert poller.state == PollingState.OUT_OF_RANGE
        assert poller._grace_start is None

    def test_connect_closes_stale_handle_and_handles_failure(self) -> None:
        """Stale disconnected handle is closed before reconnecting; failure returns False."""
        poller = Poller(_make_config())
        stale = MagicMock()
        stale.is_connected.return_value = False
        poller._api = stale

        with patch("elm327_obdii.polling._create_connection", return_value=None):
            assert (
                poller.connect(MagicMock(), MagicMock(), "w", "r", connect_timeout=8.0)
                is False
            )
        stale.close.assert_called_once()
        assert poller._api is None

    def test_create_connection_closes_transport_on_error(self) -> None:
        """_create_connection cleans up transport if Connection() raises."""
        mock_transport = MagicMock()
        with (
            patch("elm327_obdii.polling.TransportBLE", return_value=mock_transport),
            patch(
                "elm327_obdii.polling.Connection",
                side_effect=BleakError("boom"),
            ),
        ):
            assert _create_connection(MagicMock(), MagicMock(), "w", "r") is None
        mock_transport.close.assert_called_once()


class TestPollOnceVoltageGate:
    """The AT RV voltage check drives the state machine."""

    def test_poll_once_when_disconnected_returns_empty(self) -> None:
        """poll_once while disconnected preserves state and returns empty data."""
        poller = Poller(_make_config())
        result = poller.poll_once()
        assert result == PollResult(state=PollingState.OUT_OF_RANGE)

    def test_high_voltage_transitions_to_car_on(self) -> None:
        """Voltage above on_threshold -> CAR_ON."""
        poller = Poller(_make_config())
        poller._api = MagicMock()
        poller._api.is_connected.return_value = True
        poller._api.query.return_value = MagicMock(raw=b"14.2V\r>")
        result = poller.poll_once()
        assert result.state == PollingState.CAR_ON
        assert result.voltage == 14.2

    def test_low_voltage_grace_period_and_expiry_and_hysteresis(self) -> None:
        """Low voltage enters GRACE_PERIOD, expires to CAR_OFF, needs voltage_on to recover."""
        poller = Poller(
            _make_config(voltage_on=12.5, voltage_off=11.8, grace_seconds=30)
        )
        poller._api = MagicMock()
        poller._api.is_connected.return_value = True

        with patch("elm327_obdii.polling.monotonic_time_coarse") as mock_time:
            # t=100: voltage drops below 11.8 -> GRACE_PERIOD
            mock_time.return_value = 100.0
            poller._api.query.return_value = MagicMock(raw=b"10.5V\r>")
            res1 = poller.poll_once()
            assert res1.state == PollingState.GRACE_PERIOD

            # t=115: still in grace period
            mock_time.return_value = 115.0
            res2 = poller.poll_once()
            assert res2.state == PollingState.GRACE_PERIOD

            # t=130: grace period elapsed (>= 30s) -> CAR_OFF
            mock_time.return_value = 130.0
            res3 = poller.poll_once()
            assert res3.state == PollingState.CAR_OFF

            # Voltage rises to 12.2 (between off=11.8 and on=12.5) -> stays CAR_OFF (hysteresis)
            poller._api.query.return_value = MagicMock(raw=b"12.2V\r>")
            res4 = poller.poll_once()
            assert res4.state == PollingState.CAR_OFF

            # Voltage rises to 12.6 (>= on=12.5) -> recovers to CAR_ON
            poller._api.query.return_value = MagicMock(raw=b"12.6V\r>")
            res5 = poller.poll_once()
            assert res5.state == PollingState.CAR_ON
            assert poller._grace_start is None

    def test_grace_seconds_zero_transitions_immediately_to_car_off(self) -> None:
        """With grace_seconds=0, low voltage transitions straight to CAR_OFF."""
        poller = Poller(_make_config(grace_seconds=0))
        poller._api = MagicMock()
        poller._api.is_connected.return_value = True
        poller._api.query.return_value = MagicMock(raw=b"10.5V\r>")
        result = poller.poll_once()
        assert result.state == PollingState.CAR_OFF
        assert result.voltage == 10.5

    def test_voltage_check_disabled_and_atrv_unsupported(self) -> None:
        """Disabled voltage check or unsupported AT RV yields CAR_ON, None voltage."""
        for cfg in (
            _make_config(voltage_check=False),
            _make_config(atrv_supported=False),
        ):
            poller = Poller(cfg)
            poller._api = MagicMock()
            poller._api.is_connected.return_value = True
            result = poller.poll_once()
            assert result.state == PollingState.CAR_ON
            assert result.voltage is None

    def test_unparsable_or_empty_voltage_clears_grace_start(self) -> None:
        """Unparsable/empty AT RV returns CAR_ON and clears stale _grace_start."""
        poller = Poller(_make_config())
        poller._grace_start = 50.0
        poller._api = MagicMock()
        poller._api.is_connected.return_value = True
        poller._api.query.return_value = MagicMock(raw=b"NO DATA\r>")
        result = poller.poll_once()
        assert result.state == PollingState.CAR_ON
        assert result.voltage is None
        assert poller._grace_start is None

        poller._grace_start = 50.0
        poller._api.query.return_value = MagicMock(raw=b"")
        result2 = poller.poll_once()
        assert result2.state == PollingState.CAR_ON
        assert poller._grace_start is None

    def test_transport_error_during_query_plan_resets_connection(self) -> None:
        """Transport errors inside _run_query_plan propagate to poll_once and reset _api."""
        profile = ProfileConfig(standard_pids=["ENGINE_SPEED", "VEHICLE_SPEED"])
        poller = Poller(_make_config(profile=profile, voltage_check=False))
        api = MagicMock()
        api.is_connected.return_value = True
        api.query.side_effect = TimeoutError("BLE read timed out")
        poller._api = api
        poller._current_context = CanContext()
        poller._state = PollingState.CAR_ON

        result = poller.poll_once()
        assert result.state == PollingState.CAR_ON
        assert result.any_success is False
        assert poller._api is None
        api.close.assert_called_once()
        # Stopped immediately on first PID rather than hammering VEHICLE_SPEED too
        assert api.query.call_count == 1

    def test_per_pid_obd_error_does_not_reset_connection(self) -> None:
        """Per-PID ResponseBaseError skips only that PID and keeps polling."""
        profile = ProfileConfig(standard_pids=["ENGINE_SPEED", "VEHICLE_SPEED"])
        poller = Poller(_make_config(profile=profile, voltage_check=False))
        api = MagicMock()
        api.is_connected.return_value = True
        api.query.side_effect = [
            MissingDataError(b"NO DATA\r>"),
            MagicMock(raw=b"7E8 03 41 0D 3C\r>", value=60),
        ]
        poller._api = api
        poller._current_context = CanContext()

        result = poller.poll_once()
        assert result.any_success is True
        assert result.data == {"VEHICLE_SPEED": 60}
        assert poller._api is api


class TestScanSupportedStandardPids:
    """Poller.scan_supported_standard_pids resets context and maps transport errors."""

    def test_raises_when_disconnected(self) -> None:
        """Calling while disconnected raises RuntimeError."""
        poller = Poller(_make_config())
        with pytest.raises(RuntimeError, match="not connected"):
            poller.scan_supported_standard_pids()

    def test_resets_custom_context_before_scanning(self) -> None:
        """If left in a custom context, transitions to default before sending 01 00."""
        poller = Poller(_make_config())
        api = MagicMock()
        api.is_connected.return_value = True
        api.protocol = Protocol.ISO_15765_4_CAN
        api.transport.read_bytes.return_value = b"OK\r>"
        poller._api = api
        poller._current_context = CanContext(header="7E5", filter="7ED")

        with (
            patch("elm327_obdii.polling._detect_protocol", return_value="6"),
            patch(
                "elm327_obdii.polling.scan_supported_pids",
                return_value=["ENGINE_SPEED"],
            ) as mock_scan,
        ):
            assert poller.scan_supported_standard_pids() == ["ENGINE_SPEED"]
            mock_scan.assert_called_once_with(api)

        assert poller._current_context == CanContext()
        writes = [c.args[0] for c in api.transport.write_bytes.call_args_list]
        assert writes == [b"ATCRA\r", b"ATSH7DF\r"]

    def test_transport_error_resets_connection_and_raises_transport_error(self) -> None:
        """BLE error during scan closes _api and raises TransportError."""
        poller = Poller(_make_config())
        api = MagicMock()
        api.is_connected.return_value = True
        poller._api = api
        poller._current_context = CanContext()

        with (
            patch(
                "elm327_obdii.polling.scan_supported_pids",
                side_effect=BleakError("disconnected"),
            ),
            pytest.raises(TransportError),
        ):
            poller.scan_supported_standard_pids()

        api.close.assert_called_once()
        assert poller._api is None


class TestApplyCanContext:
    """CAN-context transition logic, ordering, protocol restoration, and safety."""

    def test_default_context_calls_reset(self) -> None:
        """Transitioning to the default context calls _reset_to_default_addressing."""
        transport = MagicMock()
        api = MagicMock()
        with patch("elm327_obdii.polling._reset_to_default_addressing") as mock_reset:
            _apply_can_context(transport, CanContext(), api)
            mock_reset.assert_called_once_with(transport, api)

    def test_custom_context_sends_sh_and_cra(self) -> None:
        """A custom context sends ATSH and ATCRA."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"OK\r>"
        api = MagicMock()
        ctx = CanContext(header="7E5", filter="7ED")
        _apply_can_context(transport, ctx, api)
        calls = [call.args[0] for call in transport.write_bytes.call_args_list]
        assert calls == [b"ATSH7E5\r", b"ATCRA7ED\r"]

    def test_extra_init_sent_and_empty_segments_stripped(self) -> None:
        """Extra init commands are split by semicolon and empty segments skipped."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"OK\r>"
        api = MagicMock()
        ctx = CanContext(extra_init="ATST64;; ;ATFCSM0")
        _apply_can_context(transport, ctx, api)
        calls = [call.args[0] for call in transport.write_bytes.call_args_list]
        assert calls == [b"ATST64\r", b"ATFCSM0\r"]

    def test_disallowed_extra_init_commands_blocked(self) -> None:
        """Non-AT commands (e.g. '04' Clear DTCs) and dangerous AT cmds are ignored."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"OK\r>"
        api = MagicMock()
        ctx = CanContext(
            extra_init="04;ATH0;ATS0;ATE1;ATZ;ATD;ATPPFFOFF;AT@3123456789012;ATST64"
        )
        _apply_can_context(transport, ctx, api)
        calls = [call.args[0] for call in transport.write_bytes.call_args_list]
        assert calls == [b"ATST64\r"]

    def test_29bit_context_uses_attp_then_atcp_atsh_atcra_then_fc(self) -> None:
        """29-bit contexts prefer ATTP7 (RAM-only), then ATCP+6-char ATSH, ATCRA, FC."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"OK\r>"
        api = MagicMock()
        ctx = CanContext(
            header="18DA01F1",
            filter="18DAF101",
            extra_init="ATSP7;ATFCSH18DA01F1;ATFCSD300000;ATFCSM1",
        )
        _apply_can_context(transport, ctx, api)
        calls = [call.args[0] for call in transport.write_bytes.call_args_list]
        assert calls == [
            b"ATTP7\r",
            b"ATCP18\r",
            b"ATSHDA01F1\r",
            b"ATCRA18DAF101\r",
            b"ATFCSH18DA01F1\r",
            b"ATFCSD300000\r",
            b"ATFCSM1\r",
        ]

    def test_attp_rejected_falls_back_to_atsp(self) -> None:
        """If a clone rejects ATTP with '?', falls back to ATSP."""
        transport = MagicMock()
        transport.read_bytes.side_effect = [b"?\r>", b"OK\r>", b"OK\r>", b"OK\r>"]
        api = MagicMock()
        ctx = CanContext(header="18DA01F1", extra_init="ATSP7")
        _apply_can_context(transport, ctx, api)
        calls = [call.args[0] for call in transport.write_bytes.call_args_list]
        assert calls[:2] == [b"ATTP7\r", b"ATSP7\r"]

    def test_explicit_atcp_in_extra_init_runs_before_atsh(self) -> None:
        """Explicit ATCP in extra_init executes before ATSH."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"OK\r>"
        api = MagicMock()
        ctx = CanContext(
            header="DA28F1", extra_init="ATFCSH7E5;ATCP14;ATFCSD300000;ATFCSM1"
        )
        _apply_can_context(transport, ctx, api)
        calls = [call.args[0] for call in transport.write_bytes.call_args_list]
        assert calls == [
            b"ATCP14\r",
            b"ATSHDA28F1\r",
            b"ATFCSH7E5\r",
            b"ATFCSD300000\r",
            b"ATFCSM1\r",
        ]

    def test_7char_29bit_header_zero_padded(self) -> None:
        """A 7-char 29-bit header is zero-padded to 8 chars for ATCP + ATSH."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"OK\r>"
        api = MagicMock()
        _apply_can_context(transport, CanContext(header="8DA01F1"), api)
        calls = [call.args[0] for call in transport.write_bytes.call_args_list]
        assert calls == [b"ATCP08\r", b"ATSHDA01F1\r"]

    def test_same_protocol_29bit_switch_skips_proto_and_clears_fc_and_filter(
        self,
    ) -> None:
        """Switching between 29-bit ECUs avoids redundant proto switch and clears stale state."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"OK\r>"
        api = MagicMock()
        prev = CanContext(
            header="18DA01F1",
            filter="18DAF101",
            extra_init="ATSP7;ATFCSH18DA01F1;ATFCSD300000;ATFCSM1",
        )
        nxt = CanContext(header="14DA28F1", filter=None, extra_init="ATSP7")
        _apply_can_context(transport, nxt, api, previous_context=prev)
        calls = [call.args[0] for call in transport.write_bytes.call_args_list]
        assert calls == [
            b"ATCP14\r",
            b"ATSHDA28F1\r",
            b"ATCRA\r",
            b"ATFCSM0\r",
        ]

    def test_29bit_to_11bit_switch_restores_11bit_protocol(self) -> None:
        """Switching from an explicit ATSP7 context to an 11-bit header sends ATTP6."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"OK\r>"
        api = MagicMock()
        prev = CanContext(header="18DA01F1", filter="18DAF101", extra_init="ATSP7")
        nxt = CanContext(header="7E5", filter="7ED")
        _apply_can_context(transport, nxt, api, previous_context=prev)
        calls = [call.args[0] for call in transport.write_bytes.call_args_list]
        assert calls == [
            b"ATTP6\r",
            b"ATSH7E5\r",
            b"ATCRA7ED\r",
        ]

    def test_250k_29bit_protocol_kept_and_switches_to_250k_11bit(self) -> None:
        """Protocol 9 (250k 29-bit) is kept over ATSP7 and switches to ATTP8 for 11-bit."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"OK\r>"
        api = MagicMock()
        api.protocol = Protocol.ISO_15765_4_CAN_D
        state = _CanSessionState(base_protocol="9", active_protocol="9")

        ctx_29 = CanContext(header="18DA01F1", filter="18DAF101", extra_init="ATSP7")
        _apply_can_context(transport, ctx_29, api, session_state=state)
        calls = [call.args[0] for call in transport.write_bytes.call_args_list]
        assert calls == [b"ATCP18\r", b"ATSHDA01F1\r", b"ATCRA18DAF101\r"]
        assert state.active_protocol == "9"

        transport.write_bytes.reset_mock()
        ctx_11 = CanContext(header="7E5", filter="7ED")
        _apply_can_context(
            transport, ctx_11, api, previous_context=ctx_29, session_state=state
        )
        calls2 = [call.args[0] for call in transport.write_bytes.call_args_list]
        assert calls2 == [b"ATTP8\r", b"ATSH7E5\r", b"ATCRA7ED\r"]
        assert state.active_protocol == "8"

    def test_returning_from_29bit_to_default_restores_11bit_base_protocol(self) -> None:
        """Returning from ATSP7 to CanContext() restores base Protocol 6 before reset."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"OK\r>"
        api = MagicMock()
        api.protocol = Protocol.ISO_15765_4_CAN
        state = _CanSessionState(
            base_protocol="6", active_protocol="7", fcm_active=True, cea_active=True
        )
        prev = CanContext(
            header="18DA01F1",
            filter="18DAF101",
            extra_init="ATSP7;ATCEA12;ATFCSH18DA01F1;ATFCSD300000;ATFCSM1",
        )
        with patch("elm327_obdii.polling._detect_protocol", return_value="6"):
            _apply_can_context(
                transport, CanContext(), api, previous_context=prev, session_state=state
            )
        calls = [call.args[0] for call in transport.write_bytes.call_args_list]
        assert calls == [
            b"ATFCSM0\r",
            b"ATCEA\r",
            b"ATTP6\r",
            b"ATCRA\r",
            b"ATSH7DF\r",
        ]
        assert state.active_protocol == "6"
        assert state.fcm_active is False
        assert state.cea_active is False

    def test_connect_while_ecu_asleep_lazily_records_base_protocol_before_switch(
        self,
    ) -> None:
        """When api.protocol is UNKNOWN/AUTO at connect, base_protocol is probed before switching."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"OK\r>"
        api = MagicMock()
        api.protocol = Protocol.UNKNOWN
        # Case 1: ECU has since woken on Protocol 6 (ATDPN -> A6)
        api.query.return_value = MagicMock(raw=b"A6\r\r>")
        state = _CanSessionState(base_protocol=None, active_protocol=None)
        ctx_29 = CanContext(header="18DA01F1", filter="18DAF101", extra_init="ATSP7")

        _apply_can_context(transport, ctx_29, api, session_state=state)
        assert state.base_protocol == "6"
        assert state.active_protocol == "7"
        assert [c.args[0] for c in transport.write_bytes.call_args_list] == [
            b"ATTP7\r",
            b"ATCP18\r",
            b"ATSHDA01F1\r",
            b"ATCRA18DAF101\r",
        ]

        # Returning to default context restores Protocol 6
        transport.write_bytes.reset_mock()
        api.query.return_value = MagicMock(raw=b"6\r\r>")
        _apply_can_context(
            transport, CanContext(), api, previous_context=ctx_29, session_state=state
        )
        assert state.active_protocol == "6"
        assert [c.args[0] for c in transport.write_bytes.call_args_list] == [
            b"ATTP6\r",
            b"ATCRA\r",
            b"ATSH7DF\r",
        ]

        # Case 2: ATDPN returns unparsable/empty while still asleep -> defaults base to "0" (AUTO)
        transport.write_bytes.reset_mock()
        api.query.return_value = MagicMock(raw=b"")
        state2 = _CanSessionState(base_protocol=None, active_protocol=None)
        _apply_can_context(transport, ctx_29, api, session_state=state2)
        assert state2.base_protocol == "0"
        assert state2.active_protocol == "7"

        transport.write_bytes.reset_mock()
        api.query.return_value = MagicMock(raw=b"A6\r\r>")
        _apply_can_context(
            transport, CanContext(), api, previous_context=ctx_29, session_state=state2
        )
        assert state2.active_protocol == "0"
        assert [c.args[0] for c in transport.write_bytes.call_args_list] == [
            b"ATTP0\r",
            b"ATCRA\r",
            b"ATSH7DF\r",
        ]

    def test_cea_reset_when_leaving_extended_addressing_context(self) -> None:
        """Leaving a context with ATCEA<hh> sends bare ATCEA."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"OK\r>"
        api = MagicMock()
        prev = CanContext(header="7E5", filter="7ED", extra_init="ATCEA12")
        nxt = CanContext(header="7E6", filter="7EE")
        _apply_can_context(transport, nxt, api, previous_context=prev)
        calls = [call.args[0] for call in transport.write_bytes.call_args_list]
        assert calls == [b"ATSH7E6\r", b"ATCRA7EE\r", b"ATCEA\r"]

    def test_header_reset_when_transitioning_from_custom_header_to_none_header(
        self,
    ) -> None:
        """Switching from custom header to header=None with extra_init resets ATSH."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"OK\r>"
        api = MagicMock()
        api.protocol = Protocol.ISO_15765_4_CAN
        prev = CanContext(header="7E5", filter="7ED")
        nxt = CanContext(header=None, filter=None, extra_init="ATST64")
        _apply_can_context(transport, nxt, api, previous_context=prev)
        calls = [call.args[0] for call in transport.write_bytes.call_args_list]
        assert calls == [b"ATSH7DF\r", b"ATCRA\r", b"ATST64\r"]

        # 29-bit variant resets to 18DB33F1
        transport.write_bytes.reset_mock()
        api.protocol = Protocol.ISO_15765_4_CAN_B
        _apply_can_context(transport, nxt, api, previous_context=prev)
        assert [c.args[0] for c in transport.write_bytes.call_args_list] == [
            b"ATCP18\r",
            b"ATSHDB33F1\r",
            b"ATCRA\r",
            b"ATST64\r",
        ]

    def test_11bit_to_29bit_header_auto_switches_protocol(self) -> None:
        """Switching from 11-bit protocol to an 8-char 29-bit header without ATSP sends ATTP7."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"OK\r>"
        api = MagicMock()
        api.protocol = Protocol.ISO_15765_4_CAN
        state = _CanSessionState(base_protocol="6", active_protocol="6")
        _apply_can_context(
            transport, CanContext(header="18DA01F1"), api, session_state=state
        )
        assert [c.args[0] for c in transport.write_bytes.call_args_list] == [
            b"ATTP7\r",
            b"ATCP18\r",
            b"ATSHDA01F1\r",
        ]
        assert state.active_protocol == "7"

    def test_unsupported_at_command_cached_normalized(self) -> None:
        """Commands rejected with '?' are cached and skipped on subsequent calls."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"?\r>"
        unsupported: set[str] = set()
        _send_extra_at(transport, "ATFCSM 1", unsupported)
        assert "ATFCSM1" in unsupported
        assert transport.write_bytes.call_count == 1
        _send_extra_at(transport, "ATFCSM1", unsupported)
        assert transport.write_bytes.call_count == 1


class TestResetToDefaultAddressing:
    """_reset_to_default_addressing protocol-aware resets and ATD re-init."""

    def test_11bit_protocol_sends_7df(self) -> None:
        """Protocol 6 (11-bit CAN) resets to ATSH7DF."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"OK\r>"
        api = MagicMock()
        with patch("elm327_obdii.polling._detect_protocol", return_value="6"):
            _reset_to_default_addressing(transport, api)
        calls = [call.args[0] for call in transport.write_bytes.call_args_list]
        assert calls == [b"ATCRA\r", b"ATSH7DF\r"]

    def test_29bit_protocol_sends_18db33f1(self) -> None:
        """Protocol 7 (29-bit CAN) resets via ATCP18 + ATSHDB33F1."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"OK\r>"
        api = MagicMock()
        with patch("elm327_obdii.polling._detect_protocol", return_value="7"):
            _reset_to_default_addressing(transport, api)
        calls = [call.args[0] for call in transport.write_bytes.call_args_list]
        assert calls == [b"ATCRA\r", b"ATCP18\r", b"ATSHDB33F1\r"]

    def test_unknown_protocol_sends_atd_and_reinits_framing(self) -> None:
        """Unknown protocol sends ATD followed by ATE0, ATH1, ATS1."""
        transport = MagicMock()
        transport.read_bytes.return_value = b"OK\r>"
        api = MagicMock()
        with patch("elm327_obdii.polling._detect_protocol", return_value=None):
            _reset_to_default_addressing(transport, api)
        calls = [call.args[0] for call in transport.write_bytes.call_args_list]
        assert calls == [b"ATCRA\r", b"ATD\r", b"ATE0\r", b"ATH1\r", b"ATS1\r"]

    def test_detect_protocol_handles_auto_prefix(self) -> None:
        """_detect_protocol strips the 'A' auto-detection prefix from ATDPN."""
        api = MagicMock()
        api.query.return_value = MagicMock(raw=b"A6\r\r>")
        assert _detect_protocol(api) == "6"

        api.query.return_value = MagicMock(raw=b"")
        assert _detect_protocol(api) is None


class TestSendAtAndBatching:
    """_send_at propagation and multi-signal query batching."""

    def test_send_at_rejects_crlf_and_propagates_transport_error(self) -> None:
        """_send_at rejects CR/LF and lets transport errors propagate."""
        transport = MagicMock()
        with pytest.raises(ValueError, match="CR/LF"):
            _send_at(transport, "ATSH7E5\r04")

        transport.write_bytes.side_effect = TimeoutError("timed out")
        with pytest.raises(TimeoutError):
            _send_at(transport, "ATSH7E5")

    def test_run_query_plan_batches_shared_custom_pid_wire_query(self) -> None:
        """Multiple CustomPids with the same (context, mode, query) query the ECU once."""
        profile = ProfileConfig(
            custom_pids=[
                CustomPid(
                    id="sig_a",
                    name="Sig A",
                    mode="22",
                    query="1E32",
                    can_header="7E5",
                    can_filter="7ED",
                    fmt={"bix": 0, "len": 8},
                ),
                CustomPid(
                    id="sig_b",
                    name="Sig B",
                    mode="22",
                    query="1E32",
                    can_header="7E5",
                    can_filter="7ED",
                    fmt={"bix": 8, "len": 8},
                ),
            ]
        )
        plan = _build_query_plan_from_profile(profile)
        api = MagicMock()
        api.transport.read_bytes.return_value = b"OK\r>"
        api.query.return_value = MagicMock(raw=b"7ED 05 62 1E 32 0A 14\r>")

        data, any_success, ctx = _run_query_plan(api, plan, CanContext())
        assert any_success is True
        assert data == {"sig_a": 10.0, "sig_b": 20.0}
        assert ctx == CanContext(header="7E5", filter="7ED")
        # Wire query issued ONCE for both signals!
        assert api.query.call_count == 1

    def test_run_query_plan_does_not_advance_ctx_when_send_at_fails(self) -> None:
        """If _apply_can_context fails with transport error, exception propagates."""
        profile = ProfileConfig(
            custom_pids=[
                CustomPid(
                    id="sig",
                    name="Sig",
                    mode="22",
                    query="028C",
                    can_header="7E5",
                    fmt={"bix": 0, "len": 8},
                )
            ]
        )
        plan = _build_query_plan_from_profile(profile)
        api = MagicMock()
        api.transport.write_bytes.side_effect = TransportError("disconnected")

        with pytest.raises(TransportError):
            _run_query_plan(api, plan, CanContext())


class TestBuildQueryPlanFromProfile:
    """The profile -> query-plan translation."""

    def test_empty_profile(self) -> None:
        """An empty profile produces an empty plan."""
        assert _build_query_plan_from_profile(ProfileConfig()) == []

    def test_standard_pids_only(self) -> None:
        """Standard PIDs produce a single default-context group."""
        profile = ProfileConfig(standard_pids=["ENGINE_SPEED", "VEHICLE_SPEED"])
        plan = _build_query_plan_from_profile(profile)
        assert len(plan) == 1
        assert plan[0][0] == CanContext()
        assert len(plan[0][1]) == 2

    def test_hex_mode_10_built_as_0x10_not_0x0a(self) -> None:
        """Mode '10' builds wire command '10 03', not Mode.PERMANENT_DTC '0A 03'."""
        profile = ProfileConfig(
            custom_pids=[
                CustomPid(
                    id="m10",
                    name="Session",
                    mode="10",
                    query="03",
                    fmt={"bix": 0, "len": 8},
                )
            ]
        )
        plan = _build_query_plan_from_profile(profile)
        item = plan[0][1][0]
        assert item.command.build() == b"10 03\r"

    def test_invalid_mode_query_header_or_fmt_skipped(self) -> None:
        """Invalid mode, query, CAN header, or fmt is skipped, leaving valid PIDs."""
        profile = ProfileConfig(
            custom_pids=[
                CustomPid(
                    id="b1",
                    name="BadMode",
                    mode="ZZ",
                    query="01",
                    fmt={"bix": 0, "len": 8},
                ),
                CustomPid(
                    id="b2",
                    name="BadQuery",
                    mode="22",
                    query="02\r04",
                    fmt={"bix": 0, "len": 8},
                ),
                CustomPid(
                    id="b3",
                    name="BadHdr",
                    mode="22",
                    query="028C",
                    can_header="7E5\r04",
                    fmt={"bix": 0, "len": 8},
                ),
                CustomPid(
                    id="b4",
                    name="BadFmt",
                    mode="22",
                    query="FFFF",
                    fmt={"bix": -1, "len": 8},
                ),
                CustomPid(
                    id="good",
                    name="Good",
                    mode="22",
                    query="FFFF",
                    fmt={"bix": 0, "len": 8},
                ),
            ]
        )
        plan = _build_query_plan_from_profile(profile)
        keys = [item.key for _, items in plan for item in items]
        assert keys == ["good"]

    def test_unknown_standard_pid_skipped(self) -> None:
        """An unknown standard PID name is skipped with a warning."""
        profile = ProfileConfig(standard_pids=["NONEXISTENT", "ENGINE_SPEED"])
        plan = _build_query_plan_from_profile(profile)
        assert [item.key for _, items in plan for item in items] == ["ENGINE_SPEED"]


class TestPollResult:
    """The PollResult dataclass defaults."""

    def test_defaults_and_values(self) -> None:
        """PollResult defaults and field storage."""
        result = PollResult(state=PollingState.CAR_ON)
        assert result.data == {}
        assert result.any_success is False
        assert result.voltage is None

        result2 = PollResult(
            state=PollingState.CAR_ON,
            data={"ENGINE_SPEED": 1500.0},
            any_success=True,
            voltage=14.2,
        )
        assert result2.data["ENGINE_SPEED"] == 1500.0
        assert result2.any_success is True
        assert result2.voltage == 14.2
