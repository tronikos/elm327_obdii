"""Tests for :mod:`elm327_obdii.__main__` (standalone CLI)."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from elm327_obdii import (
    ConnectionTestResult,
    PollerConfig,
    PollingState,
    PollResult,
    ProfileConfig,
    __main__ as cli,
)


def _sample_config() -> dict:
    """Return a valid saved CLI config dict."""
    return {
        "address": "AA:BB:CC:DD:EE:FF",
        "uuid_write": "0000fff2-0000-1000-8000-00805f9b34fb",
        "uuid_read": "0000fff1-0000-1000-8000-00805f9b34fb",
        "atrv_supported": True,
        "voltage_check": True,
        "voltage_on": 13.1,
        "voltage_off": 13.0,
        "grace_seconds": 30,
        "profile": {
            "standard_pids": ["FUEL_LEVEL"],
            "custom_pids": [
                {
                    "id": "soc",
                    "name": "SOC",
                    "mode": "22",
                    "query": "028C",
                    "fmt": {"bix": 0, "len": 8, "div": 2.55},
                    "can_header": "7E5",
                    "can_filter": "7ED",
                    "unit": "%",
                }
            ],
        },
    }


class TestArgparseAndConfig:
    """CLI argument parsing and config persistence."""

    def test_parse_args_defaults_and_flags(self, tmp_path: Path) -> None:
        """Valid flags parse cleanly."""
        cfg_file = tmp_path / "my.json"
        args = cli._parse_args(
            [
                "-d",
                "-c",
                str(cfg_file),
                "--reconfigure",
                "--no-profile",
                "--interval",
                "2.5",
                "--once",
            ]
        )
        assert args.debug is True
        assert args.config == cfg_file
        assert args.reconfigure is True
        assert args.no_profile is True
        assert args.interval == 2.5
        assert args.once is True

    @pytest.mark.parametrize("bad_interval", ["0", "-5", "nan", "inf", "abc"])
    def test_parse_args_rejects_invalid_interval(self, bad_interval: str) -> None:
        """Non-positive, NaN, infinite, or non-numeric intervals fail argparse."""
        with pytest.raises(SystemExit):
            cli._parse_args(["--interval", bad_interval])

    def test_save_and_load_config_round_trip(self, tmp_path: Path) -> None:
        """save_config writes atomically and load_config reads back cleanly."""
        cfg_path = tmp_path / "nested" / "cfg.json"
        data = _sample_config()
        cli.save_config(cfg_path, data)
        assert cli.load_config(cfg_path) == data

    def test_load_config_missing_corrupt_or_non_dict(self, tmp_path: Path) -> None:
        """Missing, invalid JSON, or non-object JSON returns None."""
        assert cli.load_config(tmp_path / "missing.json") is None

        bad_json = tmp_path / "bad.json"
        bad_json.write_text("{not json")
        assert cli.load_config(bad_json) is None

        list_json = tmp_path / "list.json"
        list_json.write_text("[1, 2, 3]")
        assert cli.load_config(list_json) is None

    def test_poller_config_dict_round_trip_and_validation(self) -> None:
        """_poller_config_from_dict and _to_dict round-trip and reject bad data."""
        cfg = _sample_config()
        poller_cfg = cli._poller_config_from_dict(cfg)
        assert poller_cfg.profile.standard_pids == ["FUEL_LEVEL"]
        assert len(poller_cfg.profile.custom_pids) == 1
        dumped = cli._poller_config_to_dict(
            poller_cfg, cfg["address"], cfg["uuid_write"], cfg["uuid_read"]
        )
        assert dumped["address"] == cfg["address"]
        assert dumped["voltage_on"] == 13.1

        with pytest.raises(ValueError, match="profile"):
            cli._poller_config_from_dict({"profile": "not-a-dict"})
        with pytest.raises(ValueError, match="numeric"):
            cli._poller_config_from_dict({"voltage_on": "abc"})
        with pytest.raises(ValueError, match="finite"):
            cli._poller_config_from_dict({"voltage_on": float("nan")})

    def test_validate_adapter_config_rejects_missing_keys(self) -> None:
        """Missing adapter keys raise ValueError instead of raw KeyError."""
        with pytest.raises(ValueError, match="address"):
            cli._validate_adapter_config({"uuid_write": "w", "uuid_read": "r"})
        with pytest.raises(ValueError, match="uuid_write"):
            cli._validate_adapter_config({"address": "AA:BB", "uuid_read": "r"})


class TestFormattingAndListing:
    """Output helpers: list_pids, print_poll_result, _state_interval."""

    def test_list_pids_prints_standard_custom_and_empty(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """list_pids prints both populated and empty profiles cleanly."""
        cfg = cli._poller_config_from_dict(_sample_config())
        cli.list_pids(cfg)
        out = capsys.readouterr().out
        assert "FUEL_LEVEL" in out
        assert "SOC" in out
        assert "header=7E5" in out

        empty_cfg = PollerConfig(
            profile=ProfileConfig(),
            atrv_supported=True,
            voltage_check_enabled=True,
            voltage_on=13.1,
            voltage_off=13.0,
            grace_seconds=30,
        )
        cli.list_pids(empty_cfg)
        assert "(no PIDs in profile)" in capsys.readouterr().out

    def test_print_poll_result_and_state_interval(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """print_poll_result formats voltage, state, and sorted data keys."""
        cli.print_poll_result(
            PollResult(
                state=PollingState.CAR_ON,
                voltage=14.2,
                any_success=True,
                data={"FUEL_LEVEL": 75.0, "EMPTY": None},
            ),
            poll_number=1,
        )
        out = capsys.readouterr().out
        assert "14.20 V" in out
        assert "FUEL_LEVEL: 75.0" in out
        assert "EMPTY: <none>" in out

        cli.print_poll_result(PollResult(state=PollingState.CAR_OFF), poll_number=2)
        out2 = capsys.readouterr().out
        assert "voltage:  <none>" in out2
        assert "data:     <empty>" in out2

        assert cli._state_interval(PollingState.CAR_OFF, None) == 300.0
        assert cli._state_interval(PollingState.CAR_OFF, 2.0) == 2.0


class TestDeviceScanningAndWizard:
    """BLE discovery, RSSI handling, profile picking, and setup wizard."""

    async def test_scan_for_obd_devices_uses_return_adv_and_known_keywords(
        self,
    ) -> None:
        """Prioritizes known OBD adapter brands and captures AdvertisementData RSSI."""
        d1 = MagicMock(address="11:22")
        d1.name = "Veepeak BLE+"
        d2 = MagicMock(address="33:44")
        d2.name = "TV"
        adv1 = MagicMock(rssi=-55)
        adv2 = MagicMock(rssi=-80)
        with patch(
            "elm327_obdii.__main__.BleakScanner.discover",
            new=AsyncMock(return_value={"11:22": (d1, adv1), "33:44": (d2, adv2)}),
        ):
            found = await cli._scan_for_obd_devices(scan_timeout=1.0)
        assert found == [(d1, -55)]

    async def test_scan_for_obd_devices_falls_back_to_all_devices(self) -> None:
        """If no known adapter name matches, returns all discovered devices."""
        d1 = MagicMock(address="11:22")
        d1.name = "MyCustomDongle"
        adv1 = MagicMock(rssi=-62)
        with patch(
            "elm327_obdii.__main__.BleakScanner.discover",
            new=AsyncMock(return_value={"11:22": (d1, adv1)}),
        ):
            found = await cli._scan_for_obd_devices(scan_timeout=1.0)
        assert found == [(d1, -62)]

    async def test_scan_handles_ble_exception(self) -> None:
        """BLE scan error returns empty list without crashing."""
        with patch(
            "elm327_obdii.__main__.BleakScanner.discover",
            new=AsyncMock(side_effect=RuntimeError("no bluetooth")),
        ):
            assert await cli._scan_for_obd_devices(scan_timeout=1.0) == []

    async def test_run_setup_wizard_does_not_save_on_failed_probe(
        self, tmp_path: Path
    ) -> None:
        """Failed adapter probe returns None and does NOT write config."""
        cfg_path = tmp_path / "cfg.json"
        dev = MagicMock(address="AA:BB")
        dev.name = "OBDII"
        with (
            patch(
                "elm327_obdii.__main__._scan_for_obd_devices",
                new=AsyncMock(return_value=[(dev, -60)]),
            ),
            patch("builtins.input", side_effect=["1", "1"]),
            patch(
                "elm327_obdii.__main__.probe_adapter",
                return_value=ConnectionTestResult(None, "w", "r", None),
            ),
        ):
            res = await cli.run_setup_wizard(cfg_path)

        assert res is None
        assert not cfg_path.exists()

    async def test_run_setup_wizard_saves_config_on_success(
        self, tmp_path: Path
    ) -> None:
        """Successful setup wizard writes config atomically and returns it."""
        cfg_path = tmp_path / "cfg.json"
        dev = MagicMock(address="AA:BB:CC:DD:EE:FF")
        dev.name = "OBDII"
        with (
            patch(
                "elm327_obdii.__main__._scan_for_obd_devices",
                new=AsyncMock(return_value=[(dev, -50)]),
            ),
            patch("builtins.input", side_effect=["1", "1"]),
            patch(
                "elm327_obdii.__main__.probe_adapter",
                return_value=ConnectionTestResult(
                    True, "real-w", "real-r", ["ENGINE_SPEED", "FUEL_LEVEL"]
                ),
            ),
        ):
            res = await cli.run_setup_wizard(cfg_path)

        assert res is not None
        assert res["uuid_write"] == "real-w"
        assert res["uuid_read"] == "real-r"
        assert cfg_path.exists()
        assert json.loads(cfg_path.read_text())["address"] == "AA:BB:CC:DD:EE:FF"

    async def test_pick_wican_and_obdb_profiles(self) -> None:
        """WiCAN and OBDb profile pickers handle selection and empty catalogs."""
        wican_raw = {
            "car_model": "VW: e-Golf",
            "pids": [
                {
                    "pid": "22028C",
                    "parameters": [{"name": "SOC", "expression": "B4/2.55"}],
                }
            ],
        }
        with (
            patch(
                "elm327_obdii.__main__.fetch_wican_profiles",
                new=AsyncMock(return_value={"VW: e-Golf": wican_raw}),
            ),
            patch("builtins.input", side_effect=["1"]),
        ):
            prof = await cli._pick_wican_profile()
        assert len(prof.custom_pids) == 1

        obdb_default = {
            "commands": [
                {
                    "hdr": "7E5",
                    "rax": "7ED",
                    "cmd": {"22": "028C"},
                    "filter": {"years": [2019]},
                    "signals": [
                        {"id": "SOC", "name": "SOC", "fmt": {"bix": 0, "len": 8}}
                    ],
                }
            ]
        }
        with (
            patch(
                "elm327_obdii.__main__.fetch_obdb_vehicles",
                new=AsyncMock(
                    return_value={("Volkswagen", "e-Golf"): "Volkswagen-e-Golf"}
                ),
            ),
            patch(
                "elm327_obdii.__main__.fetch_obdb_repo_default_json",
                new=AsyncMock(return_value=obdb_default),
            ),
            patch("builtins.input", side_effect=["1", "1", "1"]),
        ):
            prof2 = await cli._pick_obdb_profile()
        assert len(prof2.custom_pids) == 1

    async def test_pick_profile_routing_and_error_fallbacks(self) -> None:
        """_pick_profile routes 1/2/3; empty catalogs and import failures fall back."""
        with patch("builtins.input", side_effect=["", "bad", "9", "1"]):
            prof = await cli._pick_profile()
        assert prof.standard_pids == ["FUEL_LEVEL"]

        with (
            pytest.raises(KeyboardInterrupt),
            patch("builtins.input", side_effect=EOFError),
        ):
            cli._prompt_choice("Pick: ", 3)

        with patch(
            "elm327_obdii.__main__.fetch_wican_profiles",
            new=AsyncMock(return_value={}),
        ):
            assert (await cli._pick_wican_profile()).standard_pids == ["FUEL_LEVEL"]

        with (
            patch(
                "elm327_obdii.__main__.fetch_wican_profiles",
                new=AsyncMock(return_value={"Car": "not-a-dict"}),
            ),
            patch("builtins.input", side_effect=["1"]),
        ):
            assert (await cli._pick_wican_profile()).standard_pids == ["FUEL_LEVEL"]

        with patch(
            "elm327_obdii.__main__.fetch_obdb_vehicles",
            new=AsyncMock(return_value={}),
        ):
            assert (await cli._pick_obdb_profile()).standard_pids == ["FUEL_LEVEL"]

        with (
            patch(
                "elm327_obdii.__main__.fetch_obdb_vehicles",
                new=AsyncMock(return_value={("VW", "e-Golf"): "VW-e-Golf"}),
            ),
            patch(
                "elm327_obdii.__main__.fetch_obdb_repo_default_json",
                new=AsyncMock(return_value=None),
            ),
            patch("builtins.input", side_effect=["1", "1"]),
        ):
            assert (await cli._pick_obdb_profile()).standard_pids == ["FUEL_LEVEL"]

        with (
            patch("builtins.input", side_effect=["2"]),
            patch(
                "elm327_obdii.__main__._pick_wican_profile",
                new=AsyncMock(return_value=ProfileConfig(standard_pids=["FUEL_LEVEL"])),
            ) as mock_wican,
        ):
            await cli._pick_profile()
        mock_wican.assert_awaited_once()

        with (
            patch("builtins.input", side_effect=["3"]),
            patch(
                "elm327_obdii.__main__._pick_obdb_profile",
                new=AsyncMock(return_value=ProfileConfig(standard_pids=["FUEL_LEVEL"])),
            ) as mock_obdb,
        ):
            await cli._pick_profile()
        mock_obdb.assert_awaited_once()

    async def test_probe_and_find_device_edge_cases(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Probe handles success=False and >10 PIDs; find_device handles errors."""
        dev = MagicMock(address="AA:BB")
        dev.name = "OBDII"
        many_pids = [f"PID_{i}" for i in range(15)]
        with patch(
            "elm327_obdii.__main__.probe_adapter",
            return_value=ConnectionTestResult(False, "w", "r", many_pids),
        ):
            w, r, atrv, conn = await cli._probe_and_get_uuids(dev)
        assert (w, r, atrv, conn) == ("w", "r", False, True)
        assert "... and 5 more" in capsys.readouterr().out

        with patch(
            "elm327_obdii.__main__.BleakScanner.find_device_by_address",
            new=AsyncMock(return_value=dev),
        ):
            assert await cli._find_device_by_address("AA:BB") is dev

        with patch(
            "elm327_obdii.__main__.BleakScanner.find_device_by_address",
            new=AsyncMock(side_effect=RuntimeError("bt down")),
        ):
            assert await cli._find_device_by_address("AA:BB") is None

    async def test_setup_wizard_no_devices_returns_none(self, tmp_path: Path) -> None:
        """No BLE devices found returns None cleanly."""
        with patch(
            "elm327_obdii.__main__._scan_for_obd_devices",
            new=AsyncMock(return_value=[]),
        ):
            assert await cli.run_setup_wizard(tmp_path / "cfg.json") is None

    async def test_scan_no_devices_at_all_and_list_return(self) -> None:
        """Empty scan returns []; legacy list discover return is also handled."""
        with patch(
            "elm327_obdii.__main__.BleakScanner.discover",
            new=AsyncMock(return_value={}),
        ):
            assert await cli._scan_for_obd_devices(1.0) == []

        d = MagicMock(address="11:22")
        d.name = "OBDII"
        with patch(
            "elm327_obdii.__main__.BleakScanner.discover",
            new=AsyncMock(return_value=[d]),
        ):
            assert await cli._scan_for_obd_devices(1.0) == [(d, d.rssi)]


class TestPollingLoopAndMain:
    """run_polling_loop reconnect/exit codes and main() entrypoint."""

    async def test_polling_loop_returns_1_on_missing_device_or_failed_connect(
        self,
    ) -> None:
        """Missing BLE device or failed initial connect returns exit code 1."""
        cfg = cli._poller_config_from_dict(_sample_config())
        args = cli._parse_args(["--once"])

        with patch(
            "elm327_obdii.__main__._find_device_by_address",
            new=AsyncMock(return_value=None),
        ):
            assert await cli.run_polling_loop(cfg, "AA:BB", "w", "r", args) == 1

        dev = MagicMock(address="AA:BB")
        dev.name = "OBDII"
        mock_poller = MagicMock()
        mock_poller.connect.return_value = False
        with (
            patch(
                "elm327_obdii.__main__._find_device_by_address",
                new=AsyncMock(return_value=dev),
            ),
            patch("elm327_obdii.__main__.Poller", return_value=mock_poller),
        ):
            assert await cli.run_polling_loop(cfg, "AA:BB", "w", "r", args) == 1

    async def test_polling_loop_reconnects_after_disconnect(self) -> None:
        """When poller disconnects mid-loop, run_polling_loop reconnects on next cycle."""
        cfg = cli._poller_config_from_dict(_sample_config())
        args = cli._parse_args(["--interval", "0.01"])
        dev = MagicMock(address="AA:BB")
        dev.name = "OBDII"

        mock_poller = MagicMock()
        mock_poller.connect.return_value = True
        # First poll connected -> drops -> second poll reconnects -> raise CancelledError
        type(mock_poller).is_connected = property(lambda self: self._conn_seq.pop(0))
        mock_poller._conn_seq = [True, False]
        mock_poller.poll_once.side_effect = [
            PollResult(
                state=PollingState.CAR_ON,
                voltage=14.0,
                any_success=True,
                data={"FUEL_LEVEL": 50.0},
            ),
            PollResult(
                state=PollingState.CAR_ON,
                voltage=14.1,
                any_success=True,
                data={"FUEL_LEVEL": 49.0},
            ),
        ]

        sleep_calls = 0

        async def fake_sleep(_sec: float) -> None:
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls >= 2:
                raise asyncio.CancelledError

        with (
            patch(
                "elm327_obdii.__main__._find_device_by_address",
                new=AsyncMock(return_value=dev),
            ),
            patch("elm327_obdii.__main__.Poller", return_value=mock_poller),
            patch("elm327_obdii.__main__.asyncio.sleep", new=fake_sleep),
            pytest.raises(asyncio.CancelledError),
        ):
            await cli.run_polling_loop(cfg, "AA:BB", "w", "r", args)

        # Initial connect + 1 reconnect
        assert mock_poller.connect.call_count == 2
        mock_poller.disconnect.assert_called_once()

    def test_main_list_pids_without_config_or_missing_adapter_keys(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """--list-pids works with no config and with partial config lacking address."""
        missing = tmp_path / "missing.json"
        assert cli.main(["-c", str(missing), "--list-pids"]) == 0
        assert "FUEL_LEVEL" in capsys.readouterr().out

        partial = tmp_path / "partial.json"
        partial.write_text(json.dumps({"profile": {"standard_pids": ["ENGINE_SPEED"]}}))
        assert cli.main(["-c", str(partial), "--list-pids"]) == 0
        assert "ENGINE_SPEED" in capsys.readouterr().out

        # Without --list-pids, missing adapter keys returns exit code 1 cleanly (no KeyError)
        assert cli.main(["-c", str(partial), "--once"]) == 1
        assert "missing required adapter field" in capsys.readouterr().err

    def test_main_reconfigure_preserves_old_config_when_cancelled(
        self, tmp_path: Path
    ) -> None:
        """--reconfigure keeps existing config intact if wizard is cancelled or fails."""
        cfg_path = tmp_path / "cfg.json"
        original = _sample_config()
        cli.save_config(cfg_path, original)

        with patch(
            "elm327_obdii.__main__.run_setup_wizard",
            new=AsyncMock(side_effect=KeyboardInterrupt),
        ):
            assert cli.main(["-c", str(cfg_path), "--reconfigure"]) == 0
        assert cli.load_config(cfg_path) == original

        with patch(
            "elm327_obdii.__main__.run_setup_wizard",
            new=AsyncMock(return_value=None),
        ):
            assert cli.main(["-c", str(cfg_path), "--reconfigure"]) == 1
        assert cli.load_config(cfg_path) == original

    def test_main_no_profile_overrides_saved_profile(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """--no-profile replaces saved custom profile with RECOMMENDED_DEFAULTS."""
        cfg_path = tmp_path / "cfg.json"
        cli.save_config(cfg_path, _sample_config())
        assert cli.main(["-d", "-c", str(cfg_path), "--no-profile", "--list-pids"]) == 0
        out = capsys.readouterr().out
        assert "1 standard, 0 custom" in out
        assert "FUEL_LEVEL" in out

    async def test_polling_loop_once_and_failed_reconnect_retry(self) -> None:
        """--once exits cleanly after 1 poll; failed reconnect retries on next cycle."""
        cfg = cli._poller_config_from_dict(_sample_config())
        dev = MagicMock(address="AA:BB")
        dev.name = "OBDII"

        mock_poller = MagicMock()
        mock_poller.connect.return_value = True
        mock_poller.is_connected = True
        mock_poller.poll_once.return_value = PollResult(
            state=PollingState.CAR_ON, voltage=14.0, any_success=True
        )
        with (
            patch(
                "elm327_obdii.__main__._find_device_by_address",
                new=AsyncMock(return_value=dev),
            ),
            patch("elm327_obdii.__main__.Poller", return_value=mock_poller),
        ):
            rc = await cli.run_polling_loop(
                cfg, "AA:BB", "w", "r", cli._parse_args(["--once"])
            )
        assert rc == 0
        mock_poller.disconnect.assert_called_once()

        # Reconnect failure path with --once returns 1
        mock_poller2 = MagicMock()
        mock_poller2.connect.side_effect = [True, False]
        mock_poller2.is_connected = False
        with (
            patch(
                "elm327_obdii.__main__._find_device_by_address",
                new=AsyncMock(return_value=dev),
            ),
            patch("elm327_obdii.__main__.Poller", return_value=mock_poller2),
        ):
            rc2 = await cli.run_polling_loop(
                cfg, "AA:BB", "w", "r", cli._parse_args(["--once"])
            )
        assert rc2 == 1

    def test_main_handles_invalid_config_and_keyboard_interrupt(
        self, tmp_path: Path
    ) -> None:
        """main() handles malformed config values and KeyboardInterrupt cleanly."""
        bad_cfg = tmp_path / "bad.json"
        bad_cfg.write_text(json.dumps({"voltage_on": "oops"}))
        assert cli.main(["-c", str(bad_cfg), "--once"]) == 1

        good_cfg = tmp_path / "good.json"
        cli.save_config(good_cfg, _sample_config())
        with patch(
            "elm327_obdii.__main__.run_polling_loop",
            new=AsyncMock(side_effect=KeyboardInterrupt),
        ):
            assert cli.main(["-c", str(good_cfg), "--once"]) == 0

        with patch(
            "elm327_obdii.__main__.run_polling_loop",
            new=AsyncMock(return_value=0),
        ):
            assert cli.main(["-c", str(good_cfg), "--once"]) == 0
