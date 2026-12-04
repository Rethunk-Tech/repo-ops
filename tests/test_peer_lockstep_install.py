"""The install after a peer lockstep runs with lifecycle scripts off."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

from repo_ops_js import workspaces
from repo_ops_models import Workspace


def test_lockstep_install_carries_ignore_scripts(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text("{}")
    ws = Workspace(path=tmp_path, ecosystem="js", manager="npm", git_repo=tmp_path, label="x")
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], *_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with (
        patch.object(workspaces, "peer_lockstep", return_value=[object()]),
        patch.object(workspaces, "member_workspaces", return_value=[]),
        patch.object(workspaces, "run", side_effect=fake_run),
    ):
        workspaces.apply_with_members(ws, lambda *_: [])

    assert calls and all("--ignore-scripts" in c for c in calls)
