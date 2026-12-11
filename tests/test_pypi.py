"""Latest-version lookup against the PyPI JSON API."""

import io
import json
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from repo_ops_py.pypi import _summaries, pypi_latest, pypi_releases

_OPEN = "repo_ops_core.http.open_url"


@pytest.fixture(autouse=True)
def _fresh_summaries():
    _summaries.clear()
    yield
    _summaries.clear()


def _lookup(fn, package: str, body: bytes | BaseException, status: int = 200):
    def fake_open(url: str, *, timeout: float, headers: dict[str, str], allowed_host: str):
        assert url == f"https://pypi.org/pypi/{package}/json"
        assert timeout > 0
        assert allowed_host == "pypi.org"
        assert headers["User-Agent"] == "repo-ops"
        if isinstance(body, BaseException):
            raise body
        if status != 200:
            raise HTTPError(url, status, "err", None, None)
        return io.BytesIO(body)

    with patch(_OPEN, side_effect=fake_open):
        return fn(package)


def _latest(package: str, body: bytes | BaseException, status: int = 200) -> str | None:
    return _lookup(pypi_latest, package, body, status)


def test_pypi_latest_network_error_returns_none() -> None:
    assert _latest("requests", OSError("timed out")) is None


def test_pypi_latest_rejects_non_object_payload() -> None:
    assert _latest("requests", b'["not", "an", "object"]') is None


def test_pypi_latest_picks_highest_unyanked_release_without_info_version() -> None:
    body = json.dumps(
        {
            "info": {"version": 1},
            "releases": {
                "1.0.0": [{"yanked": False}],
                "2.0.0": [{"yanked": True}],
                "1.5.0": [{"yanked": True}, {"yanked": False}],
                "0.9.0": "not-a-list",
                "1.1.0": [],
                "1.2.0": ["not-a-file"],
            },
        }
    ).encode("utf-8")
    assert _latest("requests", body) == "1.5.0"


def test_pypi_latest_missing_releases_returns_none() -> None:
    assert _latest("requests", b'{"info": {}}') is None


def test_pypi_latest_all_releases_yanked_returns_none() -> None:
    body = json.dumps({"releases": {"1.0.0": [{"yanked": True}]}}).encode("utf-8")
    assert _latest("requests", body) is None


def test_pypi_latest_prefers_info_version() -> None:
    body = json.dumps({"info": {"version": "3.1.0"}, "releases": {"9.0.0": [{}]}}).encode()
    assert _latest("requests", body) == "3.1.0"


def test_pypi_latest_rejects_non_success_status() -> None:
    assert _latest("requests", b'{"info": {"version": "3.1.0"}}', status=503) is None


def test_pypi_releases_lists_unyanked_versions_and_tolerates_bad_payloads() -> None:
    body = json.dumps(
        {"releases": {"1.0": [{"yanked": False}], "2.0": [{"yanked": True}], "3.0": []}}
    ).encode()
    assert sorted(_lookup(pypi_releases, "requests", body)) == ["1.0"]
    assert _lookup(pypi_releases, "other", b'["x"]') == []


def test_latest_and_releases_share_one_fetch() -> None:
    body = json.dumps(
        {"info": {"version": "2.0"}, "releases": {"2.0": [{"yanked": False}]}}
    ).encode()
    assert _lookup(pypi_latest, "rich", body) == "2.0"
    # A second lookup of the same package must not open another connection.
    assert _lookup(pypi_releases, "rich", OSError("refetched")) == ["2.0"]


def test_a_failed_lookup_is_not_cached() -> None:
    assert _lookup(pypi_latest, "rich", OSError("blip")) is None
    body = json.dumps({"info": {"version": "2.0"}}).encode()
    assert _lookup(pypi_latest, "rich", body) == "2.0"
