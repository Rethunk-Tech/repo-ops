"""Apply-run decision helpers: actionable work, exit code, sibling rollback."""

from __future__ import annotations

from pathlib import Path

import pytest

from repo_ops_models import ActionBump, Change, OwnedEdit, RepoBundle, Workspace, WorkspaceResult
from repo_ops_upgrade.post_apply import capture_worktree_state
from repo_ops_upgrade.run import _has_actionable_work, _resolve_exit_code, _rollback_vetoed_repo


def _ws(tmp_path: Path) -> Workspace:
    return Workspace(
        path=tmp_path, ecosystem="node", manager="npm", git_repo=tmp_path, label="demo"
    )


def _bundles(
    tmp_path: Path,
    *,
    wr: WorkspaceResult | None = None,
    actions: list[ActionBump] | None = None,
) -> dict[Path, RepoBundle]:
    return {
        tmp_path: RepoBundle(
            git_repo=tmp_path,
            label="demo",
            workspaces=[] if wr is None else [wr],
            actions=actions or [],
        )
    }


@pytest.mark.parametrize(
    ("wr_kwargs", "actions", "expected"),
    [
        ({}, [], False),
        ({"status": "skip"}, [], False),
        ({"status": "fail"}, [], True),
        ({"changes": [Change("pkg", "1", "2")]}, [], True),
        ({"remediations": [{"hook": "biome", "status": "applied"}]}, [], True),
        (
            {},
            [ActionBump("ci.yml", "actions/checkout", "v3", "v4", status="fail")],
            True,
        ),
        (
            {},
            [
                ActionBump(
                    "ci.yml",
                    "actions/checkout",
                    "v3",
                    "v4",
                    detail="report only: SHA-pinned, not auto-applied",
                )
            ],
            False,
        ),
        (
            {},
            [ActionBump("ci.yml", "actions/checkout", "v3", "v4")],
            True,
        ),
        (
            {},
            [ActionBump("ci.yml", "actions/checkout", "v4", "v4")],
            False,
        ),
        (
            {},
            [ActionBump("ci.yml", "(actionlint)", "", "", status="warn", detail="SC2086")],
            False,
        ),
        (
            {},
            [ActionBump("ci.yml", "actions/checkout", "v4", "v4", status="policy")],
            False,
        ),
    ],
    ids=(
        "clean-ok",
        "skip",
        "workspace-fail",
        "changes",
        "remediations",
        "action-fail",
        "action-report-only",
        "action-pin-behind",
        "action-current",
        "actionlint-warn-only",
        "action-policy-only",
    ),
)
def test_has_actionable_work(
    tmp_path: Path,
    wr_kwargs: dict,
    actions: list[ActionBump],
    expected: bool,
) -> None:
    wr = WorkspaceResult(workspace=_ws(tmp_path), **wr_kwargs)
    assert _has_actionable_work(_bundles(tmp_path, wr=wr, actions=actions)) is expected


@pytest.mark.parametrize(
    ("status", "apply", "expected"),
    [
        ("ok", True, 0),
        ("ok", False, 0),
        ("fail", True, 1),
        ("fail", False, 3),
        ("changes", False, 1),
        ("changes", True, 0),
    ],
    ids=(
        "apply-clean",
        "plan-clean",
        "apply-fail",
        "plan-fail",
        "plan-actionable",
        "apply-actionable",
    ),
)
def test_resolve_exit_code(tmp_path: Path, status: str, apply: bool, expected: int) -> None:
    kwargs: dict = {}
    if status == "fail":
        kwargs["status"] = "fail"
    elif status == "changes":
        kwargs["changes"] = [Change("pkg", "1", "2")]
    bundles = _bundles(tmp_path, wr=WorkspaceResult(workspace=_ws(tmp_path), **kwargs))
    assert (
        _resolve_exit_code(bundles, apply=apply, has_actionable_work=_has_actionable_work(bundles))
        == expected
    )


@pytest.mark.parametrize(
    ("fail_disposition", "skip_sibling"),
    [
        (None, False),
        ("FAILED_CLEAN", False),
        (None, True),
    ],
    ids=("fail-rolls-siblings", "verify-fail-left-alone", "skip-left-alone"),
)
def test_rollback_vetoed_repo(
    tmp_path: Path,
    init_git_repo,
    fail_disposition: str | None,
    skip_sibling: bool,
) -> None:
    """Passing siblings of a failed workspace revert; skip/verify-fail do not."""
    init_git_repo(tmp_path, commit=True, filename="package-lock.json", content="{}\n")
    lock = tmp_path / "package-lock.json"
    original = lock.read_bytes()
    before = capture_worktree_state(tmp_path)
    mutated = b'{"mutated":true}\n'
    lock.write_bytes(mutated)

    ws = _ws(tmp_path)
    passing = WorkspaceResult(
        workspace=ws,
        status="ok",
        owned_edits={
            "package-lock.json": OwnedEdit(before=original, from_head=True, applied=mutated),
        },
    )
    other_status = "skip" if skip_sibling else "fail"
    other = WorkspaceResult(
        workspace=ws,
        status=other_status,
        verify_fail_disposition=fail_disposition,
        owned_edits={},
    )
    _rollback_vetoed_repo(tmp_path, before, [passing, other])

    assert passing.status == "skip"
    assert passing.error == "reverted: another workspace in this repo failed"
    assert lock.read_bytes() == original
    assert other.status == other_status


@pytest.mark.parametrize("installed_ok", [True, False])
def test_rollback_vetoed_repo_reinstalls_shared_bun_lockfile_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installed_ok: bool
) -> None:
    (tmp_path / "bun.lock").write_text("{}")
    siblings = [
        WorkspaceResult(
            workspace=Workspace(
                path=tmp_path / name,
                ecosystem="node",
                manager="bun",
                git_repo=tmp_path,
                label=name,
            )
        )
        for name in ("a", "b", "c")
    ]
    for wr in siblings:
        wr.workspace.path.mkdir()
    calls = []
    monkeypatch.setattr("repo_ops_upgrade.run.tree_diff", lambda *_: [])
    monkeypatch.setattr(
        "repo_ops_upgrade.run.reinstall_from_lockfile",
        lambda ws: calls.append(ws.path) or installed_ok,
    )

    _rollback_vetoed_repo(tmp_path, {}, siblings)

    assert calls == [tmp_path]
    assert all(wr.status == "skip" and wr.reverted_ok is installed_ok for wr in siblings)


def test_rollback_vetoed_repo_prints_failing_workspace_and_foreign_list_once(
    tmp_path: Path, init_git_repo, capsys: pytest.CaptureFixture[str]
) -> None:
    """Sibling skip rows share one failing-workspace line and one foreign-file list."""
    init_git_repo(tmp_path, commit=True, filename="package-lock.json", content="{}\n")
    lock = tmp_path / "package-lock.json"
    original = lock.read_bytes()
    before = capture_worktree_state(tmp_path)
    mutated = b'{"mutated":true}\n'
    lock.write_bytes(mutated)
    (tmp_path / "foreign.txt").write_text("other writer\n", encoding="utf-8")

    def _result(rel: str, status: str, *, edits: dict | None = None) -> WorkspaceResult:
        path = tmp_path / rel
        path.mkdir()
        return WorkspaceResult(
            workspace=Workspace(
                path=path, ecosystem="node", manager="npm", git_repo=tmp_path, label=rel
            ),
            status=status,
            owned_edits=edits or {},
        )

    edits = {
        "package-lock.json": OwnedEdit(before=original, from_head=True, applied=mutated),
    }
    passing = [_result(name, "ok", edits=edits) for name in ("a", "b", "c")]
    failed = _result("bad", "fail")
    _rollback_vetoed_repo(tmp_path, before, [*passing, failed])

    out = capsys.readouterr().out
    assert out.count("bad failed") == 1
    assert out.count("left in place, changed by another writer:") == 1
    assert out.count("foreign.txt") == 1
    for wr in passing:
        assert wr.status == "skip"
        assert wr.error == "reverted: another workspace in this repo failed"


def test_rollback_vetoed_repo_unwinds_a_file_two_workspaces_edited(
    tmp_path: Path, init_git_repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The later edit is undone first, or the earlier one comes back and leaves the checkout dirty."""
    init_git_repo(tmp_path, commit=True, filename="package.json", content="old\n")
    manifest = tmp_path / "package.json"
    before = capture_worktree_state(tmp_path)
    manifest.write_bytes(b"second\n")
    reinstalled: list[Path] = []
    monkeypatch.setattr(
        "repo_ops_upgrade.run.reinstall_from_lockfile",
        lambda ws: reinstalled.append(ws.path) or True,
    )

    def _result(status: str, was: bytes, now: bytes, disposition: str | None) -> WorkspaceResult:
        return WorkspaceResult(
            workspace=_ws(tmp_path),
            status=status,
            verify_fail_disposition=disposition,
            reverted_ok=disposition is None,
            owned_edits={"package.json": OwnedEdit(before=was, from_head=False, applied=now)},
        )

    failed = _result("fail", b"old\n", b"first\n", "FAILED_WITH_CHANGES")
    sibling = _result("ok", b"first\n", b"second\n", None)
    _rollback_vetoed_repo(tmp_path, before, [failed, sibling])

    assert manifest.read_bytes() == b"old\n"
    assert sibling.reverted_ok
    assert failed.verify_fail_disposition == "FAILED_CLEAN"
    assert reinstalled == [tmp_path]
