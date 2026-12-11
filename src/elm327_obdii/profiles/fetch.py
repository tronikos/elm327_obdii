"""Fetch WiCAN and OBDb vehicle profiles from their upstream sources.

Pure-async helpers; takes an :class:`aiohttp.ClientSession` (HA-agnostic).
"""

import asyncio
import logging
import os
import re
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout

_LOGGER = logging.getLogger(__name__)

WICAN_PROFILES_URL = (
    "https://raw.githubusercontent.com/meatpiHQ/wican-fw/"
    "refs/heads/main/vehicle_profiles.json"
)

# GitHub API endpoint listing repositories in the OBDb organization.
# Replaces the retired https://obdb.community/data/matrix_data.json URL.
OBDB_REPOS_URL = "https://api.github.com/orgs/OBDb/repos"

# Per-vehicle repo default.json URL template.
OBDB_REPO_DEFAULT_URL = (
    "https://raw.githubusercontent.com/OBDb/{repo}/"
    "refs/heads/main/signalsets/v3/default.json"
)

# Multi-word OBDb makes that contain a hyphen in their repository name.
_OBDB_MULTI_WORD_MAKES: dict[str, str] = {
    "alfa-romeo": "Alfa Romeo",
    "aston-martin": "Aston Martin",
    "land-rover": "Land Rover",
    "mercedes-benz": "Mercedes-Benz",
    "rolls-royce": "Rolls-Royce",
}

# Known non-vehicle repositories in the OBDb GitHub organization.
_OBDB_EXCLUDED_REPOS: frozenset[str] = frozenset({"SAEJ1979", "vscode-obdb"})

_LINK_LAST_PAGE_RE = re.compile(r'[?&]page=(\d+)[^>]*>;\s*rel="last"')
_LINK_NEXT_URL_RE = re.compile(r'<([^>]+)>;\s*rel="next"')


def _github_api_headers(token: str | None = None) -> dict[str, str]:
    """Build HTTP headers for GitHub REST API requests."""
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    resolved_token = (
        token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    )
    if resolved_token:
        headers["Authorization"] = f"Bearer {resolved_token}"
    return headers


def parse_obdb_repo_name(repo_name: str) -> tuple[str, str] | None:
    """Split an OBDb GitHub repository name into ``(make, model)``.

    Returns ``None`` for non-vehicle repositories (dot-prefixed metadata
    repos, ``*.obdb.community`` web apps, ``SAEJ1979``, ``vscode-obdb``).
    For make-only fallback repositories (e.g. ``Toyota``, ``Mercedes-Benz``),
    ``model`` is ``""``.
    """
    if (
        not repo_name
        or repo_name.startswith(".")
        or repo_name in _OBDB_EXCLUDED_REPOS
        or repo_name.endswith(".obdb.community")
    ):
        return None

    lower = repo_name.lower()
    for prefix, display_make in _OBDB_MULTI_WORD_MAKES.items():
        if lower == prefix:
            return (display_make, "")
        if lower.startswith(f"{prefix}-"):
            return (display_make, repo_name[len(prefix) + 1 :])

    if "-" not in repo_name:
        return (repo_name, "")

    make, model = repo_name.split("-", 1)
    return (make, model)


async def fetch_wican_profiles(session: ClientSession) -> dict[str, dict[str, Any]]:
    """Fetch WiCAN's ``vehicle_profiles.json`` and return ``{car_model: raw_dict}``.

    Returns ``{}`` on any failure (network, parse, shape mismatch).
    """
    try:
        async with session.get(
            WICAN_PROFILES_URL, timeout=ClientTimeout(total=5)
        ) as resp:
            if resp.status != 200:
                _LOGGER.warning("WiCAN profile fetch returned status %s", resp.status)
                return {}
            data = await resp.json(content_type=None)
        if not (
            isinstance(data, dict) and "cars" in data and isinstance(data["cars"], list)
        ):
            _LOGGER.warning("WiCAN profile JSON has unexpected shape")
            return {}
        return {car["car_model"]: car for car in data["cars"] if "car_model" in car}
    except (ClientError, TimeoutError, ValueError) as err:
        _LOGGER.warning("Could not download WiCAN profiles: %s", err)
        return {}


async def _fetch_obdb_repos_page(
    session: ClientSession,
    url: str,
    headers: dict[str, str],
) -> tuple[list[dict[str, Any]], str] | None:
    """Fetch one page of OBDb GitHub org repositories.

    Returns ``(items, link_header)`` or ``None`` on error.
    """
    async with session.get(
        url, headers=headers, timeout=ClientTimeout(total=15)
    ) as resp:
        if resp.status != 200:
            if resp.status == 403 and resp.headers.get("X-RateLimit-Remaining") == "0":
                _LOGGER.warning(
                    "GitHub API rate limit exceeded while listing OBDb repositories"
                )
            else:
                _LOGGER.warning("OBDb repo list fetch returned status %s", resp.status)
            return None
        data = await resp.json(content_type=None)
        if not isinstance(data, list):
            _LOGGER.warning("OBDb repo list JSON is not a list")
            return None
        return (data, resp.headers.get("Link", ""))


async def fetch_obdb_vehicles(
    session: ClientSession,
    *,
    token: str | None = None,
) -> dict[tuple[str, str], str]:
    """Fetch available OBDb vehicles from GitHub and return ``{(make, model): repo}``.

    Lists public, non-archived repositories in the ``OBDb`` GitHub
    organization (paginating concurrently when multiple pages exist),
    filters out non-vehicle and make-only repositories, and normalizes
    case-variant make names (e.g. ``FIAT`` / ``Fiat``).

    If ``token`` is omitted, uses ``GITHUB_TOKEN`` or ``GH_TOKEN`` from
    the environment when set to avoid GitHub's unauthenticated rate limit.
    Returns ``{}`` on any failure.
    """
    headers = _github_api_headers(token)
    first_url = f"{OBDB_REPOS_URL}?per_page=100&type=public&page=1"
    try:
        first_page = await _fetch_obdb_repos_page(session, first_url, headers)
        if first_page is None:
            return {}
        repos, link_header = first_page
        all_repos: list[dict[str, Any]] = list(repos)

        last_match = _LINK_LAST_PAGE_RE.search(link_header)
        if last_match:
            last_page = int(last_match.group(1))
            if last_page > 1:
                page_urls = [
                    f"{OBDB_REPOS_URL}?per_page=100&type=public&page={page}"
                    for page in range(2, last_page + 1)
                ]
                results = await asyncio.gather(
                    *(
                        _fetch_obdb_repos_page(session, url, headers)
                        for url in page_urls
                    )
                )
                for page_result in results:
                    if page_result is None:
                        return {}
                    all_repos.extend(page_result[0])
        else:
            next_match = _LINK_NEXT_URL_RE.search(link_header)
            while next_match:
                next_page = await _fetch_obdb_repos_page(
                    session, next_match.group(1), headers
                )
                if next_page is None:
                    return {}
                page_items, next_link = next_page
                all_repos.extend(page_items)
                next_match = _LINK_NEXT_URL_RE.search(next_link)
    except (ClientError, TimeoutError, ValueError) as err:
        _LOGGER.warning("Could not download OBDb repository list: %s", err)
        return {}

    # Collect parsed repos, preferring make-only repo casing (e.g. "Fiat",
    # "smart") when normalizing case-variant make names across model repos.
    canonical_makes: dict[str, str] = {}
    raw_models: list[tuple[str, str, str]] = []
    for item in all_repos:
        if not isinstance(item, dict) or item.get("archived"):
            continue
        repo_name = item.get("name")
        if not isinstance(repo_name, str):
            continue
        parsed = parse_obdb_repo_name(repo_name)
        if parsed is None:
            continue
        make, model = parsed
        if not model:
            canonical_makes.setdefault(make.lower(), make)
        else:
            raw_models.append((make, model, repo_name))

    vehicles: dict[tuple[str, str], str] = {}
    for make, model, repo_name in sorted(raw_models, key=lambda x: x[2].lower()):
        canonical_make = canonical_makes.setdefault(make.lower(), make)
        vehicles[(canonical_make, model)] = repo_name

    return vehicles


async def fetch_obdb_matrix(
    session: ClientSession,
    *,
    token: str | None = None,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Fetch the OBDb vehicle catalog keyed by ``(make, model)``.

    Compatibility wrapper around :func:`fetch_obdb_vehicles`. The legacy
    ``obdb.community/data/matrix_data.json`` endpoint was retired and now
    redirects to an HTML page, so this function discovers vehicles directly
    from the ``OBDb`` GitHub organization and returns empty signal lists;
    callers then fetch the selected vehicle's ``signalsets/v3/default.json``
    via :func:`fetch_obdb_repo_default_json` and pass it to
    :func:`import_obdb_profile`.

    Returns ``{}`` on any failure.
    """
    vehicles = await fetch_obdb_vehicles(session, token=token)
    return {key: [] for key in vehicles}


def obdb_repo_name(make: str, model: str) -> str:
    """Build the GitHub repo name for an OBDb vehicle.

    OBDb repos are named ``<Make>-<Model>`` with spaces replaced by
    hyphens, e.g. ``Volkswagen-e-Golf``, ``Hyundai-IONIQ-5``.
    When model is empty (e.g. ``VauxhallOpel``), the repo name is
    just the make with no trailing hyphen.
    """
    name = f"{make}-{model}".replace(" ", "-")
    return name.rstrip("-")


async def fetch_obdb_repo_default_json(
    session: ClientSession,
    make: str,
    model: str,
    *,
    repo: str | None = None,
) -> dict[str, Any] | None:
    """Fetch a per-vehicle OBDb repo's ``signalsets/v3/default.json``.

    Provides the vehicle's full command and signal definitions including
    ``hdr``, ``rax`` (ATCRA receive filter), ``fcm1`` (flow control),
    and ``filter`` (model-year applicability). Returns ``None`` on any
    failure.
    """
    repo_slug = repo or obdb_repo_name(make, model)
    url = OBDB_REPO_DEFAULT_URL.format(repo=repo_slug)
    try:
        async with session.get(url, timeout=ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                _LOGGER.debug(
                    "OBDb repo %s returned status %s",
                    repo_slug,
                    resp.status,
                )
                return None
            data = await resp.json(content_type=None)
        if not isinstance(data, dict) or "commands" not in data:
            _LOGGER.debug("OBDb repo %s JSON has unexpected shape", repo_slug)
            return None
    except (ClientError, TimeoutError, ValueError) as err:
        _LOGGER.debug("Could not download OBDb repo %s: %s", repo_slug, err)
        return None
    else:
        return data
