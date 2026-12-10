"""Tests for Yarn isolated plan snapshots."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from repo_ops_js_yarn.yarn import (
    _command_failure,
    _copy_yarn_workspace_to_temp,
    _extraction_root,
    _isolated_yarn_ignore,
    _resolved_versions,
    _workspace_declares_resolutions,
    package_json_paths,
)
from repo_ops_models import Workspace
from repo_ops_upgrade.constants import YARN_ISOLATED_COPY_SKIP


def test_yarn_not_in_isolated_copy_skip() -> None:
    assert ".yarn" not in YARN_ISOLATED_COPY_SKIP


def test_isolated_copy_skip_omits_retired_venv_name() -> None:
    assert ".dep_refresh_venv" not in YARN_ISOLATED_COPY_SKIP


def test_isolated_yarn_ignore_keeps_releases() -> None:
    ignored = _isolated_yarn_ignore("/proj/.yarn", ["releases", "cache", "unplugged"])
    assert "releases" not in ignored
    assert "cache" in ignored
    assert "unplugged" in ignored


def test_package_json_paths_includes_workspace_packages(tmp_path: Path) -> None:
    root = tmp_path / "app"
    pkg = root / "packages" / "ui"
    pkg.mkdir(parents=True)
    (root / "package.json").write_text(
        json.dumps({"workspaces": ["packages/*"]}),
        encoding="utf-8",
    )
    (pkg / "package.json").write_text("{}", encoding="utf-8")
    paths = package_json_paths(root)
    assert root / "package.json" in paths
    assert pkg / "package.json" in paths


def test_workspace_declares_resolutions_false_without_pins(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"dependencies": {"left-pad": "^1.0.0"}}),
        encoding="utf-8",
    )
    ws = Workspace(
        path=tmp_path,
        git_repo=tmp_path,
        ecosystem="node",
        manager="yarn",
        label="tmp",
    )
    assert _workspace_declares_resolutions(ws) is False


def test_workspace_declares_resolutions_true_with_pins(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"left-pad": "^1.0.0"},
                "resolutions": {"left-pad": "1.0.1"},
            }
        ),
        encoding="utf-8",
    )
    ws = Workspace(
        path=tmp_path,
        git_repo=tmp_path,
        ecosystem="node",
        manager="yarn",
        label="tmp",
    )
    assert _workspace_declares_resolutions(ws) is True


def test_isolated_copy_keeps_nested_workspace_and_drops_skip_dirs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    ws_path = repo / "packages" / "app"
    ws_path.mkdir(parents=True)
    (ws_path / "package.json").write_text("{}", encoding="utf-8")
    skipped = ws_path / "node_modules" / "left-pad"
    skipped.mkdir(parents=True)
    (skipped / "index.js").write_text("module.exports = 1\n", encoding="utf-8")
    dest_root = tmp_path / "copy"
    dest_root.mkdir()
    ws = Workspace(
        path=ws_path,
        git_repo=repo,
        ecosystem="node",
        manager="yarn",
        label="app",
    )
    copied = _copy_yarn_workspace_to_temp(ws, dest_root)
    assert copied == dest_root / "repo" / "packages" / "app"
    assert (copied / "package.json").is_file()
    assert not (copied / "node_modules").exists()
    assert _copy_yarn_workspace_to_temp(ws, dest_root) == copied


def test_yarn_failure_message_uses_stderr_then_appends_a_distinct_output_tail() -> None:
    empty = subprocess.CompletedProcess(["yarn"], 1, stdout="", stderr="")
    assert str(_command_failure("yarn up failed", empty)) == "yarn up failed"

    stderr_only = subprocess.CompletedProcess(["yarn"], 1, stdout="", stderr="boom\n")
    assert str(_command_failure("yarn up failed", stderr_only)) == "boom"

    mixed = subprocess.CompletedProcess(
        ["yarn"], 1, stdout="install log line\n", stderr="error: fail\n"
    )
    msg = str(_command_failure("yarn up failed", mixed))
    assert msg.startswith("error: fail")
    assert "install log line" in msg


def test_yarn_lock_duplicate_ranges_keep_the_highest_resolved_version(tmp_path: Path) -> None:
    lock = tmp_path / "yarn.lock"
    lock.write_text(
        "__metadata:\n"
        "  version: 8\n"
        "\n"
        '"left-pad@npm:^1.0.0":\n'
        "  version: 1.0.1\n"
        '  resolution: "left-pad@npm:1.0.1"\n'
        "\n"
        '"left-pad@npm:^1.3.0":\n'
        "  version: 1.3.0\n"
        '  resolution: "left-pad@npm:1.3.0"\n',
        encoding="utf-8",
    )
    assert _resolved_versions(lock) == {"left-pad": "1.3.0"}


def test_isolated_copy_drops_absolute_symlinks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "package.json").write_text("{}", encoding="utf-8")
    outside = tmp_path / "outside.lock"
    outside.write_text("orig", encoding="utf-8")
    (repo / "yarn.lock").symlink_to(outside)
    (repo / "rel.lock").symlink_to("package.json")
    dest_root = tmp_path / "copy"
    dest_root.mkdir()
    ws = Workspace(path=repo, git_repo=repo, ecosystem="node", manager="yarn", label="r")
    copied = _copy_yarn_workspace_to_temp(ws, dest_root)
    assert not (copied / "yarn.lock").is_symlink()
    assert not (copied / "yarn.lock").exists()
    assert (copied / "rel.lock").is_symlink()


@pytest.mark.parametrize("var_tmp_exists", [True, False])
def test_extraction_root_without_tmpdir_prefers_var_tmp(
    monkeypatch: pytest.MonkeyPatch, var_tmp_exists: bool
) -> None:
    monkeypatch.delenv("TMPDIR", raising=False)
    monkeypatch.setattr(Path, "is_dir", lambda self: var_tmp_exists)
    assert _extraction_root() == ("/var/tmp" if var_tmp_exists else None)
    monkeypatch.setenv("TMPDIR", "/x")
    assert _extraction_root() is None
