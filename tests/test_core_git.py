"""Direct unit tests for repo_ops_core.git helpers."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from repo_ops_core.git import git_repo_for, github_owner_repo, is_git_dirty, run_git
from repo_ops_core.process import run


def test_git_repo_for_finds_repo_root(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    nested = repo / "pkg" / "src"
    nested.mkdir(parents=True)

    assert git_repo_for(nested) == repo.resolve()
    assert git_repo_for(repo) == repo.resolve()


def test_git_repo_for_returns_none_outside_repo(tmp_path: Path) -> None:
    orphan = tmp_path / "orphan"
    orphan.mkdir()
    assert git_repo_for(orphan) is None


def test_git_repo_for_path_dot_self_reference(tmp_path: Path) -> None:
    """A worktree whose path is the repo root (path=.) still resolves."""
    repo = tmp_path / "umbrella"
    (repo / ".git").mkdir(parents=True)
    assert git_repo_for(repo / ".") == repo.resolve()


def test_run_git_treats_pathspec_magic_names_literally(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "f").write_text("root")
    (tmp_path / ":(top)f").write_text("odd")

    run_git(tmp_path, "add", "--", ":(top)f")

    staged = run_git(tmp_path, "diff", "--cached", "--name-only").stdout.split()
    assert staged == [":(top)f"]


def test_process_run_git_treats_pathspec_magic_names_literally(tmp_path: Path) -> None:
    from repo_ops_core.process import run

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "f").write_text("root")
    (tmp_path / ":(top)f").write_text("odd")

    run(["git", "add", "--", ":(top)f"], tmp_path)

    assert run(["git", "diff", "--cached", "--name-only"], tmp_path).stdout.split() == [":(top)f"]


@pytest.mark.parametrize("operation", ["bisect", "rebase"])
def test_is_git_dirty_counts_an_operation_in_progress(
    tmp_path: Path, init_git_repo, operation: str
) -> None:
    """A clean tree mid-rebase or mid-bisect is not a branch to commit onto."""
    init_git_repo(tmp_path, commit=True)
    (tmp_path / "README.md").write_text("two\n")
    subprocess.run(["git", "commit", "-qam", "two"], cwd=tmp_path, check=True)
    assert not is_git_dirty(tmp_path)
    if operation == "bisect":
        cmd = ["git", "bisect", "start", "HEAD", "HEAD~1"]
    else:
        cmd = ["git", "rebase", "-q", "-i", "HEAD~1"]
    env = {**os.environ, "GIT_SEQUENCE_EDITOR": "sed -i s/^pick/edit/"}
    subprocess.run(cmd, cwd=tmp_path, check=True, capture_output=True, env=env)
    assert run_git(tmp_path, "status", "--porcelain").stdout == ""
    assert is_git_dirty(tmp_path)


def test_github_owner_repo_accepts_ssh_url_with_port() -> None:
    assert github_owner_repo("ssh://git@github.com:22/owner/repo.git") == "owner/repo"
    assert github_owner_repo("ssh://git@github.com/owner/repo.git") == "owner/repo"


def test_run_git_missing_cwd_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        run_git(tmp_path / "gone", "status")


def test_is_git_dirty_on_timeout_and_failed_marker_lookup(tmp_path: Path) -> None:
    from unittest.mock import MagicMock, patch

    ok = MagicMock(returncode=0, stdout="")
    bad = MagicMock(returncode=128, stdout="")
    with patch("repo_ops_core.git.run_git", side_effect=subprocess.TimeoutExpired("git", 1)):
        assert is_git_dirty(tmp_path) is True
    with patch("repo_ops_core.git.run_git", side_effect=[ok, bad]):
        assert is_git_dirty(tmp_path) is True


def test_non_utf8_output_does_not_raise(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    alias = ("-c", "alias.raw=!printf '\\377ok'", "raw")

    assert run_git(tmp_path, *alias).stdout == "\ufffdok"
    assert run(["git", *alias], tmp_path).stdout == "\ufffdok"
