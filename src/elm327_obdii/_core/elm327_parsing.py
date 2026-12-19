"""ELM327 raw-response parsing and small coercion helpers.

Parses raw ELM327 text responses (with ``AT H1`` headers on, and either
``AT S1`` spaces on or ``AT S0`` spaces off) into labeled CAN frames and
clean data payloads (CAN header, ISO 15765-2 PCI bytes, mode echo, and
PID echo stripped) for :mod:`elm327_obdii._core.fmt_evaluator`.
"""

import logging
import math
import re
from typing import Any

_LOGGER = logging.getLogger(__name__)

_OBD_ERROR_TOKENS = (
    "DATA",
    "ERROR",
    "STOPPED",
    "UNABLE",
    "BUS",
    "SEARCHING",
    "BUFFER FULL",
    "ACT ALERT",
    "LP ALERT",
    "LV RESET",
)

_HEX_RE = re.compile(r"^[0-9A-Fa-f]+$")
_PROTOCOL_RE = re.compile(r"^A?([0-9A-F])$", re.IGNORECASE)

# Prefer a voltage reading explicitly followed by 'V' (e.g. "14.2V",
# "12.80 V"), avoiding version strings like "ELM327 v1.5". Negative
# lookarounds prevent matching longer numbers like "123.45".
_VOLTAGE_WITH_UNIT_RE = re.compile(r"(?<![\dvV])(\d{1,2}\.\d{1,3})\s*[vV]\b")
_VOLTAGE_PLAIN_RE = re.compile(r"(?<![\dvV])(\d{1,2}\.\d{1,3})(?!\d)")


def _extract_labeled_frames(
    raw_response: bytes,
    *,
    echo_commands: set[str] | None = None,
) -> list[tuple[str, list[int]]]:
    """Parse an ELM327 raw text response into ``(can_header, byte_list)`` frames."""
    frames: list[tuple[str, list[int]]] = []
    try:
        raw_str = raw_response.decode("utf-8", errors="ignore")
        lines = [
            cleaned
            for line in raw_str.splitlines()
            if (cleaned := line.replace(">", "").strip())
        ]
        for line in lines:
            upper_line = line.upper()
            if (
                upper_line in ("OK", "?")
                or upper_line.startswith(("AT", "ELM"))
                or any(token in upper_line for token in _OBD_ERROR_TOKENS)
            ):
                continue

            if echo_commands:
                compact = "".join(upper_line.split())
                if compact in echo_commands:
                    continue

            parts = line.split()

            # Fallback for AT S0 (spaces off) returning contiguous hex strings.
            # A single token longer than 3 chars is a contiguous hex frame -
            # we need to split off the CAN header (3 or 8 chars) and then
            # chunk the rest into byte pairs.
            #
            # Header-length heuristic: 11-bit CAN headers are 3 hex chars
            # (0x000..0x7FF, first digit 0-7), so an 11-bit frame line has odd
            # length (3+2k). 29-bit headers are 8 hex chars (0x00000000..
            # 0x1FFFFFFF, first digit 0 or 1), so the line has even length
            # (8+2k). Non-hex lines (echoed AT commands such as "ATSH18DA01F1")
            # are not frames.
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
                elif token[0] in "01234567":
                    header_len = 3
                else:
                    continue
                if len(token) > header_len:
                    payload = token[header_len:]
                    if len(payload) % 2 or len(payload) < 4:
                        # Valid CAN frames carry whole bytes (3+2k for 11-bit,
                        # 8+2k for 29-bit) and at least 2 bytes (PCI + data).
                        # Odd payload lengths or 1-byte lines indicate echoed
                        # OBD-II commands (e.g. "22E003" or "010C1"); skip.
                        _LOGGER.debug(
                            "Invalid spaces-off payload length, skipping: %r",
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
                header = parts[0].upper()
                if not _HEX_RE.fullmatch(header) or len(header) not in (2, 3, 8):
                    _LOGGER.debug("Non-hex or invalid frame header, skipping: %r", line)
                    continue
                frame: list[int] = []
                for part in parts[1:]:
                    if len(part) != 2 or not _HEX_RE.fullmatch(part):
                        _LOGGER.debug("Non-byte token in frame, skipping: %r", part)
                        continue
                    frame.append(int(part, 16))
                if frame:
                    frames.append((header, frame))

    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Could not extract frames: %s", err)
    return frames


def _expected_pid_bytes(mode_int: int, query: str | None) -> list[int]:
    """Parse expected PID echo bytes from a hex query string."""
    if not query:
        return []
    query_clean = query.strip()
    if mode_int in (0x03, 0x04, 0x07, 0x0A):
        return []
    if mode_int == 0x22:
        expected_chars = 4
    elif mode_int == 0x02:
        expected_chars = 4 if len(query_clean) >= 4 else 2
    else:
        expected_chars = 2
    if len(query_clean) < expected_chars:
        return []
    pid_hex = query_clean[:expected_chars]
    if not _HEX_RE.fullmatch(pid_hex):
        return []
    return list(bytes.fromhex(pid_hex))


def _matches_response_start(
    frame: list[int],
    expected_echo: int,
    expected_pid: list[int],
    *,
    require_pid: bool,
    allow_negative: bool,
) -> bool:
    """Return True if ``frame`` starts a response matching the mode (and optional PID)."""
    # ISO 15765-2 First Frame: PCI 0x10..0x1F, length low byte at [1], mode echo at [2]
    if len(frame) >= 3 and 0x10 <= frame[0] <= 0x1F and frame[2] == expected_echo:
        if require_pid and expected_pid:
            return frame[3 : 3 + len(expected_pid)] == expected_pid
        return True
    # Single Frame: PCI 0x01..0x0F, mode echo (or 0x7F negative response) at [1]
    if len(frame) >= 2 and 1 <= frame[0] <= 0x0F:
        if frame[1] == expected_echo:
            if require_pid and expected_pid:
                return frame[2 : 2 + len(expected_pid)] == expected_pid
            return True
        if allow_negative and frame[1] == 0x7F:
            return True
    return False


def _build_echo_commands(mode_norm: str, query: str | None) -> set[str]:
    """Build compact uppercase command strings that might appear as ATE1 echoes."""
    if not query:
        return set()
    q_compact = "".join(query.strip().upper().split())
    if not q_compact:
        return set()
    return {f"{mode_norm}{q_compact}"}


def _find_start_frame_index(
    labeled: list[tuple[str, list[int]]],
    expected_echo: int,
    expected_pid: list[int],
) -> tuple[int | None, bool]:
    """Find the starting response frame index.

    Returns ``(start_idx, rejected)``. When ``expected_pid`` is specified
    and no frame matches both ``expected_echo`` and ``expected_pid``,
    ``rejected`` is True so callers return ``[]`` rather than falling back
    to orphan consecutive frames, wrong-mode replies, or stale PIDs.
    """
    if expected_pid:
        for idx, (_, fr) in enumerate(labeled):
            if _matches_response_start(
                fr,
                expected_echo,
                expected_pid,
                require_pid=True,
                allow_negative=False,
            ):
                return idx, False
        return None, True

    # Prefer any positive response before accepting a 0x7F negative frame
    # (so UDS NRC 0x78 Response Pending followed by a positive reply works).
    for idx, (_, fr) in enumerate(labeled):
        if _matches_response_start(
            fr,
            expected_echo,
            expected_pid,
            require_pid=False,
            allow_negative=False,
        ):
            return idx, False
    for idx, (_, fr) in enumerate(labeled):
        if _matches_response_start(
            fr,
            expected_echo,
            expected_pid,
            require_pid=False,
            allow_negative=True,
        ):
            return idx, False
    return None, False


def _reassemble_multiframe(
    labeled: list[tuple[str, list[int]]],
    expected_echo: int,
    expected_pid: list[int],
) -> list[int] | None:
    """Reassemble an ISO 15765-2 multi-frame transfer starting at ``labeled[0]``.

    Returns ``[total_len, *reassembled]`` on success, ``[]`` if the transfer
    was damaged/incomplete, or ``None`` if ``labeled[0]`` is not a First Frame.
    """
    ff_hdr, first = labeled[0]
    if not (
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
        return None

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
            if valid_sequence and total_len > 0 and len(reassembled) >= total_len:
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
    return [total_len, *reassembled[:total_len]]


def _strip_mode_and_pid_echo(
    dirty: list[int], mode_int: int, expected_echo: int
) -> list[int]:
    """Strip PCI, mode echo, and mode-specific PID echo bytes from ``dirty``."""
    if len(dirty) >= 2 and dirty[1] == expected_echo:
        if mode_int in (0x01, 0x09, 0x21, 0x1A):
            return dirty[3:] if len(dirty) > 3 else []
        if mode_int in (0x02, 0x22):
            return dirty[4:] if len(dirty) > 4 else []
        if mode_int in (0x03, 0x04, 0x07, 0x0A):
            return dirty[2:] if len(dirty) > 2 else []
        return dirty[3:] if len(dirty) > 3 else []

    if len(dirty) >= 2 and dirty[1] == 0x7F:
        nrc = dirty[3] if len(dirty) > 3 else 0
        _LOGGER.debug("Negative response (NRC=0x%02X), skipping", nrc)
        return []

    return dirty[1:] if len(dirty) > 1 else []


def extract_clean_payload(
    raw_response: bytes,
    mode: str,
    *,
    query: str | None = None,
    can_filter: str | None = None,
) -> list[int]:
    """Parse an ELM327 raw response into the clean payload (data bytes only).

    Strips the CAN header, PCI byte (including ISO 15765-2 First Frame
    and Consecutive Frame PCI bytes for multi-frame responses), trailing
    single-frame CAN padding bytes, mode echo, and PID echo — leaving
    only the data bytes that ``fmt.bix`` offsets are measured against.

    For a Mode 01 response ``7E8 04 41 0C 1A F8``:
        clean payload = ``[0x1A, 0xF8]``  (2 data bytes after PCI + 41 + 0C)

    For a Mode 22 response ``7ED 05 62 1E 3B 05 31``:
        clean payload = ``[0x05, 0x31]``  (2 data bytes after PCI + 62 + 1E3B)

    The PID echo length depends on the mode:
        Mode 01, 09, 21, 1A: 1-byte PID echo -> strip 3 bytes (PCI + mode + PID)
        Mode 02:             1-byte PID + 1-byte frame# -> strip 4 bytes
        Mode 22:             2-byte DID echo -> strip 4 bytes
        Mode 03, 04, 07, 0A: no PID echo -> strip 2 bytes
        Other:               strip 3 bytes (conservative default)

    Skips leading echoed commands, orphan consecutive frames (``0x20..0x2F``)
    left over from an earlier transfer, UDS NRC ``0x78`` Response Pending
    frames preceding a positive reply, and interleaved frames from other
    ECUs. When ``query`` is provided, requires a frame whose PID echo
    matches the requested PID (rejecting stale replies for other PIDs).
    When ``can_filter`` is provided, restricts parsing strictly to that
    CAN receive header and returns ``[]`` if no frames match.

    Returns an empty list on UDS negative responses (service ``0x7F``).
    Falls back to the frame bytes minus PCI when ``query`` is omitted
    and no mode echo matches.
    """
    mode_norm = mode.strip().upper()
    if not is_hex(mode_norm):
        return []
    mode_int = int(mode_norm, 16)

    echo_commands = _build_echo_commands(mode_norm, query)
    labeled = _extract_labeled_frames(raw_response, echo_commands=echo_commands)
    if not labeled:
        return []

    if can_filter:
        filter_upper = can_filter.strip().upper()
        labeled = [(hdr, fr) for hdr, fr in labeled if hdr == filter_upper]
        if not labeled:
            return []

    expected_echo = 0x40 + mode_int
    expected_pid = _expected_pid_bytes(mode_int, query)

    start_idx, rejected = _find_start_frame_index(labeled, expected_echo, expected_pid)
    if rejected:
        return []
    if start_idx is not None:
        labeled = labeled[start_idx:]

    multiframe = _reassemble_multiframe(labeled, expected_echo, expected_pid)
    if multiframe is not None:
        if not multiframe:
            return []
        dirty = multiframe
    else:
        _, first = labeled[0]
        if (
            start_idx is not None
            and len(first) >= 2
            and 1 <= first[0] <= 0x0F
            and first[1] in (expected_echo, 0x7F)
        ):
            # Single Frame: trim trailing CAN padding bytes beyond PCI length.
            dirty = list(first[: 1 + first[0]])
        else:
            dirty = [b for _, frame in labeled for b in frame]

    return _strip_mode_and_pid_echo(dirty, mode_int, expected_echo)


def extract_voltage(raw_response: bytes) -> float | None:
    """Parse a voltage float from an ``AT RV`` raw response.

    Prefers readings suffixed with ``V`` (e.g. ``14.2V``) and skips
    ``ELM...`` version banners so ``ELM327 v1.5`` is never misread as
    ``1.5 V``.
    """
    raw_text = raw_response.decode("utf-8", errors="ignore")
    match = _VOLTAGE_WITH_UNIT_RE.search(raw_text)
    if match:
        try:
            return float(match.group(1))
        except ValueError:
            return None

    for line in raw_text.splitlines():
        cleaned = line.replace(">", "").strip()
        upper = cleaned.upper()
        if not cleaned or upper.startswith(("AT", "ELM")):
            continue
        match = _VOLTAGE_PLAIN_RE.search(cleaned)
        if match:
            try:
                return float(match.group(1))
            except ValueError:
                return None
    return None


def extract_protocol_number(raw_response: bytes) -> str | None:
    r"""Parse the protocol number from an ``ATDPN`` raw response.

    ``ATDPN`` returns a single hex digit ``0``-``C`` when manually set
    (e.g. ``b"6\r\r>"``) or ``A`` + hex digit when automatic protocol
    detection is active (e.g. ``b"A6\r\r>"`` for 11-bit CAN, ``b"A7\r\r>"``
    for 29-bit CAN). Returns the protocol digit (``"6"``, ``"7"``, ``"A"``,
    etc.) without the auto-detection ``A`` prefix.

    Echo-safe: if the adapter still has command echo on (``ATE1``), the
    echoed ``ATDPN`` line is stripped before parsing.
    """
    text = raw_response.decode("utf-8", errors="ignore")
    for line in text.splitlines():
        cleaned = line.replace(">", "").strip()
        if not cleaned or cleaned.upper().startswith("AT"):
            continue
        compact = "".join(ch for ch in cleaned if ch.isalnum())
        match = _PROTOCOL_RE.fullmatch(compact)
        if match:
            return match.group(1).upper()
    return None


def is_hex(s: str) -> bool:
    """True if ``s`` is a non-empty string of hex digits (no ``0x`` prefix)."""
    if not s:
        return False
    return _HEX_RE.fullmatch(s) is not None


def as_float(v: Any) -> float | None:
    """Coerce ``v`` to a finite float, returning None on failure, bool, or empty input."""
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        result = float(v)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None
