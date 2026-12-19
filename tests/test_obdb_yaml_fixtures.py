r"""Tests using OBDb's real per-vehicle YAML test cases as fixtures.

These are the strongest regression tests available — real captured ECU
responses with known-good decoded values, authored by the OBDb
community. The e-Golf fixtures are bundled offline (no network needed).

Each YAML file has this shape::

    command_id: 7E5.7ED.22028C   # hdr.rax.cmd
    test_cases:
    - expected_values:
        EGOLF_HVBAT_SOC: 33.33333
      response: 7ED0462028C55     # contiguous hex (no spaces, no \\r>)
    - expected_values:
        EGOLF_HVBAT_SOC: 94.11765
      response: 7ED0462028CF0

The test loads the vehicle's ``default.json`` directly via
:func:`import_obdb_profile`, then for each YAML test case:
  1. Parses the raw ELM327 response (including multi-frame ISO-TP) via
     :func:`extract_clean_payload`.
  2. Looks up the signal's ``fmt`` by signal ID.
  3. Evaluates the fmt against the clean payload.
  4. Asserts the result matches the expected value.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from elm327_obdii._core.elm327_parsing import extract_clean_payload
from elm327_obdii._core.fmt_evaluator import evaluate_fmt
from elm327_obdii.profiles.obdb import import_obdb_profile

_FIXTURES_DIR = Path(__file__).parent / "fixtures" / "obdb_egolf"


def _load_yaml_simple(path: Path) -> dict[str, Any]:
    """Load an OBDb test-case YAML file."""
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def _parse_command_id(command_id: str) -> tuple[str, str, str, str]:
    """Parse a command_id like ``7E5.7ED.22028C`` or ``7E0.0104``.

    Returns ``(hdr, rax, mode, query)``. Suffixes like ``|fc=1`` are
    stripped. Mode 01 PIDs use 2-part IDs (``hdr.cmd``); Mode 22 uses
    3-part IDs (``hdr.rax.cmd``).
    """
    base = command_id.split("|", maxsplit=1)[0]
    parts = base.split(".")
    if len(parts) == 2:
        hdr, cmd = parts[0], parts[1]
        rax = ""
    elif len(parts) >= 3:
        hdr, rax, cmd = parts[0], parts[1], parts[2]
    else:
        return ("", "", "", "")
    return (hdr, rax, cmd[:2], cmd[2:])


@pytest.fixture(scope="module")
def egolf_profile():
    """Load the e-Golf default.json directly via import_obdb_profile."""
    default_json = json.loads(
        (_FIXTURES_DIR / "default.json").read_text(encoding="utf-8")
    )
    return import_obdb_profile(
        repo_default=default_json,
        make="Volkswagen",
        model="e-Golf",
    )


@pytest.fixture(scope="module")
def egolf_pid_by_id(egolf_profile):
    """Build a lookup of custom PIDs by signal ID."""
    return {p.id: p for p in egolf_profile.custom_pids}


class TestEgolfYamlTestCases:
    """Run the e-Golf YAML test cases through extract_clean_payload + evaluate_fmt."""

    @pytest.mark.parametrize(
        "yaml_filename",
        sorted(f.name for f in _FIXTURES_DIR.glob("*.yaml")),
    )
    def test_yaml_test_case(self, egolf_pid_by_id, yaml_filename):
        """Each YAML test case must evaluate to its expected value.

        Mode 01 test cases (7E0.01XX) are skipped — they test standard
        SAE J1979 PIDs handled by py-obdii, not our custom fmt evaluator.
        """
        yaml_data = _load_yaml_simple(_FIXTURES_DIR / yaml_filename)
        command_id = yaml_data.get("command_id", "")
        _hdr, rax, mode, query = _parse_command_id(command_id)

        if mode == "01":
            pytest.skip("Mode 01 standard PID — handled by py-obdii, not fmt evaluator")

        test_cases = yaml_data.get("test_cases", [])
        if not test_cases:
            pytest.skip(f"No test cases in {yaml_filename}")

        failures = []
        for tc in test_cases:
            expected_values = tc.get("expected_values", {})
            response_hex = tc.get("response", "")
            if not response_hex or not expected_values:
                continue

            raw_response = response_hex.encode() + b"\r>"
            clean_payload = extract_clean_payload(
                raw_response,
                mode,
                query=query or None,
                can_filter=rax or None,
            )

            for signal_id, expected in expected_values.items():
                pid = egolf_pid_by_id.get(signal_id)
                if pid is None:
                    failures.append(f"{signal_id}: not found in imported profile")
                    continue

                result = evaluate_fmt(clean_payload, pid.fmt)
                if expected is None:
                    if result is not None:
                        failures.append(
                            f"{signal_id}: got {result}, expected None "
                            f"(clean={clean_payload}, fmt={pid.fmt})"
                        )
                elif result is None:
                    failures.append(
                        f"{signal_id}: evaluator returned None "
                        f"(clean={clean_payload}, fmt={pid.fmt})"
                    )
                elif isinstance(result, str):
                    if result != str(expected):
                        failures.append(
                            f"{signal_id}: got {result!r}, expected {expected!r}"
                        )
                else:
                    try:
                        expected_num = float(expected)
                    except (TypeError, ValueError):
                        failures.append(
                            f"{signal_id}: numeric result {result} vs non-numeric {expected!r}"
                        )
                        continue
                    if abs(result - expected_num) > 0.01:
                        failures.append(
                            f"{signal_id}: got {result}, expected {expected} "
                            f"(clean={clean_payload}, fmt={pid.fmt})"
                        )

        if failures:
            pytest.fail(
                f"{yaml_filename} had {len(failures)} failure(s):\n  "
                + "\n  ".join(failures)
            )


class TestEgolfSpecificSignals:
    """Spot-check specific e-Golf signals, decoded values, and HA metadata."""

    def test_hvbat_soc(self, egolf_pid_by_id):
        """EGOLF_HVBAT_SOC: 0x55 → 33.33%."""
        pid = egolf_pid_by_id["EGOLF_HVBAT_SOC"]
        assert pid.device_class == "battery"
        assert pid.state_class == "measurement"
        clean = extract_clean_payload(b"7ED0462028C55\r>", "22")
        result = evaluate_fmt(clean, pid.fmt)
        assert pytest.approx(result, abs=0.01) == 33.33333

    def test_hvbat_volts(self, egolf_pid_by_id):
        """EGOLF_HVBAT_VOLTS: 0x0531 → 332.25V."""
        pid = egolf_pid_by_id["EGOLF_HVBAT_VOLTS"]
        assert pid.device_class == "voltage"
        clean = extract_clean_payload(b"7ED05621E3B0531\r>", "22")
        result = evaluate_fmt(clean, pid.fmt)
        assert pytest.approx(result, abs=0.01) == 332.25

    def test_hvbat_current(self, egolf_pid_by_id):
        """EGOLF_HVBAT_CURRENT: 0x07EB → -4.25A."""
        pid = egolf_pid_by_id["EGOLF_HVBAT_CURRENT"]
        assert pid.device_class == "current"
        clean = extract_clean_payload(b"7ED05621E3D07EB\r>", "22")
        result = evaluate_fmt(clean, pid.fmt)
        assert pytest.approx(result, abs=0.01) == -4.25

    def test_hvbat_capacity_and_cumulative_energy_metadata(self, egolf_pid_by_id):
        """EGOLF_HVBAT_CAP uses full 11-bit flow control and energy_storage metadata."""
        cap = egolf_pid_by_id["EGOLF_HVBAT_CAP"]
        assert cap.init_extra == "ATFCSH710;ATFCSD300000;ATFCSM1"
        assert cap.device_class == "energy_storage"
        assert cap.state_class == "measurement"
        clean = extract_clean_payload(b"77A07622AB2011E0400\r>", "22")
        result = evaluate_fmt(clean, cap.fmt)
        assert pytest.approx(result, abs=0.01) == 14.30024

        tot_kwh = egolf_pid_by_id["EGOLF_HVBAT_TOT_KWH_CHRG"]
        assert tot_kwh.device_class == "energy"
        assert tot_kwh.state_class == "total_increasing"

    def test_odometer(self, egolf_pid_by_id):
        """EGOLF_ODO: 24-bit value from PID 2203."""
        pid = egolf_pid_by_id["EGOLF_ODO"]
        assert pid.device_class == "distance"
        assert pid.state_class == "total_increasing"
        yaml_data = _load_yaml_simple(_FIXTURES_DIR / "714.77E.222203.yaml")
        tc = yaml_data["test_cases"][0]
        clean = extract_clean_payload(tc["response"].encode() + b"\r>", "22")
        result = evaluate_fmt(clean, pid.fmt)
        expected = tc["expected_values"]["EGOLF_ODO"]
        assert pytest.approx(result, abs=1) == expected
