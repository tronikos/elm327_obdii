"""Tests for :mod:`elm327_obdii.profiles.wican`.

Exercises the WiCAN JSON → :class:`ProfileConfig` translation with the
structured ``fmt`` dict output. Covers single-frame and multi-frame
ISO-TP dirty-array offsets, Motorola bit-order translation, parenthesized
linear expressions, big/little-endian word folding, AT init parsing,
metadata normalization, and reverse de-duplication.
"""

from __future__ import annotations

import pytest

from elm327_obdii import import_wican_profile
from elm327_obdii._core.fmt_evaluator import evaluate_fmt, validate_fmt
from elm327_obdii._core.schema import ProfileConfig
from elm327_obdii.profiles.wican import (
    _merge_init_strings,
    _parse_pid_init,
    _parse_wican_formula_to_fmt,
)


class TestImportWicanProfileBasic:
    """Round-trip translation of representative WiCAN profiles."""

    def test_minimal_profile(self) -> None:
        """A profile with one custom PID translates correctly."""
        raw = {
            "car_model": "Test: Minimal",
            "init": "ATSP6;ATST96;",
            "pids": [
                {
                    "pid": "22028C1",
                    "pid_init": "ATSH7E5;ATCRA7ED;",
                    "parameters": [
                        {
                            "name": "SOC BMS",
                            "expression": "B4/2.5",
                            "unit": "%",
                            "class": "battery",
                        },
                    ],
                }
            ],
        }
        profile = import_wican_profile(raw)
        assert isinstance(profile, ProfileConfig)
        assert profile.standard_pids == []
        assert len(profile.custom_pids) == 1
        pid = profile.custom_pids[0]
        assert pid.name == "SOC BMS"
        assert pid.mode == "22"
        assert pid.query == "028C1"
        assert pid.can_header == "7E5"
        assert pid.can_filter == "7ED"
        assert pid.init_extra == "ATSP6;ATST96"
        assert pid.unit == "%"
        assert pid.device_class == "battery"
        assert pid.state_class == "measurement"
        # B4/2.5 in Mode 22: dirty[4] → clean[0], bix=0, len=8, div=2.5
        assert pid.fmt == {"bix": 0, "len": 8, "div": 2.5}
        assert pid.source == "import:wican:Test: Minimal"

    def test_empty_and_defensive_profiles(self) -> None:
        """Empty, null-pids, and non-string init profiles are handled safely."""
        assert (
            import_wican_profile({"car_model": "Empty", "pids": []}) == ProfileConfig()
        )
        assert (
            import_wican_profile({"car_model": "Null", "pids": None}) == ProfileConfig()
        )
        assert (
            import_wican_profile({"car_model": None, "init": 123, "pids": ["bad", {}]})
            == ProfileConfig()
        )

    def test_non_dict_raises_type_error(self) -> None:
        """A non-dict input raises TypeError."""
        with pytest.raises(TypeError, match="dict"):
            import_wican_profile(["not", "a", "dict"])  # type: ignore[arg-type]


class TestFormulaTranslation:
    """WiCAN string expression → fmt dict translation."""

    @pytest.mark.parametrize(
        ("wican_expr", "mode", "expected_fmt"),
        [
            # Single byte: B4/2.5 in Mode 22 → bix=0, len=8, div=2.5
            ("B4/2.5", "22", {"bix": 0, "len": 8, "div": 2.5}),
            # Single byte no scaling: B4 → bix=0, len=8
            ("B4", "22", {"bix": 0, "len": 8}),
            # Signed byte: S4 → bix=0, len=8, sign=True
            ("S4", "22", {"bix": 0, "len": 8, "sign": True}),
            # Multi-byte slice: [B5:B6]/100 → bix=8, len=16, div=100
            ("[B5:B6]/100", "22", {"bix": 8, "len": 16, "div": 100.0}),
            # Signed slice: [S5:S6] → bix=8, len=16, sign=True
            ("[S5:S6]", "22", {"bix": 8, "len": 16, "sign": True}),
            # Bit extraction (LSB=0 → Motorola MSB=0 via 7 - bit):
            ("B4:0", "22", {"bix": 7, "len": 1}),
            ("B4:7", "22", {"bix": 0, "len": 1}),
            ("B4:2", "22", {"bix": 5, "len": 1}),
            # Manual 2-byte big-endian word: (B4*256)+B5 → bix=0, len=16
            ("(B4*256)+B5", "22", {"bix": 0, "len": 16}),
            # Manual 2-byte with shift: (B4<<8)+B5
            ("(B4<<8)+B5", "22", {"bix": 0, "len": 16}),
            # Manual 3-byte: (B4*65536)+(B5*256)+B6
            ("(B4*65536)+(B5*256)+B6", "22", {"bix": 0, "len": 24}),
            # Manual 4-byte: (B4<<24)+(B5<<16)+(B6<<8)+B7
            ("(B4<<24)+(B5<<16)+(B6<<8)+B7", "22", {"bix": 0, "len": 32}),
            # Little-endian 2-byte word (BYD Atto 3 / Seal):
            (
                "((B5*256)+B4)/100",
                "22",
                {"bix": 0, "len": 16, "blsb": True, "div": 100.0},
            ),
            # Parenthesized linear expressions:
            ("(B4/2.5)", "22", {"bix": 0, "len": 8, "div": 2.5}),
            ("((B4/2)-40)", "22", {"bix": 0, "len": 8, "div": 2.0, "add": -40.0}),
            ("([B4:B5]/16)-40", "22", {"bix": 0, "len": 16, "div": 16.0, "add": -40.0}),
            ("(B4*100)/255", "22", {"bix": 0, "len": 8, "mul": 100.0, "div": 255.0}),
            ("(((B4*256)+B5)/4)", "22", {"bix": 0, "len": 16, "div": 4.0}),
            # Offset before divide:
            (
                "([B4:B5]-32768)/256",
                "22",
                {"bix": 0, "len": 16, "div": 256.0, "add": -128.0},
            ),
            # Negation / subtraction from constant:
            (
                "0-([S4:S7]/1000)",
                "22",
                {"bix": 0, "len": 32, "sign": True, "mul": -1.0, "div": 1000.0},
            ),
            # Operator precedence (+ / - vs * /):
            ("B4-40*2", "22", {"bix": 0, "len": 8, "add": -80.0}),
            # With multiply & add:
            ("B4*1.8", "22", {"bix": 0, "len": 8, "mul": 1.8}),
            ("B4-40", "22", {"bix": 0, "len": 8, "add": -40.0}),
            # Mode 01, 21, 1A all use 3-byte single-frame header:
            ("B3", "01", {"bix": 0, "len": 8}),
            ("B4", "01", {"bix": 8, "len": 8}),
            ("B3/2", "21", {"bix": 0, "len": 8, "div": 2.0}),
            ("[B3:B5]*4", "1A", {"bix": 0, "len": 24, "mul": 4.0}),
        ],
    )
    def test_formula_to_fmt(
        self, wican_expr: str, mode: str, expected_fmt: dict
    ) -> None:
        """Each WiCAN expression translates to the expected fmt dict."""
        raw = {
            "car_model": "Test",
            "pids": [
                {
                    "pid": mode + ("FFFF" if mode == "22" else "FF"),
                    "parameters": [{"name": "P", "expression": wican_expr}],
                }
            ],
        }
        profile = import_wican_profile(raw)
        assert len(profile.custom_pids) == 1
        assert profile.custom_pids[0].fmt == expected_fmt
        validate_fmt(profile.custom_pids[0].fmt)

    def test_multiframe_isotp_offsets_match_obdb_ground_truth(self) -> None:
        """Multi-frame dirty indices account for FF 2-byte PCI and CF PCIs every 8 bytes."""
        # Verified against OBDb/Hyundai-IONIQ-5 22 0101:
        #   IONIQ5_HV_CHARGING = bix 72 (clean byte 9, MSB bit 7 = 0x80) -> WiCAN B15:7
        #   IONIQ5_BMS_MAIN_RELAY = bix 79 (clean byte 9, LSB bit 0 = 0x01) -> WiCAN B15:0
        #   IONIQ5_BMS_IGNITION = bix 405 (clean byte 50, bit 2 LSB = offset 5) -> WiCAN B62:2
        assert _parse_wican_formula_to_fmt("B15:7", "22") == {"bix": 72, "len": 1}
        assert _parse_wican_formula_to_fmt("B15:0", "22") == {"bix": 79, "len": 1}
        assert _parse_wican_formula_to_fmt("B62:2", "22") == {"bix": 405, "len": 1}

        # Verify bit extraction actually extracts the right bits on a payload byte:
        payload = [0] * 10
        payload[9] = 0x80  # bit 7 set (charging=1), bit 0 clear (relay=0)
        assert evaluate_fmt(payload, {"bix": 72, "len": 1}) == 1.0
        assert evaluate_fmt(payload, {"bix": 79, "len": 1}) == 0.0

        # Multi-frame word spanning CF PCI byte B24 (Hyundai IONIQ 5 REGEN_MAX):
        # B23 = clean[16], B24 = CF3 PCI (0x23), B25 = clean[17] -> contiguous 16-bit!
        assert _parse_wican_formula_to_fmt("((B23<<8)+B25)/100", "22") == {
            "bix": 128,
            "len": 16,
            "div": 100.0,
        }
        # Slice + byte spanning CF PCI byte B8 (Audi MEB HV_A):
        # [B5:B7] = clean[0..2], B8 = CF1 PCI, B9 = clean[3] -> contiguous 32-bit!
        assert _parse_wican_formula_to_fmt("(150000-(([B5:B7]*256)+B9))/100", "22") == {
            "bix": 0,
            "len": 32,
            "mul": -1.0,
            "div": 100.0,
            "add": 1500.0,
        }
        # Right shift on multi-frame bitfield (BMW 528i ODOMETER):
        assert _parse_wican_formula_to_fmt("(([B10:B12]>>4)*0.75)-79323.25", "22") == {
            "bix": 32,
            "len": 20,
            "mul": 0.75,
            "add": -79323.25,
        }

    @pytest.mark.parametrize(
        ("expr", "mode"),
        [
            ("", "22"),
            ("B4+B5", "22"),  # non-word sum
            ("B4*B5", "22"),  # non-linear product
            ("(B4*65536)+(B5*256)+B7", "22"),  # non-contiguous gap (skips B6)
            ("B4/0", "22"),  # division by zero
            ("B4/..", "22"),  # malformed number
            ("B0", "01"),  # Mode 01 header byte (negative clean index)
            ("S3", "22"),  # Mode 22 header byte (negative clean index)
            ("B2:0", "22"),  # Mode 22 header byte bit
            ("B4:8", "22"),  # bit index out of 0..7 range
            ("[B5:B4]", "22"),  # reversed slice
            ("[B4:S5]", "22"),  # mixed signed/unsigned slice
            ("[B4:B12]", "22"),  # >64 bits and crosses CF PCI byte
            ("[B9:B17]", "22"),  # crosses CF PCI byte B16
            ("B8", "22"),  # lands directly on CF1 PCI byte
            ("42", "22"),  # constant-only expression
            ("(B4+1", "22"),  # unmatched parenthesis
            ("B4&15", "22"),  # unsupported bitwise operator
        ],
    )
    def test_invalid_or_non_expressible_formulas_skipped(
        self, expr: str, mode: str
    ) -> None:
        """Invalid, out-of-bounds, or non-linear formulas return None safely."""
        assert _parse_wican_formula_to_fmt(expr, mode) is None

    def test_malformed_param_does_not_drop_sibling_params(self) -> None:
        """One bad parameter expression in a block does not drop valid siblings."""
        raw = {
            "car_model": "Test",
            "pids": [
                {
                    "pid": "22FFFF",
                    "parameters": [
                        {"name": "Bad", "expression": "B4/.."},
                        {"name": "Good", "expression": "B4/2"},
                    ],
                }
            ],
        }
        profile = import_wican_profile(raw)
        assert [p.name for p in profile.custom_pids] == ["Good"]


class TestParsePidInit:
    """ATSH/ATCRA/ATCP parsing, profile-level init merging, and ATH0/ATS0 filtering."""

    def test_sh_and_cra_extracted(self) -> None:
        """ATSH and ATCRA are extracted as header and filter."""
        raw = {
            "car_model": "T",
            "pids": [
                {
                    "pid": "22FFFF",
                    "pid_init": "ATSH7E5;ATCRA7ED;",
                    "parameters": [{"name": "P", "expression": "B4"}],
                }
            ],
        }
        profile = import_wican_profile(raw)
        pid = profile.custom_pids[0]
        assert pid.can_header == "7E5"
        assert pid.can_filter == "7ED"
        assert pid.init_extra is None

    def test_hex_af_headers_and_29bit_atcp_combined(self) -> None:
        """Headers starting with A-F (FC007B, DACBF1, DADAF1, DA01F1) and ATTAF1/ATCERF1 parse cleanly."""
        # Audi/VW MEB 29-bit with ATCP17 + ATSHFC007B -> 17FC007B
        assert _parse_pid_init(
            "ATSP7;ATCP17;ATSHFC007B;ATFCSH17FC007B;ATCRA17FE007B;"
        ) == ("17FC007B", "17FE007B", "ATSP7;ATFCSH17FC007B")

        # GM Ultium ATCP14 + ATSHDACBF1 -> 14DACBF1
        assert _parse_pid_init(
            "ATSP7;ATCP14;ATSHDACBF1;ATCRA142AF1CB;ATFCSH14DACBF1;ATFCSD300000;ATFCSM1;"
        ) == ("14DACBF1", "142AF1CB", "ATSP7;ATFCSH14DACBF1;ATFCSD300000;ATFCSM1")

        # Dacia Spring & Honda Clarity (6-char A-F header without ATCP)
        assert _parse_pid_init("ATSHDADAF1;ATCRA18DAF1DA;") == (
            "DADAF1",
            "18DAF1DA",
            None,
        )
        assert _parse_pid_init("ATSHDA01F1;") == ("DA01F1", None, None)

        # BMW ATTAF1 / ATCERF1 are not mangled with injected spaces
        assert _parse_pid_init(
            "ATAT0;ATCEA18;ATTAF1;ATCERF1;ATFCSH6F1;ATSH6F1;ATFCSD18300000;ATFCSM1;ATCRA618;"
        ) == (
            "6F1",
            "618",
            "ATAT0;ATCEA18;ATTAF1;ATCERF1;ATFCSH6F1;ATFCSD18300000;ATFCSM1",
        )

    def test_profile_level_init_headers_and_pid_override(self) -> None:
        """Profile-level ATSH/ATCRA are extracted and cleanly overridden by pid_init."""
        raw = {
            "car_model": "BYD/BMW Test",
            "init": "ATSP6;ATSH7E7;ATCRA7EF;ATST96;ATS0;",
            "pids": [
                {
                    "pid": "220001",
                    "parameters": [{"name": "Inherited", "expression": "B4"}],
                },
                {
                    "pid": "220002",
                    "pid_init": "ATSP7;ATCP17;ATSHFC007B;ATCRA17FE007B;STCAFCP726,72E;",
                    "parameters": [{"name": "Overridden", "expression": "B4"}],
                },
            ],
        }
        profile = import_wican_profile(raw)
        pids = {p.name: p for p in profile.custom_pids}

        assert pids["Inherited"].can_header == "7E7"
        assert pids["Inherited"].can_filter == "7EF"
        assert pids["Inherited"].init_extra == "ATSP6;ATST96"

        assert pids["Overridden"].can_header == "17FC007B"
        assert pids["Overridden"].can_filter == "17FE007B"
        # pid_init's ATSP7 supersedes profile-level ATSP6; STCAFCP filtered.
        assert pids["Overridden"].init_extra == "ATST96;ATSP7"

    def test_pid_init_clear_filter_and_ecu_switch_do_not_inherit_stale_filter(
        self,
    ) -> None:
        """Bare ATCRA clears profile filter; switching ATSH drops stale ECU filter."""
        raw = {
            "car_model": "Filter Override Test",
            "init": "ATSP6;ATSH7E7;ATCRA7EF;",
            "pids": [
                # Explicit bare ATCRA; clears the profile-level 7EF filter.
                {
                    "pid": "220001",
                    "pid_init": "ATCRA;",
                    "parameters": [{"name": "ClearedFilter", "expression": "B4"}],
                },
                # Switching ATSH to another ECU without ATCRA drops 7EF.
                {
                    "pid": "220002",
                    "pid_init": "ATSH7E5;",
                    "parameters": [{"name": "OtherEcuNoFilter", "expression": "B4"}],
                },
                # Switching ATSH with its own ATCRA uses the new filter.
                {
                    "pid": "220003",
                    "pid_init": "ATSH7E5;ATCRA7ED;",
                    "parameters": [{"name": "OtherEcuWithFilter", "expression": "B4"}],
                },
                # Repeating the same ATSH without ATCRA still inherits 7EF.
                {
                    "pid": "220004",
                    "pid_init": "ATSH7E7;ATST64;",
                    "parameters": [{"name": "SameEcuInherits", "expression": "B4"}],
                },
            ],
        }
        pids = {p.name: p for p in import_wican_profile(raw).custom_pids}
        assert pids["ClearedFilter"].can_header == "7E7"
        assert pids["ClearedFilter"].can_filter is None

        assert pids["OtherEcuNoFilter"].can_header == "7E5"
        assert pids["OtherEcuNoFilter"].can_filter is None

        assert pids["OtherEcuWithFilter"].can_header == "7E5"
        assert pids["OtherEcuWithFilter"].can_filter == "7ED"

        assert pids["SameEcuInherits"].can_header == "7E7"
        assert pids["SameEcuInherits"].can_filter == "7EF"

    def test_extra_init_preserved(self) -> None:
        """Non-ATSH/ATCRA commands go into init_extra."""
        raw = {
            "car_model": "T",
            "pids": [
                {
                    "pid": "22FFFF",
                    "pid_init": "ATSH7E5;ATST64;ATFCSM0;",
                    "parameters": [{"name": "P", "expression": "B4"}],
                }
            ],
        }
        profile = import_wican_profile(raw)
        pid = profile.custom_pids[0]
        assert pid.init_extra == "ATST64;ATFCSM0"

    def test_ath0_and_ats0_filtered(self) -> None:
        """AT H0 and AT S0 are filtered from init strings."""
        raw = {
            "car_model": "T",
            "pids": [
                {
                    "pid": "22FFFF",
                    "pid_init": "ATSH7E5;AT H0;AT S0;ATST96;",
                    "parameters": [{"name": "P", "expression": "B4"}],
                }
            ],
        }
        profile = import_wican_profile(raw)
        pid = profile.custom_pids[0]
        assert pid.can_header == "7E5"
        assert pid.init_extra == "ATST96"
        assert _merge_init_strings("ATSP6;ATH0;", "ATS0;ATST96;") == "ATSP6;ATST96"

    def test_header_uppercased(self) -> None:
        """SH/CRA arguments are uppercased."""
        raw = {
            "car_model": "T",
            "pids": [
                {
                    "pid": "22FFFF",
                    "pid_init": "ATSH7e5;ATCRA7ed;",
                    "parameters": [{"name": "P", "expression": "B4"}],
                }
            ],
        }
        profile = import_wican_profile(raw)
        pid = profile.custom_pids[0]
        assert pid.can_header == "7E5"
        assert pid.can_filter == "7ED"


class TestReverseDeDupAndMetadata:
    """Mode 01 promotion, metadata normalization, and ECU ID disambiguation."""

    def test_mode01_pid_promoted_on_default_header(self) -> None:
        """A Mode 01 PID on default addressing is promoted to standard."""
        raw = {
            "car_model": "T",
            "pids": [
                {
                    "pid": "010C",  # ENGINE_SPEED
                    "parameters": [{"name": "RPM", "expression": "[B3:B4]/4"}],
                }
            ],
        }
        profile = import_wican_profile(raw)
        assert "ENGINE_SPEED" in profile.standard_pids
        assert profile.custom_pids == []

    def test_mode01_pid_not_promoted_with_custom_header(self) -> None:
        """A Mode 01 PID targeting a custom ECU header stays in custom_pids."""
        raw = {
            "car_model": "T",
            "pids": [
                {
                    "pid": "010C",
                    "pid_init": "ATSH7E2;",
                    "parameters": [{"name": "MG_RPM", "expression": "[B3:B4]/4"}],
                }
            ],
        }
        profile = import_wican_profile(raw)
        assert profile.standard_pids == []
        assert len(profile.custom_pids) == 1
        assert profile.custom_pids[0].can_header == "7E2"

    def test_unknown_and_bitmap_mode01_pids_stay_custom(self) -> None:
        """Unknown Mode 01 PIDs and SUPPORTED_PIDS bitmaps stay custom."""
        raw = {
            "car_model": "T",
            "pids": [
                {
                    "pid": "01FF",
                    "parameters": [{"name": "Unknown", "expression": "B3"}],
                },
                {
                    "pid": "0100",
                    "parameters": [{"name": "Bitmap", "expression": "B3"}],
                },
            ],
        }
        profile = import_wican_profile(raw)
        assert profile.standard_pids == []
        assert len(profile.custom_pids) == 2

    def test_metadata_normalization(self) -> None:
        """Unitless markers, invalid classes, battery-volts, and energy/odometer normalize cleanly."""
        raw = {
            "car_model": "Meta",
            "pids": [
                {
                    "pid": "220001",
                    "parameters": [
                        {
                            "name": "ODOMETER",
                            "expression": "[B4:B6]",
                            "unit": "km",
                            "class": "distance",
                        },
                        {
                            "name": "HV_CAP",
                            "expression": "[B4:B5]/10",
                            "unit": "kWh",
                            "class": "energy",
                        },
                        {
                            "name": "TOTAL_KWH",
                            "expression": "[B4:B5]/10",
                            "unit": "kWh",
                            "class": "energy",
                        },
                        {
                            "name": "CELL_DIFF",
                            "expression": "B4/50",
                            "unit": "V",
                            "class": "battery",
                        },
                        {
                            "name": "ENGINE_RPM",
                            "expression": "[B4:B5]/4",
                            "unit": "RPM",
                            "class": "frequency",
                        },
                        {
                            "name": "RAW_FLAG",
                            "expression": "B4",
                            "unit": "none",
                            "class": "none",
                        },
                    ],
                }
            ],
        }
        pids = {p.name: p for p in import_wican_profile(raw).custom_pids}
        assert pids["ODOMETER"].device_class == "distance"
        assert pids["ODOMETER"].state_class == "total_increasing"
        assert pids["HV_CAP"].device_class == "energy_storage"
        assert pids["HV_CAP"].state_class == "measurement"
        assert pids["TOTAL_KWH"].device_class == "energy"
        assert pids["TOTAL_KWH"].state_class == "total_increasing"
        assert pids["CELL_DIFF"].device_class == "voltage"
        assert pids["ENGINE_RPM"].device_class is None  # RPM invalid for frequency
        assert pids["RAW_FLAG"].unit is None
        assert pids["RAW_FLAG"].device_class is None

    def test_same_pid_across_different_ecus_gets_unique_ids(self) -> None:
        """Two blocks with identical mode/query/param name on different ECUs get distinct IDs."""
        raw = {
            "car_model": "DualECU",
            "pids": [
                {
                    "pid": "220101",
                    "pid_init": "ATSH7E4;",
                    "parameters": [{"name": "TEMP", "expression": "B4-40"}],
                },
                {
                    "pid": "220101",
                    "pid_init": "ATSH7E5;",
                    "parameters": [{"name": "TEMP", "expression": "B4-40"}],
                },
            ],
        }
        profile = import_wican_profile(raw)
        assert len(profile.custom_pids) == 2
        assert len({p.id for p in profile.custom_pids}) == 2


class TestParametersShape:
    """The parameters field can be a list or a Torque-style dict."""

    def test_list_of_dicts(self) -> None:
        """Modern list-of-dicts form."""
        raw = {
            "car_model": "T",
            "pids": [
                {
                    "pid": "22FFFF",
                    "parameters": [
                        {"name": "A", "expression": "B4", "unit": "%"},
                        {"name": "B", "expression": "B5", "unit": "V"},
                    ],
                }
            ],
        }
        profile = import_wican_profile(raw)
        assert len(profile.custom_pids) == 2

    def test_duplicate_param_names_get_unique_ids(self) -> None:
        """Two parameters with the same name must not collide on pid_id."""
        raw = {
            "car_model": "T",
            "pids": [
                {
                    "pid": "22FFFF",
                    "parameters": [
                        {"name": "SOC", "expression": "B4"},
                        {"name": "SOC", "expression": "B5"},
                    ],
                }
            ],
        }
        profile = import_wican_profile(raw)
        assert len(profile.custom_pids) == 2
        assert len({p.id for p in profile.custom_pids}) == 2

    def test_torque_style_dict(self) -> None:
        """Torque-style {name: expression} shorthand."""
        raw = {
            "car_model": "T",
            "pids": [
                {
                    "pid": "22FFFF",
                    "parameters": {"SOC": "B4/2.55", "Temp": "B5-40"},
                }
            ],
        }
        profile = import_wican_profile(raw)
        assert len(profile.custom_pids) == 2
        assert {p.name for p in profile.custom_pids} == {"SOC", "Temp"}


class TestWicanFormulaAndInitEdgeCases:
    """Additional edge-case coverage for expression folding, init parsing, and IDs."""

    @pytest.mark.parametrize(
        ("expr", "mode", "expected"),
        [
            ("+B4", "22", {"bix": 0, "len": 8}),
            ("-B4", "22", {"bix": 0, "len": 8, "mul": -1.0}),
            ("100-B4", "22", {"bix": 0, "len": 8, "mul": -1.0, "add": 100.0}),
            ("2*B4", "22", {"bix": 0, "len": 8, "mul": 2.0}),
            ("B4/-2", "22", {"bix": 0, "len": 8, "mul": -1.0, "div": 2.0}),
            ("(B4*2)/2", "22", {"bix": 0, "len": 8}),
            ("B4<<0", "22", {"bix": 0, "len": 8}),
            ("B4+(1<<2)", "22", {"bix": 0, "len": 8, "add": 4.0}),
            ("B4+(8>>1)", "22", {"bix": 0, "len": 8, "add": 4.0}),
            ("B4>>2", "22", {"bix": 0, "len": 6}),
            ("(S5*256)+B4", "22", {"bix": 0, "len": 16, "sign": True, "blsb": True}),
            ("(S4*256)+B5", "22", {"bix": 0, "len": 16, "sign": True}),
            (
                "((B4*256)+B5)*2-10",
                "22",
                {"bix": 0, "len": 16, "mul": 2.0, "add": -10.0},
            ),
            ("-(B4*256+B5)", "22", {"bix": 0, "len": 16, "mul": -1.0}),
        ],
    )
    def test_advanced_linear_expressions(
        self, expr: str, mode: str, expected: dict
    ) -> None:
        """Unary ops, negative divisors, shifts, and signed LE/BE words fold cleanly."""
        fmt = _parse_wican_formula_to_fmt(expr, mode)
        assert fmt == expected
        assert fmt is not None
        validate_fmt(fmt)

    @pytest.mark.parametrize(
        "expr",
        [
            None,
            123,
            "B4*0",
            "100/B4",
            "B4+B4",
            "B4<<1.5",
            "B4<<B5",
            "B4>>8",
            "(B4*2)>>1",
            "(B4*256)+S5",  # signed LSB in BE word is invalid
            "(B5*256)+S4",  # signed LSB in LE word is invalid
            "1/0+B4",
            "B4+((1/0))",
            "(B4)B5",
        ],
    )
    def test_rejected_edge_expressions(self, expr: object) -> None:
        """Non-linear, invalid shift, zero-scale, and malformed expressions return None."""
        assert _parse_wican_formula_to_fmt(expr, "22") is None

    def test_init_edge_cases_and_volume_metadata(self) -> None:
        """Covers control-char filtering, bare ATCRA clear, orphan ATCP, volume classes, and triple ID collision."""
        assert _parse_pid_init("ATCP18;ATST96;ATCRA7ED;ATCRA;ATSH\r\n7E5;") == (
            None,
            None,
            "ATST96;ATCP18",
        )
        raw = {
            "car_model": "Edge",
            "init": "ATCP18;",
            "pids": [
                {"pid": "ZZ", "parameters": []},  # invalid non-hex/short pid
                {
                    "pid": "220100",
                    "pid_init": "ATSH7E5;",
                    "parameters": [
                        {
                            "name": "FUEL",
                            "expression": "B4",
                            "unit": "L",
                            "class": "volume",
                        },
                        {
                            "name": "TOTAL_FUEL",
                            "expression": "B5",
                            "unit": "L",
                            "class": "volume",
                        },
                        {
                            "name": "EXPLICIT_SC",
                            "expression": "B6",
                            "unit": "km",
                            "class": "distance",
                            "state_class": "total",
                        },
                    ],
                },
                # Same header + same pid + same param name/idx -> triggers numeric suffix :2
                {
                    "pid": "220100",
                    "pid_init": "ATSH7E5;",
                    "parameters": [{"name": "FUEL", "expression": "B4"}],
                },
                {
                    "pid": "220100",
                    "pid_init": "ATSH7E5;",
                    "parameters": [{"name": "FUEL", "expression": "B4"}],
                },
                {"pid": "220101", "parameters": "not-list-or-dict"},
            ],
        }
        profile = import_wican_profile(raw)
        pids_by_id = {p.id: p for p in profile.custom_pids}
        assert len(pids_by_id) == 5
        fuel = pids_by_id["22:0100:FUEL:0"]
        assert fuel.device_class == "volume_storage"
        assert fuel.state_class == "measurement"
        assert fuel.init_extra == "ATCP18"
        tot = pids_by_id["22:0100:TOTAL_FUEL:1"]
        assert tot.device_class == "volume"
        assert tot.state_class == "total_increasing"
        exp = pids_by_id["22:0100:EXPLICIT_SC:2"]
        assert exp.state_class == "total"
