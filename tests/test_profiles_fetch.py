"""Unit tests for :mod:`elm327_obdii.profiles.fetch`."""

from __future__ import annotations

import asyncio
from typing import Any, Self
from unittest.mock import MagicMock, patch

from aiohttp import ClientError
import pytest

from elm327_obdii.profiles.fetch import (
    OBDB_REPO_DEFAULT_URL,
    OBDB_REPOS_URL,
    WICAN_PROFILES_URL,
    _github_api_headers,
    _is_allowed_github_api_url,
    _is_valid_repo_slug,
    fetch_obdb_matrix,
    fetch_obdb_repo_default_json,
    fetch_obdb_vehicles,
    fetch_wican_profiles,
    obdb_repo_name,
    parse_obdb_repo_name,
)


class _FakeResponse:
    """Minimal async context-manager mock for aiohttp.ClientResponse."""

    def __init__(
        self,
        *,
        status: int = 200,
        data: Any = None,
        headers: dict[str, str] | None = None,
        json_error: Exception | None = None,
    ) -> None:
        self.status = status
        self._data = data
        self.headers = headers or {}
        self._json_error = json_error

    async def json(self, content_type: object = None) -> Any:
        if self._json_error is not None:
            raise self._json_error
        return self._data

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class _RaisingContext:
    """Async context manager that raises on enter."""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def __aenter__(self) -> Self:
        raise self._exc

    async def __aexit__(self, *args: object) -> None:
        return None


class TestHeadersAndValidators:
    """Tests for GitHub headers, URL validation, and repo slug helpers."""

    def test_github_headers_explicit_token_and_user_agent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Explicit token is stripped and takes precedence over env vars."""
        monkeypatch.setenv("GITHUB_TOKEN", "env-token")
        headers = _github_api_headers("  my-token  ")
        assert headers["Authorization"] == "Bearer my-token"
        assert headers["User-Agent"] == "elm327-obdii"
        assert headers["Accept"] == "application/vnd.github+json"

    def test_github_headers_env_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Falls back to GITHUB_TOKEN, then GH_TOKEN, and skips whitespace tokens."""
        monkeypatch.setenv("GITHUB_TOKEN", "gh-primary")
        monkeypatch.setenv("GH_TOKEN", "gh-secondary")
        assert _github_api_headers("   ")["Authorization"] == "Bearer gh-primary"

        monkeypatch.delenv("GITHUB_TOKEN")
        assert _github_api_headers()["Authorization"] == "Bearer gh-secondary"

        monkeypatch.delenv("GH_TOKEN")
        assert "Authorization" not in _github_api_headers()

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://api.github.com/orgs/OBDb/repos?page=2", True),
            ("https://api.github.com/organizations/121072653/repos?page=2", True),
            ("http://api.github.com/orgs/OBDb/repos?page=2", False),
            ("https://evil.example.com/orgs/OBDb/repos?page=2", False),
            ("https://api.github.com.evil.com/repos", False),
            ("https://user:pass@api.github.com/orgs/OBDb/repos", False),
            ("https://api.github.com:8443/orgs/OBDb/repos", False),
            ("not-a-url", False),
        ],
    )
    def test_is_allowed_github_api_url(self, url: str, expected: bool) -> None:
        """Only HTTPS URLs on api.github.com without userinfo/port are allowed."""
        assert _is_allowed_github_api_url(url) is expected

    @pytest.mark.parametrize(
        ("slug", "expected"),
        [
            ("Volkswagen-e-Golf", True),
            ("Volkswagen-ID.4", True),
            ("Hyundai_IONIQ-5", True),
            ("", False),
            (".", False),
            ("..", False),
            ("../other/repo", False),
            ("foo/bar", False),
            ("foo..bar", False),
            ("foo?bar=1", False),
            ("foo#frag", False),
            ("foo bar", False),
        ],
    )
    def test_is_valid_repo_slug(self, slug: str, expected: bool) -> None:
        """Repo slugs must be safe single-segment GitHub repository names."""
        assert _is_valid_repo_slug(slug) is expected

    @pytest.mark.parametrize(
        ("make", "model", "expected"),
        [
            ("Volkswagen", "e-Golf", "Volkswagen-e-Golf"),
            ("Hyundai", "IONIQ 5", "Hyundai-IONIQ-5"),
            ("Alfa Romeo", "Giulia", "Alfa-Romeo-Giulia"),
            ("VauxhallOpel", "", "VauxhallOpel"),
            ("", "Prius", "Prius"),
            ("  ", "  ", ""),
            (" Toyota ", " RAV4 Prime ", "Toyota-RAV4-Prime"),
        ],
    )
    def test_obdb_repo_name(self, make: str, model: str, expected: str) -> None:
        """obdb_repo_name formats slugs cleanly without leading/trailing hyphens."""
        assert obdb_repo_name(make, model) == expected

    @pytest.mark.parametrize(
        ("repo_name", "expected"),
        [
            ("", None),
            (".github", None),
            ("SAEJ1979", None),
            ("vscode-obdb", None),
            ("editor.obdb.community", None),
            ("alfa-romeo", ("Alfa Romeo", "")),
            ("alfa-romeo-Giulia", ("Alfa Romeo", "Giulia")),
            ("Toyota", ("Toyota", "")),
            ("Honda-Civic", ("Honda", "Civic")),
        ],
    )
    def test_parse_obdb_repo_name_edge_cases(
        self, repo_name: str, expected: tuple[str, str] | None
    ) -> None:
        """parse_obdb_repo_name handles empty, excluded, multi-word, and make-only names."""
        assert parse_obdb_repo_name(repo_name) == expected


class TestFetchWicanProfiles:
    """Tests for :func:`fetch_wican_profiles`."""

    async def test_success_and_malformed_entry_filtering(self) -> None:
        """Valid cars are returned; non-dict and invalid car_model entries are skipped."""
        payload = {
            "cars": [
                {"car_model": "VW: e-Golf", "pids": []},
                None,
                123,
                "not-a-dict",
                {"car_model": ["unhashable"]},
                {"car_model": ""},
                {"pids": []},
                {"car_model": "BYD: Atto 3", "pids": []},
            ]
        }
        session = MagicMock()
        session.get.return_value = _FakeResponse(status=200, data=payload)

        result = await fetch_wican_profiles(session)
        assert list(result.keys()) == ["VW: e-Golf", "BYD: Atto 3"]
        call_args = session.get.call_args
        assert call_args.args[0] == WICAN_PROFILES_URL
        assert call_args.kwargs["timeout"].total == 15

    async def test_non_200_returns_empty(self) -> None:
        """Non-200 HTTP status returns an empty dict."""
        session = MagicMock()
        session.get.return_value = _FakeResponse(status=503)
        assert await fetch_wican_profiles(session) == {}

    @pytest.mark.parametrize("bad_shape", [[], {"not_cars": []}, {"cars": "bad"}])
    async def test_unexpected_json_shape_returns_empty(self, bad_shape: object) -> None:
        """Unexpected JSON payload shape returns an empty dict."""
        session = MagicMock()
        session.get.return_value = _FakeResponse(status=200, data=bad_shape)
        assert await fetch_wican_profiles(session) == {}

    @pytest.mark.parametrize(
        "exc",
        [ClientError("net"), TimeoutError("slow"), ValueError("bad json")],
    )
    async def test_exceptions_return_empty(self, exc: Exception) -> None:
        """Network, timeout, and JSON parse errors return an empty dict."""
        session = MagicMock()
        if isinstance(exc, ValueError):
            session.get.return_value = _FakeResponse(status=200, json_error=exc)
        else:
            session.get.return_value = _RaisingContext(exc)
        assert await fetch_wican_profiles(session) == {}


class TestFetchObdbVehicles:
    """Tests for :func:`fetch_obdb_vehicles` and :func:`fetch_obdb_matrix`."""

    async def test_single_page_filters_archived_disabled_and_malformed(self) -> None:
        """Filters archived, disabled, non-dict, non-str, and non-vehicle repos."""
        repos = [
            {"name": "Toyota", "archived": False},
            {"name": "TOYOTA-Prius", "archived": False},
            {"name": "Toyota-RAV4", "archived": True},
            {"name": "Toyota-Camry", "disabled": True},
            {"name": 42, "archived": False},
            "not-a-dict",
            {"name": ".github", "archived": False},
            {"name": "Honda-Civic", "archived": False},
        ]
        session = MagicMock()
        session.get.return_value = _FakeResponse(status=200, data=repos)

        vehicles = await fetch_obdb_vehicles(session, token="tok")
        assert vehicles == {
            ("Honda", "Civic"): "Honda-Civic",
            ("Toyota", "Prius"): "TOYOTA-Prius",
        }
        matrix = await fetch_obdb_matrix(session, token="tok")
        assert matrix == {
            ("Honda", "Civic"): [],
            ("Toyota", "Prius"): [],
        }

    async def test_rel_next_pagination_and_cycle_guard(self) -> None:
        """Follows trusted Link rel='next' pages and stops on cycles."""
        calls: list[str] = []

        def _fake_get(url: str, **_kwargs: object) -> _FakeResponse:
            calls.append(url)
            if url.endswith("page=1"):
                return _FakeResponse(
                    status=200,
                    data=[{"name": "Honda-Civic"}],
                    headers={
                        "Link": '<https://api.github.com/organizations/123/repos?page=2>; rel="next"'
                    },
                )
            # Return a cyclic link back to page=2 to ensure termination.
            return _FakeResponse(
                status=200,
                data=[{"name": "Kia-EV6"}],
                headers={
                    "Link": '<https://api.github.com/organizations/123/repos?page=2>; rel="next"'
                },
            )

        session = MagicMock()
        session.get.side_effect = _fake_get

        vehicles = await fetch_obdb_vehicles(session)
        assert vehicles == {
            ("Honda", "Civic"): "Honda-Civic",
            ("Kia", "EV6"): "Kia-EV6",
        }
        assert len(calls) == 2

    async def test_rel_next_rejects_untrusted_host(self) -> None:
        """Refuses to follow Link rel='next' pointing outside api.github.com."""
        calls: list[str] = []

        def _fake_get(url: str, **_kwargs: object) -> _FakeResponse:
            calls.append(url)
            return _FakeResponse(
                status=200,
                data=[{"name": "Honda-Civic"}],
                headers={"Link": '<https://evil.example.com/steal?page=2>; rel="next"'},
            )

        session = MagicMock()
        session.get.side_effect = _fake_get

        assert await fetch_obdb_vehicles(session, token="secret") == {}
        assert len(calls) == 1

    async def test_rel_next_stops_at_max_pages(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Stops following rel='next' once _OBDB_MAX_PAGES is reached."""
        monkeypatch.setattr("elm327_obdii.profiles.fetch._OBDB_MAX_PAGES", 2)
        calls: list[str] = []

        def _fake_get(url: str, **_kwargs: object) -> _FakeResponse:
            calls.append(url)
            page_num = len(calls)
            next_num = page_num + 1
            return _FakeResponse(
                status=200,
                data=[{"name": f"Ford-Model{page_num}"}],
                headers={"Link": f'<{OBDB_REPOS_URL}?page={next_num}>; rel="next"'},
            )

        session = MagicMock()
        session.get.side_effect = _fake_get

        vehicles = await fetch_obdb_vehicles(session)
        assert len(calls) == 2
        assert len(vehicles) == 2

    async def test_rel_last_caps_max_pages(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Caps rel='last' page count to _OBDB_MAX_PAGES."""
        monkeypatch.setattr("elm327_obdii.profiles.fetch._OBDB_MAX_PAGES", 3)
        calls: list[str] = []

        def _fake_get(url: str, **_kwargs: object) -> _FakeResponse:
            calls.append(url)
            if url.endswith("page=1"):
                return _FakeResponse(
                    status=200,
                    data=[{"name": "Audi-A4"}],
                    headers={"Link": f'<{OBDB_REPOS_URL}?page=999>; rel="last"'},
                )
            return _FakeResponse(status=200, data=[{"name": f"Audi-Q{len(calls)}"}])

        session = MagicMock()
        session.get.side_effect = _fake_get

        vehicles = await fetch_obdb_vehicles(session)
        assert len(calls) == 3
        assert ("Audi", "A4") in vehicles

    async def test_transient_5xx_retries_and_succeeds(self) -> None:
        """A single 503 response is retried once and succeeds on retry."""
        attempts = 0

        def _fake_get(url: str, **_kwargs: object) -> _FakeResponse:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return _FakeResponse(status=503)
            return _FakeResponse(status=200, data=[{"name": "BMW-i3"}])

        session = MagicMock()
        session.get.side_effect = _fake_get

        with patch("elm327_obdii.profiles.fetch.asyncio.sleep", return_value=None):
            vehicles = await fetch_obdb_vehicles(session)

        assert attempts == 2
        assert vehicles == {("BMW", "i3"): "BMW-i3"}

    async def test_transient_5xx_exhausts_retries(self) -> None:
        """Persistent 502 responses return empty dict after exhausting retries."""
        session = MagicMock()
        session.get.return_value = _FakeResponse(status=502)

        with patch("elm327_obdii.profiles.fetch.asyncio.sleep", return_value=None):
            assert await fetch_obdb_vehicles(session) == {}
        assert session.get.call_count == 2

    @pytest.mark.parametrize(
        ("status", "headers"),
        [
            (403, {"X-RateLimit-Remaining": "0"}),
            (403, {"Retry-After": "60"}),
            (429, {}),
            (404, {}),
        ],
    )
    async def test_error_statuses_return_empty(
        self, status: int, headers: dict[str, str]
    ) -> None:
        """Rate limit (403/429) and client errors return empty dict without retry."""
        session = MagicMock()
        session.get.return_value = _FakeResponse(status=status, headers=headers)
        assert await fetch_obdb_vehicles(session) == {}
        assert session.get.call_count == 1

    async def test_non_list_json_returns_empty(self) -> None:
        """Non-list JSON response from GitHub API returns empty dict."""
        session = MagicMock()
        session.get.return_value = _FakeResponse(status=200, data={"message": "oops"})
        assert await fetch_obdb_vehicles(session) == {}

    async def test_subsequent_page_failure_returns_empty(self) -> None:
        """If page 2 returns an error, the whole catalog fetch returns empty."""

        def _fake_get(url: str, **_kwargs: object) -> _FakeResponse:
            if url.endswith("page=1"):
                return _FakeResponse(
                    status=200,
                    data=[{"name": "BMW-i3"}],
                    headers={"Link": f'<{OBDB_REPOS_URL}?page=2>; rel="last"'},
                )
            return _FakeResponse(status=403, headers={"X-RateLimit-Remaining": "0"})

        session = MagicMock()
        session.get.side_effect = _fake_get
        assert await fetch_obdb_vehicles(session) == {}

    async def test_rel_next_page_failure_returns_empty(self) -> None:
        """If a rel='next' page fails, returns empty dict."""

        def _fake_get(url: str, **_kwargs: object) -> _FakeResponse:
            if url.endswith("page=1"):
                return _FakeResponse(
                    status=200,
                    data=[{"name": "BMW-i3"}],
                    headers={"Link": f'<{OBDB_REPOS_URL}?page=2>; rel="next"'},
                )
            return _FakeResponse(status=404)

        session = MagicMock()
        session.get.side_effect = _fake_get
        assert await fetch_obdb_vehicles(session) == {}

    async def test_parallel_page_exception_cancels_siblings(self) -> None:
        """An exception on one concurrent page cancels pending sibling tasks cleanly."""
        cancelled = False

        class _SlowPage:
            async def __aenter__(self) -> Self:
                nonlocal cancelled
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    cancelled = True
                    raise
                return self

            async def __aexit__(self, *args: object) -> None:
                return None

        def _fake_get(url: str, **_kwargs: object) -> Any:
            if url.endswith("page=1"):
                return _FakeResponse(
                    status=200,
                    data=[{"name": "BMW-i3"}],
                    headers={"Link": f'<{OBDB_REPOS_URL}?page=3>; rel="last"'},
                )
            if url.endswith("page=2"):
                return _RaisingContext(ClientError("boom"))
            return _SlowPage()

        session = MagicMock()
        session.get.side_effect = _fake_get

        assert await fetch_obdb_vehicles(session) == {}
        assert cancelled is True


class TestFetchObdbRepoDefaultJson:
    """Tests for :func:`fetch_obdb_repo_default_json`."""

    async def test_success_with_derived_and_explicit_repo(self) -> None:
        """Fetches valid signalset using derived slug or explicit repo override."""
        payload = {"commands": [{"hdr": "7E5", "cmd": {"22": "028C"}, "signals": []}]}
        session = MagicMock()
        session.get.return_value = _FakeResponse(status=200, data=payload)

        res = await fetch_obdb_repo_default_json(session, "Volkswagen", "e-Golf")
        assert res == payload
        assert session.get.call_args.args[0] == OBDB_REPO_DEFAULT_URL.format(
            repo="Volkswagen-e-Golf"
        )

        res2 = await fetch_obdb_repo_default_json(
            session, "VW", "Golf", repo="Volkswagen-ID.4"
        )
        assert res2 == payload
        assert session.get.call_args.args[0] == OBDB_REPO_DEFAULT_URL.format(
            repo="Volkswagen-ID.4"
        )

    @pytest.mark.parametrize(
        ("make", "model", "repo"),
        [
            ("", "", None),
            ("VW", "Golf", "../other-org/repo"),
            ("VW", "Golf", "foo/bar"),
            ("VW", "Golf", "repo?evil=1"),
            ("VW", "Golf", "repo#frag"),
            ("VW", "Golf/GTI", None),
        ],
    )
    async def test_invalid_repo_slug_rejected_before_http(
        self, make: str, model: str, repo: str | None
    ) -> None:
        """Unsafe or empty repo slugs return None without issuing any HTTP request."""
        session = MagicMock()
        assert (
            await fetch_obdb_repo_default_json(session, make, model, repo=repo) is None
        )
        session.get.assert_not_called()

    async def test_non_200_returns_none(self) -> None:
        """HTTP error status returns None."""
        session = MagicMock()
        session.get.return_value = _FakeResponse(status=404)
        assert await fetch_obdb_repo_default_json(session, "Ford", "F-150") is None

    @pytest.mark.parametrize(
        "bad_payload",
        [[], {}, {"commands": None}, {"commands": "not-a-list"}],
    )
    async def test_unexpected_shape_returns_none(self, bad_payload: object) -> None:
        """Missing or non-list commands key returns None."""
        session = MagicMock()
        session.get.return_value = _FakeResponse(status=200, data=bad_payload)
        assert await fetch_obdb_repo_default_json(session, "Ford", "F-150") is None

    @pytest.mark.parametrize(
        "exc",
        [ClientError("net"), TimeoutError("timeout"), ValueError("json")],
    )
    async def test_exceptions_return_none(self, exc: Exception) -> None:
        """Network, timeout, and JSON errors return None."""
        session = MagicMock()
        if isinstance(exc, ValueError):
            session.get.return_value = _FakeResponse(status=200, json_error=exc)
        else:
            session.get.return_value = _RaisingContext(exc)
        assert await fetch_obdb_repo_default_json(session, "Ford", "F-150") is None
