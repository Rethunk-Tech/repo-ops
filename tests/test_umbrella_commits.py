"""Umbrella submodule pointer-bump commits."""

from __future__ import annotations

from pathlib import Path
from subprocess import CompletedProcess
from typing import Literal
from unittest.mock import patch

import pytest

from repo_ops_upgrade.post_apply_commit import (
    CommitOutcome,
    commit_umbrella_submodule_pointers,
)
from repo_ops_upgrade.submodules import SubmoduleLink


def _make_child_outcome(
    git_repo: Path,
    status: Literal["committed", "dry_run", "skipped", "failed"] = "committed",
) -> CommitOutcome:
    return CommitOutcome(
        git_repo=git_repo,
        label=git_repo.name,
        status=status,
        message="chore(deps): update",
        files=["go.mod"],
    )


def _fake_git(porcelain: str, *, failing: str | None = None):
    """run_git double: records every git call; ``failing`` is the verb that returns 1."""
    calls: list[list[str]] = []

    def fake(repo: Path, *args: str, timeout: int = 60) -> CompletedProcess[str]:
        cmd = list(args)
        calls.append(cmd)
        out = porcelain if cmd[0] == "status" else ""
        rc = 1 if cmd[0] == failing else 0
        return CompletedProcess(cmd, rc, stdout=out, stderr=f"{failing} boom")

    return fake, calls


# ---------------------------------------------------------------------------
# No child commits → no umbrella commit
# ---------------------------------------------------------------------------


def test_no_child_commits_produces_no_umbrella_commit(
    tmp_path: Path,
    init_git_repo,
) -> None:
    """When no child received a commit (all skipped), no umbrella commit runs."""

    umbrella = tmp_path / "umbrella"
    child = umbrella / "child"
    child.mkdir(parents=True)
    init_git_repo(umbrella)
    init_git_repo(child)

    links = [
        SubmoduleLink(
            path="child",
            git_repo=child.resolve(),
            parent=umbrella.resolve(),
        )
    ]
    # All children skipped — no commits this run.
    child_outcomes = [
        CommitOutcome(
            git_repo=child.resolve(),
            label="child",
            status="skipped",
            detail="no changes",
        )
    ]

    outcomes, code = commit_umbrella_submodule_pointers(
        links,
        child_outcomes,
    )
    assert outcomes == []
    assert code == 0


# ---------------------------------------------------------------------------
# Core scenario: 2 committed children + 1 uncommitted + 1 unrelated dirty file
# ---------------------------------------------------------------------------


def test_stages_only_committed_child_gitlinks(
    tmp_path: Path,
    init_git_repo,
) -> None:
    """Stages exactly the 2 gitlink paths for committed children; unrelated dirty
    files and uncommitted-child gitlinks are never touched."""

    umbrella = tmp_path / "umbrella"
    child_a = umbrella / "child-a"
    child_b = umbrella / "child-b"
    child_c = umbrella / "child-c"
    for d in (child_a, child_b, child_c):
        d.mkdir(parents=True)
        init_git_repo(d)
    init_git_repo(umbrella)
    # Also plant an unrelated dirty file in the umbrella.
    (umbrella / "README.md").write_text("dirty\n", encoding="utf-8")

    links = [
        SubmoduleLink(path="child-a", git_repo=child_a.resolve(), parent=umbrella.resolve()),
        SubmoduleLink(path="child-b", git_repo=child_b.resolve(), parent=umbrella.resolve()),
        SubmoduleLink(path="child-c", git_repo=child_c.resolve(), parent=umbrella.resolve()),
    ]

    # child-a and child-b received commits; child-c was skipped.
    child_outcomes = [
        _make_child_outcome(child_a.resolve(), status="committed"),
        _make_child_outcome(child_b.resolve(), status="committed"),
        CommitOutcome(
            git_repo=child_c.resolve(),
            label="child-c",
            status="skipped",
            detail="no changes",
        ),
    ]

    # child-a, child-b and (uncommitted) child-c are dirty gitlinks, plus an unrelated file.
    fake, calls = _fake_git(" M child-a\0 M child-b\0 M child-c\0 M README.md\0")

    with patch("repo_ops_upgrade.post_apply_commit.run_git", side_effect=fake):
        outcomes, code = commit_umbrella_submodule_pointers(
            links,
            child_outcomes,
        )

    assert code == 0
    assert [o.status for o in outcomes] == ["committed"]
    assert set(outcomes[0].files) == {"child-a", "child-b"}
    # Exactly the two eligible gitlinks are staged and named in the commit pathspec.
    staged = [c[2] for c in calls if c[0] == "add"]
    assert sorted(staged) == ["child-a", "child-b"]
    (commit,) = (c for c in calls if c[0] == "commit")
    assert commit[commit.index("--") + 1 :] == ["child-a", "child-b"]


# ---------------------------------------------------------------------------
# Commit message shape
# ---------------------------------------------------------------------------


def test_umbrella_commit_message_shape(
    tmp_path: Path,
    init_git_repo,
) -> None:
    """Commit subject is 'chore(submodules): bump N child pin(s)'; body names children."""

    umbrella = tmp_path / "umbrella"
    child_x = umbrella / "libx"
    child_x.mkdir(parents=True)
    init_git_repo(umbrella)
    init_git_repo(child_x)

    links = [SubmoduleLink(path="libx", git_repo=child_x.resolve(), parent=umbrella.resolve())]
    child_outcomes = [_make_child_outcome(child_x.resolve())]

    fake, calls = _fake_git(" M libx\0")

    with patch("repo_ops_upgrade.post_apply_commit.run_git", side_effect=fake):
        outcomes, code = commit_umbrella_submodule_pointers(
            links,
            child_outcomes,
        )

    assert code == 0
    assert len(outcomes) == 1
    msg = next(c for c in calls if c[0] == "commit")
    msg = msg[msg.index("-m") + 1]
    assert msg.startswith("chore(submodules): bump 1 child pin(s)")
    # Body must name the child.
    assert "libx" in msg


@pytest.mark.parametrize("failing", ["add", "commit"])
def test_umbrella_git_failure_is_failed_outcome(tmp_path: Path, failing: str) -> None:
    umbrella = tmp_path / "umbrella"
    child = umbrella / "libx"
    child.mkdir(parents=True)
    links = [SubmoduleLink(path="libx", git_repo=child.resolve(), parent=umbrella.resolve())]

    fake, calls = _fake_git(" M libx\0", failing=failing)

    with patch("repo_ops_upgrade.post_apply_commit.run_git", side_effect=fake):
        outcomes, code = commit_umbrella_submodule_pointers(
            links, [_make_child_outcome(child.resolve())], quiet=True
        )
    assert code == 1
    assert [o.status for o in outcomes] == ["failed"]
    assert f"{failing} boom" in (outcomes[0].detail or "")
    if failing == "add":
        assert "git add" in (outcomes[0].detail or "")
    assert f"{failing} boom" in outcomes[0].detail
    # A failed add must stop before any commit is attempted.
    assert any(c[0] == "commit" for c in calls) is (failing == "commit")
