"""Tests for :mod:`elm327_obdii.profiles.obdb`.

Exercises the OBDb signal definition → :class:`ProfileConfig` translation
with the structured ``fmt`` dict. OBDb's ``fmt`` maps directly to our
internal representation with no translation loss.
"""

from types import SimpleNamespace
from typing import Self
from unittest.mock import MagicMock

import pytest

from elm327_obdii import (
    extract_obdb_model_years,
    fetch_obdb_matrix,
    fetch_obdb_vehicles,
    import_obdb_profile,
    parse_obdb_repo_name,
)
from elm327_obdii._core.can_context import context_for_custom_pid
from elm327_obdii._core.fmt_evaluator import make_fmt_evaluator
from elm327_obdii._core.query_items import CustomQueryItem
from elm327_obdii._core.schema import ProfileConfig
from elm327_obdii.profiles.obdb import ObdbImporter


def _egolf_voltage_signal() -> dict:
    """A real OBDb signal from the e-Golf (HV battery voltage)."""
    return {
        "bitLength": 16,
        "bitOffset": 0,
        "cmd": {"22": "1E3B"},
        "debug": False,
        "eax": "",
        "fmt": {"div": 4, "len": 16, "max": 1000, "unit": "volts"},
        "hdr": "7E5",
        "id": "EGOLF_HVBAT_VOLTS",
        "make": "Volkswagen",
        "model": "e-Golf",
        "name": "HV battery voltage",
        "path": "Battery",
        "pid": "22",
        "unit": "volts",
    }


def _enum_signal() -> dict:
    """An OBDb enumeration signal (hybrid/EV charging state)."""
    return {
        "bitLength": 1,
        "bitOffset": 0,
        "cmd": {"01": "9A"},
        "fmt": {
            "len": 1,
            "map": {
                "0": {"description": "Charge sustaining", "value": "CSM"},
                "1": {"description": "Charge depleting", "value": "CDM"},
            },
        },
        "hdr": "7E0",
        "id": "HEV_MODE",
        "make": "SAEJ1979",
        "model": "",
        "name": "Hybrid/EV charging state",
        "path": "Battery.Generic",
        "pid": "01",
        "unit": "",
    }


class TestImportObdbProfileBasic:
    """Basic translation of OBDb signals to ProfileConfig."""

    def test_single_signal(self) -> None:
        """One signal produces one custom PID."""
        profile = import_obdb_profile([_egolf_voltage_signal()])
        assert isinstance(profile, ProfileConfig)
        assert profile.standard_pids == []
        assert len(profile.custom_pids) == 1
        pid = profile.custom_pids[0]
        assert pid.id == "EGOLF_HVBAT_VOLTS"
        assert pid.name == "HV battery voltage"
        assert pid.mode == "22"
        assert pid.query == "1E3B"
        assert pid.can_header == "7E5"
        assert pid.unit == "V"  # translated from "volts"
        assert pid.fmt["bix"] == 0
        assert pid.fmt["len"] == 16
        assert pid.fmt["div"] == 4
        assert "max" in pid.fmt
        assert pid.source == "import:obdb:Volkswagen:e-Golf"

    def test_empty_signals(self) -> None:
        """An empty signal list produces an empty profile."""
        profile = import_obdb_profile([])
        assert profile.standard_pids == []
        assert profile.custom_pids == []

    def test_malformed_signal_skipped(self) -> None:
        """A malformed signal is skipped, not fatal."""
        profile = import_obdb_profile(
            [
                {"id": "bad", "fmt": "not a dict"},  # malformed
                _egolf_voltage_signal(),
            ]
        )
        assert len(profile.custom_pids) == 1
        assert profile.custom_pids[0].id == "EGOLF_HVBAT_VOLTS"


class TestFmtExtraction:
    """The fmt dict is extracted and normalized correctly."""

    def test_fmt_fields_preserved(self) -> None:
        """All fmt fields are preserved."""
        signal = {
            "cmd": {"22": "1E3D"},
            "fmt": {
                "bix": 16,
                "len": 16,
                "div": 4,
                "add": -511,
                "sign": True,
                "min": -200,
                "max": 200,
            },
            "hdr": "7E5",
            "id": "TEST",
            "make": "VW",
            "model": "e-Golf",
            "name": "Test",
            "unit": "amps",
        }
        profile = import_obdb_profile([signal])
        fmt = profile.custom_pids[0].fmt
        assert fmt["bix"] == 16
        assert fmt["len"] == 16
        assert fmt["div"] == 4
        assert fmt["add"] == -511
        assert fmt["sign"] is True
        assert fmt["min"] == -200
        assert fmt["max"] == 200

    def test_blsb_preserved(self) -> None:
        """The blsb flag is preserved."""
        signal = {
            "cmd": {"22": "1009"},
            "fmt": {"blsb": True, "len": 16, "sign": True, "max": 7000},
            "hdr": "7E1",
            "id": "TEST",
            "make": "Audi",
            "model": "Q3",
            "name": "Test",
            "unit": "rpm",
        }
        profile = import_obdb_profile([signal])
        assert profile.custom_pids[0].fmt["blsb"] is True

    def test_bitoffset_fallback(self) -> None:
        """BitOffset is used as fallback when bix is absent."""
        signal = {
            "bitOffset": 32,
            "cmd": {"22": "1E3B"},
            "fmt": {"len": 16, "div": 4},
            "hdr": "7E5",
            "id": "TEST",
            "make": "VW",
            "model": "e-Golf",
            "name": "Test",
            "unit": "volts",
        }
        profile = import_obdb_profile([signal])
        assert profile.custom_pids[0].fmt["bix"] == 32

    def test_enum_map_normalized(self) -> None:
        """The map dict is normalized to {str: str}."""
        profile = import_obdb_profile([_enum_signal()])
        fmt = profile.custom_pids[0].fmt
        assert "map" in fmt
        assert fmt["map"]["0"] == "CSM"
        assert fmt["map"]["1"] == "CDM"


class TestUnitTranslation:
    """OBDb long unit names → HA abbreviations."""

    @pytest.mark.parametrize(
        ("obdb_unit", "expected"),
        [
            ("volts", "V"),
            ("amps", "A"),
            ("kilowattHours", "kWh"),
            ("ampereHours", "Ah"),
            ("kilometers", "km"),
            ("miles", "mi"),
            ("celsius", "°C"),
            ("fahrenheit", "°F"),
            ("percent", "%"),
            ("kilometersPerHour", "km/h"),
            ("milesPerHour", "mph"),
            ("kilopascal", "kPa"),
            ("psi", "psi"),
            ("revolutionsPerMinute", "rpm"),
            ("seconds", "s"),
            ("minutes", "min"),
            ("hours", "h"),
        ],
    )
    def test_unit_translation(self, obdb_unit: str, expected: str) -> None:
        """Each OBDb unit name maps to the expected HA abbreviation."""
        signal = {
            "cmd": {"22": "1E3B"},
            "fmt": {"len": 8, "unit": obdb_unit},
            "hdr": "7E5",
            "id": "TEST",
            "make": "VW",
            "model": "e-Golf",
            "name": "Test",
            "unit": obdb_unit,
        }
        profile = import_obdb_profile([signal])
        assert profile.custom_pids[0].unit == expected

    def test_unknown_unit_passthrough(self) -> None:
        """Unknown unit names pass through unchanged."""
        signal = {
            "cmd": {"22": "1E3B"},
            "fmt": {"len": 8, "unit": "frobnicates"},
            "hdr": "7E5",
            "id": "TEST",
            "make": "VW",
            "model": "e-Golf",
            "name": "Test",
            "unit": "frobnicates",
        }
        profile = import_obdb_profile([signal])
        assert profile.custom_pids[0].unit == "frobnicates"

    def test_none_unit(self) -> None:
        """A None unit stays None."""
        signal = {
            "cmd": {"22": "1E3B"},
            "fmt": {"len": 8},
            "hdr": "7E5",
            "id": "TEST",
            "make": "VW",
            "model": "e-Golf",
            "name": "Test",
            "unit": None,
        }
        profile = import_obdb_profile([signal])
        assert profile.custom_pids[0].unit is None


class TestDeviceClassMapping:
    """suggestedMetric → device_class mapping."""

    @pytest.mark.parametrize(
        ("suggested", "expected_dc"),
        [
            ("stateOfCharge", "battery"),
            ("odometer", "distance"),
            ("electricRange", "distance"),
            ("vehicleSpeed", "speed"),
            ("batteryVoltage", "voltage"),
            ("batteryCurrent", "current"),
            ("batteryTemperature", "temperature"),
            ("power", "power"),
            ("energy", "energy"),
        ],
    )
    def test_suggested_metric_mapping(self, suggested: str, expected_dc: str) -> None:
        """SuggestedMetric maps to the expected device_class."""
        signal = {
            "cmd": {"22": "1E3B"},
            "fmt": {"len": 8},
            "hdr": "7E5",
            "id": "TEST",
            "make": "VW",
            "model": "e-Golf",
            "name": "Test",
            "suggestedMetric": suggested,
            "unit": "volts",
        }
        profile = import_obdb_profile([signal])
        assert profile.custom_pids[0].device_class == expected_dc

    def test_enum_has_no_device_class(self) -> None:
        """Enumeration signals have no device_class."""
        profile = import_obdb_profile([_enum_signal()])
        assert profile.custom_pids[0].device_class is None

    def test_unit_fallback_for_device_class(self) -> None:
        """Without suggestedMetric, unit is used for device_class."""
        signal = {
            "cmd": {"22": "1E3B"},
            "fmt": {"len": 8},
            "hdr": "7E5",
            "id": "TEST",
            "make": "VW",
            "model": "e-Golf",
            "name": "Test",
            "unit": "volts",
        }
        profile = import_obdb_profile([signal])
        assert profile.custom_pids[0].device_class == "voltage"


class TestYearFiltering:
    """Model-year filtering via modelYears and dbgfilter."""

    def test_no_year_filter_imports_all(self) -> None:
        """Without selected_year, all signals are imported."""
        signal = {
            "cmd": {"22": "1E3B"},
            "fmt": {"len": 8},
            "hdr": "7E5",
            "id": "TEST",
            "make": "VW",
            "model": "e-Golf",
            "name": "Test",
            "modelYears": [2017, 2017],
        }
        profile = import_obdb_profile([signal])
        assert len(profile.custom_pids) == 1

    def test_year_match_imports(self) -> None:
        """A matching year imports the signal."""
        signal = {
            "cmd": {"22": "1E3B"},
            "fmt": {"len": 8},
            "hdr": "7E5",
            "id": "TEST",
            "make": "VW",
            "model": "e-Golf",
            "name": "Test",
            "modelYears": [2017, 2020],
        }
        profile = import_obdb_profile([signal], selected_year=2019)
        assert len(profile.custom_pids) == 1

    def test_year_mismatch_skips(self) -> None:
        """A non-matching year skips the signal."""
        signal = {
            "cmd": {"22": "1E3B"},
            "fmt": {"len": 8},
            "hdr": "7E5",
            "id": "TEST",
            "make": "VW",
            "model": "e-Golf",
            "name": "Test",
            "modelYears": [2017, 2017],
        }
        profile = import_obdb_profile([signal], selected_year=2019)
        assert len(profile.custom_pids) == 0

    def test_model_years_stored(self) -> None:
        """ModelYears are stored on the CustomPid."""
        signal = {
            "cmd": {"22": "1E3B"},
            "fmt": {"len": 8},
            "hdr": "7E5",
            "id": "TEST",
            "make": "VW",
            "model": "e-Golf",
            "name": "Test",
            "modelYears": [2017, 2020],
        }
        profile = import_obdb_profile([signal])
        assert profile.custom_pids[0].model_years == [2017, 2020]


class TestRepoIntegration:
    """Per-vehicle repo default.json provides rax and dbgfilter."""

    def test_rax_from_repo(self) -> None:
        """Rax from the repo becomes can_filter."""
        matrix_signal = {
            "cmd": {"22": "1E3B"},
            "fmt": {"len": 16, "div": 4},
            "hdr": "7E5",
            "id": "TEST",
            "make": "VW",
            "model": "e-Golf",
            "name": "Test",
            "unit": "volts",
        }
        repo_default = {
            "commands": [
                {
                    "hdr": "7E5",
                    "rax": "7ED",
                    "cmd": {"22": "1E3B"},
                    "signals": [{"id": "TEST", "fmt": {"len": 16, "div": 4}}],
                }
            ],
        }
        profile = import_obdb_profile([matrix_signal], repo_default=repo_default)
        assert profile.custom_pids[0].can_filter == "7ED"

    def test_no_repo_no_filter(self) -> None:
        """Without repo_default, can_filter is None."""
        profile = import_obdb_profile([_egolf_voltage_signal()])
        assert profile.custom_pids[0].can_filter is None

    def test_fcm1_becomes_init_extra(self) -> None:
        """fcm1=true from repo adds ATFCSM1 to init_extra."""
        matrix_signal = {
            "cmd": {"22": "2AB2"},
            "fmt": {"len": 32, "div": 1310770},
            "hdr": "710",
            "id": "TEST",
            "make": "VW",
            "model": "e-Golf",
            "name": "Test",
            "unit": "kilowattHours",
        }
        repo_default = {
            "commands": [
                {
                    "hdr": "710",
                    "rax": "77A",
                    "fcm1": True,
                    "cmd": {"22": "2AB2"},
                    "signals": [{"id": "TEST", "fmt": {"len": 32, "div": 1310770}}],
                }
            ],
        }
        profile = import_obdb_profile([matrix_signal], repo_default=repo_default)
        assert profile.custom_pids[0].init_extra is not None
        assert "ATFCSM1" in profile.custom_pids[0].init_extra

    def test_direct_import_from_repo_default(self) -> None:
        """Importing directly from repo_default extracts signals, fmt.unit, rax, and fcm1."""
        repo_default = {
            "commands": [
                {
                    "hdr": "7E5",
                    "rax": "7ED",
                    "fcm1": True,
                    "cmd": {"22": "1E3B"},
                    "signals": [
                        {
                            "id": "EGOLF_HVBAT_VOLTS",
                            "path": "Battery",
                            "fmt": {
                                "len": 16,
                                "div": 4,
                                "max": 1000,
                                "unit": "volts",
                            },
                            "name": "HV battery voltage",
                        }
                    ],
                }
            ]
        }
        profile = import_obdb_profile(
            repo_default=repo_default, make="Volkswagen", model="e-Golf"
        )
        assert len(profile.custom_pids) == 1
        pid = profile.custom_pids[0]
        assert pid.id == "EGOLF_HVBAT_VOLTS"
        assert pid.can_header == "7E5"
        assert pid.can_filter == "7ED"
        assert pid.init_extra == "ATFCSM1"
        assert pid.unit == "V"
        assert pid.device_class == "voltage"
        assert pid.fmt["min"] == 0
        assert pid.source == "import:obdb:Volkswagen:e-Golf"

    def test_empty_matrix_signals_falls_back_to_repo_default(self) -> None:
        """Passing empty matrix_signals with repo_default still imports all repo signals."""
        repo_default = {
            "commands": [
                {
                    "hdr": "7E5",
                    "rax": "7ED",
                    "cmd": {"22": "028C"},
                    "signals": [
                        {
                            "id": "EGOLF_HVBAT_SOC",
                            "name": "HV battery charge",
                            "fmt": {"len": 8, "max": 100, "unit": "percent"},
                        }
                    ],
                }
            ]
        }
        profile = import_obdb_profile([], repo_default=repo_default)
        assert len(profile.custom_pids) == 1
        assert profile.custom_pids[0].id == "EGOLF_HVBAT_SOC"
        assert profile.custom_pids[0].unit == "%"
        assert profile.custom_pids[0].source == "import:obdb"

    def test_repo_filter_year_matching(self) -> None:
        """Repo filter supports from, to, inclusive range, split range, and years."""
        repo_default = {
            "commands": [
                {
                    "hdr": "700",
                    "cmd": {"22": "0001"},
                    "filter": {"from": 2020},
                    "signals": [{"id": "FROM_ONLY", "name": "A", "fmt": {"len": 8}}],
                },
                {
                    "hdr": "700",
                    "cmd": {"22": "0002"},
                    "filter": {"from": 2016, "to": 2019},
                    "signals": [{"id": "RANGE", "name": "B", "fmt": {"len": 8}}],
                },
                {
                    "hdr": "700",
                    "cmd": {"22": "0003"},
                    "filter": {"to": 2015, "from": 2023},
                    "signals": [{"id": "SPLIT", "name": "C", "fmt": {"len": 8}}],
                },
                {
                    "hdr": "700",
                    "cmd": {"22": "0004"},
                    "dbgfilter": {"to": 2015, "from": 2020},
                    "signals": [
                        {"id": "DBGFILTER_ONLY", "name": "D", "fmt": {"len": 8}}
                    ],
                },
            ]
        }
        ids_2018 = {
            p.id
            for p in import_obdb_profile(
                repo_default=repo_default, selected_year=2018
            ).custom_pids
        }
        assert ids_2018 == {"RANGE", "DBGFILTER_ONLY"}

        ids_2024 = {
            p.id
            for p in import_obdb_profile(
                repo_default=repo_default, selected_year=2024
            ).custom_pids
        }
        assert ids_2024 == {"FROM_ONLY", "SPLIT", "DBGFILTER_ONLY"}

        assert extract_obdb_model_years(repo_default) == [
            2015,
            2016,
            2017,
            2018,
            2019,
            2020,
            2023,
        ]

    def test_obdb_importer_handles_repo_dict(self) -> None:
        """ObdbImporter accepts both repo default.json dicts and legacy signal lists."""
        importer = ObdbImporter()
        repo_default = {
            "commands": [
                {
                    "hdr": "7E5",
                    "cmd": {"22": "028C"},
                    "signals": [{"id": "SOC", "name": "SOC", "fmt": {"len": 8}}],
                }
            ]
        }
        assert importer.can_handle(repo_default) is True
        assert importer.can_handle([_egolf_voltage_signal()]) is True
        assert importer.can_handle({"cars": []}) is False
        profile = importer.import_profile(repo_default)
        assert [p.id for p in profile.custom_pids] == ["SOC"]


class TestObdb29BitAddressing:
    """Compact 29-bit CAN addressing and flow-control init in OBDb imports."""

    @staticmethod
    def _make_29bit_profile(
        *,
        hdr: str = "DA01",
        receive: str | None = "18DAF101",
        fcm1: bool = True,
        proto: str | None = "15765-4-29bit",
        **options: object,
    ) -> ProfileConfig:
        cmd: dict[str, object] = {
            "hdr": hdr,
            "cmd": {"22": "202A"},
            "signals": [
                {
                    "id": "TEST_29BIT_SOC",
                    "name": "SOC",
                    "fmt": {
                        "bix": 400,
                        "len": 8,
                        "unit": "percent",
                        "max": 100,
                    },
                }
            ],
        }
        if receive is not None:
            cmd["rax"] = receive
        if fcm1:
            cmd["fcm1"] = True
        if proto is not None:
            cmd["proto"] = proto
        cmd.update(options)
        return import_obdb_profile(
            repo_default={"commands": [cmd]}, make="Honda", model="eNP2"
        )

    @pytest.mark.parametrize("receive", ["01", "DAF101", "18DAF101"])
    def test_compact_29bit_addresses_and_fcm1(self, receive: str) -> None:
        """Compact transmit and receive forms expand to full 8-char CAN IDs."""
        pid = self._make_29bit_profile(receive=receive).custom_pids[0]
        assert pid.can_header == "18DA01F1"
        assert pid.can_filter == "18DAF101"
        assert pid.init_extra == "ATSP7;ATFCSH18DA01F1;ATFCSD300000;ATFCSM1"

    def test_29bit_without_fcm1(self) -> None:
        """A 29-bit command without fcm1 only sets ATSP7 in init_extra."""
        pid = self._make_29bit_profile(receive="10", fcm1=False, proto=None).custom_pids[
            0
        ]
        assert pid.can_header == "18DA01F1"
        assert pid.can_filter == "18DAF110"
        assert pid.init_extra == "ATSP7"

    def test_priority_and_tester_overrides(self) -> None:
        """OBDb pri/tst overrides apply to both transmit and receive IDs."""
        pid = self._make_29bit_profile(receive="01", pri="19", tst="F2").custom_pids[0]
        assert pid.can_header == "19DA01F2"
        assert pid.can_filter == "19DAF201"
        assert pid.init_extra == "ATSP7;ATFCSH19DA01F2;ATFCSD300000;ATFCSM1"

    def test_non_da_db_4char_header_without_proto(self) -> None:
        """4-char CAN headers outside DA/DB (e.g. Polestar D016) expand as 29-bit."""
        pid = self._make_29bit_profile(
            hdr="D016",
            receive="1EC6EE80",
            proto=None,
            pri="1D",
            tst="37",
        ).custom_pids[0]
        assert pid.can_header == "1DD01637"
        assert pid.can_filter == "1EC6EE80"
        assert pid.init_extra == "ATSP7;ATFCSH1DD01637;ATFCSD300000;ATFCSM1"

    def test_kline_4char_header_not_expanded(self) -> None:
        """4-char K-line headers with proto=14230 are left untouched."""
        pid = self._make_29bit_profile(
            hdr="812A", receive=None, fcm1=False, proto="14230"
        ).custom_pids[0]
        assert pid.can_header == "812A"
        assert pid.can_filter is None
        assert pid.init_extra is None

    def test_7char_rax_preserves_top_byte(self) -> None:
        """A 7-char full 29-bit rax is zero-padded rather than ORed with pri."""
        pid = self._make_29bit_profile(receive="8DAF101", pri="1D").custom_pids[0]
        assert pid.can_header == "1DDA01F1"
        assert pid.can_filter == "08DAF101"

    def test_6char_low_value_rax_uses_priority(self) -> None:
        """A 6-char rax like 000001 is treated as 24 low bits, not a 1-byte ECU ID."""
        pid = self._make_29bit_profile(receive="000001").custom_pids[0]
        assert pid.can_filter == "18000001"

    def test_explicit_null_pri_and_tst_use_defaults(self) -> None:
        """Explicit None values for pri/tst fall back to 18/F1 without failing."""
        pid = self._make_29bit_profile(receive="01", pri=None, tst=None).custom_pids[0]
        assert pid.can_header == "18DA01F1"
        assert pid.can_filter == "18DAF101"

    def test_29bit_profile_executes_against_long_split_header_reply(self) -> None:
        """End-to-end execution of an imported 29-bit PID on a 243-byte reply."""
        data = [0] * 243
        data[50] = 81
        message = [0x62, 0x20, 0x2A, *data]
        frames = [[0x10, len(message), *message[:6]]]
        for number, offset in enumerate(range(6, len(message), 7), 1):
            frame = [0x20 | (number & 0x0F), *message[offset : offset + 7]]
            frames.append(frame + [0x55] * (8 - len(frame)))
        raw = (
            "\r".join(
                "18 DA F1 01 " + " ".join(f"{b:02X}" for b in f) for f in frames
            )
            + "\r\r>"
        ).encode()
        pid = self._make_29bit_profile().custom_pids[0]
        item = CustomQueryItem(
            pid, None, make_fmt_evaluator(pid.fmt), context_for_custom_pid(pid)
        )
        assert (
            item.execute(SimpleNamespace(query=lambda _: SimpleNamespace(raw=raw)))
            == 81
        )


class TestObdbRepoCatalog:
    """Parsing and fetching the OBDb vehicle list from GitHub."""

    @pytest.mark.parametrize(
        ("repo_name", "expected"),
        [
            ("Volkswagen-e-Golf", ("Volkswagen", "e-Golf")),
            ("Volkswagen-ID.4", ("Volkswagen", "ID.4")),
            ("Hyundai-IONIQ-5", ("Hyundai", "IONIQ-5")),
            ("Alfa-Romeo-Giulia", ("Alfa Romeo", "Giulia")),
            ("Aston-Martin-Vantage", ("Aston Martin", "Vantage")),
            ("Land-Rover-Range-Rover", ("Land Rover", "Range-Rover")),
            ("Mercedes-Benz-C-Class", ("Mercedes-Benz", "C-Class")),
            ("Rolls-Royce", ("Rolls-Royce", "")),
            ("Toyota", ("Toyota", "")),
            (".github", None),
            (".meta", None),
            (".schemas", None),
            ("SAEJ1979", None),
            ("vscode-obdb", None),
            ("editor.obdb.community", None),
        ],
    )
    def test_parse_obdb_repo_name(
        self, repo_name: str, expected: tuple[str, str] | None
    ) -> None:
        """Repo names split accurately into (make, model) or None for non-vehicles."""
        assert parse_obdb_repo_name(repo_name) == expected

    async def test_fetch_obdb_vehicles_paginates_and_normalizes(self) -> None:
        """fetch_obdb_vehicles paginates via Link header and normalizes makes."""
        page1_data = [
            {"name": ".github", "archived": False},
            {"name": "SAEJ1979", "archived": False},
            {"name": "Fiat", "archived": False},
            {"name": "FIAT-500", "archived": False},
            {"name": "Fiat-Punto", "archived": False},
            {"name": "MINI-JCW", "archived": True},
        ]
        page2_data = [
            {"name": "Volkswagen-e-Golf", "archived": False},
            {"name": "Mercedes-Benz-C-Class", "archived": False},
            {"name": "editor.obdb.community", "archived": False},
        ]

        class _FakeResp:
            def __init__(self, data: list, headers: dict[str, str]) -> None:
                self.status = 200
                self._data = data
                self.headers = headers

            async def json(self, content_type: object = None) -> list:
                return self._data

            async def __aenter__(self) -> Self:
                return self

            async def __aexit__(self, *args: object) -> None:
                return None

        def _fake_get(url: str, **_kwargs: object) -> _FakeResp:
            if "&page=1" in url or "?page=1" in url:
                return _FakeResp(
                    page1_data,
                    {
                        "Link": '<https://api.github.com/orgs/OBDb/repos?per_page=100&page=2>; rel="last"'
                    },
                )
            return _FakeResp(page2_data, {})

        session = MagicMock()
        session.get.side_effect = _fake_get

        vehicles = await fetch_obdb_vehicles(session, token="test-token")
        assert vehicles == {
            ("Fiat", "500"): "FIAT-500",
            ("Fiat", "Punto"): "Fiat-Punto",
            ("Mercedes-Benz", "C-Class"): "Mercedes-Benz-C-Class",
            ("Volkswagen", "e-Golf"): "Volkswagen-e-Golf",
        }

        matrix = await fetch_obdb_matrix(session, token="test-token")
        assert set(matrix.keys()) == set(vehicles.keys())
        assert all(v == [] for v in matrix.values())
