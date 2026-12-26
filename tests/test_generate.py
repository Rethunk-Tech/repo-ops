"""A declared [generate] command runs after a bump and its output is committed."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from _run_stubs import stub_discovery

from repo_ops_core.constants import TIMEOUT_VERIFY
from repo_ops_models import RepoBundle, WorkspaceResult
from repo_ops_upgrade import generate as generate_mod
from repo_ops_upgrade import orchestration
from repo_ops_upgrade import run as run_mod
from repo_ops_upgrade.generate import run_generate
from repo_ops_upgrade.post_apply_commit import plan_repo_commit


def test_generate_failure_detail_carries_exit_status_and_output_tail(
    tmp_path: Path, init_git_repo
) -> None:
    init_git_repo(tmp_path, commit=True, filename="package.json", content="{}\n")
    (tmp_path / ".repo-ops.toml").write_text("[generate]\nrun = \"sh -c 'echo boom; exit 3'\"\n")
    detail, _changed = run_generate(tmp_path)
    assert detail is not None
    assert "exited 3" in detail
    assert detail.endswith("boom")


def test_generate_failure_output_is_bounded_to_last_20_lines(tmp_path: Path, init_git_repo) -> None:
    init_git_repo(tmp_path, commit=True, filename="package.json", content="{}\n")
    (tmp_path / ".repo-ops.toml").write_text("[generate]\nrun = \"sh -c 'seq 1 30; exit 3'\"\n")
    detail, _changed = run_generate(tmp_path)
    assert detail is not None
    assert detail.splitlines()[1:] == [str(n) for n in range(11, 31)]


def test_generate_failure_still_reports_written_files(tmp_path: Path, init_git_repo) -> None:
    init_git_repo(tmp_path, commit=True, filename="package.json", content="{}\n")
    (tmp_path / ".repo-ops.toml").write_text(
        "[generate]\nrun = \"sh -c 'echo x > CREDITS; exit 3'\"\n"
    )
    detail, changed = run_generate(tmp_path)
    assert detail is not None
    assert "CREDITS" in changed


@pytest.mark.parametrize(
    ("exc", "prefix"),
    [
        (subprocess.TimeoutExpired("x", TIMEOUT_VERIFY), "generate timed out after"),
        (OSError("nope"), "generate failed:"),
    ],
)
def test_generate_spawn_errors_are_verify_errors(
    tmp_path: Path, monkeypatch, init_git_repo, exc: BaseException, prefix: str
) -> None:
    init_git_repo(tmp_path, commit=True, filename="package.json", content="{}\n")
    (tmp_path / ".repo-ops.toml").write_text('[generate]\nrun = "true"\n')

    def _boom(*_a, **_k):
        raise exc

    monkeypatch.setattr(generate_mod, "run", _boom)
    detail, _changed = run_generate(tmp_path)
    assert detail is not None
    assert detail.startswith(prefix)


def _two_workspace_repo(tmp_path: Path, init_git_repo, make_workspace, generate_run: str):
    init_git_repo(tmp_path, commit=True, filename="package.json", content="{}\n")
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "package.json").write_text("{}\n")
    (tmp_path / ".repo-ops.toml").write_text("[generate]\nrun = " + json.dumps(generate_run) + "\n")
    subprocess.run(
        ["git", "add", "nested/package.json", ".repo-ops.toml"], cwd=tmp_path, check=True
    )
    subprocess.run(["git", "commit", "-qm", "nested+generate"], cwd=tmp_path, check=True)
    wss = [
        make_workspace(tmp_path, label="root"),
        make_workspace(nested, git_repo=tmp_path, label="nested"),
    ]
    bundles = {
        tmp_path: RepoBundle(
            git_repo=tmp_path,
            label="demo",
            workspaces=[WorkspaceResult(workspace=w) for w in wss],
        )
    }
    return wss, bundles


def _process_all(wss) -> list[WorkspaceResult]:
    return [
        orchestration._process_workspace_body(
            WorkspaceResult(workspace=ws),
            do_apply=True,
            do_verify=True,
            allow_dirty=False,
            on_verify_fail="keep",
            repo_started_dirty=False,
        )
        for ws in wss
    ]


def test_generate_runs_per_workspace_and_output_lands_in_commit(
    tmp_path: Path, monkeypatch, init_git_repo, make_workspace
) -> None:
    wss, _bundles = _two_workspace_repo(
        tmp_path, init_git_repo, make_workspace, "sh -c 'echo x >> CREDITS'"
    )

    def _apply(workspace) -> list:
        (workspace.path / "package.json").write_text('{"name":"changed"}\n')
        return []

    monkeypatch.setattr(orchestration.ecosystems, "apply_workspace", _apply)
    monkeypatch.setattr(orchestration, "dispatch_remediations", lambda *_a, **_k: None)
    monkeypatch.setattr(orchestration.verify_mod, "verify_workspace", lambda *_a, **_k: None)
    n_generate = {"n": 0}
    real_generate = orchestration.run_generate

    def _count_generate(repo: Path):
        n_generate["n"] += 1
        return real_generate(repo)

    monkeypatch.setattr(orchestration, "run_generate", _count_generate)

    results = _process_all(wss)
    orchestration.finish_repo_generate(results, do_verify=True)
    assert n_generate["n"] == 2  # once per verified workspace; finish adds none
    assert (tmp_path / "CREDITS").read_text() == "x\nx\n"
    plan = plan_repo_commit(RepoBundle(git_repo=tmp_path, label="demo", workspaces=results))
    assert "CREDITS" in plan.files


def test_generate_failure_fails_each_workspace_verify(
    tmp_path: Path, monkeypatch, init_git_repo, make_workspace, upgrade_args
) -> None:
    wss, bundles = _two_workspace_repo(
        tmp_path, init_git_repo, make_workspace, "sh -c 'echo boom; exit 3'"
    )

    def _apply(workspace) -> list:
        (workspace.path / "package.json").write_text('{"name":"changed"}\n')
        return []

    stub_discovery(monkeypatch, wss, bundles)
    monkeypatch.setattr(orchestration.ecosystems, "apply_workspace", _apply)
    monkeypatch.setattr(orchestration, "dispatch_remediations", lambda *_a, **_k: None)
    monkeypatch.setattr(orchestration.verify_mod, "verify_workspace", lambda *_a, **_k: None)
    n_generate = {"n": 0}
    real_generate = orchestration.run_generate

    def _count_generate(repo: Path):
        n_generate["n"] += 1
        return real_generate(repo)

    monkeypatch.setattr(orchestration, "run_generate", _count_generate)
    monkeypatch.setattr(run_mod, "reinstall_from_lockfile", lambda *a, **kw: True)
    monkeypatch.setattr(
        run_mod.post_apply_commit, "run_post_apply_commits", lambda b, **kw: ([], 0)
    )

    rc = run_mod._run_upgrade_body(
        apply=True,
        args=upgrade_args(no_verify=False, no_commit=True),
        roots=[str(tmp_path)],
    )
    assert rc != 0
    assert n_generate["n"] == 2
    results = bundles[tmp_path].workspaces
    failed = [r for r in results if r.verify_error]
    assert len(failed) == 2
    assert "exited 3" in (failed[0].verify_error or "")


def test_generate_runs_when_last_workspace_skips_before_apply(
    tmp_path: Path, monkeypatch, init_git_repo, make_workspace
) -> None:
    wss, _bundles = _two_workspace_repo(
        tmp_path, init_git_repo, make_workspace, "sh -c 'echo x >> CREDITS'"
    )
    nested = wss[1].path.resolve()
    monkeypatch.setattr(orchestration, "should_exclude", lambda p: Path(p).resolve() == nested)

    def _apply(workspace) -> list:
        (workspace.path / "package.json").write_text('{"name":"changed"}\n')
        return []

    monkeypatch.setattr(orchestration.ecosystems, "apply_workspace", _apply)
    monkeypatch.setattr(orchestration, "dispatch_remediations", lambda *_a, **_k: None)
    monkeypatch.setattr(orchestration.verify_mod, "verify_workspace", lambda *_a, **_k: None)
    n_generate = {"n": 0}
    real_generate = orchestration.run_generate

    def _count_generate(repo: Path):
        n_generate["n"] += 1
        return real_generate(repo)

    monkeypatch.setattr(orchestration, "run_generate", _count_generate)

    results = _process_all(wss)
    orchestration.finish_repo_generate(results, do_verify=True)
    assert n_generate["n"] == 1
    assert (tmp_path / "CREDITS").read_text() == "x\n"
    plan = plan_repo_commit(RepoBundle(git_repo=tmp_path, label="demo", workspaces=results))
    assert "CREDITS" in plan.files


def test_generate_does_not_run_when_every_workspace_skips(
    tmp_path: Path, monkeypatch, init_git_repo, make_workspace
) -> None:
    wss, _bundles = _two_workspace_repo(
        tmp_path, init_git_repo, make_workspace, "sh -c 'echo x >> CREDITS'"
    )
    monkeypatch.setattr(orchestration, "should_exclude", lambda _p: True)
    n_generate = {"n": 0}

    def _count_generate(_repo: Path):
        n_generate["n"] += 1
        return None, set()

    monkeypatch.setattr(orchestration, "run_generate", _count_generate)
    results = _process_all(wss)
    orchestration.finish_repo_generate(results, do_verify=True)
    assert n_generate["n"] == 0
    assert not (tmp_path / "CREDITS").exists()
    assert all(r.status == "skip" for r in results)


def test_generate_runs_after_bump_and_output_lands_in_commit(
    tmp_path: Path, monkeypatch, init_git_repo, make_workspace
) -> None:
    init_git_repo(tmp_path, commit=True, filename="package.json", content="{}\n")
    (tmp_path / ".repo-ops.toml").write_text("[generate]\nrun = \"sh -c 'echo ok > CREDITS'\"\n")
    subprocess.run(["git", "add", ".repo-ops.toml"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "generate"], cwd=tmp_path, check=True)

    def _apply(workspace) -> list:
        (workspace.path / "package.json").write_text('{"name":"changed"}\n')
        return []

    monkeypatch.setattr(orchestration.ecosystems, "apply_workspace", _apply)
    monkeypatch.setattr(orchestration, "dispatch_remediations", lambda *_a, **_k: None)
    monkeypatch.setattr(orchestration.verify_mod, "verify_workspace", lambda *_a, **_k: None)

    result = orchestration._process_workspace_body(
        WorkspaceResult(workspace=make_workspace(tmp_path)),
        do_apply=True,
        do_verify=True,
        allow_dirty=False,
        on_verify_fail="keep",
    )
    orchestration.finish_repo_generate([result], do_verify=True)
    assert result.error is None, result.error
    assert (tmp_path / "CREDITS").read_text() == "ok\n"
    plan = plan_repo_commit(RepoBundle(git_repo=tmp_path, label="demo", workspaces=[result]))
    assert "CREDITS" in plan.files


def test_generated_output_is_verified_before_commit(
    tmp_path: Path, monkeypatch, init_git_repo, make_workspace
) -> None:
    wss, _bundles = _two_workspace_repo(
        tmp_path, init_git_repo, make_workspace, "sh -c 'echo x > CREDITS'"
    )
    checked = []

    def _apply(workspace) -> list:
        (workspace.path / "package.json").write_text('{"name":"changed"}\n')
        return []

    def _verify(workspace, *, owned_edits):
        checked.append((workspace.path, (tmp_path / "CREDITS").exists()))
        if (tmp_path / "CREDITS").exists():
            # An unchanged regeneration is owned by the workspace that first wrote it.
            assert "CREDITS" in owned_edits or workspace.path != tmp_path
            return "credits gate failed"
        return None

    monkeypatch.setattr(orchestration.ecosystems, "apply_workspace", _apply)
    monkeypatch.setattr(orchestration, "dispatch_remediations", lambda *_a, **_k: None)
    monkeypatch.setattr(orchestration.verify_mod, "verify_workspace", _verify)
    results = _process_all(wss)
    orchestration.finish_repo_generate(results, do_verify=True)
    assert checked[-1] == (wss[-1].path, True)
    assert results[-1].verify_error == "credits gate failed"
    plan = plan_repo_commit(RepoBundle(git_repo=tmp_path, label="demo", workspaces=results))
    assert not plan.files
    assert "credits gate failed" in (plan.skipped_reason or "")


def test_generate_runs_without_secret_env(tmp_path: Path, monkeypatch, init_git_repo) -> None:
    init_git_repo(tmp_path, commit=True, filename="package.json", content="{}\n")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_x")
    cmd = json.dumps("sh -c 'test -z \"$GITHUB_TOKEN\" || exit 7'")
    (tmp_path / ".repo-ops.toml").write_text(f"[generate]\nrun = {cmd}\n")
    detail, _changed = run_generate(tmp_path)
    assert detail is None


def test_a_comment_only_generate_run_is_a_no_op(tmp_path: Path, init_git_repo) -> None:
    init_git_repo(tmp_path, commit=True, filename="package.json", content="{}\n")
    (tmp_path / ".repo-ops.toml").write_text('[generate]\nrun = "# noop"\n')
    assert run_generate(tmp_path) == (None, set())


def test_generate_runs_before_a_gate_that_checks_generated_files(
    tmp_path: Path, monkeypatch, init_git_repo, make_workspace
) -> None:
    init_git_repo(tmp_path, commit=True, filename="package.json", content="{}\n")
    (tmp_path / ".repo-ops.toml").write_text("[generate]\nrun = \"sh -c 'echo ok > CREDITS'\"\n")
    subprocess.run(["git", "add", ".repo-ops.toml"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "generate"], cwd=tmp_path, check=True)

    def _apply(workspace) -> list:
        (workspace.path / "package.json").write_text('{"name":"changed"}\n')
        return []

    def _gate(workspace, *, owned_edits):
        ok = (tmp_path / "CREDITS").is_file() and "CREDITS" in owned_edits
        return None if ok else "CREDITS is out of date"

    monkeypatch.setattr(orchestration.ecosystems, "apply_workspace", _apply)
    monkeypatch.setattr(orchestration, "dispatch_remediations", lambda *_a, **_k: None)
    monkeypatch.setattr(orchestration.verify_mod, "verify_workspace", _gate)
    result = orchestration._process_workspace_body(
        WorkspaceResult(workspace=make_workspace(tmp_path)),
        do_apply=True,
        do_verify=True,
        allow_dirty=False,
        on_verify_fail="keep",
    )
    assert result.verify_error is None
    assert result.status != "fail"


@pytest.mark.parametrize("edited_by_another", [False, True])
def test_failed_verify_keeps_its_cause_and_owns_generated_files(
    tmp_path: Path, monkeypatch, init_git_repo, make_workspace, edited_by_another: bool
) -> None:
    wss, _bundles = _two_workspace_repo(
        tmp_path, init_git_repo, make_workspace, "sh -c 'echo new > CREDITS'"
    )
    (tmp_path / "CREDITS").write_text("old\n")
    subprocess.run(["git", "add", "CREDITS"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "credits"], cwd=tmp_path, check=True)

    def _apply(workspace) -> list:
        (workspace.path / "package.json").write_text('{"name":"changed"}\n')
        return []

    def _verify(*_a, **_k) -> str:
        if edited_by_another:
            (tmp_path / "CREDITS").write_text("theirs\n")
        return "site gate exited 1"

    monkeypatch.setattr(orchestration.ecosystems, "apply_workspace", _apply)
    monkeypatch.setattr(orchestration, "dispatch_remediations", lambda *_a, **_k: None)
    monkeypatch.setattr(orchestration.verify_mod, "verify_workspace", _verify)

    result = orchestration._process_workspace_body(
        WorkspaceResult(workspace=wss[0]),
        do_apply=True,
        do_verify=True,
        allow_dirty=False,
        on_verify_fail="revert",
        repo_started_dirty=False,
    )

    assert result.verify_error == "site gate exited 1"
    if edited_by_another:
        assert (result.error or "").startswith("site gate exited 1; ")
        assert result.foreign == ["CREDITS"]
        assert (tmp_path / "CREDITS").read_text() == "theirs\n"
    else:
        assert result.error is None and result.foreign == []
        assert result.reverted_ok
        assert (tmp_path / "CREDITS").read_text() == "old\n"
