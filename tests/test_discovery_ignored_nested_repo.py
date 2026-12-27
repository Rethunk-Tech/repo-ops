"""A git repo nested in a directory its parent ignores is scratch, not a project."""

from __future__ import annotations

import subprocess
from pathlib import Path

from repo_ops_upgrade.discovery import (
    DiscoveryDiagnostics,
    discover_all,
    discover_workspaces_in_root,
    group_by_repo,
    merge_action_only_bundles,
)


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


def test_repo_inside_ignored_dir_with_network_origin_is_scanned(
    tmp_path: Path, init_git_repo
) -> None:
    repo = tmp_path / "parent"
    repo.mkdir()
    init_git_repo(repo)
    (repo / ".gitignore").write_text("tmp/\nkids/\nlocal/\n")
    child = repo / "kids" / "child"
    child.mkdir(parents=True)
    init_git_repo(child)
    subprocess.run(
        ["git", "-C", str(child), "remote", "add", "origin", "git@github.com:o/child.git"],
        check=True,
    )
    (child / "go.mod").write_text("module example.com/child\n\ngo 1.22\n")
    scratch = repo / "tmp" / "scratch"
    scratch.mkdir(parents=True)
    init_git_repo(scratch)
    subprocess.run(
        ["git", "-C", str(scratch), "remote", "add", "origin", "https://github.com/o/s.git"],
        check=True,
    )
    (scratch / "go.mod").write_text("module example.com/s\n\ngo 1.22\n")
    clone = repo / "local" / "clone"
    clone.mkdir(parents=True)
    init_git_repo(clone)
    subprocess.run(["git", "-C", str(clone), "remote", "add", "origin", str(repo)], check=True)
    (clone / "go.mod").write_text("module example.com/clone\n\ngo 1.22\n")

    dirs = {Path(w.path).resolve() for w in discover_all([str(tmp_path)])}

    assert child.resolve() in dirs
    assert clone.resolve() not in dirs
    assert scratch.resolve() not in dirs


def _workflow(repo: Path) -> None:
    wf = repo / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text(
        "on: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@v3\n"
    )


def test_action_only_merge_skips_repo_inside_ignored_dir(tmp_path: Path, init_git_repo) -> None:
    repo = tmp_path / "parent"
    repo.mkdir()
    init_git_repo(repo)
    (repo / ".gitignore").write_text("tmp/\n")
    (repo / "go.mod").write_text("module example.com/parent\n\ngo 1.22\n")
    scratch = repo / "tmp" / "clone"
    scratch.mkdir(parents=True)
    init_git_repo(scratch)
    _workflow(scratch)
    roots = [str(tmp_path)]

    bundles = merge_action_only_bundles(group_by_repo(discover_all(roots), roots), roots)

    assert scratch.resolve() not in bundles
    assert repo.resolve() in bundles


def test_nested_repo_workspace_is_found_once(tmp_path: Path, init_git_repo) -> None:
    repo = tmp_path / "parent"
    repo.mkdir()
    init_git_repo(repo)
    nested = repo / "sub"
    nested.mkdir()
    init_git_repo(nested)
    (nested / "go.mod").write_text("module example.com/sub\n\ngo 1.22\n")

    found = discover_workspaces_in_root(tmp_path, diagnostics=DiscoveryDiagnostics())
    paths = [Path(w.path).resolve() for w in found]

    assert paths == [nested.resolve()]


def test_repo_whose_ignored_dirs_git_cannot_list_is_left_alone(
    tmp_path: Path, init_git_repo
) -> None:
    repo = tmp_path / "parent"
    cache = repo / "tmp" / "crate"
    cache.mkdir(parents=True)
    init_git_repo(repo)
    (repo / ".gitignore").write_text("tmp/\n")
    (cache / "go.mod").write_text("module example.com/cached\n\ngo 1.22\n")
    (repo / ".git" / "index").write_bytes(b"not an index")

    assert discover_all([str(tmp_path)]) == []
