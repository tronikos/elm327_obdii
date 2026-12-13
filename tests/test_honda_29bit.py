"""Regression coverage for long Honda replies and OBDb 29-bit addressing."""

from types import SimpleNamespace

import pytest

from elm327_obdii._core.can_context import context_for_custom_pid
from elm327_obdii._core.elm327_parsing import extract_clean_payload
from elm327_obdii._core.fmt_evaluator import make_fmt_evaluator
from elm327_obdii._core.query_items import CustomQueryItem
from elm327_obdii.profiles.obdb import import_obdb_profile


def _frames() -> tuple[list[str], list[int]]:
    data = [0] * 243
    data[50] = 81
    message = [0x62, 0x20, 0x2A, *data]
    frames = [[0x10, len(message), *message[:6]]]
    for number, offset in enumerate(range(6, len(message), 7), 1):
        frame = [0x20 | (number & 15), *message[offset : offset + 7]]
        frames.append(frame + [0x55] * (8 - len(frame)))
    return [
        "18 DA F1 01 " + " ".join(f"{b:02X}" for b in frame) for frame in frames
    ], data


def _raw(lines: list[str]) -> bytes:
    return ("\r".join(lines) + "\r\r>").encode()


def _profile(receive: str = "18DAF101", **options: str):
    return import_obdb_profile(
        repo_default={
            "commands": [
                {
                    "hdr": "DA01",
                    "rax": receive,
                    "fcm1": True,
                    "proto": "15765-4-29bit",
                    **options,
                    "cmd": {"22": "202A"},
                    "signals": [
                        {
                            "id": "HONDA_ENP2_SOC",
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
            ]
        },
        make="Honda",
        model="eNP2",
    )


def test_complete_243_byte_split_header_reply() -> None:
    """A complete reply survives both ISO-TP sequence wraps and split headers."""
    frames, data = _frames()
    raw = _raw(frames)
    assert extract_clean_payload(raw, "22", query="202A", can_filter="18DAF101") == data
    pid = _profile().custom_pids[0]
    item = CustomQueryItem(
        pid, None, make_fmt_evaluator(pid.fmt), context_for_custom_pid(pid)
    )
    assert item.execute(SimpleNamespace(query=lambda _: SimpleNamespace(raw=raw))) == 81


@pytest.mark.parametrize("damage", ["missing", "duplicate", "reordered", "truncated"])
def test_damaged_long_reply_is_rejected(damage: str) -> None:
    """Lost, duplicate, reordered and missing final frames must not yield a SOC."""
    frames, _ = _frames()
    if damage == "missing":
        del frames[3]
    elif damage == "duplicate":
        frames.insert(3, frames[2])
    elif damage == "reordered":
        frames[2], frames[3] = frames[3], frames[2]
    else:
        frames.pop()
    assert (
        extract_clean_payload(_raw(frames), "22", query="202A", can_filter="18DAF101")
        == []
    )


@pytest.mark.parametrize("receive", ["01", "DAF101", "18DAF101"])
def test_obdb_compact_honda_addresses(receive: str) -> None:
    """Compact transmit and receive forms become complete ELM327 addresses."""
    pid = _profile(receive).custom_pids[0]
    assert pid.can_header == "18DA01F1"
    assert pid.can_filter == "18DAF101"
    assert pid.init_extra == (
        "ATSP7;ATCAF1;ATCFC1;ATSH18DA01F1;ATCRA18DAF101;"
        "ATFCSH18DA01F1;ATFCSD300000;ATFCSM1"
    )


def test_obdb_priority_and_tester() -> None:
    """OBDb priority/tester overrides are reflected in both directions."""
    pid = _profile("01", pri="19", tst="F2").custom_pids[0]
    assert pid.can_header == "19DA01F2"
    assert pid.can_filter == "19DAF201"
