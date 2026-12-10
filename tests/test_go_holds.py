"""Go wiring for package version-ceiling ("hold") rules."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from repo_ops_core.holds import HoldRule
from repo_ops_go.go import (
    _changes_from_go_list_json,
    _enforce_version_ceilings,
    _explicit_go_get_targets,
    _filter_held_go_changes,
    _go_ceiling_query,
)

_GLOBAL_HOLDS_CACHE = "repo_ops_core.holds._global_holds_cached"
_MODULE = "example.com/a"


def _held_rule(**overrides) -> HoldRule:
    defaults = {"package": _MODULE, "max_version": "1.5"}
    defaults.update(overrides)
    return HoldRule(**defaults)


def _fake_run_with_gomod(list_stdout: str, require_paths: list[str], make_proc):
    gomod = json.dumps(
        {
            "Module": {"Path": "example.com/main"},
            "Require": [{"Path": p, "Version": "v0.0.0"} for p in require_paths],
        }
    )

    def fake_run(cmd, cwd, timeout=0, env=None):
        stdout = gomod if cmd[:3] == ["go", "mod", "edit"] else list_stdout
        return make_proc(stdout=stdout)

    return fake_run


@pytest.mark.parametrize(
    ("max_version", "expected"),
    [
        ("6", "<=v6.999999.999999"),
        ("5.9", "<=v5.9.999999"),
        ("1.2.3", "<=v1.2.3"),
        # Go version comparison queries skip pseudo-versions; pin the exact one.
        ("0.0.0-20260821135717-be32def86098", "v0.0.0-20260821135717-be32def86098"),
        ("v0.0.0-20260821135717-be32def86098", "v0.0.0-20260821135717-be32def86098"),
    ],
)
def test_go_ceiling_query_uses_shared_hold_padding(max_version: str, expected: str) -> None:
    assert _go_ceiling_query(max_version) == expected


def test_changes_from_go_list_json_advance_a_held_module_to_its_ceiling(
    tmp_path, make_workspace, make_proc
) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    line = json.dumps(
        {
            "Path": _MODULE,
            "Version": "v1.2.0",
            "Update": {"Path": _MODULE, "Version": "v2.0.0"},
        }
    )
    fake_run = _fake_run_with_gomod(line, [_MODULE], make_proc)
    with (
        patch(_GLOBAL_HOLDS_CACHE, return_value=(_held_rule(),)),
        patch("repo_ops_go.go.run", side_effect=fake_run),
        patch(
            "repo_ops_go.go._released_go_versions",
            return_value=["v1.2.0", "v1.4.0", "v1.5.1-rc.1", "v1.6.0", "v2.0.0"],
        ),
    ):
        changes = _changes_from_go_list_json(ws)
        filtered = _filter_held_go_changes(ws, changes)
    assert [(c.name, c.from_ver, c.to) for c in changes] == [(_MODULE, "v1.2.0", "v1.4.0")]
    assert filtered == changes


def test_filter_held_go_changes_keeps_within_ceiling(tmp_path, make_workspace, make_proc) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    line = json.dumps(
        {
            "Path": _MODULE,
            "Version": "v1.2.0",
            "Update": {"Path": _MODULE, "Version": "v1.4.0"},
        }
    )
    fake_run = _fake_run_with_gomod(line, [_MODULE], make_proc)
    with (
        patch(_GLOBAL_HOLDS_CACHE, return_value=(_held_rule(),)),
        patch("repo_ops_go.go.run", side_effect=fake_run),
    ):
        changes = _changes_from_go_list_json(ws)
        filtered = _filter_held_go_changes(ws, changes)
    assert filtered == changes


def test_explicit_go_get_targets_skips_held_target_past_ceiling(
    tmp_path, make_workspace, make_proc
) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    line = json.dumps(
        {
            "Path": _MODULE,
            "Version": "v1.2.0",
            "Update": {"Path": _MODULE, "Version": "v2.0.0"},
        }
    )
    fake_run = _fake_run_with_gomod(line, [_MODULE], make_proc)
    with (
        patch(_GLOBAL_HOLDS_CACHE, return_value=(_held_rule(),)),
        patch("repo_ops_go.go.run", side_effect=fake_run),
    ):
        assert _explicit_go_get_targets(ws) == []


def test_enforce_version_ceilings_clamps_resolved_above_ceiling(
    tmp_path, make_workspace, make_proc
) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    versions = {_MODULE: "v1.8.0"}

    def fake_run(cmd, cwd, timeout=0, env=None):
        if cmd[:3] == ["go", "mod", "edit"]:
            return make_proc(
                stdout=json.dumps(
                    {
                        "Module": {"Path": "example.com/main"},
                        "Require": [{"Path": _MODULE, "Version": "v0.0.0"}],
                    }
                )
            )
        if cmd[:3] == ["go", "list", "-m"]:
            return make_proc(stdout=json.dumps({"Path": _MODULE, "Version": versions[_MODULE]}))
        if cmd[:2] == ["go", "get"]:
            versions[_MODULE] = "v1.5.0"
            return make_proc()
        if cmd == ["go", "mod", "tidy"]:
            return make_proc()
        raise AssertionError(f"unexpected command: {cmd}")

    with (
        patch(_GLOBAL_HOLDS_CACHE, return_value=(_held_rule(),)),
        patch("repo_ops_go.go.run", side_effect=fake_run),
    ):
        _enforce_version_ceilings(ws)
    assert versions[_MODULE] == "v1.5.0"


def test_enforce_version_ceilings_raises_when_still_above_ceiling(
    tmp_path, make_workspace, make_proc
) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")

    def fake_run(cmd, cwd, timeout=0, env=None):
        if cmd[:3] == ["go", "mod", "edit"]:
            return make_proc(
                stdout=json.dumps(
                    {
                        "Module": {"Path": "example.com/main"},
                        "Require": [{"Path": _MODULE, "Version": "v0.0.0"}],
                    }
                )
            )
        if cmd[:3] == ["go", "list", "-m"]:
            return make_proc(stdout=json.dumps({"Path": _MODULE, "Version": "v1.8.0"}))
        if cmd[:2] == ["go", "get"]:
            return make_proc()  # succeeds but resolved version never actually moves
        raise AssertionError(f"unexpected command: {cmd}")

    with (
        patch(_GLOBAL_HOLDS_CACHE, return_value=(_held_rule(),)),
        patch("repo_ops_go.go.run", side_effect=fake_run),
        pytest.raises(RuntimeError, match="hold"),
    ):
        _enforce_version_ceilings(ws)


def test_enforce_version_ceilings_skips_unheld_and_already_compliant(
    tmp_path,
    make_workspace,
    make_proc,
) -> None:
    """Mixed candidates: no matching rule, and held-but-already-compliant —
    neither triggers a corrective `go get`."""
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    unheld = "example.com/unheld"
    compliant = "example.com/compliant"
    get_calls: list[list[str]] = []

    def fake_run(cmd, cwd, timeout=0, env=None):
        if cmd[:3] == ["go", "mod", "edit"]:
            return make_proc(
                stdout=json.dumps(
                    {
                        "Module": {"Path": "example.com/main"},
                        "Require": [
                            {"Path": unheld, "Version": "v0.0.0"},
                            {"Path": compliant, "Version": "v0.0.0"},
                        ],
                    }
                )
            )
        if cmd[:3] == ["go", "list", "-m"]:
            module = cmd[4]
            version = "v9.0.0" if module == unheld else "v1.2.0"
            return make_proc(stdout=json.dumps({"Path": module, "Version": version}))
        if cmd[:2] == ["go", "get"]:
            get_calls.append(cmd)
            return make_proc()
        raise AssertionError(f"unexpected command: {cmd}")

    # Rule only matches `compliant`, and its resolved version (v1.2.0)
    # already satisfies the ceiling (max_version=6) — no correction needed.
    with (
        patch(_GLOBAL_HOLDS_CACHE, return_value=(_held_rule(package=compliant),)),
        patch("repo_ops_go.go.run", side_effect=fake_run),
    ):
        _enforce_version_ceilings(ws)

    assert get_calls == []


def test_enforce_version_ceilings_raises_when_corrective_get_command_fails(
    tmp_path,
    make_workspace,
    make_proc,
) -> None:
    """Distinct failure mode from 'still above ceiling after get': the
    corrective `go get` command itself errors out (e.g. network failure)."""
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")

    def fake_run(cmd, cwd, timeout=0, env=None):
        if cmd[:3] == ["go", "mod", "edit"]:
            return make_proc(
                stdout=json.dumps(
                    {
                        "Module": {"Path": "example.com/main"},
                        "Require": [{"Path": _MODULE, "Version": "v0.0.0"}],
                    }
                )
            )
        if cmd[:3] == ["go", "list", "-m"]:
            return make_proc(stdout=json.dumps({"Path": _MODULE, "Version": "v1.8.0"}))
        if cmd[:2] == ["go", "get"]:
            return make_proc(returncode=1, stderr="network error")
        raise AssertionError(f"unexpected command: {cmd}")

    with (
        patch(_GLOBAL_HOLDS_CACHE, return_value=(_held_rule(),)),
        patch("repo_ops_go.go.run", side_effect=fake_run),
        pytest.raises(RuntimeError, match=r"hold.*network error"),
    ):
        _enforce_version_ceilings(ws)


def test_enforce_version_ceilings_raises_when_go_mod_unreadable_under_a_hold(
    tmp_path, make_workspace, make_proc
) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    with (
        patch(_GLOBAL_HOLDS_CACHE, return_value=(_held_rule(),)),
        patch("repo_ops_go.go.run", return_value=make_proc(returncode=1)),
        pytest.raises(RuntimeError, match=r"could not read go\.mod"),
    ):
        _enforce_version_ceilings(ws)


def test_no_hold_means_no_go_commands_for_the_ceiling_check(tmp_path) -> None:
    from repo_ops_go.go import _requires_held_module_over_ceiling
    from repo_ops_models import Workspace

    ws = Workspace(path=tmp_path, ecosystem="go", manager="go", git_repo=tmp_path, label="mod")
    with (
        patch("repo_ops_core.holds._global_holds_cached", return_value=()),
        patch("repo_ops_go.go.run") as fake_run,
    ):
        assert _requires_held_module_over_ceiling(ws, "example.com/dep", "v1.1.0") is False
    fake_run.assert_not_called()
