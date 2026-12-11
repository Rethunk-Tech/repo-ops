from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from _helpers import completed_proc

from repo_ops_go import vulndb
from repo_ops_go.go import _changes_from_go_list_json, _explicit_go_get_targets

GRPC = "google.golang.org/grpc"
GRPC_RELEASES = ["v1.82.0", "v1.82.2", "v1.83.0", "v1.83.1", "v1.83.2", "v1.84.0"]

# GO-2026-6443 as the database publishes it: fixed on two release lines and on the
# main branch, so the newest release, v1.84.0, is still affected.
ADVISORY = {
    "id": "GO-2026-6443",
    "affected": [
        {
            "package": {"name": GRPC},
            "ranges": [
                {
                    "type": "SEMVER",
                    "events": [
                        {"introduced": "0"},
                        {"fixed": "1.82.2"},
                        {"introduced": "1.83.0"},
                        {"fixed": "1.83.2"},
                        {"introduced": "1.84.0-dev"},
                        {"fixed": "1.85.0-dev.0.20260825072537-93e31b48545e"},
                    ],
                }
            ],
        }
    ],
}


@pytest.fixture
def grpc_advisory(monkeypatch: pytest.MonkeyPatch) -> None:
    docs = {
        f"{vulndb.VULNDB}/index/modules.json": [{"path": GRPC, "vulns": [{"id": "GO-2026-6443"}]}],
        f"{vulndb.VULNDB}/ID/GO-2026-6443.json": ADVISORY,
    }
    monkeypatch.setattr(vulndb, "_fetch_json", lambda url: docs[url])


@pytest.mark.usefixtures("grpc_advisory")
@pytest.mark.parametrize(
    ("version", "affected"),
    [
        ("v1.82.1", True),
        ("v1.82.2", False),
        ("v1.83.1", True),
        ("v1.83.2", False),
        ("v1.84.0", True),
        ("v1.85.0-dev.0.20260825072537-93e31b48545e", False),
        ("v1.85.0", False),
    ],
)
def test_is_affected_follows_every_range(version: str, affected: bool) -> None:
    assert vulndb.is_affected(GRPC, version) is affected


@pytest.mark.usefixtures("grpc_advisory")
def test_affected_latest_falls_back_to_newest_clean_release() -> None:
    target = vulndb.safe_go_target(GRPC, "v1.83.0", "v1.84.0", lambda: GRPC_RELEASES)
    assert target == "v1.83.2"


@pytest.mark.usefixtures("grpc_advisory")
def test_affected_latest_with_nothing_clean_above_current_is_skipped() -> None:
    assert vulndb.safe_go_target(GRPC, "v1.83.2", "v1.84.0", lambda: GRPC_RELEASES) is None


@pytest.mark.usefixtures("grpc_advisory")
def test_clean_proposal_is_taken_without_listing_releases() -> None:
    def released() -> list[str]:
        raise AssertionError("releases listed for a clean proposal")

    assert vulndb.safe_go_target(GRPC, "v1.83.2", "v1.85.0", released) == "v1.85.0"


def test_unreachable_database_does_not_block_upgrades(monkeypatch: pytest.MonkeyPatch) -> None:
    def unreachable(url: str) -> object:
        raise OSError("offline")

    monkeypatch.setattr(vulndb, "_fetch_json", unreachable)
    assert vulndb.safe_go_target(GRPC, "v1.83.2", "v1.84.0", lambda: []) == "v1.84.0"


def test_open_ended_range_keeps_later_versions_affected(monkeypatch: pytest.MonkeyPatch) -> None:
    advisory = {
        "affected": [
            {
                "package": {"name": GRPC},
                "ranges": [{"events": [{"introduced": "1.2.0"}]}],
            }
        ]
    }
    docs = {
        f"{vulndb.VULNDB}/index/modules.json": [{"path": GRPC, "vulns": [{"id": "GO-1"}]}],
        f"{vulndb.VULNDB}/ID/GO-1.json": advisory,
    }
    monkeypatch.setattr(vulndb, "_fetch_json", lambda url: docs[url])
    assert vulndb.is_affected(GRPC, "v9.0.0")
    assert not vulndb.is_affected(GRPC, "v1.1.0")


def test_one_unreadable_advisory_does_not_hide_the_next(monkeypatch: pytest.MonkeyPatch) -> None:
    docs = {
        f"{vulndb.VULNDB}/index/modules.json": [
            {"path": GRPC, "vulns": [{"id": "GO-BAD"}, {"id": "GO-2026-6443"}]}
        ],
        f"{vulndb.VULNDB}/ID/GO-2026-6443.json": ADVISORY,
    }

    def fetch(url: str) -> object:
        if url.endswith("GO-BAD.json"):
            raise OSError("gone")
        return docs[url]

    monkeypatch.setattr(vulndb, "_fetch_json", fetch)
    assert vulndb.is_affected(GRPC, "v1.82.1")


def _fake_go(current: str) -> object:
    gomod = json.dumps({"Require": [{"Path": GRPC, "Version": current}]})
    listing = json.dumps({"Path": GRPC, "Version": current, "Update": {"Version": "v1.84.0"}})
    versions = json.dumps({"Path": GRPC, "Versions": GRPC_RELEASES})

    def fake_run(cmd: list[str], cwd: Path, timeout: float = 0, env: object = None) -> object:
        if cmd[:3] == ["go", "mod", "edit"]:
            out = gomod
        elif "-versions" in cmd:
            out = versions
        else:
            out = listing
        return completed_proc(0, out, "")

    return fake_run


@pytest.mark.usefixtures("grpc_advisory")
def test_apply_targets_the_newest_clean_release(tmp_path: Path, make_workspace) -> None:
    fake = _fake_go("v1.83.0")
    calls: list[list[str]] = []
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="m")

    def counting(cmd: list[str], *a: object, **kw: object) -> object:
        calls.append(cmd)
        return fake(cmd, *a, **kw)

    with patch("repo_ops_go.go.run", side_effect=counting):
        assert _explicit_go_get_targets(ws) == [f"{GRPC}@v1.83.2"]
        changes = _changes_from_go_list_json(ws)
    assert [(c.name, c.to) for c in changes] == [(GRPC, "v1.83.2")]
    # Both passes screen the same module: its release list is fetched once.
    assert sum("-versions" in cmd for cmd in calls) == 1


@pytest.mark.usefixtures("grpc_advisory")
def test_apply_leaves_a_clean_module_off_an_affected_latest(tmp_path: Path, make_workspace) -> None:
    with patch("repo_ops_go.go.run", side_effect=_fake_go("v1.83.2")):
        assert (
            _explicit_go_get_targets(
                make_workspace(tmp_path, ecosystem="go", manager="go", label="m")
            )
            == []
        )
        assert (
            _changes_from_go_list_json(
                make_workspace(tmp_path, ecosystem="go", manager="go", label="m")
            )
            == []
        )


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("github.com/a/b", ("github.com/a/b/v2", 2)),
        ("github.com/a/b/v86", ("github.com/a/b/v87", 87)),
        ("gopkg.in/yaml.v3", ("gopkg.in/yaml.v4", 4)),
        ("gopkg.in/yaml.v1", ("gopkg.in/yaml.v2", 2)),
        ("gopkg.in/pkg", ("gopkg.in/pkg.v1", 1)),
    ],
)
def test_next_major_path(path: str, expected: tuple[str, int]) -> None:
    from repo_ops_go.go import _next_major_path

    assert _next_major_path(path) == expected


@pytest.mark.integration
def test_newer_major_real_proxy() -> None:
    from repo_ops_go.go import _newer_major_latest

    found = _newer_major_latest("github.com/stripe/stripe-go/v70")
    assert found is not None
    assert found[1] == 71
    assert _newer_major_latest("github.com/Rethunk-Tech/no-such-module-xyz") is None
