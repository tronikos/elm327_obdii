"""Tests for :mod:`elm327_obdii._core.query_items` and :mod:`elm327_obdii._core.can_context`.

Covers CAN-context normalization/validation, default-first and protocol-grouped
ordering, and StandardQueryItem/CustomQueryItem execution paths.
"""

from dataclasses import FrozenInstanceError
from unittest.mock import MagicMock

from bleak.exc import BleakError
from obdii.errors import BufferFullError, MissingDataError
import pytest

from elm327_obdii._core.can_context import CanContext, context_for_custom_pid
from elm327_obdii._core.fmt_evaluator import make_fmt_evaluator
from elm327_obdii._core.query_items import (
    CustomQueryItem,
    StandardQueryItem,
    build_query_plan,
)
from elm327_obdii._core.schema import CustomPid

_FMT = {"bix": 0, "len": 8}


def _make_pid(
    pid_id: str = "test", name: str = "Test", header: str | None = None
) -> CustomPid:
    """Build a minimal CustomPid with a valid fmt."""
    return CustomPid(
        id=pid_id,
        name=name,
        mode="22",
        query="FFFF",
        fmt=dict(_FMT),
        can_header=header,
    )


class TestCanContext:
    """CanContext normalization, validation, equality, and immutability."""

    def test_default_context_is_all_none(self) -> None:
        """A default CanContext has all fields set to None."""
        ctx = CanContext()
        assert ctx.header is None
        assert ctx.filter is None
        assert ctx.extra_init is None

    def test_normalizes_whitespace_case_and_empty_strings(self) -> None:
        """Whitespace/lowercase hex is normalized; empty strings become None."""
        ctx = CanContext(header=" 7e5 ", filter=" 7ed ", extra_init="  ATST64  ")
        assert ctx.header == "7E5"
        assert ctx.filter == "7ED"
        assert ctx.extra_init == "ATST64"

        empty = CanContext(header="", filter="   ", extra_init=" ")
        assert empty == CanContext()

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"header": "7E5\r04"},
            {"header": "ZZZ"},
            {"filter": "7ED\n04"},
            {"filter": "NOTHEX"},
            {"extra_init": "ATST64\r04"},
            {"extra_init": "ATST64\nATZ"},
        ],
    )
    def test_rejects_invalid_hex_and_crlf_injection(self, kwargs: dict) -> None:
        """Non-hex addressing fields and CR/LF sequences raise ValueError."""
        with pytest.raises(ValueError, match="CanContext"):
            CanContext(**kwargs)

    def test_equal_contexts_are_equal(self) -> None:
        """Two CanContexts with equivalent fields compare equal."""
        a = CanContext(header="7e5", filter="7ed")
        b = CanContext(header="7E5", filter="7ED")
        assert a == b
        assert hash(a) == hash(b)

    def test_different_contexts_not_equal(self) -> None:
        """CanContexts with differing headers compare unequal."""
        assert CanContext(header="7E5") != CanContext(header="7E6")

    def test_frozen(self) -> None:
        """CanContext is frozen: assigning a field raises FrozenInstanceError."""
        ctx = CanContext()
        with pytest.raises((FrozenInstanceError, AttributeError)):
            ctx.header = "7E5"  # type: ignore[misc]

    def test_context_for_custom_pid(self) -> None:
        """context_for_custom_pid maps the PID's header/filter/init_extra."""
        pid = CustomPid(
            id="test",
            name="Test",
            mode="22",
            query="FFFF",
            fmt=dict(_FMT),
            can_header="7e5",
            can_filter="7ed",
            init_extra="ATST64",
        )
        ctx = context_for_custom_pid(pid)
        assert ctx == CanContext(header="7E5", filter="7ED", extra_init="ATST64")

    def test_context_for_custom_pid_defaults(self) -> None:
        """A PID without header/filter/init_extra yields the default context."""
        assert context_for_custom_pid(_make_pid()) == CanContext()


class TestBuildQueryPlan:
    """The query-plan builder groups items by context, default first."""

    def test_default_context_first(self) -> None:
        """The default-context group is emitted before custom-context groups."""
        default_item = StandardQueryItem(
            command_name="ENGINE_SPEED", command=MagicMock()
        )
        custom_item = CustomQueryItem(
            pid=_make_pid(header="7E5"),
            command=MagicMock(),
            evaluator=make_fmt_evaluator(_FMT),
            context=CanContext(header="7E5"),
        )
        plan = build_query_plan([custom_item, default_item])
        assert plan[0][0] == CanContext()
        assert plan[1][0] == CanContext(header="7E5")

    def test_items_grouped_by_context(self) -> None:
        """Items sharing a context are grouped into a single plan entry."""
        ctx_a = CanContext(header="7E5")
        ctx_b = CanContext(header="7E6")
        items = [
            CustomQueryItem(
                pid=_make_pid("1", "A"),
                command=MagicMock(),
                evaluator=make_fmt_evaluator(_FMT),
                context=ctx_a,
            ),
            CustomQueryItem(
                pid=_make_pid("2", "B"),
                command=MagicMock(),
                evaluator=make_fmt_evaluator(_FMT),
                context=ctx_a,
            ),
            CustomQueryItem(
                pid=_make_pid("3", "C"),
                command=MagicMock(),
                evaluator=make_fmt_evaluator(_FMT),
                context=ctx_b,
            ),
        ]
        plan = build_query_plan(items)
        assert len(plan) == 2
        assert sorted(len(group_items) for _, group_items in plan) == [1, 2]

    def test_empty_plan(self) -> None:
        """An empty items list produces an empty plan."""
        assert build_query_plan([]) == []

    def test_only_default_context(self) -> None:
        """Standard-only items collapse into a single default-context group."""
        items = [
            StandardQueryItem(command_name="ENGINE_SPEED", command=MagicMock()),
            StandardQueryItem(command_name="VEHICLE_SPEED", command=MagicMock()),
        ]
        plan = build_query_plan(items)
        assert len(plan) == 1
        assert plan[0][0] == CanContext()
        assert len(plan[0][1]) == 2

    def test_custom_contexts_sorted_by_protocol_then_header(self) -> None:
        """Same-protocol groups stay adjacent; headers sort deterministically."""
        items = [
            CustomQueryItem(
                pid=_make_pid("29a", "29a"),
                command=MagicMock(),
                evaluator=make_fmt_evaluator(_FMT),
                context=CanContext(header="18DA01F1", extra_init="ATSP7"),
            ),
            CustomQueryItem(
                pid=_make_pid("11b", "11b"),
                command=MagicMock(),
                evaluator=make_fmt_evaluator(_FMT),
                context=CanContext(header="7E7"),
            ),
            CustomQueryItem(
                pid=_make_pid("11a", "11a"),
                command=MagicMock(),
                evaluator=make_fmt_evaluator(_FMT),
                context=CanContext(header="7E5"),
            ),
            CustomQueryItem(
                pid=_make_pid("29b", "29b"),
                command=MagicMock(),
                evaluator=make_fmt_evaluator(_FMT),
                context=CanContext(header="14DA28F1", extra_init="ATSP7"),
            ),
        ]
        plan = build_query_plan(items)
        assert [ctx.header for ctx, _ in plan] == [
            "7E5",
            "7E7",
            "14DA28F1",
            "18DA01F1",
        ]


class TestStandardQueryItemExecute:
    """StandardQueryItem.execute delegates to obdii's connection.query."""

    def test_returns_value_on_success(self) -> None:
        """A successful query returns the response's value."""
        cmd = MagicMock()
        cmd.name = "ENGINE_SPEED"
        conn = MagicMock()
        conn.query.return_value = MagicMock(value=1500.0, raw=b"7E8 04 41 0C 1A F8\r>")
        item = StandardQueryItem(command_name="ENGINE_SPEED", command=cmd)
        assert item.execute(conn) == 1500.0

    def test_returns_none_on_no_response(self) -> None:
        """A None response from the connection yields None."""
        conn = MagicMock()
        conn.query.return_value = None
        item = StandardQueryItem(command_name="ENGINE_SPEED", command=MagicMock())
        assert item.execute(conn) is None

    def test_returns_none_on_buffer_full_or_response_error(self) -> None:
        """BUFFER FULL and ResponseBaseError yield None; transport errors propagate."""
        conn = MagicMock()
        conn.query.return_value = MagicMock(value=1500.0, raw=b"BUFFER FULL\r>")
        item = StandardQueryItem(command_name="ENGINE_SPEED", command=MagicMock())
        assert item.execute(conn) is None

        conn.query.side_effect = MissingDataError(b"NO DATA\r>")
        assert item.execute(conn) is None

        conn.query.side_effect = BleakError("link lost")
        with pytest.raises(BleakError):
            item.execute(conn)

    def test_key_is_command_name(self) -> None:
        """The item's key is the command_name."""
        item = StandardQueryItem(command_name="ENGINE_SPEED", command=MagicMock())
        assert item.key == "ENGINE_SPEED"


class TestCustomQueryItemExecute:
    """CustomQueryItem.execute extracts the clean payload and evaluates fmt."""

    def test_returns_evaluated_value(self) -> None:
        """A Mode 22 response is parsed and the fmt is evaluated."""
        conn = MagicMock()
        conn.query.return_value = MagicMock(raw=b"7ED 05 62 02 8C 1F A0\r>")
        pid = CustomPid(
            id="t", name="SOC", mode="22", query="028C", fmt={"bix": 0, "len": 8}
        )
        item = CustomQueryItem(
            pid=pid,
            command=MagicMock(),
            evaluator=make_fmt_evaluator({"bix": 0, "len": 8}),
            context=CanContext(header="7ED"),
        )
        assert item.execute(conn) == 31.0

    def test_returns_none_on_no_response_or_empty_or_obd_error(self) -> None:
        """None, empty raw, BUFFER FULL, and ResponseBaseError yield None."""
        pid = _make_pid()
        item = CustomQueryItem(
            pid=pid,
            command=MagicMock(),
            evaluator=make_fmt_evaluator(_FMT),
            context=CanContext(),
        )
        conn = MagicMock()
        conn.query.return_value = None
        assert item.execute(conn) is None

        conn.query.return_value = MagicMock(raw=b"")
        assert item.execute(conn) is None

        conn.query.return_value = MagicMock(raw=b"BUFFER FULL\r>")
        assert item.execute(conn) is None

        conn.query.side_effect = BufferFullError(b"BUFFER FULL\r>")
        assert item.execute(conn) is None

    def test_transport_error_propagates(self) -> None:
        """Transport errors propagate out of execute()."""
        pid = _make_pid()
        item = CustomQueryItem(
            pid=pid,
            command=MagicMock(),
            evaluator=make_fmt_evaluator(_FMT),
            context=CanContext(),
        )
        conn = MagicMock()
        conn.query.side_effect = TimeoutError("BLE timeout")
        with pytest.raises(TimeoutError):
            item.execute(conn)

    def test_key_is_pid_id(self) -> None:
        """The item's key is the PID's unique id, not its display name."""
        pid = _make_pid("t", "SOC BMS")
        item = CustomQueryItem(
            pid=pid,
            command=MagicMock(),
            evaluator=make_fmt_evaluator(_FMT),
            context=CanContext(),
        )
        assert item.key == "t"

    def test_returns_value_when_first_payload_byte_is_0x7f(self) -> None:
        """A positive response starting with payload byte 0x7F (127) is not dropped."""
        conn = MagicMock()
        conn.query.return_value = MagicMock(raw=b"7E8 04 62 02 8C 7F\r>")
        pid = CustomPid(
            id="t", name="Test", mode="22", query="028C", fmt={"bix": 0, "len": 8}
        )
        item = CustomQueryItem(
            pid=pid,
            command=MagicMock(),
            evaluator=make_fmt_evaluator({"bix": 0, "len": 8}),
            context=CanContext(),
        )
        assert item.execute(conn) == 127.0

    def _smart_item(self) -> CustomQueryItem:
        """12 V reading from a 29-bit BECM (header 1DD01635, reply 1EC6AE80)."""
        pid = CustomPid(
            id="t",
            name="12V",
            mode="22",
            query="DD02",
            fmt={"bix": 0, "len": 8, "div": 4},
        )
        return CustomQueryItem(
            pid=pid,
            command=MagicMock(),
            evaluator=make_fmt_evaluator({"bix": 0, "len": 8, "div": 4}),
            context=CanContext(header="1DD01635", filter="1EC6AE80"),
        )

    def test_filter_matches_spaced_29bit_header(self) -> None:
        """An 8-char filter matches a header printed as 4 spaced bytes."""
        conn = MagicMock()
        conn.query.return_value = MagicMock(raw=b"1E C6 AE 80 04 62 DD 02 3A\r\r>")
        assert self._smart_item().execute(conn) == 14.5

    def test_filter_rejects_other_ecu_spaced_29bit(self) -> None:
        """A reply from another ECU is rejected."""
        conn = MagicMock()
        conn.query.return_value = MagicMock(raw=b"1E C6 AE 81 04 62 DD 02 3A\r\r>")
        assert self._smart_item().execute(conn) is None

    def test_returns_none_on_uds_negative_response(self) -> None:
        """A UDS negative response (7F 22 31) returns None."""
        conn = MagicMock()
        conn.query.return_value = MagicMock(raw=b"7E8 03 7F 22 31\r>")
        pid = CustomPid(
            id="t", name="Test", mode="22", query="028C", fmt={"bix": 0, "len": 8}
        )
        item = CustomQueryItem(
            pid=pid,
            command=MagicMock(),
            evaluator=make_fmt_evaluator({"bix": 0, "len": 8}),
            context=CanContext(),
        )
        assert item.execute(conn) is None
