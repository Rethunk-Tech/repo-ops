"""run._dirty_paths shares the porcelain parser, including renames."""

from __future__ import annotations

from pathlib import Path

from _git import git

from repo_ops_upgrade.run import _dirty_paths


def test_rename_reports_only_the_new_path(tmp_path: Path, init_git_repo) -> None:
    init_git_repo(tmp_path)
    (tmp_path / "old-name.txt").write_text("x\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "init")
    git(tmp_path, "mv", "old-name.txt", "new-name.txt")
    assert _dirty_paths(tmp_path) == {"new-name.txt"}
