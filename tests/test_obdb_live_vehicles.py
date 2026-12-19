"""Network tests that fetch OBDb per-vehicle repos live.

Run their YAML test cases through the fmt evaluator. These are end-to-end
regression tests verifying that our importer + fmt evaluator produces the
same values as the OBDb community's expected results for vehicles beyond
the bundled e-Golf fixtures.

Run with::

    pytest -m network --run-network tests/test_obdb_live_vehicles.py
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

import aiohttp
import pytest
import yaml

from elm327_obdii._core.elm327_parsing import extract_clean_payload
from elm327_obdii._core.fmt_evaluator import evaluate_fmt
from elm327_obdii.profiles.fetch import (
    _github_api_headers,
    fetch_obdb_repo_default_json,
    obdb_repo_name,
)
from elm327_obdii.profiles.obdb import import_obdb_profile

_LOGGER = logging.getLogger(__name__)

network = pytest.mark.network
run_network = pytest.mark.skipif(
    "not config.getoption('--run-network')",
    reason="needs --run-network to hit GitHub",
)

_LIVE_VEHICLES = [
    ("Toyota", "Prius"),
    ("Hyundai", "IONIQ-5"),
    ("Kia", "EV6"),
    ("Toyota", "RAV4"),
]

_REPO_TEST_CASES_URL = (
    "https://api.github.com/repos/OBDb/{repo}/contents/tests/test_cases"
)
_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15)


async def _fetch_test_case_dirs(
    session: aiohttp.ClientSession, make: str, model: str
) -> list[str]:
    """Fetch sorted year directories under tests/test_cases/."""
    repo = obdb_repo_name(make, model)
    url = _REPO_TEST_CASES_URL.format(repo=repo)
    async with session.get(
        url, headers=_github_api_headers(), timeout=_HTTP_TIMEOUT
    ) as resp:
        if resp.status != 200:
            return []
        items = await resp.json(content_type=None)
    if not isinstance(items, list):
        return []
    return sorted(
        item["name"]
        for item in items
        if isinstance(item, dict)
        and item.get("type") == "dir"
        and isinstance(item.get("name"), str)
    )


async def _fetch_yaml_test_cases(
    session: aiohttp.ClientSession, make: str, model: str, year: str
) -> dict[str, dict]:
    """Fetch all YAML test cases for a given year. Returns {filename: yaml_dict}."""
    repo = obdb_repo_name(make, model)
    url = f"https://api.github.com/repos/OBDb/{repo}/contents/tests/test_cases/{year}/commands"
    async with session.get(
        url, headers=_github_api_headers(), timeout=_HTTP_TIMEOUT
    ) as resp:
        if resp.status != 200:
            return {}
        items = await resp.json(content_type=None)
    if not isinstance(items, list):
        return {}

    yaml_items = [
        item
        for item in items
        if isinstance(item, dict)
        and isinstance(item.get("name"), str)
        and item["name"].endswith(".yaml")
        and isinstance(item.get("download_url"), str)
    ]
    semaphore = asyncio.Semaphore(10)

    async def _fetch_one(item: dict) -> tuple[str, dict | None]:
        async with (
            semaphore,
            session.get(item["download_url"], timeout=_HTTP_TIMEOUT) as yaml_resp,
        ):
            if yaml_resp.status != 200:
                return (item["name"], None)
            text = await yaml_resp.text()
            with contextlib.suppress(yaml.YAMLError):
                parsed = yaml.safe_load(text)
                if isinstance(parsed, dict):
                    return (item["name"], parsed)
            return (item["name"], None)

    fetched = await asyncio.gather(*(_fetch_one(item) for item in yaml_items))
    return {name: data for name, data in fetched if data is not None}


def _parse_command_id(command_id: str) -> tuple[str, str, str, str]:
    """Parse command_id → (hdr, rax, mode, query)."""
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


def _uses_extended_addressing(command_id: str) -> bool:
    """Return True if the OBDb command_id specifies ISO-TP extended addressing."""
    if "|" not in command_id:
        return False
    flags = command_id.split("|", maxsplit=1)[1].split(",")
    return any(flag.startswith("e=") for flag in flags)


@network
@run_network
@pytest.mark.parametrize(
    ("make", "model"),
    _LIVE_VEHICLES,
    ids=[f"{m}-{mo}" for m, mo in _LIVE_VEHICLES],
)
async def test_obdb_vehicle_yaml_test_cases(make: str, model: str) -> None:
    """Fetch a vehicle's repo + test cases and verify evaluation correctness."""
    async with aiohttp.ClientSession() as session:
        repo_default = await fetch_obdb_repo_default_json(session, make, model)
        if repo_default is None:
            pytest.skip(f"repo {obdb_repo_name(make, model)} unavailable")
        year_dirs = await _fetch_test_case_dirs(session, make, model)

        # Fetch up to 2 most recent non-empty years of test cases.
        cases_by_year: list[tuple[int | None, dict[str, dict]]] = []
        for year in reversed(year_dirs):
            cases = await _fetch_yaml_test_cases(session, make, model, year)
            if cases:
                selected_year = int(year) if year.isdigit() else None
                cases_by_year.append((selected_year, cases))
                if len(cases_by_year) >= 2:
                    break

    if not cases_by_year:
        pytest.skip(f"no test cases for {make} {model}")

    failures: list[str] = []
    checked = 0

    for selected_year, yaml_cases in cases_by_year:
        profile = import_obdb_profile(
            repo_default=repo_default,
            selected_year=selected_year,
            make=make,
            model=model,
        )
        pid_by_id = {p.id: p for p in profile.custom_pids}

        for filename, yaml_data in yaml_cases.items():
            if not isinstance(yaml_data, dict):
                continue
            command_id = yaml_data.get("command_id", "")
            if _uses_extended_addressing(command_id):
                continue
            _, rax, mode, query = _parse_command_id(command_id)

            if mode == "01":
                continue

            for tc in yaml_data.get("test_cases", []):
                expected_values = tc.get("expected_values", {})
                response_hex = tc.get("response", "")
                if not response_hex or not expected_values:
                    continue

                raw = response_hex.encode() + b"\r>"
                clean = extract_clean_payload(
                    raw, mode, query=query or None, can_filter=rax or None
                )

                for signal_id, expected in expected_values.items():
                    pid = pid_by_id.get(signal_id)
                    if pid is None:
                        continue
                    result = evaluate_fmt(clean, pid.fmt)
                    checked += 1
                    if expected is None:
                        if result is not None:
                            failures.append(
                                f"{filename} {signal_id}: {result} != None (fmt={pid.fmt})"
                            )
                    elif result is None:
                        failures.append(f"{filename} {signal_id}: None (fmt={pid.fmt})")
                    elif isinstance(result, str):
                        if result != str(expected):
                            failures.append(
                                f"{filename} {signal_id}: {result!r} != {expected!r}"
                            )
                    elif abs(result - float(expected)) > 0.1:
                        failures.append(
                            f"{filename} {signal_id}: {result} != {expected}"
                        )

    assert checked > 0, f"no signals checked for {make} {model}"
    failure_rate = len(failures) / checked
    if failure_rate > 0.05:
        pytest.fail(
            f"{make} {model}: {len(failures)} of {checked} failures "
            f"({failure_rate:.0%}):\n  " + "\n  ".join(failures[:15])
        )
    elif failures:
        _LOGGER.warning(
            "%s %s: %d of %d signals had minor discrepancies",
            make,
            model,
            len(failures),
            checked,
        )
