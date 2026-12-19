"""Profile importer interface.

Each upstream profile format (OBDb signalsets, WiCAN JSON, or future
community formats) gets one importer module that knows the upstream
schema shape. Everything downstream works only with the
:class:`elm327_obdii.ProfileConfig` produced by the importer, never
with the raw upstream payload.
"""

from typing import Protocol, runtime_checkable

from .._core.schema import ProfileConfig


@runtime_checkable
class ProfileImporter(Protocol):
    """An importer translates an external profile format into :class:`ProfileConfig`.

    Implementations are responsible for:

      - **Reverse de-duplication**: where applicable (e.g. WiCAN), any
        parameter that maps to a standard Mode 01 PID on default CAN
        addressing is promoted to ``standard_pids`` and dropped from
        ``custom_pids``.

      - **Formula translation**: upstream formula expressions or format
        definitions are converted into the structured ``fmt`` dict
        evaluated by :mod:`elm327_obdii._core.fmt_evaluator` (clean-payload
        bit offset ``bix``, bit length ``len``, linear scaling, signedness,
        byte order, bounds, and enumerations).

      - **Header/init extraction**: upstream addressing and init strings
        are parsed into the structured ``can_header`` / ``can_filter`` /
        ``init_extra`` fields on :class:`CustomPid`, so the query scheduler
        can group on them as real values.
    """

    def can_handle(self, raw: object) -> bool:
        """Return True if this importer recognizes the input shape.

        Used by a registry/dispatcher that tries multiple importers
        against the same raw input. Cheap structural check only — do
        not validate the full payload here.
        """

    def import_profile(self, raw: object) -> ProfileConfig:
        """Translate ``raw`` into a :class:`ProfileConfig`.

        Raises :class:`ValueError` if ``raw`` is not a shape this
        importer can handle (i.e. :meth:`can_handle` returns ``False``).
        Should never raise on a single bad PID or parameter — skip it
        and continue so one malformed entry doesn't lose the whole
        profile.
        """
