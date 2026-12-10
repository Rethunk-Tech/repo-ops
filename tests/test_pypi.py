"""Latest-version lookup against the PyPI JSON API."""

import json
from unittest.mock import patch

import pytest

from repo_ops_py.pypi import _documents, pypi_latest, pypi_releases

_CONNECTION = "repo_ops_py.pypi.HTTPSConnection"


@pytest.fixture(autouse=True)
def _fresh_documents():
    _documents.clear()
    yield
    _documents.clear()


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self) -> bytes:
        return self._body


def _lookup(fn, package: str, body: bytes | BaseException, status: int = 200):
    class FakeConnection:
        def __init__(self, host: str, timeout: float) -> None:
            assert host == "pypi.org"
            assert timeout > 0

        def request(self, method: str, path: str, headers: dict[str, str]) -> None:
            if isinstance(body, BaseException):
                raise body
            assert method == "GET"
            assert path == f"/pypi/{package}/json"
            assert headers["User-Agent"] == "repo-ops"

        def getresponse(self) -> _FakeResponse:
            assert isinstance(body, bytes)
            return _FakeResponse(body, status)

        def close(self) -> None:
            pass

    with patch(_CONNECTION, side_effect=FakeConnection):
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
