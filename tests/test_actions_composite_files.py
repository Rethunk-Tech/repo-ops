"""Composite-action `action.yml`/`action.yaml` files are scanned like workflows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import repo_ops_core.walk as walk
from repo_ops_upgrade import actions
from repo_ops_upgrade.actions import discover_action_files, scan_actions
from repo_ops_upgrade.discovery import _unignored_repos

_V10_2_0 = "cccccccccccccccccccccccccccccccccccccccc"
_V10_1_0 = "dddddddddddddddddddddddddddddddddddddddd"


_COMPOSITE = """\
name: setup-python
description: Set up Python and uv
runs:
  using: composite
  steps:
    - uses: actions/checkout@v4
    - uses: astral-sh/setup-uv@{sha}  # v10.1.0
      shell: bash
"""


def _write_action(path: Path, sha: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_COMPOSITE.format(sha=sha), encoding="utf-8")
    return path


def test_discover_action_files_finds_nested_action_yml(tmp_path: Path) -> None:
    _write_action(tmp_path / "setup-python" / "action.yml", _V10_1_0)
    (tmp_path / "unrelated.txt").write_text("noop", encoding="utf-8")
    found = discover_action_files(tmp_path)
    assert found == [tmp_path / "setup-python" / "action.yml"]


def test_discover_action_files_skips_installed_and_vendored_manifests(tmp_path: Path) -> None:
    """A dependency's or vendored tree's action.yml is not ours to rewrite."""
    real = _write_action(tmp_path / ".github" / "actions" / "local" / "action.yml", _V10_1_0)
    for skipped in (("node_modules", "dep"), (".venv", "lib"), ("vendor", "x")):
        _write_action(tmp_path.joinpath(*skipped) / "action.yml", _V10_1_0)

    assert discover_action_files(tmp_path) == [real]


def test_composite_action_yml_pin_bumps(tmp_path: Path, make_tags_proc: Any, gh_run: Any) -> None:
    """A pinned third-party `uses:` inside a composite action.yml advances like a workflow pin."""
    action = _write_action(tmp_path / "setup-python" / "action.yml", _V10_1_0)
    tags_proc = make_tags_proc(
        f"v10.2.0 {_V10_2_0}",
        f"v10.1.0 {_V10_1_0}",
        f"v10 {_V10_2_0}",
    )

    with gh_run(tags_proc):
        bumps, scanned = scan_actions(tmp_path, apply=True)

    assert scanned == 1
    setup_uv = [b for b in bumps if b.action == "astral-sh/setup-uv"]
    assert len(setup_uv) == 1, bumps
    assert setup_uv[0].workflow == "setup-python/action.yml"
    assert setup_uv[0].latest == _V10_2_0

    text = action.read_text(encoding="utf-8")
    assert f"@{_V10_2_0}" in text
    assert "# v10.2.0" in text


def test_composite_action_under_excluded_glob_is_not_scanned(
    tmp_path: Path, make_tags_proc: Any, gh_run: Any
) -> None:
    """A pin under an excluded workspace glob is neither scanned nor rewritten."""
    action = _write_action(
        tmp_path / ".github" / "test-fixtures" / "broken" / "action.yml", _V10_1_0
    )
    original = action.read_text(encoding="utf-8")
    tags_proc = make_tags_proc(
        f"v10.2.0 {_V10_2_0}",
        f"v10.1.0 {_V10_1_0}",
        f"v10 {_V10_2_0}",
    )

    with gh_run(tags_proc):
        bumps, scanned = scan_actions(
            tmp_path, apply=True, exclude_patterns=[".github/test-fixtures/*"]
        )

    assert scanned == 0
    assert bumps == []
    assert action.read_text(encoding="utf-8") == original


def test_discover_action_files_skips_ignored_dirs_and_nested_checkouts(
    tmp_path: Path, init_git_repo
) -> None:
    init_git_repo(tmp_path)
    (tmp_path / ".gitignore").write_text("tmp/\n")
    real = _write_action(tmp_path / ".github" / "actions" / "x" / "action.yml", _V10_2_0)
    scratch = tmp_path / "tmp" / "clone"
    init_git_repo(scratch)
    _write_action(scratch / ".github" / "actions" / "x" / "action.yml", _V10_2_0)
    nested = tmp_path / "vendored" / "sub"
    init_git_repo(nested)
    _write_action(nested / "action.yml", _V10_2_0)

    assert discover_action_files(tmp_path) == [real]


def test_ignored_dirs_are_listed_once_per_repo_per_run(
    tmp_path: Path, init_git_repo, monkeypatch: Any
) -> None:
    init_git_repo(tmp_path)
    (tmp_path / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    _write_action(tmp_path / "ignored" / "action.yml", _V10_2_0)
    original_run = walk.run
    spawns = 0

    def counting_run(args: list[str], *run_args: Any, **run_kwargs: Any) -> Any:
        nonlocal spawns
        if args[:3] == ["git", "ls-files", "--others"]:
            spawns += 1
        return original_run(args, *run_args, **run_kwargs)

    monkeypatch.setattr(walk, "run", counting_run)
    actions.reset_run_caches()
    try:
        kept = _unignored_repos({"repo": str(tmp_path)})
        assert isinstance(kept[0][1], frozenset)
        assert discover_action_files(tmp_path) == []
        assert spawns == 1

        actions.reset_run_caches()
        assert discover_action_files(tmp_path) == []
        assert spawns == 2
    finally:
        actions.reset_run_caches()
