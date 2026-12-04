"""run._dirty_paths shares the porcelain parser, including renames."""

from __future__ import annotations

import subprocess
from pathlib import Path

from repo_ops_upgrade.run import _dirty_paths


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_rename_reports_only_the_new_path(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "old-name.txt").write_text("x\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "init")
    _git(tmp_path, "mv", "old-name.txt", "new-name.txt")
    assert _dirty_paths(tmp_path) == {"new-name.txt"}
