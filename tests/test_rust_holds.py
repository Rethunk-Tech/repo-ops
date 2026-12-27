"""Rust wiring for package version-ceiling ("hold") rules."""

import io
import json
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from repo_ops_core.holds import HoldRule
from repo_ops_rust.rust import (
    _cargo_registry_versions,
    _enforce_version_ceilings,
    cargo_manifests,
)

_REGISTRY_CONNECTION = "repo_ops_rust.rust.open_url"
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


def _fake_open(body, *, status=200, requests=None):
    def fake_open(url, *, timeout, headers, allowed_host):
        assert allowed_host == "index.crates.io"
        assert timeout > 0
        if requests is not None:
            requests.append((url, headers))
        if status != 200:
            raise HTTPError(url, status, "err", None, None)
        return io.BytesIO(body.encode("utf-8"))

    return fake_open


def _lines(*entries) -> str:
    return "\n".join(json.dumps(e) for e in entries) + "\n"


def test_cargo_registry_versions_parses_index_and_skips_yanked() -> None:
    requests: list = []
    body = _lines(
        {"vers": "1.5.7", "yanked": False},
        {"vers": "1.5.6", "yanked": True},
        {"vers": "1.5.5"},
    )
    with patch(_REGISTRY_CONNECTION, side_effect=_fake_open(body, requests=requests)):
        versions = _cargo_registry_versions(_CRATE)

    assert requests[0][0] == "https://index.crates.io/se/rd/serde"
    assert requests[0][1]["User-Agent"] == "repo-ops"
    assert set(versions) == {"1.5.7", "1.5.5"}
    # A second lookup is served from the process cache: no new connection.
    assert _cargo_registry_versions(_CRATE) == versions
    assert len(requests) == 1


def test_cargo_registry_versions_failure_is_not_cached() -> None:
    requests: list = []
    with (
        patch(_REGISTRY_CONNECTION, side_effect=_fake_open("", status=500, requests=requests)),
        pytest.raises(RuntimeError, match="HTTP 500"),
    ):
        _cargo_registry_versions(_CRATE)
    ok = _lines({"vers": "1.0.0"})
    with patch(_REGISTRY_CONNECTION, side_effect=_fake_open(ok, requests=requests)):
        assert _cargo_registry_versions(_CRATE) == {"1.0.0": None}
    assert len(requests) == 2


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (500, "", "HTTP 500"),
        (200, "[]\n", "invalid data"),
        (200, '{"vers": "1.0.0"}\n{oops\n', "invalid data"),
        (200, "", "no versions"),
        (200, _lines({"vers": "1.0.0", "yanked": True}), "no versions"),
    ],
)
def test_cargo_registry_versions_rejects_bad_responses(
    status: int, body: str, message: str
) -> None:
    fake = _fake_open(body, status=status)
    with patch(_REGISTRY_CONNECTION, side_effect=fake), pytest.raises(RuntimeError, match=message):
        _cargo_registry_versions(_CRATE)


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
        patch("repo_ops_rust.rust.has_active_holds", return_value=True),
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
