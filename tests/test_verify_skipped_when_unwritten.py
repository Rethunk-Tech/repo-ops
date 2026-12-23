"""Verify runs for an upgrade this run made, and not for one it did not."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from repo_ops_models import WorkspaceResult
from repo_ops_upgrade import orchestration


def _run(monkeypatch: Any, ws: Any, *, writes: str | None) -> tuple[WorkspaceResult, list[str]]:
    verified: list[str] = []

    def _apply(workspace: Any) -> list:
        if writes is not None:
            (Path(workspace.path) / "package.json").write_text(writes, encoding="utf-8")
        return []

    monkeypatch.setattr(orchestration.ecosystems, "apply_workspace", _apply)
    monkeypatch.setattr(orchestration, "dispatch_remediations", lambda *a, **k: None)
    monkeypatch.setattr(
        orchestration.verify_mod,
        "verify_workspace",
        lambda w, **_k: verified.append(str(w.path)) or None,
    )
    result = orchestration._process_workspace_body(
        WorkspaceResult(workspace=ws),
        do_apply=True,
        do_verify=True,
        allow_dirty=False,
        on_verify_fail="report",
    )
    return result, verified


def test_verify_is_skipped_when_the_apply_wrote_nothing(
    tmp_path, monkeypatch, init_git_repo, make_workspace
):
    init_git_repo(tmp_path, commit=True, filename="package.json", content="{}\n")
    ws = make_workspace(tmp_path)
    result, verified = _run(monkeypatch, ws, writes=None)
    assert verified == []
    assert result.verify_skipped is True


def test_verify_runs_when_gitignored_lockfile_changed(
    tmp_path, monkeypatch, init_git_repo, make_workspace
):
    """A gitignored lockfile is invisible to porcelain but still a write."""
    init_git_repo(tmp_path, commit=True, filename="Cargo.toml", content="[package]\nname='x'\n")
    (tmp_path / ".gitignore").write_text("Cargo.lock\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "ignore"], cwd=tmp_path, check=True)
    (tmp_path / "Cargo.lock").write_text("old\n", encoding="utf-8")
    ws = make_workspace(tmp_path, ecosystem="rust", manager="rust")
    verified: list[str] = []

    def _apply(workspace):
        (workspace.path / "Cargo.lock").write_text("new\n", encoding="utf-8")
        return []

    monkeypatch.setattr(orchestration.ecosystems, "apply_workspace", _apply)
    monkeypatch.setattr(orchestration, "dispatch_remediations", lambda *a, **k: None)
    monkeypatch.setattr(
        orchestration.verify_mod,
        "verify_workspace",
        lambda w, **_k: verified.append(str(w.path)) or None,
    )
    result = orchestration._process_workspace_body(
        WorkspaceResult(workspace=ws),
        do_apply=True,
        do_verify=True,
        allow_dirty=False,
        on_verify_fail="report",
    )
    assert verified == [str(tmp_path)]
    assert result.verify_skipped is False
    assert "Cargo.lock" in result.owned_edits


def test_verify_runs_when_the_apply_wrote_a_file(
    tmp_path, monkeypatch, init_git_repo, make_workspace
):
    init_git_repo(tmp_path, commit=True, filename="package.json", content="{}\n")
    ws = make_workspace(tmp_path)
    result, verified = _run(monkeypatch, ws, writes='{"name":"changed"}\n')
    assert verified == [str(tmp_path)]
    assert result.verify_skipped is False


def test_deferred_verify_sees_every_sibling_workspace_applied(
    tmp_path, monkeypatch, init_git_repo, make_workspace
):
    """Verify passes only with both siblings' edits present, so it must wait for both."""
    init_git_repo(tmp_path, commit=True, filename="a.txt", content="0\n")
    (tmp_path / "b.txt").write_text("0\n", encoding="utf-8")
    subprocess.run(["git", "add", "b.txt"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "b"], cwd=tmp_path, check=True)
    sub_a, sub_b = tmp_path / "a", tmp_path / "b2"
    sub_a.mkdir()
    sub_b.mkdir()
    wss = [make_workspace(sub_a), make_workspace(sub_b)]

    def _apply(workspace: Any) -> list:
        name = "a.txt" if workspace.path == sub_a else "b.txt"
        (tmp_path / name).write_text("1\n", encoding="utf-8")
        return []

    def _verify(_w: Any, **_k: Any) -> str | None:
        both = all((tmp_path / n).read_text() == "1\n" for n in ("a.txt", "b.txt"))
        return None if both else "needs both workspaces"

    monkeypatch.setattr(orchestration.ecosystems, "apply_workspace", _apply)
    monkeypatch.setattr(orchestration, "dispatch_remediations", lambda *a, **k: None)
    monkeypatch.setattr(orchestration.verify_mod, "verify_workspace", _verify)
    pending: list = []
    results = [
        orchestration._process_workspace_body(
            WorkspaceResult(workspace=ws),
            do_apply=True,
            do_verify=True,
            allow_dirty=True,
            on_verify_fail="report",
            deferred_verify=pending,
            check_foreign=ws is wss[0],
        )
        for ws in wss
    ]
    assert len(pending) == 2
    assert all(r.verify_error is None for r in results)
    for run in pending:
        run()
    assert all(r.status != "fail" and r.verify_error is None for r in results)


def test_a_failed_deferred_verify_does_not_blame_a_sibling_workspace(
    tmp_path, monkeypatch, init_git_repo, make_workspace
):
    """A sibling applied before the verify ran, so its edit is this run's, not another writer's."""
    init_git_repo(tmp_path, commit=True, filename="a.txt", content="0\n")
    wss = [
        make_workspace(tmp_path / name, ecosystem="node", manager="npm", git_repo=tmp_path)
        for name in ("a", "b")
    ]
    for ws in wss:
        ws.path.mkdir()
        (ws.path / "package.json").write_text("{}\n", encoding="utf-8")
    subprocess.run(["git", "add", "a", "b"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "b"], cwd=tmp_path, check=True)

    def _apply(workspace: Any) -> list:
        (workspace.path / "package.json").write_text('{"name":"x"}\n', encoding="utf-8")
        return []

    monkeypatch.setattr(orchestration.ecosystems, "apply_workspace", _apply)
    monkeypatch.setattr(orchestration, "dispatch_remediations", lambda *a, **k: None)
    monkeypatch.setattr(orchestration.verify_mod, "verify_workspace", lambda *a, **k: "boom")
    pending: list = []
    results = [
        orchestration._process_workspace_body(
            WorkspaceResult(workspace=ws),
            do_apply=True,
            do_verify=True,
            allow_dirty=False,
            on_verify_fail="revert",
            repo_started_dirty=False,
            deferred_verify=pending,
        )
        for ws in wss
    ]
    pending[0]()
    assert results[0].verify_error == "boom"
    assert results[0].foreign == []
    assert "another writer" not in (results[0].error or "")
    assert (wss[0].path / "package.json").read_text() == "{}\n"
