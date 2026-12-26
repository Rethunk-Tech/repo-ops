"""Every plan/apply writes its transcript and JSON report into a run dir."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest.mock import patch

from repo_ops._register import register_all
from repo_ops_core.filesystem import new_run_dir
from repo_ops_upgrade.run import main_apply, main_plan


def _npm_repo(root: Path, init_git_repo) -> None:
    init_git_repo(root)
    (root / "package.json").write_text('{"name":"root","packageManager":"npm@10.0.0"}')
    (root / "package-lock.json").write_text("{}")


def test_plan_writes_log_and_report_and_prints_paths_last(
    tmp_path: Path, capsys, init_git_repo, run_dir: Path
) -> None:
    repo = tmp_path / "repo"
    _npm_repo(repo, init_git_repo)
    register_all()
    with patch(
        "repo_ops_upgrade.run.orchestration.process_workspace", side_effect=lambda wr, **_: wr
    ):
        rc = main_plan([str(repo)])

    last = capsys.readouterr().out.strip().splitlines()[-1]
    assert last == f"repo-ops: log {run_dir / 'log'}  report {run_dir / 'report.json'}"
    report = json.loads((run_dir / "report.json").read_text())
    assert report["mode"] == "plan"
    assert report["exit_code"] == rc
    assert "exit_code:" in (run_dir / "log").read_text()


def test_apply_report_keeps_colocated_npm_and_container(
    tmp_path: Path, init_git_repo, run_dir: Path
) -> None:
    """Two WorkspaceResults sharing a path both survive result reconciliation."""
    _npm_repo(tmp_path, init_git_repo)
    (tmp_path / "Dockerfile").write_text("FROM alpine:3.19\n")
    register_all()

    def _stamp(wr, **_kwargs):
        wr.status = "ok"
        wr.error = f"processed:{wr.workspace.manager}"
        return wr

    with patch("repo_ops_upgrade.run.orchestration.process_workspace", side_effect=_stamp):
        rc = main_apply([str(tmp_path), "--no-commit"])

    assert rc == 0
    payload = json.loads((run_dir / "report.json").read_text())
    by_manager = {ws["manager"]: ws for repo in payload["repos"] for ws in repo["workspaces"]}
    assert by_manager["npm"]["error"] == "processed:npm"
    assert by_manager["container"]["error"] == "processed:container"


def test_run_dirs_keep_fresh_runs_and_prune_old_ones(tmp_path: Path, monkeypatch) -> None:
    """Concurrent runs must survive each other's prune; an aged one still goes."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr("repo_ops_core.filesystem._RUNS_KEPT", 2)
    runs = tmp_path / "repo-ops" / "runs"
    stale = runs / "20200101T000000.000000Z-plan"
    stale.mkdir(parents=True)
    old = time.time() - 2 * 60 * 60
    os.utime(stale, (old, old))

    made = [new_run_dir("plan") for _ in range(3)]

    assert sorted(runs.iterdir()) == sorted(made)


def test_prune_removes_dead_run_env_but_keeps_a_live_one(tmp_path: Path) -> None:
    from repo_ops_core.filesystem import _RUNS_GRACE_S, _prune_runs

    dead = tmp_path / "20200101T000000.000000Z-999999999-plan"
    live = tmp_path / f"20200101T000000.000000Z-{os.getpid()}-plan"
    for d in (dead, live):
        (d / "env").mkdir(parents=True)
        (d / "env" / "npmrc").write_text("_authToken=t")
        past = time.time() - _RUNS_GRACE_S - 60
        os.utime(d, (past, past))
    _prune_runs(tmp_path)
    assert not (dead / "env").exists()
    assert (live / "env" / "npmrc").exists()


def test_prune_keeps_run_env_when_pid_probe_is_denied(tmp_path: Path, monkeypatch) -> None:
    from repo_ops_core.filesystem import _prune_runs

    run = tmp_path / "20200101T000000.000000Z-424242-plan"
    env = run / "env"
    env.mkdir(parents=True)
    (env / "npmrc").write_text("_authToken=t")

    def deny_pid_probe(_pid: int, _signal: int) -> None:
        raise PermissionError

    monkeypatch.setattr("repo_ops_core.filesystem.os.kill", deny_pid_probe)
    _prune_runs(tmp_path)

    assert run.is_dir()
    assert (env / "npmrc").is_file()


def test_prune_enforces_hard_cap_without_removing_live_runs(tmp_path: Path, monkeypatch) -> None:
    from repo_ops_core.filesystem import _prune_runs

    monkeypatch.setattr("repo_ops_core.filesystem._RUNS_KEPT", 2)
    monkeypatch.setattr("repo_ops_core.filesystem._RUNS_HARD_CAP", 4, raising=False)
    live = tmp_path / f"000-{os.getpid()}-plan"
    live.mkdir()
    dead = [tmp_path / f"{i:03}-999999999-plan" for i in range(1, 6)]
    for run in dead:
        run.mkdir()
    _prune_runs(tmp_path)
    assert live.exists()
    assert not dead[0].exists()
    assert not dead[1].exists()
    assert all(run.exists() for run in dead[2:])


def test_plans_never_evict_an_apply_run(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr("repo_ops_core.filesystem._RUNS_KEPT", 1)
    monkeypatch.setattr("repo_ops_core.filesystem._RUNS_HARD_CAP", 2)
    runs = tmp_path / "repo-ops" / "runs"
    apply = runs / "20200101T000000.000000Z-apply"
    apply.mkdir(parents=True)
    for i in range(4):
        (runs / f"20200102T00000{i}.000000Z-plan").mkdir()
    new_run_dir("plan")
    assert apply.is_dir()
