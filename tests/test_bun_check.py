"""Regression tests for ``check_bun`` outdated parsing."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from repo_ops_core.constants import TIMEOUT_CHECK
from repo_ops_js_bun.bun import check_bun

# Real `bun outdated` (>=1.3) output: no `--json` support, an ANSI-coloured box
# table led by a `bun outdated vX (hash)` banner. The banner must NOT be parsed
# as a package "bun" at version "(hash)" — the original `bun update bun@(hash)`
# hard-failure bug.
_REAL_BUN_TABLE = (
    "\x1b[0m\x1b[1mbun outdated \x1b[0m\x1b[2mv1.3.14 (0d9b296a)\x1b[0m\n"
    "  \U0001f50d Resolving... ┌──┐\n"
    "│ \x1b[1m\x1b[34mPackage\x1b[0m │ \x1b[1mCurrent\x1b[0m "
    "│ \x1b[1mUpdate\x1b[0m │ \x1b[1mLatest\x1b[0m │\n"
    "├────│\n"
    "│ @hono/node-server\x1b[2m\x1b[0m │ 1.19.14 │ "
    "\x1b[2m1.19.14\x1b[0m │ \x1b[1m\x1b[31m2.0.4\x1b[0m │\n"
    "│ ai\x1b[2m\x1b[0m │ 6.0.193 │ "
    "\x1b[2m6.0.\x1b[1m\x1b[32m195\x1b[0m │ 6.0.195 │\n"
    "│ vitest\x1b[2m (dev)\x1b[0m │ 4.1.7 │ 4.1.8 │ 4.1.8 │\n"
)


def _patched_check(table_stdout: str, tmp_path: Path, make_workspace):
    def fake_run(cmd, cwd, timeout=600, env=None):
        return subprocess.CompletedProcess(cmd, 0, stdout=table_stdout, stderr="")

    with patch("repo_ops_js_bun.bun.run", fake_run):
        return check_bun(make_workspace(tmp_path, ecosystem="node", manager="bun", label="demo"))


def test_check_bun_targets_latest_column(tmp_path: Path, make_workspace) -> None:
    changes, behind_latest = _patched_check(_REAL_BUN_TABLE, tmp_path, make_workspace)

    # Latest column: @hono now upgrades out-of-range to 2.0.4.
    assert ("@hono/node-server", "2.0.4") in [(c.name, c.to) for c in changes]
    assert behind_latest == []


# a real npm dependency literally named ``bun`` must be detected
# as a Change, while the ``bun outdated vX (hash)`` banner on the same output is
# still NOT emitted. The discriminator is structural — the banner is not a
# ``│``-delimited table row — not a by-name exclusion of "bun".
_TABLE_WITH_REAL_BUN_DEP = (
    "\x1b[0m\x1b[1mbun outdated \x1b[0m\x1b[2mv1.3.14 (0d9b296a)\x1b[0m\n"
    "│ \x1b[1m\x1b[34mPackage\x1b[0m │ \x1b[1mCurrent\x1b[0m "
    "│ \x1b[1mUpdate\x1b[0m │ \x1b[1mLatest\x1b[0m │\n"
    "├────│\n"
    # A genuine dependency named `bun` with an in-range bump 1.0.0 -> 1.1.0.
    "│ bun │ 1.0.0 │ 1.1.0 │ 1.1.0 │\n"
)


def test_check_bun_detects_real_bun_dep_but_not_banner(tmp_path: Path, make_workspace) -> None:
    """Real `bun` dep detected; `(hash)` banner still filtered."""
    changes, _behind = _patched_check(_TABLE_WITH_REAL_BUN_DEP, tmp_path, make_workspace)

    # (a) The real `bun` dependency is detected as an in-range upgrade.
    assert ("bun", "1.0.0", "1.1.0") in [(c.name, c.from_ver, c.to) for c in changes]
    # (b) The banner never leaks through as a bogus `bun@(hash)` change.
    assert all("0d9b296a" not in c.to for c in changes)


# On a non-UTF-8 terminal (GitHub Actions runners, minimal containers) bun
# renders the same table with ASCII ``|`` separators.  Fixture is verbatim `bun outdated` v1.3.14 (0d9b296a)
# output captured in an ubuntu:24.04 container (no locales installed).
_ASCII_PIPE_TABLE = (
    "bun outdated v1.3.14 (0d9b296a)\n"
    "|--------------------------------------|\n"
    "| Package  | Current | Update | Latest |\n"
    "|----------|---------|--------|--------|\n"
    "| is-odd   | 0.1.2   | 1.0.0  | 3.0.1  |\n"
    "|--------------------------------------|\n"
)


def test_check_bun_parses_ascii_pipe_table(tmp_path: Path, make_workspace) -> None:
    """ASCII-pipe table (CI/non-UTF-8 terminal) must parse."""
    changes, behind_latest = _patched_check(_ASCII_PIPE_TABLE, tmp_path, make_workspace)

    # The single data row parses; the Latest column (3.0.1) is the target.
    assert [(c.name, c.from_ver, c.to) for c in changes] == [("is-odd", "0.1.2", "3.0.1")]
    # Border/header rows must not leak: no dash-led or "Package" pseudo-names.
    assert behind_latest == []


def test_check_bun_passes_timeout_check(tmp_path: Path, make_workspace) -> None:
    """``bun outdated`` must use TIMEOUT_CHECK, not run()'s default."""
    captured: list[dict] = []

    def fake_run(cmd, cwd, timeout=None):
        captured.append({"cmd": list(cmd), "timeout": timeout})
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with patch("repo_ops_js_bun.bun.run", fake_run):
        check_bun(make_workspace(tmp_path, ecosystem="node", manager="bun", label="demo"))

    assert captured == [{"cmd": ["bun", "outdated"], "timeout": TIMEOUT_CHECK}]


def test_check_bun_checks_each_workspace_member(
    monkeypatch, tmp_path: Path, make_workspace
) -> None:
    """`bun outdated` reports only the cwd's workspace; members are checked from their dirs."""
    (tmp_path / "package.json").write_text(json.dumps({"workspaces": ["apps/*"]}))
    web = tmp_path / "apps" / "web"
    web.mkdir(parents=True)
    (web / "package.json").write_text(json.dumps({"dependencies": {"next": "16.3.0"}}))
    tables = {web: "│ Package │ Current │ Update │ Latest │\n│ next │ 16.3.0 │ 16.3.0 │ 16.3.5 │\n"}

    def fake_run(cmd, cwd, timeout=600, env=None):
        return subprocess.CompletedProcess(cmd, 0, stdout=tables.get(cwd, ""), stderr="")

    with patch("repo_ops_js_bun.bun.run", fake_run):
        changes, _behind = check_bun(make_workspace(tmp_path, manager="bun"))

    assert [(c.name, c.from_ver, c.to) for c in changes] == [("next", "16.3.0", "16.3.5")]


def test_check_bun_proposes_private_member_peer_lockstep(
    monkeypatch, tmp_path: Path, make_workspace
) -> None:
    """A private member's peer pin follows the version its own manifest depends on."""
    (tmp_path / "package.json").write_text(json.dumps({"workspaces": ["packages/*"]}))
    (tmp_path / ".repo-ops.toml").write_text(
        '[[hold]]\npackage = "react-native"\nmax_version = "0.86"\nworkspace = "packages/ui"\n'
    )
    manifests = {
        "auth": {"private": True, "devDependencies": {"next": "16.3.5"}},
        "lib": {"devDependencies": {"next": "16.3.5"}},
        "ui": {
            "private": True,
            "devDependencies": {
                "react": "^19.3.0",
                "react-dom": "^19.2.8",
                "react-native": "0.87.1",
            },
            "peerDependencies": {
                "react": "^19.2.8",
                "react-dom": "^19.2.8",
                "react-native": "0.86.0",
            },
        },
    }
    manifests["auth"]["peerDependencies"] = manifests["lib"]["peerDependencies"] = {
        "next": "16.3.1"
    }
    for name, data in manifests.items():
        (tmp_path / "packages" / name).mkdir(parents=True)
        (tmp_path / "packages" / name / "package.json").write_text(json.dumps(data))
    auth = tmp_path / "packages" / "auth"
    tables = {
        auth: "│ Package │ Current │ Update │ Latest │\n│ next │ 16.3.5 │ 16.3.5 │ 16.3.6 │\n"
    }

    def fake_run(cmd, cwd, timeout=600, env=None):
        return subprocess.CompletedProcess(cmd, 0, stdout=tables.get(cwd, ""), stderr="")

    with patch("repo_ops_js_bun.bun.run", fake_run):
        changes, _behind = check_bun(make_workspace(tmp_path, manager="bun"))

    assert {(c.name, c.from_ver, c.to, c.member) for c in changes} == {
        ("next", "16.3.5", "16.3.6", "packages/auth"),
        ("next", "16.3.1", "16.3.6", "packages/auth"),
        ("react", "^19.2.8", "^19.3.0", "packages/ui"),
    }


def test_check_bun_plans_a_held_package_at_its_ceiling(tmp_path: Path, make_workspace) -> None:
    from repo_ops_core.holds import HoldRule

    table = "│ typescript │ 4.9.5 │ 4.9.5 │ 7.0.2 │\n"
    with (
        patch(
            "repo_ops_core.holds._global_holds_cached", return_value=(HoldRule("typescript", "5"),)
        ),
        patch("repo_ops_js.holds.ceiling_version", return_value="5.9.3"),
    ):
        changes, behind = _patched_check(table, tmp_path, make_workspace)
    assert [(c.name, c.to) for c in changes] == [("typescript", "5.9.3")]
    assert [(c.name, c.to) for c in behind] == [("typescript", "7.0.2")]


def test_check_bun_outdated_failure_raises_with_stdout_detail(
    tmp_path: Path, make_workspace
) -> None:
    def fake_run(cmd, cwd, timeout=600, env=None):
        return subprocess.CompletedProcess(cmd, 2, stdout="registry down\n", stderr="")

    with (
        patch("repo_ops_js_bun.bun.run", fake_run),
        pytest.raises(RuntimeError, match="registry down"),
    ):
        check_bun(make_workspace(tmp_path, ecosystem="node", manager="bun", label="demo"))
