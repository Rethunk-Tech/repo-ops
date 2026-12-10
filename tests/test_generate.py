"""A declared [generate] command runs after a bump and its output is committed."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from repo_ops_core.constants import TIMEOUT_VERIFY
from repo_ops_models import RepoBundle, WorkspaceResult
from repo_ops_upgrade import generate as generate_mod
from repo_ops_upgrade import orchestration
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


def test_generate_runs_after_bump_and_output_lands_in_commit(
    tmp_path: Path, monkeypatch, init_git_repo, make_workspace
) -> None:
    init_git_repo(tmp_path, commit=True, filename="package.json", content="{}\n")
    (tmp_path / "gen.py").write_text(
        "from pathlib import Path\nPath('CREDITS').write_text('ok\\n')\n"
    )
    (tmp_path / ".repo-ops.toml").write_text(
        "[generate]\nrun = " + json.dumps(f"{sys.executable} gen.py") + "\n"
    )
    subprocess.run(["git", "add", "gen.py", ".repo-ops.toml"], cwd=tmp_path, check=True)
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
        on_verify_fail="report",
    )
    assert (tmp_path / "CREDITS").read_text() == "ok\n"
    plan = plan_repo_commit(RepoBundle(git_repo=tmp_path, label="demo", workspaces=[result]))
    assert "CREDITS" in plan.files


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
