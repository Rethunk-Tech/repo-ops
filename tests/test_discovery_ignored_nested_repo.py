"""A git repo nested in a directory its parent ignores is scratch, not a project."""

from __future__ import annotations

from pathlib import Path

from repo_ops_upgrade.discovery import discover_all


def test_repo_inside_ignored_dir_is_not_scanned(tmp_path: Path, init_git_repo) -> None:
    repo = tmp_path / "parent"
    repo.mkdir()
    init_git_repo(repo)
    (repo / ".gitignore").write_text("tmp/\n")
    (repo / "go.mod").write_text("module example.com/parent\n\ngo 1.22\n")
    scratch = repo / "tmp" / "clone"
    scratch.mkdir(parents=True)
    init_git_repo(scratch)
    (scratch / "go.mod").write_text("module example.com/scratch\n\ngo 1.22\n")

    dirs = {Path(w.path).resolve() for w in discover_all([str(tmp_path)])}

    assert repo.resolve() in dirs
    assert scratch.resolve() not in dirs
