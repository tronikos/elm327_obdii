"""End-to-end network tests: fetch the live WiCAN ``vehicle_profiles.json``.

Verifies every car profile parses without error and passes ``validate_fmt()``.

Run with::

    pytest -m network --run-network tests/test_wican_profiles_live.py
"""

from __future__ import annotations

import aiohttp
import pytest

from elm327_obdii import WICAN_PROFILES_URL, fetch_wican_profiles, import_wican_profile
from elm327_obdii._core.fmt_evaluator import validate_fmt

network = pytest.mark.network
run_network = pytest.mark.skipif(
    "not config.getoption('--run-network')",
    reason="needs --run-network to hit GitHub",
)


@network
@run_network
async def test_fetch_and_parse_all_wican_profiles() -> None:
    """Fetch vehicle_profiles.json via fetch_wican_profiles and parse every car."""
    async with aiohttp.ClientSession() as session:
        profiles = await fetch_wican_profiles(session)

    assert len(profiles) >= 50, (
        f"Expected at least 50 WiCAN car profiles, got {len(profiles)}"
    )

    parsed_count = 0
    errors: list[str] = []

    for car_model, car in profiles.items():
        try:
            profile = import_wican_profile(car)
            for pid in profile.custom_pids:
                try:
                    validate_fmt(pid.fmt)
                except Exception as exc:  # noqa: BLE001
                    errors.append(
                        f"{car_model}: PID {pid.name!r} fmt "
                        f"{pid.fmt!r} failed validation: {exc}"
                    )
            parsed_count += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{car_model}: import raised {type(exc).__name__}: {exc}")

    assert parsed_count >= 50, (
        f"Only parsed {parsed_count} of {len(profiles)} car profiles - "
        f"check the importer against the latest WiCAN schema"
    )

    if errors:
        pytest.fail(
            f"{len(errors)} errors across {len(profiles)} profiles:\n"
            + "\n".join(f"  - {e}" for e in errors[:20])
            + (f"\n  ... and {len(errors) - 20} more" if len(errors) > 20 else "")
        )


@network
@run_network
async def test_wican_profiles_shape_stable() -> None:
    """Sanity-check the top-level shape of vehicle_profiles.json."""
    async with (
        aiohttp.ClientSession() as session,
        session.get(
            WICAN_PROFILES_URL, timeout=aiohttp.ClientTimeout(total=15)
        ) as resp,
    ):
        assert resp.status == 200
        data = await resp.json(content_type=None)

    assert isinstance(data, dict)
    assert "cars" in data
    assert isinstance(data["cars"], list)
    assert len(data["cars"]) > 0

    first = data["cars"][0]
    assert "car_model" in first, "First car missing 'car_model'"
    assert "pids" in first, "First car missing 'pids'"
    assert isinstance(first["pids"], list), "'pids' is not a list"
