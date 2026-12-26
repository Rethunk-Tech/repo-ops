"""A failed-verify rollback never touches what another process wrote."""

from __future__ import annotations

import fcntl
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from _git import git
from _run_stubs import stub_discovery

from repo_ops._register import register_all
from repo_ops_models import Change, OwnedEdit, RepoBundle, Workspace, WorkspaceResult
from repo_ops_upgrade import orchestration
from repo_ops_upgrade import orchestration as orch_mod
from repo_ops_upgrade import run as run_mod
from repo_ops_upgrade.post_apply import FAILED_WITH_CHANGES
from repo_ops_upgrade.post_apply_commit import plan_repo_commit
from repo_ops_upgrade.verify import verify_node


def _repo(tmp_path: Path, init_git_repo) -> Workspace:
    init_git_repo(tmp_path)
    for name, text in {
        "package.json": "{}\n",
        "package-lock.json": "{}\n",
        "README.md": "v1\n",
    }.items():
        (tmp_path / name).write_text(text)
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-q", "-m", "init")
    return Workspace(path=tmp_path, ecosystem="node", manager="npm", git_repo=tmp_path, label=".")


def _apply_and_fail_verify(ws: Workspace, during_verify) -> WorkspaceResult:
    root = ws.path

    def _apply(_ws: Workspace) -> None:
        (root / "package.json").write_text('{"dependencies":{"a":"2"}}\n')
        (root / "package-lock.json").write_text('{"a":"2"}\n')

    def _verify(_ws: Workspace, **_kw) -> str:
        during_verify(root)
        return "gate failed"

    register_all()
    with (
        patch("repo_ops_upgrade.orchestration.ecosystems.apply_workspace", side_effect=_apply),
        patch("repo_ops_upgrade.orchestration.dispatch_remediations"),
        patch("repo_ops_upgrade.orchestration.verify_mod.verify_workspace", side_effect=_verify),
    ):
        return orchestration.process_workspace(
            WorkspaceResult(workspace=ws),
            do_apply=True,
            do_verify=True,
            allow_dirty=False,
            on_verify_fail="revert",
        )


def test_concurrent_edits_survive_a_failed_verify_rollback(tmp_path: Path, init_git_repo) -> None:
    ws = _repo(tmp_path, init_git_repo)

    def _agent(root: Path) -> None:
        (root / "README.md").write_text("agent edit\n")
        (root / "new_file.txt").write_text("agent file\n")

    out = _apply_and_fail_verify(ws, _agent)

    assert (tmp_path / "README.md").read_text() == "agent edit\n"
    assert (tmp_path / "new_file.txt").read_text() == "agent file\n"
    assert (tmp_path / "package.json").read_text() == "{}\n"
    assert (tmp_path / "package-lock.json").read_text() == "{}\n"
    assert out.status == "fail"
    assert out.reverted_ok is False
    assert out.verify_fail_disposition == FAILED_WITH_CHANGES
    assert "README.md" in (out.error or "")
    # A new untracked file is indistinguishable from a build's output: not a writer.
    assert "new_file.txt" not in (out.error or "")


def test_an_owned_file_changed_by_someone_else_is_left_alone(tmp_path: Path, init_git_repo) -> None:
    ws = _repo(tmp_path, init_git_repo)

    def _agent(root: Path) -> None:
        (root / "package.json").write_text('{"dependencies":{"a":"2"},"scripts":{"x":"y"}}\n')

    out = _apply_and_fail_verify(ws, _agent)

    assert "scripts" in (tmp_path / "package.json").read_text()
    assert (tmp_path / "package-lock.json").read_text() == "{}\n"
    assert out.verify_fail_disposition == FAILED_WITH_CHANGES
    assert "package.json" in (out.error or "")


def _two_repo_bundles(tmp_path: Path, init_git_repo):
    repo = tmp_path / "flaky"
    repo.mkdir()
    init_git_repo(repo)
    ws = Workspace(path=repo, ecosystem="go", manager="go", git_repo=repo, label="org/flaky")
    return (
        repo,
        ws,
        {
            repo: RepoBundle(
                git_repo=repo, label="org/flaky", workspaces=[WorkspaceResult(workspace=ws)]
            )
        },
    )


def test_retry_is_skipped_when_the_checkout_became_dirty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, init_git_repo, upgrade_args
) -> None:
    repo, ws, bundles = _two_repo_bundles(tmp_path, init_git_repo)
    stub_discovery(monkeypatch, [ws], bundles)
    monkeypatch.setattr(run_mod, "reinstall_from_lockfile", lambda *a, **kw: True)
    monkeypatch.setattr(
        run_mod.post_apply_commit, "run_post_apply_commits", lambda b, **kw: ([], 0)
    )
    calls: list[str] = []

    def _process(wr: WorkspaceResult, **kw) -> WorkspaceResult:
        calls.append(wr.workspace.label)
        wr.status = "fail"
        wr.error = "gate failed"
        (repo / "agent.txt").write_text("someone else's work\n")
        return wr

    monkeypatch.setattr(orch_mod, "process_workspace", _process)

    rc = run_mod._run_upgrade_body(
        apply=True,
        args=upgrade_args(no_verify=False, no_commit=False),
        roots=[str(tmp_path)],
        fleet=True,
    )

    assert rc == 1
    assert calls == ["org/flaky"]
    assert (repo / "agent.txt").exists()
    assert "not retried" in (bundles[repo].workspaces[0].error or "")


def test_a_sibling_made_dirty_mid_bundle_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, init_git_repo, upgrade_args, make_workspace
) -> None:
    repo = tmp_path / "r"
    repo.mkdir()
    init_git_repo(repo)
    wss = [
        make_workspace(repo, ecosystem="go", manager="go", label="r/a"),
        make_workspace(repo, ecosystem="node", manager="npm", label="r/b"),
    ]
    bundles = {
        repo: RepoBundle(
            git_repo=repo, label="r", workspaces=[WorkspaceResult(workspace=w) for w in wss]
        )
    }
    stub_discovery(monkeypatch, wss, bundles)
    monkeypatch.setattr(
        run_mod.post_apply_commit, "run_post_apply_commits", lambda b, **kw: ([], 0)
    )
    started: list[tuple[str, bool | None]] = []

    def _process(wr: WorkspaceResult, **kw) -> WorkspaceResult:
        started.append((wr.workspace.label, kw["repo_started_dirty"]))
        if wr.workspace.label == "r/a":
            (repo / "go.mod").write_text("applied by r/a\n")
        return wr

    monkeypatch.setattr(orch_mod, "process_workspace", _process)
    real_capture = run_mod.capture_worktree_state
    captures: list[int] = []

    def _capture(path: Path):
        state = real_capture(path)
        captures.append(1)
        if len(captures) == 2:  # right after r/a: its own go.mod is expected, this is not
            (repo / "agent.txt").write_text("someone else\n")
        return state

    monkeypatch.setattr(run_mod, "capture_worktree_state", _capture)
    run_mod._run_upgrade_body(
        apply=True,
        args=upgrade_args(no_verify=False, no_commit=False),
        roots=[str(tmp_path)],
        fleet=True,
    )

    assert started == [("r/a", False), ("r/b", True)]


def test_verify_runs_only_gates_a_default_gate_run_runs(tmp_path: Path, make_workspace) -> None:
    (tmp_path / "package.json").write_text("{}")
    listing = json.dumps(
        {
            "gates": [
                {"name": "build"},
                {"name": "gate"},
                {"name": "e2e", "e2e": True, "skipped": True},
                {"name": "perf", "e2e": True, "skipped": True},
            ]
        }
    )
    calls: list[list[str]] = []

    def fake_run(cmd, cwd, timeout=None, env=None, network=True, scrub_auth=False):
        calls.append(cmd)
        if cmd == ["gate", "--json", "record"]:
            return subprocess.CompletedProcess(cmd, 0, stdout='{"fresh": true}', stderr="")
        return subprocess.CompletedProcess(
            cmd, 0, stdout=listing if "--json" in cmd else "", stderr=""
        )

    ws = make_workspace(tmp_path, manager="bun", ecosystem="node", label="demo")
    with (
        patch("repo_ops_upgrade.verify.shutil.which", return_value="/usr/bin/gate"),
        patch("repo_ops_upgrade.verify.run", side_effect=fake_run),
    ):
        assert verify_node(ws) is None

    assert calls[-2] == ["gate", "--ndjson", "--timeout", "0", "--force", "--fuzz"]


def test_named_checkout_never_commits_a_file_the_operator_had_edited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, init_git_repo, upgrade_args, capsys
) -> None:
    ws = _repo(tmp_path, init_git_repo)
    head = git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "package.json").write_text('{"scripts":{"wip":"x"}}\n')
    bundles = {tmp_path: RepoBundle(git_repo=tmp_path, label=".", workspaces=[WorkspaceResult(ws)])}
    stub_discovery(monkeypatch, [ws], bundles)

    def _process(wr: WorkspaceResult, **kw) -> WorkspaceResult:
        before = (tmp_path / "package.json").read_bytes()
        applied = b'{"scripts":{"wip":"x"},"dependencies":{"a":"2"}}\n'
        (tmp_path / "package.json").write_bytes(applied)
        (tmp_path / "package-lock.json").write_text('{"a":"2"}\n')
        wr.changes = [Change("a", "1", "2")]
        wr.owned_edits = {
            "package.json": OwnedEdit(before=before, from_head=False, applied=applied),
            "package-lock.json": OwnedEdit(before=b"{}\n", from_head=True, applied=b'{"a":"2"}\n'),
        }
        return wr

    monkeypatch.setattr(orch_mod, "process_workspace", _process)
    run_mod._run_upgrade_body(
        apply=True,
        args=upgrade_args(no_verify=False, no_commit=False, eco_filter="node"),
        roots=[str(tmp_path)],
        fleet=False,
    )

    assert git(tmp_path, "rev-parse", "HEAD") == head
    assert '"wip"' in (tmp_path / "package.json").read_text()
    assert '"a":"2"' in (tmp_path / "package.json").read_text()
    assert (tmp_path / "package-lock.json").read_text() == '{"a":"2"}\n'
    assert "left uncommitted: your edits in package.json" in capsys.readouterr().out


def test_a_repo_another_apply_holds_is_left_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, init_git_repo, upgrade_args, capsys
) -> None:
    ws = _repo(tmp_path, init_git_repo)
    bundles = {tmp_path: RepoBundle(git_repo=tmp_path, label=".", workspaces=[WorkspaceResult(ws)])}
    stub_discovery(monkeypatch, [ws], bundles)
    processed: list[WorkspaceResult] = []
    monkeypatch.setattr(orch_mod, "process_workspace", lambda wr, **kw: processed.append(wr) or wr)
    git_dir = Path(git(tmp_path, "rev-parse", "--absolute-git-dir").strip())

    with (git_dir / "repo-ops.lock").open("a") as other_run:
        fcntl.flock(other_run, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code = run_mod._run_upgrade_body(
            apply=True,
            args=upgrade_args(no_verify=False, no_commit=False, eco_filter="node"),
            roots=[str(tmp_path)],
            fleet=False,
        )

    assert processed == []
    assert code == 1
    assert "another repo-ops apply" in capsys.readouterr().err


def test_a_verify_failure_with_a_foreign_writer_is_not_blamed_on_the_bump(
    tmp_path: Path, init_git_repo
) -> None:
    ws = _repo(tmp_path, init_git_repo)

    out = _apply_and_fail_verify(ws, lambda root: (root / "README.md").write_text("agent\n"))

    assert (out.error or "").startswith(
        f"{out.verify_error}; verify ran while another writer changed: README.md"
    )


def test_build_output_created_by_a_failing_verify_is_not_a_foreign_writer(
    tmp_path: Path, init_git_repo
) -> None:
    ws = _repo(tmp_path, init_git_repo)

    def _build(root: Path) -> None:
        (root / "dist").mkdir()
        (root / "dist" / "out.js").write_text("built\n")

    out = _apply_and_fail_verify(ws, _build)

    assert "another writer" not in (out.error or "")
    assert out.foreign == []


@pytest.mark.parametrize("owned", [True, False])
def test_verify_owned_lockfile_is_not_a_concurrent_writer(
    tmp_path: Path, init_git_repo, owned: bool
) -> None:
    ws = _repo(tmp_path, init_git_repo)
    lock = tmp_path / "layers" / "ast-grep.lock.json"
    lock.parent.mkdir()
    lock.write_text("old\n")
    (tmp_path / ".repo-ops.toml").write_text(
        'verify_owned = ["layers/*.lock.json"]\n' if owned else "verify_owned = []\n"
    )
    git(tmp_path, "add", "layers/ast-grep.lock.json", ".repo-ops.toml")
    git(tmp_path, "commit", "-q", "-m", "add lock")

    out = _apply_and_fail_verify(ws, lambda root: lock.write_text("verified\n"))

    assert lock.read_text() == "verified\n"
    assert out.reverted_ok is owned
    assert ("layers/ast-grep.lock.json" in (out.error or "")) is not owned
    assert ("layers/ast-grep.lock.json" in out.foreign) is not owned


def test_verify_owned_files_are_committed_only_when_apply_touched_them(
    tmp_path: Path, init_git_repo
) -> None:
    ws = _repo(tmp_path, init_git_repo)
    (tmp_path / ".repo-ops.toml").write_text('verify_owned = ["package*.json"]\n')
    git(tmp_path, "add", ".repo-ops.toml")
    git(tmp_path, "commit", "-q", "-m", "config")
    (tmp_path / "package.json").write_text("update\n")
    (tmp_path / "package-lock.json").write_text("verify\n")
    wr = WorkspaceResult(workspace=ws, changes=[Change("a", "1", "2")])
    wr.owned_edits = {
        "package.json": OwnedEdit(before=b"{}\n", from_head=True, applied=b"update\n")
    }
    plan = plan_repo_commit(RepoBundle(git_repo=tmp_path, label=".", workspaces=[wr]))
    assert plan.files == ["package.json"]
    wr.owned_edits = {}
    assert plan_repo_commit(RepoBundle(git_repo=tmp_path, label=".", workspaces=[wr])).files == []


def test_passing_verify_can_rewrite_a_verify_owned_update(tmp_path: Path, init_git_repo) -> None:
    ws = _repo(tmp_path, init_git_repo)
    (tmp_path / ".repo-ops.toml").write_text('verify_owned = ["package-lock.json"]\n')
    git(tmp_path, "add", ".repo-ops.toml")
    git(tmp_path, "commit", "-q", "-m", "config")

    def apply(_ws: Workspace) -> None:
        (tmp_path / "package-lock.json").write_text("updated\n")

    def verify(_ws: Workspace, **_kw) -> None:
        (tmp_path / "package-lock.json").write_text("verified\n")

    register_all()
    with (
        patch("repo_ops_upgrade.orchestration.ecosystems.apply_workspace", side_effect=apply),
        patch("repo_ops_upgrade.orchestration.dispatch_remediations"),
        patch("repo_ops_upgrade.orchestration.verify_mod.verify_workspace", side_effect=verify),
    ):
        out = orchestration.process_workspace(
            WorkspaceResult(workspace=ws), do_apply=True, do_verify=True, allow_dirty=False
        )
    assert out.status == "ok"
    plan = plan_repo_commit(RepoBundle(git_repo=tmp_path, label=".", workspaces=[out]))
    assert plan.files == ["package-lock.json"]


def test_concurrent_edit_during_apply_is_foreign_not_owned(tmp_path: Path, init_git_repo) -> None:
    ws = _repo(tmp_path, init_git_repo)
    root = ws.path

    def _apply(_ws: Workspace) -> None:
        (root / "package.json").write_text('{"dependencies":{"a":"2"}}\n')
        (root / "package-lock.json").write_text('{"a":"2"}\n')
        (root / "README.md").write_text("agent edit\n")

    register_all()
    with (
        patch("repo_ops_upgrade.orchestration.ecosystems.apply_workspace", side_effect=_apply),
        patch("repo_ops_upgrade.orchestration.dispatch_remediations"),
        patch("repo_ops_upgrade.orchestration.verify_mod.verify_workspace", return_value=None),
    ):
        out = orchestration.process_workspace(
            WorkspaceResult(workspace=ws),
            do_apply=True,
            do_verify=True,
            allow_dirty=False,
            on_verify_fail="revert",
        )

    assert sorted(out.owned_edits) == ["package-lock.json", "package.json"]
    assert out.foreign == ["README.md"]
    assert out.to_json()["foreign"] == ["README.md"]
    assert (root / "README.md").read_text() == "agent edit\n"


@pytest.mark.parametrize(
    ("manager", "ecosystem", "manifest", "lockfile"),
    [
        ("poetry", "python", "pyproject.toml", "poetry.lock"),
        ("pdm", "python", "pyproject.toml", "pdm.lock"),
        ("pipenv", "python", "Pipfile", "Pipfile.lock"),
        ("deno", "deno", "deno.json", "deno.lock"),
        ("go", "go", "go.work", "go.sum"),
    ],
)
def test_a_manifest_written_by_the_package_manager_is_owned(
    tmp_path: Path,
    init_git_repo,
    manager: str,
    ecosystem: str,
    manifest: str,
    lockfile: str,
    make_workspace,
) -> None:
    init_git_repo(tmp_path)
    for name in (manifest, lockfile):
        (tmp_path / name).write_text("v1\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-q", "-m", "init")
    ws = make_workspace(tmp_path, ecosystem=ecosystem, manager=manager, label=".")

    def _apply(_ws: Workspace) -> None:
        # A subprocess (poetry add, deno outdated, ...) writes without guarded_write.
        (tmp_path / manifest).write_text("v2\n")
        (tmp_path / lockfile).write_text("v2\n")

    register_all()
    with (
        patch("repo_ops_upgrade.orchestration.ecosystems.apply_workspace", side_effect=_apply),
        patch("repo_ops_upgrade.orchestration.dispatch_remediations"),
        patch("repo_ops_upgrade.orchestration.verify_mod.verify_workspace", return_value=None),
    ):
        out = orchestration.process_workspace(
            WorkspaceResult(workspace=ws),
            do_apply=True,
            do_verify=True,
            allow_dirty=False,
            on_verify_fail="revert",
        )

    assert sorted(out.owned_edits) == sorted([manifest, lockfile])
    assert out.foreign == []
