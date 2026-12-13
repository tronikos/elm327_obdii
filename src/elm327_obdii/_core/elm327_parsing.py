"""ELM327 raw-response parsing and small coercion helpers.

The "dirty array" data contract
-------------------------------
Custom OBD-II formulas in WiCAN, Torque, and RealDash profiles are
written by users looking at raw ELM327 terminal output. When a user
sends ``22 028C`` and sees::

    7E8 05 62 02 8C 1F A0 03 E8

...they count bytes from left to right starting at the PCI byte:
index 0 = ``05`` (PCI), 1 = ``62`` (mode echo), 2 = ``02`` (PID high),
3 = ``8C`` (PID low), 4 = ``1F`` (first payload byte), etc. A formula
like ``B(4) / 2.55`` refers to that 5th byte overall.

This is the de facto industry-standard data contract for custom PID
formulas. py-obdii's ``Response.unparsed`` is a *clean* payload with
PCI/mode/PID bytes stripped - which is correct for standard Mode 01
PIDs (where py-obdii's own typed resolvers handle the scaling), but
*wrong* for custom PIDs whose formulas were authored against the
dirty-array convention.

ELM327 adapters with ``AT CAF1`` (CAN Auto Formatting, the default)
handle ISO 15765-2 multi-frame reassembly in hardware and emit the
reassembled payload as a single text response. The interspersed PCI
bytes that appear at frame boundaries in the dirty array are the
*adapter's* PCI bytes, not raw CAN-frame PCI bytes - they're part
of the ELM327's text output format that formula authors see and
count against.
"""

import logging
import re
from typing import Any

_LOGGER = logging.getLogger(__name__)

_OBD_ERROR_TOKENS = ("DATA", "ERROR", "STOPPED", "UNABLE", "BUS")

_HEX_RE = re.compile(r"^[0-9A-Fa-f]+$")

# Matches 1-2 digits, decimal point, 1-3 digits (e.g. "14.2V", "12.80V",
# "14.234V"). Negative lookarounds prevent matching longer numbers like
# "123.45".
_VOLTAGE_RE = re.compile(r"(?<!\d)(\d{1,2}\.\d{1,3})(?!\d)")


def _extract_labeled_frames(raw_response: bytes) -> list[tuple[str, list[int]]]:
    """Parse an ELM327 raw text response into ``(can_header, byte_list)`` frames."""
    frames: list[tuple[str, list[int]]] = []
    try:
        raw_str = raw_response.decode("utf-8", errors="ignore")
        lines = [
            line.strip()
            for line in raw_str.splitlines()
            if line.strip() and ">" not in line
        ]
        for line in lines:
            if any(token in line for token in _OBD_ERROR_TOKENS):
                continue

            parts = line.split()
            # Some ELM327 adapters print a 29-bit ID as four separate bytes.
            if (
                len(parts) >= 5
                and parts[0].upper() in ("18", "19")
                and all(
                    len(part) == 2 and _HEX_RE.fullmatch(part) for part in parts[:4]
                )
            ):
                parts = ["".join(parts[:4]), *parts[4:]]

            # Fallback for AT S0 (spaces off) returning contiguous hex strings.
            # A single token longer than 3 chars is a contiguous hex frame -
            # we need to split off the CAN header (3 or 8 chars) and then
            # chunk the rest into byte pairs.
            #
            # Header-length heuristic: 11-bit CAN headers are 3 hex chars
            # (e.g. "7E8"), so an 11-bit frame line has odd length (3+2k).
            # 29-bit headers are 8 hex chars (e.g. "18DAF110", but also
            # manufacturer ranges such as "1EC6AE80"), so the line has even
            # length (8+2k). The length parity tells them apart without
            # assuming the "18" prefix of OBD-II functional addressing.
            # A 29-bit ID is at most 0x1FFFFFFF, so its first digit is 0 or 1;
            # this also keeps echoed commands ("22E003E004") out. Non-hex
            # lines (echoed AT commands such as "ATSH18DA01F1") are not frames.
            #
            # Note: using >= 8 instead of > 8 so header-only frames (exactly
            # 8 chars, no payload) are still recognized as 29-bit and dropped
            # (no payload bytes to parse) rather than mis-parsed as 11-bit.
            if len(parts) == 1 and len(line) > 3 and _HEX_RE.fullmatch(line):
                token = parts[0]
                _LOGGER.debug(
                    "Contiguous-hex fallback (AT S0) fired for frame: %r", token
                )
                if len(token) >= 8 and len(token) % 2 == 0 and token[0] in "01":
                    header_len = 8
                else:
                    header_len = 3
                if len(token) > header_len:
                    payload = token[header_len:]
                    if len(payload) % 2:
                        # Valid CAN frames carry whole bytes (3+2k chars for
                        # 11-bit, 8+2k for 29-bit). An odd payload length
                        # typically indicates an echoed OBD-II command line
                        # (e.g. "22E003" with ATE1 enabled); skip it.
                        _LOGGER.debug(
                            "Odd trailing nibble in spaces-off line, skipping: %r",
                            token,
                        )
                        continue
                    parts = [token[:header_len]] + [
                        payload[i : i + 2] for i in range(0, len(payload), 2)
                    ]

            # With AT S1 (spaces on) the ELM327 prints a 29-bit header as four
            # separate bytes ("18 DA F1 10 ..."), while an 11-bit header is a
            # single 3-char token ("7E8 ..."). Join the four bytes into one
            # label. The hex and top-byte (00-1F) checks leave out echoed AT
            # commands and 3-byte K-line/J1850 headers ("48 6B 10 ..."). A
            # header-only line collapses to one token and is dropped below.
            if (
                len(parts) >= 4
                and all(len(p) == 2 and _HEX_RE.fullmatch(p) for p in parts[:4])
                and parts[0][0] in "01"
            ):
                parts = ["".join(parts[:4]), *parts[4:]]

            if len(parts) > 1:
                # First word is the CAN header (e.g., '7E8'). Keep it as the
                # frame label; the frame body is data bytes only (PCI + echoes + payload).
                header = parts[0].upper()
                frame: list[int] = []
                for part in parts[1:]:
                    try:
                        frame.append(int(part, 16))
                    except ValueError:
                        _LOGGER.debug("Non-hex token in frame, skipping: %r", part)
                if frame:
                    frames.append((header, frame))

    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Could not extract frames: %s", err)
    return frames


def _extract_frames(raw_response: bytes) -> list[list[int]]:
    """Parse an ELM327 raw text response into per-frame byte lists (header stripped)."""
    return [frame for _, frame in _extract_labeled_frames(raw_response)]


def extract_dirty_array(raw_response: bytes) -> list[int]:
    """Parse an ELM327 raw text response into a flat list of hex bytes.

    This is the "dirty array" that custom PID formulas (WiCAN, Torque,
    RealDash notation) are written against. It includes PCI bytes,
    mode echoes, and PID echoes at the positions the formula authors
    see when looking at raw ELM327 terminal output.

    Handles:
      - Space-delimited packets (AT S1, default): "7E8 05 41 0C 1A F8"
      - Contiguous hex strings (AT S0, spaces off): "7E805410C1AF8"
      - 11-bit CAN headers (3 hex chars): "7E8"
      - 29-bit CAN headers (8 hex chars): "18DAF110"
      - Multi-line responses (one CAN frame per line)
      - ``>`` prompt character stripping
      - Error token filtering (DATA, ERROR, STOPPED, UNABLE, BUS)

    The CAN header token at the start of each line is skipped - only
    the data bytes (PCI + mode echo + PID echo + payload) are included
    in the returned array.
    """
    return [b for frame in _extract_frames(raw_response) for b in frame]


def _expected_pid_bytes(mode_int: int, query: str | None) -> list[int]:
    """Parse expected PID echo bytes from a hex query string."""
    if not query:
        return []
    expected_chars = 4 if mode_int == 0x22 else 2
    if len(query) < expected_chars:
        return []
    pid_hex = query[:expected_chars]
    if not _HEX_RE.fullmatch(pid_hex):
        return []
    return list(bytes.fromhex(pid_hex))


def _matches_response_start(
    frame: list[int],
    expected_echo: int,
    expected_pid: list[int],
    *,
    require_pid: bool,
) -> bool:
    """Return True if ``frame`` starts a response matching the mode (and optional PID)."""
    # ISO 15765-2 First Frame: PCI 0x10..0x1F, length low byte at [1], mode echo at [2]
    if len(frame) >= 3 and 0x10 <= frame[0] <= 0x1F and frame[2] == expected_echo:
        if require_pid and expected_pid:
            return frame[3 : 3 + len(expected_pid)] == expected_pid
        return True
    # Single Frame: PCI 0x00..0x0F, mode echo (or 0x7F negative response) at [1]
    if len(frame) >= 2 and frame[0] <= 0x0F:
        if frame[1] == expected_echo:
            if require_pid and expected_pid:
                return frame[2 : 2 + len(expected_pid)] == expected_pid
            return True
        if not require_pid and frame[1] == 0x7F:
            return True
    return False


def extract_clean_payload(
    raw_response: bytes,
    mode: str,
    *,
    query: str | None = None,
    can_filter: str | None = None,
) -> list[int]:
    """Parse an ELM327 raw response into the clean payload (data bytes only).

    Strips the CAN header, PCI byte (including ISO 15765-2 First Frame
    and Consecutive Frame PCI bytes for multi-frame responses), mode echo,
    and PID echo — leaving only the data bytes that ``fmt.bix`` offsets
    are measured against.

    For a Mode 01 response ``7E8 04 41 0C 1A F8``:
        dirty array = ``[0x04, 0x41, 0x0C, 0x1A, 0xF8]``
        clean payload = ``[0x1A, 0xF8]``  (2 data bytes after PCI + 41 + 0C)

    For a Mode 22 response ``7ED 05 62 1E 3B 05 31``:
        dirty array = ``[0x05, 0x62, 0x1E, 0x3B, 0x05, 0x31]``
        clean payload = ``[0x05, 0x31]``  (2 data bytes after PCI + 62 + 1E3B)

    The PID echo length depends on the mode:
        Mode 01: 1-byte PID echo → strip 3 bytes (PCI + mode + PID)
        Mode 02: 1-byte PID echo → strip 3 bytes
        Mode 22: 2-byte PID echo → strip 4 bytes (PCI + mode + PIDhi + PIDlo)
        Other:   strip 3 bytes (conservative default)

    Skips leading echoed commands, orphan consecutive frames (``0x20..0x2F``)
    left over from an earlier transfer, and interleaved frames from other
    ECUs. When ``query`` is provided, prefers a frame whose PID echo matches
    the requested PID (skipping stale responses from earlier queries). When
    ``can_filter`` is provided and matching frames are present, restricts
    parsing to that CAN receive header.

    Returns an empty list on UDS negative responses (service ``0x7F``).
    Falls back to the dirty array (minus the PCI byte) if the mode
    echo doesn't match — degrades gracefully on malformed responses.
    """
    labeled = _extract_labeled_frames(raw_response)
    if not labeled:
        return []

    if can_filter:
        filter_upper = can_filter.upper()
        filtered = [(hdr, fr) for hdr, fr in labeled if hdr == filter_upper]
        if filtered:
            labeled = filtered

    # Expect the mode echo byte to be (0x40 + mode_int).
    try:
        mode_int = int(mode, 16)
    except ValueError:
        mode_int = 0

    expected_echo = 0x40 + mode_int
    expected_pid = _expected_pid_bytes(mode_int, query)

    # Locate the starting frame of the response, skipping leading echoed
    # commands, orphan consecutive frames, or stale replies for other PIDs.
    start_idx: int | None = None
    if expected_pid:
        for idx, (_, fr) in enumerate(labeled):
            if _matches_response_start(
                fr, expected_echo, expected_pid, require_pid=True
            ):
                start_idx = idx
                break
    if start_idx is None:
        for idx, (_, fr) in enumerate(labeled):
            if _matches_response_start(
                fr, expected_echo, expected_pid, require_pid=False
            ):
                start_idx = idx
                break
    if start_idx is not None:
        labeled = labeled[start_idx:]

    # Reassemble ISO 15765-2 multi-frame responses (First Frame PCI 0x10..0x1F
    # with 12-bit length in bytes 0..1 and mode echo at byte 2, followed by
    # Consecutive Frames with PCI 0x20..0x2F at byte 0 from the same CAN ID).
    ff_hdr, first = labeled[0]
    if (
        len(first) >= 3
        and 0x10 <= first[0] <= 0x1F
        and (
            any(
                hdr == ff_hdr and bool(fr) and 0x20 <= fr[0] <= 0x2F
                for hdr, fr in labeled[1:]
            )
            or (first[1] != expected_echo and first[2] == expected_echo)
        )
    ):
        total_len = ((first[0] & 0x0F) << 8) | first[1]
        reassembled: list[int] = list(first[2:])
        next_sequence = 1
        valid_sequence = True
        for hdr, cf in labeled[1:]:
            if hdr != ff_hdr:
                continue
            if cf and 0x20 <= cf[0] <= 0x2F:
                if cf[0] & 0x0F != next_sequence:
                    valid_sequence = False
                next_sequence = (next_sequence + 1) & 0x0F
                reassembled.extend(cf[1:])
                if total_len > 0 and len(reassembled) >= total_len:
                    break
            elif (
                len(cf) >= 3
                and 0x10 <= cf[0] <= 0x1F
                and cf[2] == expected_echo
                and (not expected_pid or cf[3 : 3 + len(expected_pid)] == expected_pid)
            ):
                # Previous multi-frame transfer was truncated/aborted and a
                # fresh First Frame for the same response started; restart.
                total_len = ((cf[0] & 0x0F) << 8) | cf[1]
                reassembled = list(cf[2:])
                next_sequence = 1
                valid_sequence = True
            else:
                break
        if not valid_sequence or total_len <= 0 or len(reassembled) < total_len:
            return []
        reassembled = reassembled[:total_len]
        dirty = [total_len, *reassembled]
    elif (
        start_idx is not None
        and len(first) >= 2
        and first[0] <= 0x0F
        and first[1] in (expected_echo, 0x7F)
    ):
        dirty = list(first)
    else:
        dirty = [b for _, frame in labeled for b in frame]

    if len(dirty) >= 2 and dirty[1] == expected_echo:
        if mode_int in (0x01, 0x02, 0x09):
            # 1-byte PID echo
            return dirty[3:] if len(dirty) > 3 else []
        if mode_int == 0x22:
            # 2-byte PID echo
            return dirty[4:] if len(dirty) > 4 else []
        # Unknown mode — strip PCI + mode + 1 PID byte as a guess
        return dirty[3:] if len(dirty) > 3 else []

    if len(dirty) >= 2 and dirty[1] == 0x7F:
        nrc = dirty[3] if len(dirty) > 3 else 0
        _LOGGER.debug("Negative response (NRC=0x%02X), skipping", nrc)
        return []

    # Mode echo mismatch — return everything after the PCI byte.
    return dirty[1:] if len(dirty) > 1 else []


def extract_voltage(raw_response: bytes) -> float | None:
    """Parse a voltage float from an ``AT RV`` raw response."""
    raw_text = raw_response.decode("utf-8", errors="ignore")
    match = _VOLTAGE_RE.search(raw_text)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def extract_protocol_number(raw_response: bytes) -> str | None:
    r"""Parse the protocol number from an ``ATDPN`` raw response.

    ``ATDPN`` returns just a number (no ``OK``), so the raw response is
    typically ``b"6\r\r>"`` or similar. The number is a single digit
    1-9 or letter A-C.

    Echo-safe: if the adapter still has command echo on (``ATE1``), the
    response looks like ``b"ATDPN\r6\r\r>"`` - the echoed command line
    is stripped before parsing so we don't misread ``A`` (from "ATDPN")
    as the protocol.
    """
    text = raw_response.decode("utf-8", errors="ignore")
    for line in text.splitlines():
        line = line.strip()
        if not line or line.upper().startswith("AT"):
            continue
        for ch in line:
            if ch.isalnum():
                return ch.upper()
    return None


def is_hex(s: str) -> bool:
    """True if ``s`` is a non-empty string of hex digits (no ``0x`` prefix)."""
    if not s:
        return False
    return _HEX_RE.fullmatch(s) is not None


def as_float(v: Any) -> float | None:
    """Coerce ``v`` to float, returning None on failure or empty input."""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
