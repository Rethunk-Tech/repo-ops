"""A repo a sweep finds dirty stays skipped for every one of its workspaces."""

from __future__ import annotations

from pathlib import Path

import pytest
from _run_stubs import stub_discovery

from repo_ops_models import RepoBundle, Workspace, WorkspaceResult
from repo_ops_upgrade import orchestration as orch_mod
from repo_ops_upgrade import run as run_mod


def test_dirty_repo_is_skipped_for_every_workspace(
    tmp_path: Path, init_git_repo, monkeypatch: pytest.MonkeyPatch, upgrade_args
) -> None:
    init_git_repo(tmp_path, commit=True)
    (tmp_path / "WIP.md").write_text("someone's edit\n")
    wss = [
        Workspace(path=tmp_path, ecosystem="node", manager="npm", git_repo=tmp_path, label=name)
        for name in ("a", "b", "c")
    ]
    bundles = {
        tmp_path: RepoBundle(
            git_repo=tmp_path, label="r", workspaces=[WorkspaceResult(workspace=w) for w in wss]
        )
    }
    stub_discovery(monkeypatch, wss, bundles)
    seen: list[bool] = []

    def _process(wr: WorkspaceResult, **kw) -> WorkspaceResult:
        seen.append(kw["repo_started_dirty"])
        wr.status = "skip"
        return wr

    monkeypatch.setattr(orch_mod, "process_workspace", _process)

    run_mod._run_upgrade_body(apply=True, args=upgrade_args(), roots=[str(tmp_path)], fleet=True)

    assert seen == [True, True, True]
