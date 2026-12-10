"""Post-apply commit automation."""

from __future__ import annotations

import subprocess
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest

from repo_ops_models import ActionBump, Change, OwnedEdit, RepoBundle, Workspace, WorkspaceResult
from repo_ops_upgrade import post_apply_commit
from repo_ops_upgrade.post_apply import collect_changes_after_apply


def _bundle(
    tmp_path: Path, init_git_repo, *, started_dirty: bool = False, commit: bool = False
) -> RepoBundle:
    init_git_repo(tmp_path, commit=commit)
    ws = Workspace(
        path=tmp_path,
        ecosystem="node",
        manager="npm",
        git_repo=tmp_path,
        label="demo",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.started_dirty = started_dirty
    return RepoBundle(git_repo=tmp_path, label="demo", workspaces=[wr])


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        "apps/web/.env.local",
        "../package-lock.json",
        "/etc/passwd",
        ".yarnrc.yml",
        "apps/.npmrc",
        ".pypirc",
        "signing.p8",
        ".git-credentials",
        ".aws/credentials",
    ],
)
def test_forbidden_env_blocks_commit(path: str) -> None:
    assert post_apply_commit.is_forbidden_commit_path(path)
    assert not post_apply_commit.is_forbidden_commit_path("package-lock.json")


def test_parse_porcelain_unstaged_preserves_filename() -> None:
    # Regression: unstaged entries (" M path") have a space in the X column.
    # Stripping the entry before slicing dropped the filename's first char
    # ("go.mod" -> "o.mod"), which broke staging and subject classification.
    out = " M go.mod\0 M go.sum\0"
    assert post_apply_commit._parse_porcelain(out) == ["go.mod", "go.sum"]


def test_parse_porcelain_staged_and_rename() -> None:
    # -z reverses rename field order to new-path-first: the record's own PATH
    # is the new name, followed by a second NUL-terminated field for the origin.
    out = "M  package-lock.json\0R  new.txt\0old.txt\0?? extra.json\0"
    assert post_apply_commit._parse_porcelain(out) == [
        "package-lock.json",
        "new.txt",
        "extra.json",
    ]


def test_parse_porcelain_paths_with_spaces_and_rename() -> None:
    # (superseded by the -z rewrite): with -z, git emits paths
    # verbatim — no quoting or octal escaping — even when they contain spaces.
    # Also verifies a rename entry returns only the new (right-hand) path.
    out = " M path with spaces.txt\0R  new dir/b.txt\0old dir/a.txt\0"
    assert post_apply_commit._parse_porcelain(out) == [
        "path with spaces.txt",
        "new dir/b.txt",
    ]


def test_unstaged_go_change_classifies_as_go_modules() -> None:
    # End-to-end of the bug: a real unstaged go.mod/go.sum change must yield
    # the Go subject, not the generic fallback.
    paths = post_apply_commit._parse_porcelain(" M go.mod\0 M go.sum\0")
    assert post_apply_commit.classify_commit_subject(paths) == ("chore(deps): update Go modules")


def test_classify_bun_lock_text_format_is_node() -> None:
    """bun.lock (Bun >=1.0 text format) must classify as Node, not generic."""
    assert post_apply_commit.classify_commit_subject(["bun.lock"]) == (
        "chore(deps): update Node lockfiles and manifests"
    )


def test_classify_bun_lockb_is_node() -> None:
    """Legacy binary bun.lockb must classify as Node, not the generic deps subject."""
    assert post_apply_commit.classify_commit_subject(["bun.lockb"]) == (
        "chore(deps): update Node lockfiles and manifests"
    )


def test_classify_pnpm_workspace_catalog_is_node() -> None:
    """pnpm workspace catalog changes must classify as Node dependencies."""
    assert post_apply_commit.classify_commit_subject(["pnpm-workspace.yaml"]) == (
        "chore(deps): update Node lockfiles and manifests"
    )


def test_skips_verify_fail_by_default(tmp_path: Path, init_git_repo) -> None:
    bundle = _bundle(tmp_path, init_git_repo=init_git_repo)
    bundle.workspaces[0].status = "fail"
    bundle.workspaces[0].verify_error = "build failed"
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    plan = post_apply_commit.plan_repo_commit(bundle)
    assert plan.skipped_reason == "verify failed: build failed"


def test_allow_dirty_scopes_commit_to_upgrade_paths(tmp_path: Path, init_git_repo) -> None:
    bundle = _bundle(tmp_path, started_dirty=True, init_git_repo=init_git_repo)
    (tmp_path / "package-lock.json").write_text('{"v":2}', encoding="utf-8")
    (tmp_path / "wip.txt").write_text("unrelated", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    bundle.workspaces[0].changes = [Change("pkg", "1", "2")]
    plan = post_apply_commit.plan_repo_commit(bundle)
    assert plan.files == ["package-lock.json"]
    assert "wip.txt" not in plan.files


def test_pnpm_root_workspace_yaml_in_commit_scope() -> None:
    assert post_apply_commit._manifest_names_for_manager("pnpm") == {
        "package.json",
        "pnpm-workspace.yaml",
    }


def test_dirty_start_no_upgrade_changes_skips(tmp_path: Path, init_git_repo) -> None:
    # when the repo started dirty but no workspace produced changes, the
    # commit is scoped to upgrade paths (none here), so it skips rather than
    # sweeping the stray dirty file into a commit.
    bundle = _bundle(tmp_path, started_dirty=True, init_git_repo=init_git_repo)
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    plan = post_apply_commit.plan_repo_commit(bundle)
    assert plan.skipped_reason == "no upgrade-scoped changes to commit (dirty worktree)"


def test_dirty_start_with_upgrades_already_applied_fails(tmp_path: Path, init_git_repo) -> None:
    # a rerun after a failed verify finds the upgrades already on disk: it wrote
    # nothing attributable, so it must not look like a pass.
    bundle = _bundle(tmp_path, started_dirty=True, init_git_repo=init_git_repo)
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "package-lock.json").write_text("{}", encoding="utf-8")
    bundle.workspaces[0].workspace.path = sub
    bundle.workspaces[0].changes = [Change("pkg", "1", "2")]
    outcome = post_apply_commit.execute_commit_plan(post_apply_commit.plan_repo_commit(bundle))
    assert outcome.status == "failed"
    assert "already in the dirty worktree" in (outcome.detail or "")


def test_dirty_sibling_does_not_block_clean_workspace_commit(tmp_path: Path, init_git_repo) -> None:
    # a dirty sibling file must not block committing a clean workspace's
    # applied bump. The root workspace's manifest AND lockfile are both scoped
    # (the manifest fix prevents a partial commit); the unrelated dirty file is
    # never staged. Fails without the root-manifest scoping fix.
    bundle = _bundle(tmp_path, started_dirty=True, init_git_repo=init_git_repo)
    (tmp_path / "package.json").write_text('{"version":"1.0.0"}', encoding="utf-8")
    (tmp_path / "package-lock.json").write_text('{"v":2}', encoding="utf-8")
    (tmp_path / "WIP.md").write_text("unrelated pre-existing edit", encoding="utf-8")
    bundle.workspaces[0].changes = [Change("pkg", "1", "2")]
    plan = post_apply_commit.plan_repo_commit(bundle)
    assert set(plan.files) == {"package.json", "package-lock.json"}
    assert "WIP.md" not in plan.files


def test_skipped_dirty_sibling_workspace_does_not_block_commit(
    tmp_path: Path, init_git_repo
) -> None:
    # a *sibling workspace* skipped as dirty (status="skip",
    # error "dirty git worktree") must not veto committing a clean workspace's
    # applied bump (the _bundle_apply_ok gate).
    bundle = _bundle(tmp_path, init_git_repo=init_git_repo)  # clean root workspace, status "ok"
    bundle.workspaces[0].changes = [Change("pkg", "1", "2")]
    (tmp_path / "package.json").write_text('{"version":"1.0.0"}', encoding="utf-8")
    (tmp_path / "package-lock.json").write_text('{"v":2}', encoding="utf-8")
    # A go sibling skipped because the repo started dirty (orchestration sets this).
    sibling = WorkspaceResult(
        workspace=Workspace(
            path=tmp_path / "cmd" / "example",
            ecosystem="go",
            manager="go",
            git_repo=tmp_path,
            label="example",
        ),
        status="skip",
    )
    sibling.error = "dirty git worktree (name the checkout as a root to update it anyway)"
    sibling.started_dirty = True
    bundle.workspaces.append(sibling)

    plan = post_apply_commit.plan_repo_commit(bundle)
    assert plan.skipped_reason is None
    assert set(plan.files) == {"package.json", "package-lock.json"}


def test_actions_only_repo_commits(tmp_path: Path, init_git_repo) -> None:
    # A repo with workflow bumps but no package workspaces must still commit:
    # _bundle_apply_ok must not treat "no workspaces" as nothing to do.
    from repo_ops_models import ActionBump

    init_git_repo(tmp_path)
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    wf = wf_dir / "ci.yml"
    wf.write_text("on: push\njobs: {}\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True)
    # The action bump rewrites the (tracked) workflow file.
    wf.write_text("on: push  # bumped\njobs: {}\n", encoding="utf-8")
    bundle = RepoBundle(
        git_repo=tmp_path,
        label="actions-only",
        workspaces=[],
        actions=[
            ActionBump(
                workflow=".github/workflows/ci.yml",
                action="actions/checkout",
                pin="v4",
                latest="v6",
            )
        ],
    )
    plan = post_apply_commit.plan_repo_commit(bundle)
    assert plan.skipped_reason is None
    assert ".github/workflows/ci.yml" in plan.files
    assert "chore(ci)" in plan.message


def test_commit_timeout_is_a_failed_outcome_not_a_crash(
    tmp_path: Path, init_git_repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _bundle(tmp_path, init_git_repo=init_git_repo)
    (tmp_path / "package-lock.json").write_text('{"v":2}', encoding="utf-8")
    hook = tmp_path / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nsleep 5\n", encoding="utf-8")
    hook.chmod(0o755)
    bundle.workspaces[0].changes = [Change("pkg", "1", "2")]
    plan = post_apply_commit.plan_repo_commit(bundle)
    real = post_apply_commit.run_git
    monkeypatch.setattr(
        post_apply_commit,
        "run_git",
        lambda repo, *a, **kw: real(
            repo, *a, **({**kw, "timeout": 0.1} if a[0] == "commit" else kw)
        ),
    )
    outcome = post_apply_commit.execute_commit_plan(plan)
    assert outcome.status == "failed"
    assert "timed out" in (outcome.detail or "")


def test_conventional_commit_writes(tmp_path: Path, init_git_repo) -> None:
    bundle = _bundle(tmp_path, init_git_repo=init_git_repo)
    lock = tmp_path / "package-lock.json"
    lock.write_text('{"v":2}', encoding="utf-8")
    subprocess.run(["git", "add", "package-lock.json"], cwd=tmp_path, check=True)
    bundle.workspaces[0].changes = [Change("pkg", "1", "2")]
    plan = post_apply_commit.plan_repo_commit(bundle)
    outcome = post_apply_commit.execute_commit_plan(plan)
    assert outcome.status == "committed"
    log = subprocess.run(
        ["git", "log", "-1", "--oneline"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "chore(deps)" in log.stdout
    raw = subprocess.run(
        ["git", "cat-file", "commit", "HEAD"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "gpgsig " in raw.stdout, "repo-ops must sign every commit it makes"


def test_collect_changes_no_phantom_downgrade(tmp_path: Path) -> None:
    """Removed (-) package.json lines must not produce phantom Changes."""
    # Use a subdirectory workspace so rel_s ("app") is a real prefix of the
    # path returned by git diff --name-only ("app/package.json").
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    ws = Workspace(
        path=app_dir,
        ecosystem="node",
        manager="npm",
        git_repo=tmp_path,
        label="demo",
    )
    # Simulate a git diff where pkg bumps from 1.0.0 to 1.1.0.
    # The [+-] regex bug would yield two Changes; the fixed \+ regex yields one.
    pkg_diff = (
        "diff --git a/app/package.json b/app/package.json\n"
        "--- a/app/package.json\n"
        "+++ b/app/package.json\n"
        "@@ -1,5 +1,5 @@\n"
        " {\n"
        '   "dependencies": {\n'
        '-    "pkg": "1.0.0"\n'
        '+    "pkg": "1.1.0"\n'
        "   }\n"
        " }\n"
    )

    def _fake_run(cmd: list[str], cwd: object, **kwargs: object) -> CompletedProcess[str]:
        if "--name-only" in cmd:
            return CompletedProcess(cmd, 0, stdout="app/package.json\n", stderr="")
        # git diff -- app/package.json
        return CompletedProcess(cmd, 0, stdout=pkg_diff, stderr="")

    with patch("repo_ops_upgrade.post_apply.run", side_effect=_fake_run):
        changes = collect_changes_after_apply(ws)

    assert len(changes) == 1, f"expected 1 Change, got {changes}"
    assert changes[0].name == "pkg"
    assert changes[0].to == "1.1.0"


def test_collect_changes_root_workspace_and_non_dep_fields_excluded(
    tmp_path: Path,
) -> None:
    """Root workspace (rel_s==".") must not drop diff paths,
    and non-dependency fields (version, name, scripts) must not appear as Changes."""
    # Root workspace: path == git_repo so relative_to yields "."
    ws = Workspace(
        path=tmp_path,
        ecosystem="node",
        manager="npm",
        git_repo=tmp_path,
        label="root",
    )
    # Diff contains a top-level "version" field change AND a real dep bump.
    # Only the dep inside "dependencies" section must be returned.
    pkg_diff = (
        "diff --git a/package.json b/package.json\n"
        "--- a/package.json\n"
        "+++ b/package.json\n"
        "@@ -1,9 +1,9 @@\n"
        " {\n"
        '-  "version": "1.0.0",\n'
        '+  "version": "1.1.0",\n'
        '   "dependencies": {\n'
        '-    "react": "18.0.0"\n'
        '+    "react": "18.3.0"\n'
        "   }\n"
        " }\n"
    )

    def _fake_run(cmd: list[str], cwd: object, **kwargs: object) -> CompletedProcess[str]:
        if "--name-only" in cmd:
            # bare "package.json" — no leading subdirectory prefix
            return CompletedProcess(cmd, 0, stdout="package.json\n", stderr="")
        return CompletedProcess(cmd, 0, stdout=pkg_diff, stderr="")

    with patch("repo_ops_upgrade.post_apply.run", side_effect=_fake_run):
        changes = collect_changes_after_apply(ws)

    names = {c.name for c in changes}
    # "react" dep bump captured
    assert "react" in names, f"expected react dep in changes, got {changes}"
    # "version" top-level field must not appear
    assert "version" not in names, f"version field leaked into changes: {changes}"


def test_collect_changes_json_yaml_bun_lock_fallback(tmp_path: Path) -> None:
    """package-lock.json, pnpm-lock.yaml, bun.lock must appear in fallback changes.

    These filenames don't match .endswith(".lock") but are in NODE_LOCKFILES, so
    the git diff --name-only gate already filters to them. The elif must use
    set(lock_names) membership rather than the .endswith heuristic.
    """
    ws = Workspace(
        path=tmp_path,
        ecosystem="node",
        manager="npm",
        git_repo=tmp_path,
        label="root",
    )

    def _fake_run(cmd: list[str], cwd: object, **kwargs: object) -> CompletedProcess[str]:
        if "--name-only" in cmd:
            return CompletedProcess(
                cmd,
                0,
                stdout="package-lock.json\npnpm-lock.yaml\nbun.lock\n",
                stderr="",
            )
        return CompletedProcess(cmd, 0, stdout="", stderr="")

    with patch("repo_ops_upgrade.post_apply.run", side_effect=_fake_run):
        changes = collect_changes_after_apply(ws)

    names = {c.name for c in changes}
    assert "package-lock.json" in names, f"package-lock.json missing from changes: {changes}"
    assert "pnpm-lock.yaml" in names, f"pnpm-lock.yaml missing from changes: {changes}"
    assert "bun.lock" in names, f"bun.lock missing from changes: {changes}"


def test_collect_changes_deno_lock_fallback(tmp_path: Path) -> None:
    """deno.lock must appear in post-apply changes the way other lockfiles do."""
    ws = Workspace(
        path=tmp_path,
        ecosystem="deno",
        manager="deno",
        git_repo=tmp_path,
        label="root",
    )

    def _fake_run(cmd: list[str], cwd: object, **kwargs: object) -> CompletedProcess[str]:
        if "--name-only" in cmd:
            return CompletedProcess(cmd, 0, stdout="deno.lock\n", stderr="")
        return CompletedProcess(cmd, 0, stdout="", stderr="")

    with patch("repo_ops_upgrade.post_apply.run", side_effect=_fake_run):
        changes = collect_changes_after_apply(ws)

    names = {c.name for c in changes}
    assert "deno.lock" in names, f"deno.lock missing from changes: {changes}"


# ---------------------------------------------------------------------------
# Actions-only commit must not sweep pre-dirty files
# ---------------------------------------------------------------------------


def _owned(*rels: str) -> dict[str, OwnedEdit]:
    return {rel: OwnedEdit(before=b"", from_head=True, applied=b"x") for rel in rels}


def test_owned_edits_exclude_unrelated_root_lockfile(tmp_path: Path, init_git_repo) -> None:
    """An npm apply must not stage a dirty yarn.lock just because NODE_LOCKFILES
    lists every Node lockfile basename."""
    init_git_repo(tmp_path)
    ws = Workspace(
        path=tmp_path,
        ecosystem="node",
        manager="npm",
        git_repo=tmp_path,
        label="root",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("pkg", "1", "2")]
    wr.owned_edits = _owned("package-lock.json", "package.json")
    bundle = RepoBundle(git_repo=tmp_path, label="root", workspaces=[wr])
    scoped = post_apply_commit.upgrade_scoped_paths(
        bundle, ["package-lock.json", "package.json", "yarn.lock"]
    )
    assert scoped == ["package-lock.json", "package.json"]


def test_owned_edits_exclude_unrelated_root_bun_lockb(tmp_path: Path, init_git_repo) -> None:
    """A bun apply that only rewrote bun.lock must not stage a pre-dirty bun.lockb."""
    init_git_repo(tmp_path)
    ws = Workspace(
        path=tmp_path,
        ecosystem="node",
        manager="bun",
        git_repo=tmp_path,
        label="root",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("pkg", "1", "2")]
    wr.owned_edits = _owned("bun.lock", "package.json")
    bundle = RepoBundle(git_repo=tmp_path, label="root", workspaces=[wr])
    scoped = post_apply_commit.upgrade_scoped_paths(
        bundle, ["bun.lock", "package.json", "bun.lockb"]
    )
    assert scoped == ["bun.lock", "package.json"]


def test_owned_edits_exclude_dirty_file_under_nested_prefix(tmp_path: Path, init_git_repo) -> None:
    init_git_repo(tmp_path)
    foo = tmp_path / "packages" / "foo"
    foo.mkdir(parents=True)
    ws = Workspace(
        path=foo,
        ecosystem="node",
        manager="npm",
        git_repo=tmp_path,
        label="foo",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("pkg", "1", "2")]
    wr.owned_edits = _owned("packages/foo/package.json")
    bundle = RepoBundle(git_repo=tmp_path, label="nested", workspaces=[wr])
    scoped = post_apply_commit.upgrade_scoped_paths(
        bundle, ["packages/foo/package.json", "packages/foo/notes.md"]
    )
    assert scoped == ["packages/foo/package.json"]


def test_action_fail_vetoes_repo_commit(tmp_path: Path, init_git_repo) -> None:
    bundle = _bundle(tmp_path, init_git_repo=init_git_repo)
    bundle.workspaces[0].changes = [Change("pkg", "1", "2")]
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    bundle.actions = [
        ActionBump(
            workflow=".github/workflows/ci.yml",
            action="actions/checkout",
            pin="v4",
            latest="v6",
            status="fail",
            detail="actionlint failed",
        )
    ]
    plan = post_apply_commit.plan_repo_commit(bundle)
    assert plan.skipped_reason == "action failures"


def test_actions_only_does_not_sweep_predirty_lockfile(tmp_path: Path, init_git_repo) -> None:
    """An actions-only pin bump must stage only the workflow file, not a
    pre-existing dirty yarn.lock that was never touched by this run."""
    from repo_ops_models import ActionBump

    init_git_repo(tmp_path)
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    wf = wf_dir / "ci.yml"
    wf.write_text("on: push\njobs: {}\n", encoding="utf-8")
    # Commit a baseline yarn.lock so it is tracked.
    yarn_lock = tmp_path / "yarn.lock"
    yarn_lock.write_text("# baseline\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True)

    # Operator-kept dirty yarn.lock (1,232 lines untouched by this run).
    yarn_lock.write_text("# operator edit\n" + "x\n" * 1231, encoding="utf-8")
    # Run bumps only the workflow.
    wf.write_text("on: push  # bumped\njobs: {}\n", encoding="utf-8")

    bundle = RepoBundle(
        git_repo=tmp_path,
        label="ci-only",
        workspaces=[],
        actions=[
            ActionBump(
                workflow=".github/workflows/ci.yml",
                action="actions/checkout",
                pin="v4",
                latest="v6",
            )
        ],
    )
    plan = post_apply_commit.plan_repo_commit(bundle)
    assert plan.skipped_reason is None
    assert plan.files == [".github/workflows/ci.yml"]
    assert "yarn.lock" not in plan.files


# ---------------------------------------------------------------------------
# prefix-boundary bug in upgrade_scoped_paths
# ---------------------------------------------------------------------------


def test_upgrade_scoped_paths_prefix_boundary(tmp_path: Path, init_git_repo) -> None:
    """Owned edits must not sweep a sibling prefix or extra files under the dir."""
    init_git_repo(tmp_path)
    foo_dir = tmp_path / "packages" / "foo"
    foo_dir.mkdir(parents=True)
    foobar_dir = tmp_path / "packages" / "foobar"
    foobar_dir.mkdir(parents=True)

    ws = Workspace(
        path=foo_dir,
        ecosystem="node",
        manager="yarn",
        git_repo=tmp_path,
        label="foo",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("pkg", "1", "2")]
    wr.owned_edits = _owned("packages/foo/yarn.lock")
    bundle = RepoBundle(git_repo=tmp_path, label="boundary", workspaces=[wr])

    porcelain = [
        "packages/foo/yarn.lock",
        "packages/foo/.yarnrc.yml",
        "packages/foobar/yarn.lock",
    ]
    scoped = post_apply_commit.upgrade_scoped_paths(bundle, porcelain)
    assert scoped == ["packages/foo/yarn.lock"]


def test_upgrade_scoped_paths_no_prefix_without_owned_edits(tmp_path: Path, init_git_repo) -> None:
    """Missing owned_edits must not prefix-match a nested workspace tree."""
    init_git_repo(tmp_path)
    foo_dir = tmp_path / "packages" / "foo"
    foo_dir.mkdir(parents=True)

    ws = Workspace(
        path=foo_dir,
        ecosystem="node",
        manager="yarn",
        git_repo=tmp_path,
        label="foo",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("pkg", "1", "2")]
    bundle = RepoBundle(git_repo=tmp_path, label="closed", workspaces=[wr])

    scoped = post_apply_commit.upgrade_scoped_paths(
        bundle, ["packages/foo/yarn.lock", "packages/foo/.yarnrc.yml"]
    )
    assert scoped == []


def test_upgrade_scoped_paths_root_exact_path(tmp_path: Path, init_git_repo) -> None:
    """Root-workspace name match must not fire for a subdirectory path.

    'yarn.lock' at root must be included; 'sub/yarn.lock' must not, because the
    active workspace is at the repo root and the subdirectory is unrelated.
    """
    init_git_repo(tmp_path)
    ws = Workspace(
        path=tmp_path,
        ecosystem="node",
        manager="yarn",
        git_repo=tmp_path,
        label="root",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("pkg", "1", "2")]
    bundle = RepoBundle(git_repo=tmp_path, label="root", workspaces=[wr])

    porcelain = ["yarn.lock", "sub/yarn.lock"]
    scoped = post_apply_commit.upgrade_scoped_paths(bundle, porcelain)
    assert "yarn.lock" in scoped
    assert "sub/yarn.lock" not in scoped


# ---------------------------------------------------------------------------
# nested yarn-workspace package.json dropped from root-scoped commit
# ---------------------------------------------------------------------------


def test_upgrade_scoped_paths_includes_nested_yarn_workspace_member(
    tmp_path: Path,
    init_git_repo,
) -> None:
    """A root-scanned yarn workspaces monorepo whose install resolves a bump
    into a nested member's package.json must stage that manifest alongside the
    root yarn.lock — not silently drop it and leave lockfile/manifest out of
    sync on main."""
    init_git_repo(tmp_path)
    (tmp_path / "package.json").write_text(
        '{"name":"root","workspaces":["apps/*"]}', encoding="utf-8"
    )
    (tmp_path / "apps" / "web").mkdir(parents=True)

    ws = Workspace(
        path=tmp_path,
        ecosystem="node",
        manager="yarn",
        git_repo=tmp_path,
        label="root",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("pkg", "1", "2")]
    bundle = RepoBundle(git_repo=tmp_path, label="root", workspaces=[wr])

    porcelain = ["yarn.lock", "apps/web/package.json"]
    scoped = post_apply_commit.upgrade_scoped_paths(bundle, porcelain)
    assert "yarn.lock" in scoped
    assert "apps/web/package.json" in scoped


def test_upgrade_scoped_paths_excludes_non_member_nested_package_json(
    tmp_path: Path,
    init_git_repo,
) -> None:
    """A dirty package.json outside the monorepo's declared workspace globs must
    never be swept into the commit — only declared members are eligible."""
    init_git_repo(tmp_path)
    (tmp_path / "package.json").write_text(
        '{"name":"root","workspaces":["apps/*"]}', encoding="utf-8"
    )
    (tmp_path / "vendor" / "other").mkdir(parents=True)

    ws = Workspace(
        path=tmp_path,
        ecosystem="node",
        manager="yarn",
        git_repo=tmp_path,
        label="root",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("pkg", "1", "2")]
    bundle = RepoBundle(git_repo=tmp_path, label="root", workspaces=[wr])

    porcelain = ["yarn.lock", "vendor/other/package.json"]
    scoped = post_apply_commit.upgrade_scoped_paths(bundle, porcelain)
    assert "yarn.lock" in scoped
    assert "vendor/other/package.json" not in scoped


# ---------------------------------------------------------------------------
# remediation-written files (e.g. biome_schema's biome.json)
# dropped from root-workspace commits
# ---------------------------------------------------------------------------


def test_upgrade_scoped_paths_includes_soup_table(
    tmp_path: Path,
    init_git_repo,
) -> None:
    """A SOUP table rewritten on apply must be staged with the deps commit."""
    init_git_repo(tmp_path)
    (tmp_path / ".repo-ops.toml").write_text('[soup]\npath = "docs/SOUP.md"\n', encoding="utf-8")
    ws = Workspace(
        path=tmp_path,
        ecosystem="node",
        manager="yarn",
        git_repo=tmp_path,
        label="root",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("next", "^16.3.0", "^16.4.0")]
    bundle = RepoBundle(git_repo=tmp_path, label="root", workspaces=[wr])

    porcelain = ["yarn.lock", "docs/SOUP.md"]
    scoped = post_apply_commit.upgrade_scoped_paths(bundle, porcelain)
    assert "yarn.lock" in scoped
    assert "docs/SOUP.md" in scoped


def test_upgrade_scoped_paths_includes_applied_remediation_file(
    tmp_path: Path,
    init_git_repo,
) -> None:
    """A root-scanned workspace's applied biome_schema remediation rewrites
    biome.json's $schema URL — a third file class outside the manager's own
    manifest/lockfile — and it must be staged alongside the lockfile rather
    than silently dropped and left dirty on main."""
    init_git_repo(tmp_path)
    ws = Workspace(
        path=tmp_path,
        ecosystem="node",
        manager="yarn",
        git_repo=tmp_path,
        label="root",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("pkg", "1", "2")]
    wr.remediations = [
        {
            "id": "biome_schema",
            "status": "applied",
            "detail": "biome migrate --write (ok)",
            "files": ["biome.json"],
        }
    ]
    bundle = RepoBundle(git_repo=tmp_path, label="root", workspaces=[wr])

    porcelain = ["yarn.lock", "biome.json"]
    scoped = post_apply_commit.upgrade_scoped_paths(bundle, porcelain)
    assert "yarn.lock" in scoped
    assert "biome.json" in scoped


def test_upgrade_scoped_paths_excludes_unapplied_remediation_file(
    tmp_path: Path,
    init_git_repo,
) -> None:
    """A remediation that only reported (plan mode) or failed to apply must not
    stage the file it would have touched — nothing was actually written."""
    init_git_repo(tmp_path)
    ws = Workspace(
        path=tmp_path,
        ecosystem="node",
        manager="yarn",
        git_repo=tmp_path,
        label="root",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("pkg", "1", "2")]
    wr.remediations = [
        {
            "id": "biome_schema",
            "status": "pending",
            "detail": "biome migrate --write",
            "files": ["biome.json"],
        }
    ]
    bundle = RepoBundle(git_repo=tmp_path, label="root", workspaces=[wr])

    # biome.json is pre-existing dirt (unrelated to this run) — must not be swept in.
    porcelain = ["yarn.lock", "biome.json"]
    scoped = post_apply_commit.upgrade_scoped_paths(bundle, porcelain)
    assert "yarn.lock" in scoped
    assert "biome.json" not in scoped


def test_upgrade_scoped_paths_includes_nested_remediation_file(
    tmp_path: Path,
    init_git_repo,
) -> None:
    """A subdirectory workspace's applied remediation file must also be staged
    by the general remediation-files match (not just the prefix match), and
    must respect the workspace's own directory even outside its prefix."""
    init_git_repo(tmp_path)
    sub = tmp_path / "frontend"
    sub.mkdir()

    ws = Workspace(
        path=sub,
        ecosystem="node",
        manager="yarn",
        git_repo=tmp_path,
        label="frontend",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("pkg", "1", "2")]
    wr.remediations = [
        {
            "id": "biome_schema",
            "status": "applied",
            "detail": "biome migrate --write (ok)",
            "files": ["biome.json"],
        }
    ]
    bundle = RepoBundle(git_repo=tmp_path, label="root", workspaces=[wr])

    porcelain = ["frontend/yarn.lock", "frontend/biome.json"]
    scoped = post_apply_commit.upgrade_scoped_paths(bundle, porcelain)
    assert scoped == ["frontend/biome.json"]


# ---------------------------------------------------------------------------
# classify_commit_subject multi-ecosystem
# ---------------------------------------------------------------------------


def test_bun_version_only_commit_names_bun_not_actions() -> None:
    """A runtime input bump touches one workflow file, same as a ``uses:`` bump."""
    ws = Workspace(
        path=Path("/nonexistent"),
        ecosystem="node",
        manager="bun",
        git_repo=Path("/nonexistent"),
        label="bun-only",
    )
    bundle = RepoBundle(
        git_repo=Path("/nonexistent"),
        label="bun-only",
        workspaces=[
            WorkspaceResult(
                workspace=ws,
                remediations=[
                    {
                        "id": "bun_workflow_version",
                        "status": "applied",
                        "detail": "bun-version → 1.4.4 in .github/workflows/ci.yml (ok)",
                    }
                ],
            )
        ],
    )

    message = post_apply_commit.build_conventional_message(bundle, [".github/workflows/ci.yml"])

    assert message.splitlines()[0] == "chore(ci): bump bun to 1.4.4 in workflows"


def test_actions_only_commit_keeps_the_actions_subject() -> None:
    bundle = RepoBundle(
        git_repo=Path("/nonexistent"),
        label="actions-only",
        workspaces=[],
        actions=[
            ActionBump(
                workflow=".github/workflows/ci.yml",
                action="actions/checkout",
                pin="v4",
                latest="v6",
            )
        ],
    )

    message = post_apply_commit.build_conventional_message(bundle, [".github/workflows/ci.yml"])

    assert message.splitlines()[0] == "chore(ci): bump GitHub Actions pins"


def test_classify_cargo_lock_as_rust() -> None:
    assert post_apply_commit.classify_commit_subject(["Cargo.lock"]) == (
        "chore(deps): update Rust lockfiles"
    )


@pytest.mark.parametrize(
    "filename",
    ["pdm.lock", "Pipfile.lock", "requirements.in"],
)
def test_classify_python_lockfiles(filename: str) -> None:
    assert post_apply_commit.classify_commit_subject([filename]) == (
        "chore(deps): update Python dependencies"
    )


def test_classify_deno_lock_as_deno() -> None:
    assert post_apply_commit.classify_commit_subject(["deno.lock"]) == (
        "chore(deps): update Deno lockfiles"
    )


def test_classify_deno_jsonc_as_deno() -> None:
    assert post_apply_commit.classify_commit_subject(["deno.jsonc"]) == (
        "chore(deps): update Deno lockfiles"
    )


def test_classify_mixed_deno_and_node() -> None:
    assert post_apply_commit.classify_commit_subject(["deno.lock", "yarn.lock"]) == (
        "chore(deps): update Node lockfiles and manifests, and Deno lockfiles"
    )


def test_classify_mixed_rust_and_ci_pins() -> None:
    subject = post_apply_commit.classify_commit_subject(["Cargo.lock", ".github/workflows/ci.yml"])
    assert subject == "chore(deps,ci): update Rust lockfiles and CI pins"


def test_classify_mixed_node_and_ci_pins() -> None:
    """yarn.lock + workflow file must not collapse to chore(ci)-only subject."""
    files = ["yarn.lock", ".github/workflows/ci.yml"]
    subject = post_apply_commit.classify_commit_subject(files)
    # Must mention both Node lockfiles and CI pins.
    assert "Node" in subject
    assert "CI" in subject
    # Must NOT be pure chore(ci) — that would misattribute the lockfile bumps.
    assert subject != "chore(ci): bump GitHub Actions pins"


def test_classify_go_and_node_mixed() -> None:
    """Multi-ecosystem deps-only commit should enumerate both."""
    files = ["go.mod", "go.sum", "yarn.lock"]
    subject = post_apply_commit.classify_commit_subject(files)
    assert "Go" in subject
    assert "Node" in subject


def test_classify_container_only_dockerfile() -> None:
    assert post_apply_commit.classify_commit_subject(["Dockerfile"]) == (
        "chore(deps): update container image pins"
    )
    assert post_apply_commit.classify_commit_subject(["app.compose.yml"]) == (
        "chore(deps): update container image pins"
    )


def test_classify_mixed_node_and_container() -> None:
    assert post_apply_commit.classify_commit_subject(["yarn.lock", "Dockerfile"]) == (
        "chore(deps): update Node lockfiles and manifests, and container image pins"
    )


def test_classify_mixed_container_and_ci_pins() -> None:
    assert post_apply_commit.classify_commit_subject(
        [".github/workflows/ci.yml", "Dockerfile"]
    ) == ("chore(deps,ci): update container image pins and CI pins")


def test_classify_single_ecosystem_unchanged() -> None:
    """Single-ecosystem commits must keep exact existing subject strings."""
    assert post_apply_commit.classify_commit_subject(["go.mod", "go.sum"]) == (
        "chore(deps): update Go modules"
    )
    assert post_apply_commit.classify_commit_subject(["yarn.lock"]) == (
        "chore(deps): update Node lockfiles and manifests"
    )
    assert post_apply_commit.classify_commit_subject([".github/workflows/ci.yml"]) == (
        "chore(ci): bump GitHub Actions pins"
    )
    assert post_apply_commit.classify_commit_subject([".pre-commit-config.yaml"]) == (
        "chore(hooks): bump pre-commit hook pins"
    )
    assert post_apply_commit.classify_commit_subject([".pre-commit-config.yml"]) == (
        "chore(hooks): bump pre-commit hook pins"
    )


def test_classify_mixed_precommit_and_node() -> None:
    subject = post_apply_commit.classify_commit_subject([".pre-commit-config.yaml", "yarn.lock"])
    assert "Node" in subject
    assert "hook" in subject
    assert subject != "chore(deps): update Node lockfiles and manifests"


# ---------------------------------------------------------------------------
# run_post_apply_commits parallelism
# ---------------------------------------------------------------------------


def test_collect_changes_no_diff_reports_nothing(tmp_path: Path) -> None:
    """A clean git diff means no changes were applied. A checker fallback
    must not re-run the ecosystem checker here, or still-available updates
    get reported as applied (ghost upgrades)."""
    ws = Workspace(
        path=tmp_path,
        ecosystem="go",
        manager="go",
        git_repo=tmp_path,
        label="root",
    )

    def _fake_run(cmd: list[str], cwd: object, **kwargs: object) -> CompletedProcess[str]:
        return CompletedProcess(cmd, 0, stdout="", stderr="")

    with patch("repo_ops_upgrade.post_apply.run", side_effect=_fake_run):
        changes = collect_changes_after_apply(ws)

    assert changes == [], f"clean diff must yield no changes, got {changes}"


def test_bun_root_lockb_only_in_commit_scope(tmp_path: Path, init_git_repo) -> None:
    """A root Bun workspace with only bun.lockb dirty stages it as a Node lockfile."""
    init_git_repo(tmp_path)
    (tmp_path / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    (tmp_path / "bun.lockb").write_bytes(b"lockb-v0")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True)
    (tmp_path / "bun.lockb").write_bytes(b"lockb-v1")
    ws = Workspace(
        path=tmp_path,
        ecosystem="node",
        manager="bun",
        git_repo=tmp_path,
        label="demo",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("pkg", "1", "2")]
    bundle = RepoBundle(git_repo=tmp_path, label="demo", workspaces=[wr])
    plan = post_apply_commit.plan_repo_commit(bundle)
    assert plan.skipped_reason is None
    assert plan.files == ["bun.lockb"]
    assert plan.message.startswith("chore(deps): update Node lockfiles and manifests")


def test_pdm_root_lock_and_manifest_in_commit_scope(tmp_path: Path, init_git_repo) -> None:
    """pdm.lock + pyproject.toml are staged for root pdm workspaces."""
    init_git_repo(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (tmp_path / "pdm.lock").write_text("[[package]]\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True)
    (tmp_path / "pdm.lock").write_text("[[package]]\nname = 'x'\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.1"\n', encoding="utf-8"
    )
    ws = Workspace(
        path=tmp_path,
        ecosystem="py",
        manager="pdm",
        git_repo=tmp_path,
        label="demo",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("requests", "2.0", "2.1")]
    bundle = RepoBundle(git_repo=tmp_path, label="demo", workspaces=[wr])
    plan = post_apply_commit.plan_repo_commit(bundle)
    assert plan.skipped_reason is None
    assert set(plan.files) == {"pdm.lock", "pyproject.toml"}


def test_pip_tools_root_lock_and_requirements_in_in_commit_scope(
    tmp_path: Path, init_git_repo
) -> None:
    """requirements.txt + requirements.in are staged for root pip-tools workspaces."""
    init_git_repo(tmp_path)
    (tmp_path / "requirements.in").write_text("requests\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("requests==2.0.0\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True)
    (tmp_path / "requirements.in").write_text("requests==2.1.0\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("requests==2.1.0\n", encoding="utf-8")
    ws = Workspace(
        path=tmp_path,
        ecosystem="py",
        manager="pip-tools",
        git_repo=tmp_path,
        label="demo",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("requests", "2.0.0", "2.1.0")]
    bundle = RepoBundle(git_repo=tmp_path, label="demo", workspaces=[wr])
    plan = post_apply_commit.plan_repo_commit(bundle)
    assert plan.skipped_reason is None
    assert set(plan.files) == {"requirements.in", "requirements.txt"}


def test_precommit_root_config_in_commit_scope(tmp_path: Path, init_git_repo) -> None:
    """`.pre-commit-config.yaml` is staged for a root precommit workspace."""
    init_git_repo(tmp_path)
    (tmp_path / ".pre-commit-config.yaml").write_text(
        "repos:\n- repo: https://example.com/hooks\n  rev: v1.0.0\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True)
    (tmp_path / ".pre-commit-config.yaml").write_text(
        "repos:\n- repo: https://example.com/hooks\n  rev: v1.1.0\n",
        encoding="utf-8",
    )
    ws = Workspace(
        path=tmp_path,
        ecosystem="precommit",
        manager="precommit",
        git_repo=tmp_path,
        label="demo",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("https://example.com/hooks", "v1.0.0", "v1.1.0")]
    bundle = RepoBundle(git_repo=tmp_path, label="demo", workspaces=[wr])
    plan = post_apply_commit.plan_repo_commit(bundle)
    assert plan.skipped_reason is None
    assert plan.files == [".pre-commit-config.yaml"]


def test_deno_root_lock_and_manifest_in_commit_scope(tmp_path: Path, init_git_repo) -> None:
    """deno.lock + deno.json are staged for root Deno workspaces."""
    init_git_repo(tmp_path)
    (tmp_path / "deno.json").write_text('{"imports":{"std/":"https://x/"}}\n', encoding="utf-8")
    (tmp_path / "deno.lock").write_text("{}\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True)
    (tmp_path / "deno.lock").write_text('{"version":"4"}\n', encoding="utf-8")
    (tmp_path / "deno.json").write_text(
        '{"imports":{"std/":"https://x/","oak":"jsr:@oak/oak"}}\n', encoding="utf-8"
    )
    ws = Workspace(
        path=tmp_path,
        ecosystem="deno",
        manager="deno",
        git_repo=tmp_path,
        label="demo",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("jsr:@oak/oak", "?", "1.0.0")]
    bundle = RepoBundle(git_repo=tmp_path, label="demo", workspaces=[wr])
    plan = post_apply_commit.plan_repo_commit(bundle)
    assert plan.skipped_reason is None
    assert set(plan.files) == {"deno.lock", "deno.json"}


def test_pipenv_root_lock_and_manifest_in_commit_scope(tmp_path: Path, init_git_repo) -> None:
    """Pipfile.lock + Pipfile are staged for root pipenv workspaces."""
    init_git_repo(tmp_path)
    (tmp_path / "Pipfile").write_text('[packages]\nrequests = "*"\n', encoding="utf-8")
    (tmp_path / "Pipfile.lock").write_text('{"default":{}}', encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True)
    (tmp_path / "Pipfile.lock").write_text('{"default":{"requests":{}}}', encoding="utf-8")
    (tmp_path / "Pipfile").write_text('[packages]\nrequests = "==2.1"\n', encoding="utf-8")
    ws = Workspace(
        path=tmp_path,
        ecosystem="py",
        manager="pipenv",
        git_repo=tmp_path,
        label="demo",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("requests", "2.0", "2.1")]
    bundle = RepoBundle(git_repo=tmp_path, label="demo", workspaces=[wr])
    plan = post_apply_commit.plan_repo_commit(bundle)
    assert plan.skipped_reason is None
    assert set(plan.files) == {"Pipfile.lock", "Pipfile"}


# ---------------------------------------------------------------------------
# Container image pins applied but left uncommitted
# ---------------------------------------------------------------------------


def test_upgrade_scoped_paths_includes_container_files(tmp_path: Path, init_git_repo) -> None:
    """A container workspace's repinned image file must reach the commit.

    Container files have no fixed basename set, so before this they matched
    neither the root-basename nor the subdirectory-prefix rule and a digest
    bump was applied to the tree but never staged.

    The repo here carries both names for one file, the shape seen in the
    wild. Discovery dedupes by resolved path, so only one of them comes
    back; what matters is that the path git reports as modified — the
    symlink's target — is the one that gets staged.
    """
    init_git_repo(tmp_path)
    (tmp_path / "Containerfile").write_text("FROM fedora:44\n", encoding="utf-8")
    (tmp_path / "Dockerfile").symlink_to("Containerfile")
    ws = Workspace(
        path=tmp_path,
        ecosystem="container",
        manager="container",
        git_repo=tmp_path,
        label="root",
    )
    wr = WorkspaceResult(workspace=ws, status="ok")
    wr.changes = [Change("registry.fedoraproject.org/fedora:44", "sha256:old", "sha256:new")]
    bundle = RepoBundle(git_repo=tmp_path, label="root", workspaces=[wr])

    scoped = post_apply_commit.upgrade_scoped_paths(
        bundle, ["Containerfile", "Dockerfile", "unrelated.txt"]
    )
    assert "Containerfile" in scoped
    assert "unrelated.txt" not in scoped


def test_commit_leaves_previously_staged_files_out(tmp_path: Path, init_git_repo) -> None:
    bundle = _bundle(tmp_path, init_git_repo=init_git_repo)
    (tmp_path / "notes.md").write_text("someone else's work\n", encoding="utf-8")
    subprocess.run(["git", "add", "notes.md"], cwd=tmp_path, check=True)
    (tmp_path / "package-lock.json").write_text('{"v":2}', encoding="utf-8")
    bundle.workspaces[0].changes = [Change("pkg", "1", "2")]
    plan = post_apply_commit.plan_repo_commit(bundle)
    assert post_apply_commit.execute_commit_plan(plan).status == "committed"

    def _git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=tmp_path, capture_output=True, text=True, check=True
        ).stdout

    assert _git("show", "--name-only", "--format=", "HEAD").split() == ["package-lock.json"]
    assert _git("diff", "--cached", "--name-only").split() == ["notes.md"]


def test_a_hook_that_rewrites_files_leaves_nothing_staged(tmp_path: Path, init_git_repo) -> None:
    init_git_repo(tmp_path, commit=True, filename="version.txt")
    git = ["git", "-C", str(tmp_path)]
    (tmp_path / "lock.txt").write_text("a\n")
    subprocess.run([*git, "add", "lock.txt"], check=True)
    subprocess.run([*git, "commit", "-qm", "lock"], check=True)
    (tmp_path / "lock.txt").write_text("b\n")
    hook = tmp_path / ".git" / "hooks" / "pre-commit"
    hook.write_text(
        "#!/bin/sh\necho c > lock.txt && echo 2 > version.txt && git add lock.txt version.txt\n"
    )
    hook.chmod(0o755)

    plan = post_apply_commit.CommitPlan(tmp_path, "repo", "chore: bump", files=["lock.txt"])
    outcome = post_apply_commit.execute_commit_plan(plan)

    assert outcome.status == "committed"
    show = subprocess.run(
        [*git, "show", "HEAD:lock.txt", "HEAD:version.txt"], capture_output=True, text=True
    )
    assert show.stdout == "c\n2\n"
    assert (
        subprocess.run([*git, "status", "--porcelain"], capture_output=True, text=True).stdout == ""
    )


def test_commit_retry_refuses_a_file_edited_since_apply(tmp_path: Path, init_git_repo) -> None:
    from repo_ops_upgrade import report, run

    bundle = _bundle(tmp_path, init_git_repo=init_git_repo, commit=True)
    lock = tmp_path / "package-lock.json"
    lock.write_text('{"v":2}', encoding="utf-8")
    hook = tmp_path / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    bundle.workspaces[0].changes = [Change("pkg", "1", "2")]
    outcome = post_apply_commit.execute_commit_plan(post_apply_commit.plan_repo_commit(bundle))
    assert outcome.status == "failed"
    hook.unlink()
    payload = report.build_json_payload({}, roots=[], mode="apply", commits=[outcome])

    assert len(run._commit_only_plans(run._retry_commit_plans(payload))) == 1
    lock.write_text('{"v":2,"someone":"else"}', encoding="utf-8")
    assert run._commit_only_plans(run._retry_commit_plans(payload)) == []


def test_commit_retry_waits_on_the_apply_lock_and_rechecks_bytes(
    tmp_path: Path, init_git_repo
) -> None:
    from repo_ops_upgrade import run

    init_git_repo(tmp_path, commit=True, filename="lock.txt", content="a\n")
    (tmp_path / "lock.txt").write_text("b\n")
    plan = post_apply_commit.CommitPlan(
        tmp_path,
        "repo",
        "chore: bump",
        files=["lock.txt"],
        hashes={"lock.txt": post_apply_commit.content_hash(tmp_path, "lock.txt")},
    )

    held = run._try_lock(tmp_path)
    assert held is not None
    with pytest.raises(BlockingIOError):
        run._try_lock(tmp_path)
    held.close()

    assert run._commit_plan_current(plan)
    (tmp_path / "lock.txt").write_text("c\n")
    assert not run._commit_plan_current(plan)


def test_failed_commit_leaves_nothing_staged(tmp_path: Path, init_git_repo) -> None:
    bundle = _bundle(tmp_path, init_git_repo=init_git_repo)
    (tmp_path / "package-lock.json").write_text('{"v":2}', encoding="utf-8")
    hook = tmp_path / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    bundle.workspaces[0].changes = [Change("pkg", "1", "2")]
    plan = post_apply_commit.plan_repo_commit(bundle)
    outcome = post_apply_commit.execute_commit_plan(plan)
    assert outcome.status == "failed"
    staged = subprocess.run(
        ["git", "diff", "--cached", "--name-only"], cwd=tmp_path, capture_output=True, text=True
    ).stdout
    assert staged == ""


def test_plan_refuses_forbidden_owned_path(tmp_path: Path, init_git_repo) -> None:
    bundle = _bundle(tmp_path, init_git_repo=init_git_repo)
    (tmp_path / "package-lock.json").write_bytes(b"x")
    (tmp_path / ".env").write_bytes(b"x")
    wr = bundle.workspaces[0]
    wr.changes = [Change("pkg", "1", "2")]
    wr.owned_edits = _owned("package-lock.json", ".env")
    plan = post_apply_commit.plan_repo_commit(bundle)
    assert plan.skipped_reason is not None
    assert "forbidden paths: .env" in plan.skipped_reason
    assert not plan.files


def test_failed_add_unstages_paths_added_before_it(tmp_path: Path, init_git_repo) -> None:
    init_git_repo(tmp_path)
    (tmp_path / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    (tmp_path / "ignored.txt").write_text("x", encoding="utf-8")
    plan = post_apply_commit.CommitPlan(
        tmp_path, "demo", "msg", files=["package-lock.json", "ignored.txt"], hashes={}
    )
    outcome = post_apply_commit.execute_commit_plan(plan)
    assert outcome.status == "failed"
    assert "ignored.txt" in outcome.detail
    staged = subprocess.run(
        ["git", "diff", "--cached", "--name-only"], cwd=tmp_path, capture_output=True, text=True
    ).stdout
    assert staged == ""
