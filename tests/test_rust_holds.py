"""Rust wiring for package version-ceiling ("hold") rules."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from repo_ops_core.holds import HoldRule
from repo_ops_rust.rust import (
    _cargo_registry_versions,
    _enforce_version_ceilings,
    cargo_manifests,
)

_REGISTRY_CONNECTION = "repo_ops_rust.rust.HTTPSConnection"
_CRATE = "serde"


@pytest.fixture(autouse=True)
def _fresh_registry_cache() -> None:
    _cargo_registry_versions.cache_clear()


def test_cargo_manifests_ignore_root_manifest_symlink_escape(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    victim = tmp_path / "outside" / "Cargo.toml"
    victim.parent.mkdir(parents=True)
    victim.write_text('[package]\nname = "evil"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / "Cargo.toml").symlink_to(victim)

    assert cargo_manifests(repo) == []


def _fake_connection(responses, *, status=200, requests=None, closed=None):
    class FakeResponse:
        def __init__(self, document):
            self.status = status
            self.document = document

        def read(self):
            return json.dumps(self.document).encode("utf-8")

    class FakeConnection:
        def __init__(self, host, timeout):
            assert host == "crates.io"
            assert timeout > 0

        def request(self, method, path, headers):
            if requests is not None:
                requests.append((method, path, headers))

        def getresponse(self):
            return FakeResponse(responses.pop(0))

        def close(self):
            if closed is not None:
                closed.append(True)

    return FakeConnection


def test_cargo_registry_versions_follows_seek_pagination() -> None:
    responses = [
        {
            "versions": [
                {"num": "1.5.7", "yanked": False},
                {"num": "1.5.6", "yanked": True},
            ],
            "meta": {
                "next_page": "?per_page=100&seek=WyIxLjUuNiIsMTIzXQ==",
            },
        },
        {
            "versions": [{"num": "1.5.5", "yanked": False}],
            "meta": {"next_page": None},
        },
    ]
    requests: list[tuple[str, str, dict[str, str]]] = []
    FakeConnection = _fake_connection(responses, requests=requests)

    with patch(_REGISTRY_CONNECTION, side_effect=FakeConnection):
        versions = _cargo_registry_versions(_CRATE)

    assert [method for method, _, _ in requests] == ["GET", "GET"]
    assert requests[0][1] == "/api/v1/crates/serde/versions?per_page=100"
    assert requests[1][1] == (
        "/api/v1/crates/serde/versions?per_page=100&seek=WyIxLjUuNiIsMTIzXQ=="
    )
    assert "?page=" not in requests[0][1]
    assert "?page=" not in requests[1][1]
    assert requests[0][2]["User-Agent"] == "repo-ops"
    assert set(versions) == {"1.5.7", "1.5.5"}
    # A second lookup is served from the process cache: no new connection.
    assert _cargo_registry_versions(_CRATE) == versions
    assert len(requests) == 2


def test_cargo_registry_versions_failure_is_not_cached() -> None:
    requests: list[tuple[str, str, dict[str, str]]] = []
    with (
        patch(
            _REGISTRY_CONNECTION, side_effect=_fake_connection([{}], status=500, requests=requests)
        ),
        pytest.raises(RuntimeError, match="HTTP 500"),
    ):
        _cargo_registry_versions(_CRATE)
    ok = [{"versions": [{"num": "1.0.0"}], "meta": {"next_page": None}}]
    with patch(_REGISTRY_CONNECTION, side_effect=_fake_connection(ok, requests=requests)):
        assert _cargo_registry_versions(_CRATE) == ("1.0.0",)
    assert len(requests) == 2


@pytest.mark.parametrize(
    ("status", "document", "message"),
    [
        (500, {}, "HTTP 500"),
        (200, [], "invalid data"),
        (200, {"versions": None}, "no versions"),
        (
            200,
            {"versions": [{"num": "1.0.0"}], "meta": {"next_page": "page=2"}},
            "invalid pagination",
        ),
    ],
)
def test_cargo_registry_versions_rejects_bad_responses_and_closes(
    status: int, document, message: str
) -> None:
    closed: list[bool] = []
    fake = _fake_connection([document], status=status, closed=closed)
    with patch(_REGISTRY_CONNECTION, side_effect=fake), pytest.raises(RuntimeError, match=message):
        _cargo_registry_versions(_CRATE)
    assert closed == [True]


def test_cargo_manifests_ignore_member_symlink_escape(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["crates/*"]\n',
        encoding="utf-8",
    )
    victim = tmp_path / "outside" / "evil" / "Cargo.toml"
    victim.parent.mkdir(parents=True)
    victim.write_text('[package]\nname = "evil"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / "crates").symlink_to(tmp_path / "outside")

    manifests = cargo_manifests(repo)
    assert victim.resolve() not in {path.resolve() for path in manifests}


def test_enforce_version_ceilings_raises_when_a_clamp_does_not_land(
    tmp_path: Path, make_workspace, make_proc
) -> None:
    metadata = json.dumps({"packages": [{"name": _CRATE, "version": "1.8.0", "id": "serde-id"}]})

    def fake_run(cmd, *_a, **_k):
        return make_proc(stdout=metadata if cmd[:2] == ["cargo", "metadata"] else "")

    ws = make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
    with (
        patch("repo_ops_rust.rust.run", side_effect=fake_run),
        patch(
            "repo_ops_rust.rust._resolve_crate_hold",
            return_value=HoldRule(package=_CRATE, max_version="1.5.0"),
        ),
        pytest.raises(RuntimeError, match=r"hold: serde still at 1\.8\.0"),
    ):
        _enforce_version_ceilings(ws)


def test_enforce_version_ceilings_raises_when_cargo_metadata_fails_under_a_hold(
    tmp_path: Path, make_workspace, make_proc
) -> None:
    ws = make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
    with (
        patch("repo_ops_rust.rust.run", return_value=make_proc(returncode=101)),
        patch("repo_ops_rust.rust.has_active_holds", return_value=True),
        pytest.raises(RuntimeError, match="could not read cargo metadata"),
    ):
        _enforce_version_ceilings(ws)


def test_resolved_versions_ignore_packages_outside_the_resolve_graph(
    tmp_path: Path, make_workspace, make_proc
) -> None:
    metadata = json.dumps(
        {
            "packages": [
                {"name": _CRATE, "version": "1.8.0", "id": "unresolved"},
                {"name": _CRATE, "version": "1.4.0", "id": "resolved"},
            ],
            "resolve": {"nodes": [{"id": "resolved"}]},
        }
    )
    ws = make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
    with (
        patch("repo_ops_rust.rust.run", return_value=make_proc(stdout=metadata)),
        patch(
            "repo_ops_rust.rust._resolve_crate_hold",
            return_value=HoldRule(package=_CRATE, max_version="1.5.0"),
        ),
    ):
        _enforce_version_ceilings(ws)  # 1.8.0 is unresolved, so nothing to clamp
