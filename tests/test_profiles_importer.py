"""Tests for :mod:`elm327_obdii.profiles.importer` and importer protocol dispatch."""

from __future__ import annotations

import pytest

from elm327_obdii._core.schema import ProfileConfig
from elm327_obdii.profiles.importer import ProfileImporter
from elm327_obdii.profiles.obdb import ObdbImporter
from elm327_obdii.profiles.wican import WicanImporter


def _dispatch_import(
    raw: object, importers: tuple[ProfileImporter, ...]
) -> ProfileConfig:
    """Example runtime dispatcher exercising the ProfileImporter protocol."""
    for importer in importers:
        if importer.can_handle(raw):
            return importer.import_profile(raw)
    raise ValueError("No importer recognized payload")


class TestProfileImporterProtocol:
    """Protocol conformance and error contracts for all profile importers."""

    def test_importers_conform_to_runtime_protocol(self) -> None:
        """Both WicanImporter and ObdbImporter satisfy ProfileImporter."""
        assert isinstance(WicanImporter(), ProfileImporter)
        assert isinstance(ObdbImporter(), ProfileImporter)

    @pytest.mark.parametrize(
        ("payload", "expected_handle"),
        [
            ({"car_model": "VW: e-Golf", "pids": []}, True),
            ({"pids": []}, True),
            ({"car_model": "Empty"}, True),
            ({"car_model": "Bad", "pids": "not-a-list"}, False),
            ({"commands": []}, False),
            ({}, False),
            (["not", "a", "dict"], False),
            (None, False),
        ],
    )
    def test_wican_importer_can_handle_and_error_contract(
        self, payload: object, expected_handle: bool
    ) -> None:
        """WicanImporter.import_profile accepts handled shapes and raises ValueError otherwise."""
        importer = WicanImporter()
        assert importer.can_handle(payload) is expected_handle
        if expected_handle:
            result = importer.import_profile(payload)
            assert isinstance(result, ProfileConfig)
        else:
            with pytest.raises(ValueError, match="WiCAN"):
                importer.import_profile(payload)

    @pytest.mark.parametrize(
        ("payload", "expected_handle"),
        [
            ({"commands": []}, True),
            ([{"cmd": {"22": "028C"}, "fmt": {"len": 8}}], True),
            ({"commands": "not-a-list"}, False),
            ({"car_model": "VW", "pids": []}, False),
            ([], False),
            ([123], False),
            ([{"id": "missing_fmt"}], False),
            ("not-valid", False),
            (None, False),
        ],
    )
    def test_obdb_importer_can_handle_and_error_contract(
        self, payload: object, expected_handle: bool
    ) -> None:
        """ObdbImporter.import_profile accepts handled shapes and raises ValueError otherwise."""
        importer = ObdbImporter()
        assert importer.can_handle(payload) is expected_handle
        if expected_handle:
            result = importer.import_profile(payload)
            assert isinstance(result, ProfileConfig)
        else:
            with pytest.raises(ValueError, match="OBDb"):
                importer.import_profile(payload)

    def test_runtime_dispatch_between_importers(self) -> None:
        """A dispatcher routes WiCAN vs OBDb payloads to the right importer."""
        importers: tuple[ProfileImporter, ...] = (WicanImporter(), ObdbImporter())

        wican_raw = {
            "car_model": "Test EV",
            "pids": [
                {
                    "pid": "22028C1",
                    "parameters": [
                        {"name": "SOC", "expression": "B4/2.5", "unit": "%"}
                    ],
                }
            ],
        }
        obdb_raw = {
            "commands": [
                {
                    "hdr": "7E5",
                    "cmd": {"22": "028C"},
                    "signals": [
                        {
                            "id": "EV_SOC",
                            "name": "SOC",
                            "fmt": {"len": 8, "max": 100, "unit": "percent"},
                        }
                    ],
                }
            ]
        }

        wican_profile = _dispatch_import(wican_raw, importers)
        assert len(wican_profile.custom_pids) == 1
        assert wican_profile.custom_pids[0].source == "import:wican:Test EV"

        obdb_profile = _dispatch_import(obdb_raw, importers)
        assert len(obdb_profile.custom_pids) == 1
        assert obdb_profile.custom_pids[0].id == "EV_SOC"

        with pytest.raises(ValueError, match="No importer"):
            _dispatch_import({"unknown": True}, importers)
