"""A repo dirty only in its own manifests/lockfiles is upgraded, not skipped."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from repo_ops_core import state as state_mod
from repo_ops_models import DIRTY_SKIP_MARKER, RepoBundle, Workspace, WorkspaceResult
from repo_ops_upgrade import inflight, orchestration
from repo_ops_upgrade.post_apply_commit import plan_repo_commit


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path: Path, init_git_repo, monkeypatch: pytest.MonkeyPatch) -> Path:
    state_mod._CACHE = None
    state_mod._DIRTY = False
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    work = tmp_path / "repo"
    work.mkdir()
    init_git_repo(work)
    (work / "package.json").write_text('{"dependencies":{"turbo":"1.0.0"}}\n')
    (work / "bun.lock").write_text("turbo 1.0.0\n")
    (work / "src").mkdir()
    (work / "src" / "index.js").write_text("export const x = 1;\n")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "init")
    return work


def _bump(ws: Workspace) -> list:
    (ws.path / "package.json").write_text('{"dependencies":{"turbo":"2.0.0"}}\n')
    (ws.path / "bun.lock").write_text("turbo 2.0.0\n")
    return []


def _leave_behind(repo: Path, **files: str) -> None:
    """What a run killed after apply leaves: the files and its in-flight record."""
    for name, text in files.items():
        (repo / name.replace("_", ".")).write_text(text)
    rels = [name.replace("_", ".") for name in files]
    inflight.record(repo, {rel: orchestration._hash(repo, rel) for rel in rels})


def _process(repo: Path, *, verify_error: str = "") -> WorkspaceResult:
    ws = Workspace(path=repo, ecosystem="node", manager="bun", git_repo=repo, label="r")
    with (
        patch.object(orchestration, "should_exclude", return_value=False),
        patch.object(orchestration.ecosystems, "apply_workspace", side_effect=_bump),
        patch.object(orchestration, "merge_toolchains", side_effect=lambda c, b, *a: (c, b)),
        patch.object(orchestration, "sync_soup_versions"),
        patch.object(orchestration, "overrides_audit", return_value=[]),
        patch.object(orchestration, "dispatch_remediations"),
        patch.object(orchestration.verify_mod, "verify_workspace", return_value=verify_error),
    ):
        return orchestration.process_workspace(
            WorkspaceResult(workspace=ws),
            do_apply=True,
            do_verify=True,
            allow_dirty=False,
            on_verify_fail="revert",
            emit_progress=False,
        )


def test_manifest_and_lockfile_only_dirt_is_upgraded_and_committed(repo: Path) -> None:
    _leave_behind(
        repo, package_json='{"dependencies":{"turbo":"1.5.0"}}\n', bun_lock="turbo 1.5.0\n"
    )

    out = _process(repo)

    assert out.status == "ok", out.error
    assert out.adopted_dirty == frozenset({"package.json", "bun.lock"})
    assert (repo / "package.json").read_text() == '{"dependencies":{"turbo":"2.0.0"}}\n'
    bundle = RepoBundle(git_repo=repo, label="r", workspaces=[out])
    bundle.pre_dirty = frozenset({"package.json", "bun.lock"})
    plan = plan_repo_commit(bundle)
    assert sorted(plan.files) == ["bun.lock", "package.json"]


def test_source_file_dirt_still_skips_with_marker(repo: Path) -> None:
    (repo / "src" / "index.js").write_text("export const x = 2;\n")

    out = _process(repo)

    assert out.status == "skip"
    assert out.error is not None and DIRTY_SKIP_MARKER in out.error
    assert (repo / "package.json").read_text() == '{"dependencies":{"turbo":"1.0.0"}}\n'


def test_verify_failure_on_adopted_repo_leaves_tree_at_head(repo: Path) -> None:
    _leave_behind(
        repo, package_json='{"dependencies":{"turbo":"1.5.0"}}\n', bun_lock="turbo 1.5.0\n"
    )

    out = _process(repo, verify_error="gate failed")

    assert out.status == "fail"
    assert out.error is not None and "reverted to HEAD" in out.error
    assert _git(repo, "status", "--porcelain") == ""
    assert (repo / "package.json").read_text() == '{"dependencies":{"turbo":"1.0.0"}}\n'
    assert (repo / "bun.lock").read_text() == "turbo 1.0.0\n"


def test_operator_edit_of_a_manifest_is_not_adopted_or_reverted(repo: Path) -> None:
    (repo / "package.json").write_text('{"dependencies":{"turbo":"1.5.0"}}\n')

    out = _process(repo, verify_error="gate failed")

    assert out.status == "skip"
    assert (repo / "package.json").read_text() == '{"dependencies":{"turbo":"1.5.0"}}\n'


def test_hand_edit_after_the_kill_is_not_adopted(repo: Path) -> None:
    _leave_behind(repo, package_json='{"dependencies":{"turbo":"1.5.0"}}\n')
    (repo / "package.json").write_text('{"dependencies":{"turbo":"1.6.0"}}\n')

    assert _process(repo).status == "skip"
    assert (repo / "package.json").read_text() == '{"dependencies":{"turbo":"1.6.0"}}\n'


def test_untracked_go_sum_the_operator_made_survives_a_failed_verify(
    tmp_path: Path, init_git_repo
) -> None:
    work = tmp_path / "gorepo"
    init_git_repo(work, commit=True, filename="go.mod", content="module x\n\ngo 1.21\n")
    (work / "go.sum").write_text("operator-owned\n")
    ws = Workspace(path=work, ecosystem="go", manager="go", git_repo=work, label="g")

    with patch.object(orchestration, "should_exclude", return_value=False):
        out = orchestration.process_workspace(
            WorkspaceResult(workspace=ws),
            do_apply=True,
            do_verify=True,
            allow_dirty=False,
            on_verify_fail="revert",
            emit_progress=False,
        )

    assert out.status == "skip"
    assert (work / "go.sum").read_text() == "operator-owned\n"


def test_adopted_leftovers_with_nothing_written_are_not_committed(repo: Path) -> None:
    leftover = '{"dependencies":{"turbo":"2.0.0"}}\n'
    _leave_behind(repo, package_json=leftover, bun_lock="turbo 2.0.0\n")
    ws = Workspace(path=repo, ecosystem="node", manager="bun", git_repo=repo, label="r")
    with (
        patch.object(orchestration, "should_exclude", return_value=False),
        patch.object(orchestration.ecosystems, "apply_workspace", return_value=[]),
        patch.object(orchestration, "merge_toolchains", side_effect=lambda c, b, *a: (c, b)),
        patch.object(orchestration, "sync_soup_versions"),
        patch.object(orchestration, "overrides_audit", return_value=[]),
        patch.object(orchestration, "dispatch_remediations"),
        patch.object(orchestration, "collect_changes_after_apply", return_value=[]),
    ):
        out = orchestration.process_workspace(
            WorkspaceResult(workspace=ws),
            do_apply=True,
            do_verify=True,
            allow_dirty=False,
            on_verify_fail="revert",
            emit_progress=False,
        )

    assert out.verify_skipped
    bundle = RepoBundle(git_repo=repo, label="r", workspaces=[out])
    bundle.pre_dirty = frozenset({"package.json", "bun.lock"})
    assert plan_repo_commit(bundle).files == []


def test_commit_is_refused_when_a_path_changed_after_apply(repo: Path) -> None:
    out = _process(repo)
    assert out.status == "ok", out.error
    assert out.owned_edits
    bundle = RepoBundle(git_repo=repo, label="r", workspaces=[out])
    assert plan_repo_commit(bundle).files

    (repo / "package.json").write_text('{"dependencies":{"turbo":"2.0.0"}}\n// edit\n')

    plan = plan_repo_commit(bundle)
    assert plan.files == []
    assert plan.skipped_reason is not None and "changed since apply" in plan.skipped_reason


def _detach(repo: Path) -> None:
    _git(repo, "checkout", "-q", "--detach")


def test_detached_head_is_a_dirty_skip_in_a_sweep_and_a_refusal_when_named(repo: Path) -> None:
    _detach(repo)
    ws = Workspace(path=repo, ecosystem="node", manager="bun", git_repo=repo, label="r")

    def run(*, allow_dirty: bool) -> WorkspaceResult:
        with patch.object(orchestration, "should_exclude", return_value=False):
            return orchestration.process_workspace(
                WorkspaceResult(workspace=ws),
                do_apply=True,
                do_verify=False,
                allow_dirty=allow_dirty,
                on_verify_fail="revert",
                emit_progress=False,
            )

    swept = run(allow_dirty=False)
    assert swept.status == "skip" and swept.error and DIRTY_SKIP_MARKER in swept.error
    named = run(allow_dirty=True)
    assert named.status == "fail" and named.error and "detached HEAD" in named.error
    assert (repo / "package.json").read_text() == '{"dependencies":{"turbo":"1.0.0"}}\n'


def _process_named(repo: Path) -> WorkspaceResult:
    ws = Workspace(path=repo, ecosystem="node", manager="bun", git_repo=repo, label="r")
    with (
        patch.object(orchestration, "should_exclude", return_value=False),
        patch.object(orchestration.ecosystems, "apply_workspace", side_effect=_bump),
    ):
        return orchestration.process_workspace(
            WorkspaceResult(workspace=ws),
            do_apply=True,
            do_verify=False,
            allow_dirty=True,
            on_verify_fail="keep",
            emit_progress=False,
        )


def test_named_root_refuses_foreign_tracked_dirt_before_writing(repo: Path) -> None:
    (repo / "src" / "index.js").write_text("export const x = 2;\n")

    out = _process_named(repo)

    assert out.status == "fail"
    assert out.error == "dirty: src/index.js; commit or stash first"
    assert (repo / "package.json").read_text() == '{"dependencies":{"turbo":"1.0.0"}}\n'


def test_named_root_with_manifest_only_dirt_still_applies(repo: Path) -> None:
    (repo / "package.json").write_text('{"dependencies":{"turbo":"1.5.0"}}\n')

    out = _process_named(repo)

    assert out.status == "ok", out.error


def test_go_work_rewritten_by_two_members_still_commits(
    tmp_path: Path, init_git_repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A go.work member a rewrote and member b then rewrote is still a commit."""
    state_mod._CACHE = None
    state_mod._DIRTY = False
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    work = tmp_path / "repo"
    init_git_repo(work)
    for name in ("a", "b"):
        (work / name).mkdir()
        (work / name / "go.mod").write_text(f"module example.com/{name}\n\ngo 1.23\n")
    (work / "go.work").write_text("go 1.22\n\nuse (\n\t./a\n\t./b\n)\n")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "init")

    from repo_ops_core.filesystem import guarded_write, note_write

    wss = [
        Workspace(path=work / n, ecosystem="go", manager="go", git_repo=work, label=n)
        for n in ("a", "b")
    ]

    def _apply(ws: Workspace) -> list:
        if ws.label == "a":
            text = (work / "go.work").read_text()
            guarded_write(work / "go.work", text.replace("1.22", "1.23").encode(), work)
        else:
            # b's own go.work rewrite comes from a subprocess (`go work use`).
            (work / "go.work").write_text((work / "go.work").read_text() + "// b\n")
            note_write(work / "go.work")
        return []

    outs = []
    for ws in wss:
        with (
            patch.object(orchestration, "should_exclude", return_value=False),
            patch.object(orchestration.ecosystems, "apply_workspace", side_effect=_apply),
            patch.object(orchestration, "merge_toolchains", side_effect=lambda c, b, *a: (c, b)),
            patch.object(orchestration, "sync_soup_versions"),
            patch.object(orchestration, "dispatch_remediations"),
            patch.object(orchestration.verify_mod, "verify_workspace", return_value=""),
        ):
            outs.append(
                orchestration.process_workspace(
                    WorkspaceResult(workspace=ws),
                    do_apply=True,
                    do_verify=True,
                    allow_dirty=True,
                    repo_started_dirty=False,
                    on_verify_fail="revert",
                    emit_progress=False,
                )
            )
    bundle = RepoBundle(git_repo=work, label="r", workspaces=outs)
    plan = plan_repo_commit(bundle)
    assert plan.skipped_reason is None, plan.skipped_reason
    assert "go.work" in plan.files


@pytest.mark.skipif(shutil.which("go") is None, reason="go not on PATH")
def test_go_work_use_declares_its_go_work_write(tmp_path: Path) -> None:
    from repo_ops_core.filesystem import begin_write_log, end_write_log
    from repo_ops_go import go as go_mod

    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "go.mod").write_text("module example.com/a\n\ngo 1.23\n")
    (tmp_path / "go.work").write_text("go 1.22\n\nuse ./a\n")
    ws = Workspace(path=tmp_path / "a", ecosystem="go", manager="go", git_repo=tmp_path, label="a")
    go_mod.register_go_work_dir(ws.path, tmp_path)
    begin_write_log()
    go_mod._apply_go_work_directive(ws)
    assert (tmp_path / "go.work").resolve() in end_write_log()


def test_named_root_sibling_manifest_is_not_foreign_dirt(
    tmp_path: Path, init_git_repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Workspace b is not refused because sibling a's package.json is dirty."""
    state_mod._CACHE = None
    state_mod._DIRTY = False
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    work = tmp_path / "multi"
    work.mkdir()
    init_git_repo(work)
    wss = []
    for name in ("a", "b"):
        (work / name).mkdir()
        (work / name / "package.json").write_text('{"dependencies":{"turbo":"1.0.0"}}\n')
        (work / name / "package-lock.json").write_text("{}\n")
        wss.append(
            Workspace(path=work / name, ecosystem="node", manager="npm", git_repo=work, label=name)
        )
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "init")
    (work / "a" / "package.json").write_text('{"dependencies":{"turbo":"2.0.0"}}\n')

    with (
        patch.object(orchestration, "should_exclude", return_value=False),
        patch.object(orchestration.ecosystems, "apply_workspace", return_value=[]),
    ):
        out = orchestration.process_workspace(
            WorkspaceResult(workspace=wss[1]),
            do_apply=True,
            do_verify=False,
            allow_dirty=True,
            on_verify_fail="keep",
            emit_progress=False,
            repo_started_dirty=True,
            repo_workspaces=wss,
        )

    assert out.status == "ok", out.error


def test_inflight_write_does_not_use_a_fixed_tmp_name(tmp_path: Path, init_git_repo) -> None:
    init_git_repo(tmp_path, commit=True)
    path = inflight._file(tmp_path)
    assert path is not None
    path.with_name(path.name + ".tmp").mkdir()
    inflight.record(tmp_path, {"a": "h"})
    assert inflight.load(tmp_path) == {"a": "h"}


def test_inflight_forget_drops_the_path(tmp_path: Path, init_git_repo) -> None:
    init_git_repo(tmp_path, commit=True)
    inflight.record(tmp_path, {"a": "h", "b": "i"})
    inflight.forget(tmp_path, ["a"])
    assert inflight.load(tmp_path) == {"b": "i"}


def test_restore_deletes_a_file_head_never_had_and_resets_one_it_has(repo: Path) -> None:
    (repo / "new.lock").write_text("created by an earlier run\n")
    (repo / "package.json").write_text('{"dependencies":{"turbo":"9.0.0"}}\n')

    assert orchestration._restore_paths_to_head(repo, frozenset({"new.lock", "package.json"}))

    assert not (repo / "new.lock").exists()
    assert (repo / "package.json").read_text() == '{"dependencies":{"turbo":"1.0.0"}}\n'


def test_inflight_ignores_a_non_object_file(tmp_path: Path, init_git_repo) -> None:
    init_git_repo(tmp_path)
    inflight._file(tmp_path).write_text("[1, 2]", encoding="utf-8")
    assert inflight.load(tmp_path) == {}


def test_inflight_without_a_git_dir_is_a_no_op(tmp_path: Path) -> None:
    inflight.record(tmp_path, {"a": "h"})
    inflight.forget(tmp_path, ["a"])
    assert inflight.load(tmp_path) == {}
