"""End-to-end test: fetch the live OBDb catalog and vehicle signalsets from GitHub.

Verifies the OBDb GitHub organization catalog parses cleanly and that a
diverse sample of per-vehicle ``signalsets/v3/default.json`` profiles
import and pass ``validate_fmt()`` without error. This test is **ignored**
by default (marked ``@pytest.mark.network``) because it requires network
access to GitHub. Run it with:

    pytest tests/test_obdb_matrix_live.py -m network

or

    pytest tests/test_obdb_matrix_live.py --run-network
"""

import asyncio
import logging

import aiohttp
import pytest

from elm327_obdii import (
    fetch_obdb_matrix,
    fetch_obdb_repo_default_json,
    fetch_obdb_vehicles,
    import_obdb_profile,
)
from elm327_obdii._core.fmt_evaluator import validate_fmt

_LOGGER = logging.getLogger(__name__)

network = pytest.mark.network
run_network = pytest.mark.skipif(
    "not config.getoption('--run-network')",
    reason="needs --run-network to hit GitHub",
)

# Representative vehicles spanning EVs, hybrids, ICE, multi-word makes,
# and model names with punctuation.
_SAMPLE_VEHICLES: list[tuple[str, str]] = [
    ("Alfa Romeo", "Giulia"),
    ("Audi", "e-tron"),
    ("BMW", "i3"),
    ("BYD", "Atto-3"),
    ("Chevrolet", "Bolt-EV"),
    ("Ford", "F-150"),
    ("Ford", "Mustang-Mach-E"),
    ("Honda", "Civic"),
    ("Hyundai", "IONIQ-5"),
    ("Hyundai", "Kona-Electric"),
    ("Jeep", "Wrangler"),
    ("Kia", "EV6"),
    ("Kia", "Niro-EV"),
    ("Land Rover", "Defender"),
    ("Mazda", "CX-5"),
    ("Mercedes-Benz", "C-Class"),
    ("Nissan", "Leaf"),
    ("Polestar", "2"),
    ("Porsche", "Taycan"),
    ("Subaru", "Outback"),
    ("Toyota", "Camry"),
    ("Toyota", "Prius"),
    ("Toyota", "RAV4"),
    ("Volkswagen", "e-Golf"),
    ("Volkswagen", "ID.4"),
]


@network
@run_network
def test_fetch_and_parse_all_obdb_vehicles() -> None:
    """Fetch a diverse set of OBDb repo signalsets and validate every fmt.

    This test:
      1. Concurrently downloads ``signalsets/v3/default.json`` for each
         sample vehicle from ``raw.githubusercontent.com/OBDb``.
      2. Runs ``import_obdb_profile()`` on each vehicle.
      3. Validates every translated ``fmt`` via ``validate_fmt()``.
      4. Asserts every sampled vehicle parsed with custom PIDs and zero errors.
    """

    async def _fetch_all() -> list[tuple[str, str, dict | None]]:
        async with aiohttp.ClientSession() as session:
            results = await asyncio.gather(
                *(
                    fetch_obdb_repo_default_json(session, make, model)
                    for make, model in _SAMPLE_VEHICLES
                )
            )
        return [
            (make, model, repo_default)
            for (make, model), repo_default in zip(
                _SAMPLE_VEHICLES, results, strict=True
            )
        ]

    fetched = asyncio.run(_fetch_all())
    parsed_count = 0
    errors: list[str] = []

    for make, model, repo_default in fetched:
        if repo_default is None:
            errors.append(f"{make} {model}: failed to fetch default.json")
            continue
        try:
            profile = import_obdb_profile(
                repo_default=repo_default, make=make, model=model
            )
            if not profile.custom_pids:
                errors.append(f"{make} {model}: imported 0 custom PIDs")
                continue
            for pid in profile.custom_pids:
                try:
                    validate_fmt(pid.fmt)
                except Exception as exc:  # noqa: BLE001
                    errors.append(
                        f"{make} {model}: PID {pid.name!r} fmt "
                        f"{pid.fmt!r} failed validation: {exc}"
                    )
            parsed_count += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{make} {model}: import raised {type(exc).__name__}: {exc}")

    assert parsed_count >= len(_SAMPLE_VEHICLES) - 2, (
        f"Only parsed {parsed_count} of {len(_SAMPLE_VEHICLES)} sample vehicles - "
        f"check the importer against the latest OBDb schema"
    )

    if errors:
        pytest.fail(
            f"{len(errors)} errors across {len(_SAMPLE_VEHICLES)} vehicles:\n"
            + "\n".join(f"  - {e}" for e in errors[:20])
            + (f"\n  ... and {len(errors) - 20} more" if len(errors) > 20 else "")
        )


@network
@run_network
def test_obdb_matrix_shape_stable() -> None:
    """Sanity-check the OBDb GitHub vehicle catalog and compat matrix wrapper."""

    async def _fetch() -> tuple[
        dict[tuple[str, str], str], dict[tuple[str, str], list]
    ]:
        async with aiohttp.ClientSession() as session:
            vehicles = await fetch_obdb_vehicles(session)
            matrix = await fetch_obdb_matrix(session)
            return vehicles, matrix

    vehicles, matrix = asyncio.run(_fetch())
    assert len(vehicles) >= 500, f"Expected 500+ OBDb vehicles, got {len(vehicles)}"
    assert set(matrix.keys()) == set(vehicles.keys())

    # Spot-check well-known models including multi-word makes and dotted model names.
    for expected in (
        ("Volkswagen", "e-Golf"),
        ("Volkswagen", "ID.4"),
        ("Toyota", "Prius"),
        ("Hyundai", "IONIQ-5"),
        ("Kia", "EV6"),
        ("Mercedes-Benz", "C-Class"),
        ("Alfa Romeo", "Giulia"),
    ):
        assert expected in vehicles, f"Expected {expected} in OBDb vehicle catalog"

    # Non-vehicle repos must be filtered out.
    for make, model in vehicles:
        assert not make.startswith(".")
        assert make != "SAEJ1979"
        assert model != ""
        assert not vehicles[(make, model)].endswith(".obdb.community")
