r"""Tests for :mod:`elm327_obdii._core.elm327_parsing`.

Raw-response fixtures are real ELM327 text output, mirroring the
byte-string style used by the py-obdii test suite
(``b"7E8 04 41 0C 40 80\\r>"``). The dirty-array contract is what
custom PID formulas are authored against - PCI bytes, mode echoes, and
PID echoes at the positions a user sees in a terminal.
"""

import pytest

from elm327_obdii._core.elm327_parsing import (
    _extract_labeled_frames,
    as_float,
    extract_clean_payload,
    extract_dirty_array,
    extract_protocol_number,
    extract_voltage,
    is_hex,
)


class TestExtractDirtyArray:
    """Parse ELM327 raw text into a flat list of hex bytes."""

    def test_single_frame_11bit(self) -> None:
        """Standard 11-bit single-frame response: header + 4 data bytes."""
        raw = b"7E8 04 41 0C 1A F8\r>"
        assert extract_dirty_array(raw) == [0x04, 0x41, 0x0C, 0x1A, 0xF8]

    def test_single_frame_29bit(self) -> None:
        """29-bit CAN header (8 hex chars, 18DAF110 prefix)."""
        raw = b"18DAF110 05 41 0C 41 C2\r>"
        assert extract_dirty_array(raw) == [0x05, 0x41, 0x0C, 0x41, 0xC2]

    def test_multi_line_response(self) -> None:
        """Multi-frame ISO-TP response (AT CAF1 reassembles in hardware)."""
        raw = b"7E8 10 14 49 02 01 57 56 57\r7E8 21 5A 5A 5A 31 4A 4D 33\r7E8 22 36 33 39 37 36 00 00\r>"
        result = extract_dirty_array(raw)
        assert result[:5] == [0x10, 0x14, 0x49, 0x02, 0x01]
        # The dirty array includes all data bytes from all frames (headers stripped)
        assert len(result) == 24

    def test_strips_prompt_char(self) -> None:
        """The '>' prompt character is stripped, not parsed as data."""
        raw = b"7E8 03 41 05 7C\r\r>"
        assert extract_dirty_array(raw) == [0x03, 0x41, 0x05, 0x7C]

    def test_filters_error_tokens(self) -> None:
        """Lines containing OBD error tokens are skipped."""
        raw = b"SEARCHING...\r7E8 03 41 05 7C\rUNABLE TO CONNECT\r>"
        assert extract_dirty_array(raw) == [0x03, 0x41, 0x05, 0x7C]

    def test_filters_data_error(self) -> None:
        """'DATA ERROR' lines are filtered, valid frames survive."""
        raw = b"DATA ERROR\r7E8 03 41 05 7C\r>"
        assert extract_dirty_array(raw) == [0x03, 0x41, 0x05, 0x7C]

    def test_contiguous_hex_spaces_off_11bit(self) -> None:
        """AT S0 (spaces off) returns contiguous hex; 11-bit header split."""
        raw = b"7E804410C1AF8\r>"
        assert extract_dirty_array(raw) == [0x04, 0x41, 0x0C, 0x1A, 0xF8]

    def test_contiguous_hex_spaces_off_29bit(self) -> None:
        """AT S0 with 29-bit header (18 prefix) splits 8-char header."""
        raw = b"18DAF11005410C41C2\r>"
        result = extract_dirty_array(raw)
        assert result == [0x05, 0x41, 0x0C, 0x41, 0xC2]

    def test_spaced_29bit_header_split_into_bytes(self) -> None:
        """AT S1 prints a 29-bit header as 4 separate bytes; none are data."""
        raw = b"18 DA F1 10 05 41 0C 41 C2\r>"
        assert extract_dirty_array(raw) == [0x05, 0x41, 0x0C, 0x41, 0xC2]

    def test_spaced_29bit_header_not_starting_with_18(self) -> None:
        """29-bit headers outside the 18xxxxxx OBD range (e.g. smart #1 BECM)."""
        raw = b"1E C6 AE 80 04 62 DD 02 3A\r\r>"
        assert extract_dirty_array(raw) == [0x04, 0x62, 0xDD, 0x02, 0x3A]

    def test_contiguous_hex_29bit_header_not_starting_with_18(self) -> None:
        """AT S0: an even-length line has an 8-char (29-bit) header."""
        raw = b"1EC6AE800462DD023A\r>"
        assert extract_dirty_array(raw) == [0x04, 0x62, 0xDD, 0x02, 0x3A]

    @pytest.mark.parametrize(
        "line",
        [
            b"ATSH18DA01F1",
            b"ATFCSD300000",
            b"ATSH1DD01635",
            b"22E003E004",
            b"1EC6AE80",
            b"1E C6 AE 80",
        ],
    )
    def test_echo_or_header_only_line_is_not_a_29bit_frame(self, line: bytes) -> None:
        """Echoed commands and header-only lines carry no frame data."""
        assert extract_dirty_array(line + b"\r>") == []

    def test_spaced_at_echo_is_not_joined(self) -> None:
        """A spaced AT command echo does not become an 8-char header."""
        frames = _extract_labeled_frames(b"AT SH 18 DA 01 F1\r>")
        assert "ATSH18DA" not in [hdr for hdr, _ in frames]

    def test_spaced_3byte_kline_header_is_not_joined(self) -> None:
        """A 3-byte K-line/J1850 header does not swallow the first data byte."""
        raw = b"48 6B 10 41 0C 1A F8 C2\r>"
        assert extract_dirty_array(raw) == [0x6B, 0x10, 0x41, 0x0C, 0x1A, 0xF8, 0xC2]

    def test_empty_response(self) -> None:
        """Empty input returns an empty list."""
        assert extract_dirty_array(b"") == []

    def test_prompt_only(self) -> None:
        """A lone prompt returns an empty list."""
        assert extract_dirty_array(b">") == []

    def test_non_hex_token_skipped(self) -> None:
        """Non-hex tokens within a frame are skipped, not fatal."""
        raw = b"7E8 ZZ 41 0C 1A F8\r>"
        assert extract_dirty_array(raw) == [0x41, 0x0C, 0x1A, 0xF8]

    def test_multi_ecu_response(self) -> None:
        """Multiple ECUs responding with different headers are all parsed."""
        raw = b"7E8 04 41 0C 40 80\r7E2 04 41 0C 40 40\r>"
        result = extract_dirty_array(raw)
        # Both frames' data bytes are concatenated into the dirty array
        assert len(result) == 10

    def test_custom_pid_response(self) -> None:
        """A Mode 22 custom-PID response with ATSH/ATCRA set."""
        raw = b"7ED 05 62 02 8C 1F A0\r>"
        assert extract_dirty_array(raw) == [0x05, 0x62, 0x02, 0x8C, 0x1F, 0xA0]


class TestExtractVoltage:
    """Parse a voltage float from an AT RV response."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (b"14.2V\r>", 14.2),
            (b"12.80V\r>", 12.80),
            (b"14.234V\r>", 14.234),
            (b"AT RV\r14.2V\r\r>", 14.2),
            (b"9.5V\r>", 9.5),
        ],
        ids=[
            "one-decimal",
            "two-decimals",
            "three-decimals",
            "with-echo",
            "low-voltage",
        ],
    )
    def test_valid_voltage(self, raw: bytes, expected: float) -> None:
        """Parseable voltages return the float value."""
        assert extract_voltage(raw) == pytest.approx(expected)

    def test_no_voltage_returns_none(self) -> None:
        """No voltage pattern returns None."""
        assert extract_voltage(b"NO DATA\r>") is None

    def test_empty_returns_none(self) -> None:
        """Empty input returns None."""
        assert extract_voltage(b"") is None

    def test_long_number_not_matched(self) -> None:
        """A 3-digit integer part (e.g. '123.45') is not matched as voltage."""
        assert extract_voltage(b"123.45V\r>") is None


class TestExtractProtocolNumber:
    """Parse the protocol number from an ATDPN response."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (b"6\r\r>", "6"),
            (b"7\r\r>", "7"),
            (b"8\r\r>", "8"),
            (b"9\r\r>", "9"),
            (b"A\r\r>", "A"),
            (b"ATDPN\r6\r\r>", "6"),
            (b"ATDPN\r7\r\r>", "7"),
        ],
        ids=["proto-6", "proto-7", "proto-8", "proto-9", "proto-A", "echo-6", "echo-7"],
    )
    def test_valid_protocol(self, raw: bytes, expected: str) -> None:
        """Protocol numbers are extracted as uppercased single chars."""
        assert extract_protocol_number(raw) == expected

    def test_empty_returns_none(self) -> None:
        """Empty input returns None."""
        assert extract_protocol_number(b"") is None

    def test_no_alnum_returns_none(self) -> None:
        """Non-alphanumeric input returns None."""
        assert extract_protocol_number(b"\r\r>") is None

    def test_strips_at_echo(self) -> None:
        """The echoed 'ATDPN' line is not misread as protocol 'A'."""
        assert extract_protocol_number(b"ATDPN\r6\r\r>") == "6"


class TestIsHex:
    """Hex-string validation."""

    @pytest.mark.parametrize(
        "s",
        ["7E8", "7DF", "028C", "ABCDEF", "0123456789", "abcdef"],
        ids=["7e8", "7df", "028c", "uppercase", "digits", "lowercase"],
    )
    def test_valid_hex(self, s: str) -> None:
        """Valid hex strings return True."""
        assert is_hex(s) is True

    @pytest.mark.parametrize(
        "s",
        ["", "0x7E8", "7E8 ", " 7E8", "GHIJ", "7E8\r", "7E8>", "ZZ"],
        ids=[
            "empty",
            "0x-prefix",
            "trailing-space",
            "leading-space",
            "non-hex",
            "cr",
            "prompt",
            "zz",
        ],
    )
    def test_invalid_hex(self, s: str) -> None:
        """Non-hex strings return False."""
        assert is_hex(s) is False


class TestAsFloat:
    """Coerce arbitrary values to float."""

    @pytest.mark.parametrize(
        ("v", "expected"),
        [
            (1, 1.0),
            (1.5, 1.5),
            ("3.14", 3.14),
            ("42", 42.0),
            (0, 0.0),
        ],
        ids=["int", "float", "float-str", "int-str", "zero"],
    )
    def test_valid(self, v: object, expected: float) -> None:
        """Coercible values return the float."""
        assert as_float(v) == pytest.approx(expected)

    @pytest.mark.parametrize(
        "v",
        [None, "", "abc", [], {}],
        ids=["none", "empty-str", "non-numeric-str", "list", "dict"],
    )
    def test_invalid_returns_none(self, v: object) -> None:
        """Non-coercible values return None."""
        assert as_float(v) is None


class TestExtractCleanPayload:
    """Parse ELM327 raw response into the clean payload (data bytes only)."""

    def test_mode22_single_frame(self) -> None:
        """Mode 22 response: strip PCI + mode echo + 2-byte PID echo."""
        raw = b"7ED 05 62 1E 3B 05 31\r>"
        assert extract_clean_payload(raw, "22") == [0x05, 0x31]

    def test_mode01_single_frame(self) -> None:
        """Mode 01 response: strip PCI + mode echo + 1-byte PID echo."""
        raw = b"7E8 04 41 0C 1A F8\r>"
        assert extract_clean_payload(raw, "01") == [0x1A, 0xF8]

    def test_mode22_multi_byte_pid(self) -> None:
        """Mode 22 with a longer PID payload."""
        raw = b"7ED 05 62 02 8C 1F A0\r>"
        assert extract_clean_payload(raw, "22") == [0x1F, 0xA0]

    def test_mode22_spaced_29bit_with_filter(self) -> None:
        """Spaced 29-bit header matches an 8-char can_filter."""
        raw = b"1E C6 AE 80 04 62 DD 02 3A\r\r>"
        assert extract_clean_payload(
            raw, "22", query="DD02", can_filter="1EC6AE80"
        ) == [0x3A]

    def test_empty_response(self) -> None:
        """Empty input returns empty list."""
        assert extract_clean_payload(b"", "22") == []

    def test_mode_echo_mismatch_fallback(self) -> None:
        """If the mode echo doesn't match, fall back to dirty[1:]."""
        raw = b"7ED 05 00 1E 3B 05 31\r>"  # mode echo 0x00, not 0x62
        result = extract_clean_payload(raw, "22")
        # Fallback: strip PCI only → [0x00, 0x1E, 0x3B, 0x05, 0x31]
        assert result == [0x00, 0x1E, 0x3B, 0x05, 0x31]

    def test_prompt_only(self) -> None:
        """A lone prompt returns empty list."""
        assert extract_clean_payload(b">", "22") == []

    def test_strips_error_tokens(self) -> None:
        """Error tokens are filtered before clean payload extraction."""
        raw = b"SEARCHING...\r7E8 04 41 0C 1A F8\r>"
        assert extract_clean_payload(raw, "01") == [0x1A, 0xF8]

    def test_negative_response_returns_empty(self) -> None:
        """UDS negative response (service 0x7F at byte 1) returns empty list."""
        raw = b"7E8 03 7F 22 31\r>"
        assert extract_clean_payload(raw, "22") == []

    def test_positive_response_with_0x7f_first_data_byte(self) -> None:
        """A positive response whose first payload byte is 0x7F is preserved."""
        raw = b"7E8 04 62 02 8C 7F\r>"
        assert extract_clean_payload(raw, "22") == [0x7F]

    def test_mode22_multiframe_isotp(self) -> None:
        """Multi-frame ISO 15765-2 response strips FF/CF PCI and trailing padding."""
        # Total length 0x013 = 19 bytes: 62 1E 32 + 16 data bytes, plus 1 padding byte (0xAA)
        raw = (
            b"7ED 10 13 62 1E 32 00 1A 2B\r"
            b"7ED 21 3C 4D 5E 6F 70 81 92\r"
            b"7ED 22 A3 B4 C5 D6 E7 F8 AA\r>"
        )
        assert extract_clean_payload(raw, "22") == [
            0x00,
            0x1A,
            0x2B,
            0x3C,
            0x4D,
            0x5E,
            0x6F,
            0x70,
            0x81,
            0x92,
            0xA3,
            0xB4,
            0xC5,
            0xD6,
            0xE7,
            0xF8,
        ]

    def test_mode22_multiframe_with_echoed_command(self) -> None:
        """An echoed ATE1 command line before a multi-frame response is skipped."""
        raw = (
            b"22E003\n74C100F62E003010203\n74C210405060708090A\n74C220B0CAAAAAAAAAA\r>"
        )
        assert extract_clean_payload(raw, "22", query="E003", can_filter="74C") == [
            0x01,
            0x02,
            0x03,
            0x04,
            0x05,
            0x06,
            0x07,
            0x08,
            0x09,
            0x0A,
            0x0B,
            0x0C,
        ]

    def test_mode22_multiframe_with_leading_orphan_cfs(self) -> None:
        """Leading orphan consecutive frames before the First Frame are ignored."""
        raw = (
            b"7ED240000004343003B\n"
            b"7ED2500020000000000\n"
            b"7ED100A62E001112233\n"
            b"7ED2144556677AAAAAA\r>"
        )
        assert extract_clean_payload(raw, "22", query="E001", can_filter="7ED") == [
            0x11,
            0x22,
            0x33,
            0x44,
            0x55,
            0x66,
            0x77,
        ]

    def test_mode22_multiframe_interleaved_ecus_filtered(self) -> None:
        """Interleaved frames from other ECUs are ignored when can_filter is set."""
        raw = (
            b"7ED100B62E003C00000\n"
            b"7ED210000000000AAAA\n"
            b"7EB100A62E003AABBCC\n"
            b"7EA100A62E003999999\n"
            b"7EB21DDEEFF00AAAAAA\n"
            b"7EA2188888888AAAAAA\r>"
        )
        assert extract_clean_payload(raw, "22", query="E003", can_filter="7EB") == [
            0xAA,
            0xBB,
            0xCC,
            0xDD,
            0xEE,
            0xFF,
            0x00,
        ]

    def test_mode22_skips_stale_reply_for_other_pid(self) -> None:
        """When query is provided, a preceding reply for another PID is skipped."""
        raw = (
            b"738100A62F1B1312E30\n"
            b"73821302E3030AAAAAA\n"
            b"738100A62F010123456\n"
            b"73821789ABCDEAAAAAA\r>"
        )
        assert extract_clean_payload(raw, "22", query="F010", can_filter="738") == [
            0x12,
            0x34,
            0x56,
            0x78,
            0x9A,
            0xBC,
            0xDE,
        ]

    def test_mode22_query_with_trailing_frame_count(self) -> None:
        """An odd-length query with trailing frame count (e.g. '028C1') still matches."""
        raw = b"7ED 05 62 02 8C 1F A0\r>"
        assert extract_clean_payload(raw, "22", query="028C1") == [0x1F, 0xA0]

    def test_mode22_multiframe_aborted_then_restarted(self) -> None:
        """A truncated First Frame sequence restarts cleanly on a fresh First Frame."""
        raw = (
            b"7EC1010620101AABBCC\n"
            b"7EC21DDEEFF\n"
            b"7EC100A620101112233\n"
            b"7EC2144556677AAAAAA\r>"
        )
        assert extract_clean_payload(raw, "22", query="0101", can_filter="7EC") == [
            0x11,
            0x22,
            0x33,
            0x44,
            0x55,
            0x66,
            0x77,
        ]

    @staticmethod
    def _long_29bit_frames() -> tuple[list[str], list[int]]:
        """Build a 243-data-byte 29-bit ISO-TP reply spanning two sequence wraps."""
        data = [0] * 243
        data[50] = 81
        message = [0x62, 0x20, 0x2A, *data]
        frames = [[0x10, len(message), *message[:6]]]
        for number, offset in enumerate(range(6, len(message), 7), 1):
            frame = [0x20 | (number & 0x0F), *message[offset : offset + 7]]
            frames.append(frame + [0x55] * (8 - len(frame)))
        return [
            "18 DA F1 01 " + " ".join(f"{b:02X}" for b in frame) for frame in frames
        ], data

    def test_long_29bit_multiframe_sequence_wraps(self) -> None:
        """A complete 243-byte reply survives two ISO-TP sequence wraps."""
        frames, data = self._long_29bit_frames()
        raw = ("\r".join(frames) + "\r\r>").encode()
        assert (
            extract_clean_payload(raw, "22", query="202A", can_filter="18DAF101")
            == data
        )

    @pytest.mark.parametrize(
        "damage", ["missing", "duplicate", "reordered", "truncated"]
    )
    def test_damaged_long_multiframe_is_rejected(self, damage: str) -> None:
        """Missing, duplicate, reordered, or truncated CFs return an empty payload."""
        frames, _ = self._long_29bit_frames()
        if damage == "missing":
            del frames[3]
        elif damage == "duplicate":
            frames.insert(3, frames[2])
        elif damage == "reordered":
            frames[2], frames[3] = frames[3], frames[2]
        else:
            frames.pop()
        raw = ("\r".join(frames) + "\r\r>").encode()
        assert (
            extract_clean_payload(raw, "22", query="202A", can_filter="18DAF101") == []
        )

    def test_damaged_transfer_reaching_length_recovers_on_restarted_ff(self) -> None:
        """A bad CF reaching total_len still recovers if a fresh First Frame follows."""
        raw = (
            b"18 DA F1 01 10 0A 62 20 2A 11 22 33\r"
            b"18 DA F1 01 22 44 55 66 77 AA AA AA\r"
            b"18 DA F1 01 10 0A 62 20 2A 99 88 77\r"
            b"18 DA F1 01 21 66 55 44 33 AA AA AA\r>"
        )
        assert extract_clean_payload(
            raw, "22", query="202A", can_filter="18DAF101"
        ) == [
            0x99,
            0x88,
            0x77,
            0x66,
            0x55,
            0x44,
            0x33,
        ]
