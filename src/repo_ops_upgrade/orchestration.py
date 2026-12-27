"""Workspace processing orchestration for plan/apply."""

from __future__ import annotations

import logging
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date
from itertools import groupby
from pathlib import Path
from typing import Literal

from repo_ops_core.filesystem import (
    begin_write_log,
    end_write_log,
    is_workspace_member,
    norm_rel,
    should_exclude,
)
from repo_ops_core.git import head_detached, is_git_dirty, is_submodule_checkout, run_git
from repo_ops_core.state import (
    cache_clear_dirty_skip,
    cache_record_behind_latest,
    cache_record_dirty_skip,
)
from repo_ops_core.text import first_error_line
from repo_ops_js.holds import hold_for_run, release_run_hold, resolve_package_hold
from repo_ops_js.overrides import overrides_audit
from repo_ops_lockfiles.constants import NODE_MANAGERS
from repo_ops_lockfiles.snapshots import (
    diff_workspace_snapshots,
    snapshot_workspace_files,
)
from repo_ops_models import (
    DIRTY_SKIP_MARKER,
    Change,
    OwnedEdit,
    Workspace,
    WorkspaceResult,
    WorkspaceSkip,
)
from repo_ops_upgrade import inflight
from repo_ops_upgrade import registry as ecosystems
from repo_ops_upgrade import verify as verify_mod
from repo_ops_upgrade.constants import BIOME_PKG
from repo_ops_upgrade.generate import run_generate
from repo_ops_upgrade.post_apply import (
    capture_worktree_state,
    classify_verify_fail_disposition,
    collect_changes_after_apply,
    note_foreign_changes,
    record_owned_edits,
    revert_workspace_after_verify_fail,
    tree_diff,
)
from repo_ops_upgrade.soup import sync_soup_versions
from repo_ops_upgrade.toolchains import apply_toolchains, merge_toolchains, plan_toolchain_pins
from repo_ops_upgrade_remediations_core.remediations import dispatch as dispatch_remediations
from repo_ops_upgrade_remediations_core.remediations import load_ecosystem_hooks

load_ecosystem_hooks()

logger = logging.getLogger(__name__)


OnVerifyFail = Literal["keep", "revert"]

# Protects stderr progress lines so parallel workers never interleave.
_PROGRESS_LOCK = threading.Lock()


def _format_elapsed(elapsed_s: float) -> str:
    """Human-readable duration for progress lines (glanceable slow-repo spotting)."""
    if elapsed_s < 60:
        return f"{elapsed_s:.1f}s"
    minutes = int(elapsed_s // 60)
    seconds = elapsed_s % 60
    return f"{minutes}m {seconds:.0f}s"


def _progress_line(result: WorkspaceResult, *, elapsed_s: float) -> str:
    ws = result.workspace
    label = ws.label or str(ws.path)
    n = len(result.changes)
    duration = _format_elapsed(elapsed_s)
    line = f"[done] {label} ({ws.manager}) — {n} change(s) in {duration}"
    if result.status == "fail":
        first_err = first_error_line(result.verify_error or result.error) or "failed"
        line = f"{line}, FAIL: {first_err}"
    return line


def _emit_progress(result: WorkspaceResult, *, elapsed_s: float) -> None:
    """Emit one [done] line to stderr if progress is enabled.

    The lock prevents torn lines under parallel execution.
    """
    with _PROGRESS_LOCK:
        print(_progress_line(result, elapsed_s=elapsed_s), file=sys.stderr)


def _emit_progress_grouped(results: list[WorkspaceResult]) -> None:
    """Collapse consecutive identical [done] lines into one ``xN workspaces`` line."""

    def _line(result: WorkspaceResult) -> str:
        elapsed = result.elapsed_s if result.elapsed_s is not None else 0.0
        return _progress_line(result, elapsed_s=elapsed)

    with _PROGRESS_LOCK:
        for line, group in groupby(results, key=_line):
            count = sum(1 for _ in group)
            suffix = f" x{count} workspaces" if count > 1 else ""
            print(f"{line}{suffix}", file=sys.stderr)


def process_workspace(
    result: WorkspaceResult,
    *,
    do_apply: bool,
    do_verify: bool,
    allow_dirty: bool,
    on_verify_fail: OnVerifyFail = "keep",
    repo_started_dirty: bool | None = None,
    emit_progress: bool = True,
    repo_workspaces: Sequence[Workspace] = (),
    check_foreign: bool = True,
    deferred_verify: list[Callable[[], WorkspaceResult]] | None = None,
) -> WorkspaceResult:
    _t0 = time.monotonic()
    out = _process_workspace_body(
        result,
        do_apply=do_apply,
        do_verify=do_verify,
        allow_dirty=allow_dirty,
        on_verify_fail=on_verify_fail,
        repo_started_dirty=repo_started_dirty,
        repo_workspaces=repo_workspaces,
        check_foreign=check_foreign,
        deferred_verify=deferred_verify,
    )
    elapsed = time.monotonic() - _t0
    out.elapsed_s = elapsed
    if out.status == "ok":
        # Feed the staleness store (plan and apply both compute behind_latest).
        # Skipped/failed workspaces carry no fresh behind data, so recording
        # only ok results keeps a dirty-skipped repo from spuriously resetting
        # its first-behind aging clock.
        # A package an active hold pins is not drifting, so it must not age a
        # repo's staleness score: an Expo app scored highest in the fleet purely
        # on dependencies its SDK bundles.
        # Resolve per monorepo member: an Expo app's package.json sits in its
        # own member dir, and the repo root knows nothing about the SDK.
        _ws = out.workspace
        unheld_behind = sum(
            1
            for c in out.behind_latest
            if not c.held_until
            and resolve_package_hold(
                replace(_ws, path=_ws.path / c.member) if c.member else _ws, c.name
            )
            is None
        )
        cache_record_behind_latest(
            out.workspace.git_repo,
            out.workspace.manager,
            unheld_behind,
            date.today(),
        )
    if emit_progress:
        _emit_progress(out, elapsed_s=elapsed)
    return out


def _is_managed_dirty_path(ws: Workspace, repo: Path, norm: str) -> bool:
    """True when *norm* is a manifest/lockfile this workspace's upgrade owns.

    The same basename set the lockfile snapshot and the commit scope use, so a
    file one of them would upgrade and commit is never foreign dirt here.
    """
    from repo_ops_upgrade.post_apply_commit import (
        _lockfile_names_for_manager,
        _manifest_names_for_manager,
    )

    names = _lockfile_names_for_manager(ws.manager) | _manifest_names_for_manager(ws.manager)
    if not names:
        return False
    path = repo / norm
    try:
        rel = path.resolve().relative_to(ws.path.resolve())
    except ValueError:
        return False
    if rel.parent == Path("."):
        return rel.name in names
    if ws.manager not in NODE_MANAGERS or rel.name not in names:
        return False
    # A root-scanned node monorepo's install rewrites member manifests too, and
    # the commit scope stages them, so a leftover there is still this upgrade's.
    from repo_ops_js.workspaces import yarn_workspace_members

    members = yarn_workspace_members(ws.path)
    return bool(members) and is_workspace_member(path.resolve().parent, ws.path.resolve(), members)


def _hash(repo: Path, rel: str) -> str:
    from repo_ops_upgrade.post_apply_commit import content_hash

    return content_hash(repo, rel)


def _adopted_dirty_paths(ws: Workspace) -> dict[str, str] | None:
    """Dirty paths that are only this upgrade's own files (path to hash), or None to skip.

    A run killed after apply leaves its manifest/lockfile writes behind; treating
    them as the operator's work would skip the repo on every later sweep and
    freeze its dependencies. A path counts only when the in-flight record lists
    it and its bytes still match what the run left; anything else dirty, or a git
    that cannot answer, keeps today's skip.
    """
    from repo_ops_upgrade.post_apply_commit import _parse_porcelain

    repo = ws.git_repo
    proc = run_git(
        repo,
        "status",
        "--porcelain",
        "-z",
        "--untracked-files=all",
        "--ignore-submodules=dirty",
        timeout=60,
    )
    if proc.returncode != 0:
        return None
    dirty = frozenset(norm_rel(p) for p in _parse_porcelain(proc.stdout))
    if not all(_is_managed_dirty_path(ws, repo, p) for p in dirty):
        return None
    recorded = inflight.load(repo)
    hashes = {p: _hash(repo, p) for p in dirty}
    if any(recorded.get(p) != h for p, h in hashes.items()):
        return None
    return hashes


def _foreign_dirty_paths(
    ws: Workspace, siblings: Sequence[Workspace] = (), adopted: dict[str, str] | None = None
) -> list[str]:
    """Tracked dirty paths that are not a manifest or lockfile of *ws* or a sibling workspace.

    A git that cannot answer reads as no foreign dirt, so only a clear answer refuses.
    """
    from repo_ops_upgrade.post_apply_commit import _parse_porcelain

    proc = run_git(
        ws.git_repo,
        "status",
        "--porcelain",
        "-z",
        "--untracked-files=no",
        "--ignore-submodules=dirty",
        timeout=60,
    )
    if proc.returncode != 0:
        return []
    dirty = {norm_rel(p) for p in _parse_porcelain(proc.stdout)}
    recorded = inflight.load(ws.git_repo) if adopted is not None else {}
    if adopted is not None:
        adopted.update(
            (p, digest)
            for p in dirty & recorded.keys()
            if (digest := _hash(ws.git_repo, p)) == recorded[p]
        )
    owners = [ws, *siblings]
    # A Go member's bump rewrites the repo's go.work directive, which no one member owns.
    work_file = any(o.manager == "go" for o in owners)
    return sorted(
        p
        for p in dirty
        if not (adopted is not None and p in adopted)
        if p in recorded
        or (
            not (work_file and Path(p).name in ("go.work", "go.work.sum"))
            and not any(_is_managed_dirty_path(o, ws.git_repo, p) for o in owners)
        )
    )


def _restore_paths_to_head(repo: Path, paths: frozenset[str]) -> bool:
    """Put *paths* back to HEAD, deleting the ones HEAD never had.

    The caller passes only paths recorded as repo-ops' own writes.
    """
    tracked = run_git(
        repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", *sorted(paths), timeout=60
    )
    if tracked.returncode != 0:
        return False
    in_head = set(tracked.stdout.split("\0")) - {""}
    for rel in paths - in_head:
        (repo / rel).unlink(missing_ok=True)
    if not in_head:
        return True
    proc = run_git(repo, "checkout", "HEAD", "--", *sorted(in_head), timeout=120)
    if proc.returncode != 0:
        logger.warning(
            "HEAD restore failed for %s (rc=%d): %s",
            repo,
            proc.returncode,
            (proc.stderr or proc.stdout).strip(),
        )
    return proc.returncode == 0


def _retry_with_biome_held(
    failed: WorkspaceResult,
    biome: Change,
    verify_error: str,
    *,
    do_verify: bool,
    allow_dirty: bool,
    on_verify_fail: OnVerifyFail,
    repo_workspaces: Sequence[Workspace] = (),
) -> WorkspaceResult:
    """Re-apply a reverted workspace with Biome capped at its current version.

    A Biome bump that still fails verify after its safe fixes must not cost the
    workspace its other bumps; the hold is scoped to this call.
    """
    ws = failed.workspace
    first_line = verify_error.splitlines()[0] if verify_error else "verify failed"
    reason = (
        f"{BIOME_PKG} {biome.from_ver} → {biome.to} failed verify after safe fixes: {first_line}"
    )
    hold_for_run(ws, BIOME_PKG, biome.from_ver, reason)
    try:
        retry = _process_workspace_body(
            WorkspaceResult(workspace=ws),
            do_apply=True,
            do_verify=do_verify,
            allow_dirty=allow_dirty,
            on_verify_fail=on_verify_fail,
            repo_started_dirty=failed.started_dirty,
            repo_workspaces=repo_workspaces,
            biome_held=True,
        )
    finally:
        release_run_hold(ws, BIOME_PKG)
    retry.remediations.append(
        {"id": "biome_hold", "status": "held", "detail": f"held at {biome.from_ver}: {reason}"}
    )
    return retry


def _process_workspace_body(
    result: WorkspaceResult,
    *,
    do_apply: bool,
    do_verify: bool,
    allow_dirty: bool,
    on_verify_fail: OnVerifyFail,
    repo_started_dirty: bool | None = None,
    biome_held: bool = False,
    repo_workspaces: Sequence[Workspace] = (),
    check_foreign: bool = True,
    deferred_verify: list[Callable[[], WorkspaceResult]] | None = None,
) -> WorkspaceResult:
    ws = result.workspace
    if should_exclude(str(ws.path)):
        result.status = "skip"
        result.error = "excluded path"
        return result

    before_snap: dict[Path, bytes] | None = None
    before_tree = None
    adopted_hashes: dict[str, str] = {}
    if do_apply:
        # Snapshotted once per bundle by the caller when repo_started_dirty is
        # given, rather than re-checked live here — an earlier sibling workspace
        # in the same repo/run may have already applied its own (not-yet-
        # committed) changes, which would otherwise make every later sibling look
        # dirty and skip outright even though the repo was clean at run-start.
        # Falls back to a live check when the caller has no bundle context
        # (e.g. direct process_workspace callers/tests).
        result.started_dirty = (
            is_git_dirty(ws.git_repo) if repo_started_dirty is None else repo_started_dirty
        )
        if head_detached(ws.git_repo):
            # A commit on a detached HEAD belongs to no branch. A submodule child
            # is detached by design, so it only warns.
            if is_submodule_checkout(ws.git_repo):
                logger.warning("%s: detached HEAD in a submodule checkout", ws.git_repo)
            elif allow_dirty:
                result.status = "fail"
                result.error = "detached HEAD: check out a branch before applying"
                return result
            else:
                result.status = "skip"
                result.error = f"{DIRTY_SKIP_MARKER}: detached HEAD (check out a branch)"
                cache_record_dirty_skip(ws.git_repo, date.today())
                return result
        if result.started_dirty and not allow_dirty:
            adopted = _adopted_dirty_paths(ws)
            if adopted is None:
                result.status = "skip"
                result.error = (
                    f"{DIRTY_SKIP_MARKER} (name the checkout as a root to update it anyway)"
                )
                cache_record_dirty_skip(ws.git_repo, date.today())
                return result
            result.adopted_dirty = frozenset(adopted)
            adopted_hashes = adopted
        elif result.started_dirty and check_foreign:
            # A named root runs even when dirty, but the verify would gate
            # someone's in-progress edit and a failure would strand the bump.
            foreign = _foreign_dirty_paths(ws, repo_workspaces, adopted_hashes)
            if foreign:
                result.status = "fail"
                result.error = f"dirty: {', '.join(foreign)}; commit or stash first"
                return result
            result.adopted_dirty = frozenset(adopted_hashes)

        # Repo processed cleanly — clear any stale dirty-skip entry.
        cache_clear_dirty_skip(ws.git_repo)
        before_tree = capture_worktree_state(ws.git_repo)
        before_snap = snapshot_workspace_files(ws.path, ws.manager)
        begin_write_log()
        try:
            planned_pins = plan_toolchain_pins(ws)
            behind_after = ecosystems.apply_workspace(ws)
            if behind_after:
                # Direct deps the apply left behind (yarn).
                result.behind_latest = behind_after
            after_snap = snapshot_workspace_files(ws.path, ws.manager)
            result.changes = diff_workspace_snapshots(before_snap, after_snap, ws.manager)
            if not result.changes:
                result.changes = collect_changes_after_apply(ws)
            result.changes, result.behind_latest = merge_toolchains(
                result.changes, result.behind_latest, *apply_toolchains(ws, planned_pins)
            )
            sync_soup_versions(ws.git_repo, result.changes, [ws.path, ws.git_repo], ws.manager)
            if ws.ecosystem == "node":
                result.overrides_audit = overrides_audit(ws.path, ws.manager)
        except Exception as exc:  # any parse crash must still reach the rollback record
            result.status = "skip" if isinstance(exc, WorkspaceSkip) else "fail"
            result.error = str(exc)
            result.owned_edits = record_owned_edits(
                ws,
                before_snap,
                before_tree,
                capture_worktree_state(ws.git_repo),
                _written_rel(ws, result, end_write_log()),
                result.foreign,
            )
            inflight.record(
                ws.git_repo, {rel: _hash(ws.git_repo, rel) for rel in result.owned_edits}
            )
            return result
    else:
        result = ecosystems.check_workspace(ws)

    if not (do_apply and result.status == "fail"):
        result.pre_apply_snapshot = before_snap or {}
        dispatch_remediations(result, apply=do_apply)
        result.pre_apply_snapshot = {}

    # Verify exists to catch an upgrade this run made. When the apply and its
    # remediations wrote nothing, the gate can only be judging state the run
    # never touched, which is CI's job and costs a full gate per repo.
    applied_tree = capture_worktree_state(ws.git_repo) if do_apply else None
    if before_snap is not None:
        result.owned_edits = record_owned_edits(
            ws,
            before_snap,
            before_tree,
            applied_tree,
            _written_rel(ws, result, end_write_log()),
            result.foreign,
        )
    if allow_dirty and check_foreign:
        for rel, digest in adopted_hashes.items():
            if rel not in result.owned_edits and _hash(ws.git_repo, rel) != digest:
                continue
            head = subprocess.run(
                ["git", "-C", str(ws.git_repo), "show", f"HEAD:{rel}"],
                capture_output=True,
                timeout=60,
            )
            path = ws.git_repo / rel
            applied = path.read_bytes() if path.is_file() else None
            result.owned_edits[rel] = OwnedEdit(
                before=head.stdout if head.returncode == 0 else None,
                from_head=True,
                applied=applied,
            )
    wrote_nothing = (
        do_apply
        and before_tree is not None
        and applied_tree == before_tree
        and not result.owned_edits
    )
    if wrote_nothing:
        result.verify_skipped = True
        # Nothing was verified, so leftovers an earlier run wrote are not committed.
        result.adopted_dirty = frozenset()
    elif result.owned_edits:
        inflight.record(ws.git_repo, {rel: _hash(ws.git_repo, rel) for rel in result.owned_edits})

    def _verify_applied(refresh: bool = False) -> WorkspaceResult:
        nonlocal applied_tree
        if refresh:
            # Siblings applied since: their edits are not another writer's.
            applied_tree = capture_worktree_state(ws.git_repo)
        generated: set[str] = set()
        try:
            # The gate may check generated files, so they must be fresh first.
            verr, generated = _record_generate(result)
            result.generated = True
            if not verr:
                verr = verify_mod.verify_workspace(ws, owned_edits=result.owned_edits)
        except Exception as exc:
            # A verify that cannot finish (e.g. a gate timeout) is a failed
            # verify, and must reach the revert below like any other.
            verr = str(exc)
        if verr:
            result.verify_error = verr
            result.status = "fail"
            foreign_now = (
                tree_diff(
                    ws.git_repo, applied_tree, ignore_new_untracked=True, ignore_verify_owned=True
                )
                if applied_tree
                else None
            )
            # What [generate] just wrote is this run's, unless its bytes changed since.
            foreign_now = [
                rel
                for rel in foreign_now or []
                if rel not in generated
                or _file_bytes(ws.git_repo / rel) != result.owned_edits[rel].applied
            ]
            # Every note below follows the verify's own cause, never replaces it.
            if foreign_now:
                note = f"verify ran while another writer changed: {', '.join(foreign_now)}"
                result.error = f"{result.error or verr}; {note}"
                result.foreign = sorted({*result.foreign, *foreign_now})
            if before_snap is not None:
                reverted_ok = True
                if on_verify_fail == "revert":
                    try:
                        outcome = revert_workspace_after_verify_fail(
                            ws, result.owned_edits, before_tree
                        )
                        reverted_ok = outcome.ok
                        foreign = outcome.foreign
                        if refresh and applied_tree is not None:
                            # What siblings applied before this verify is theirs to undo.
                            late = set(tree_diff(ws.git_repo, applied_tree) or [])
                            foreign = [rel for rel in foreign if rel in late]
                        if foreign:
                            result.foreign = sorted({*result.foreign, *foreign})
                            result.error = note_foreign_changes(result.error or verr, foreign)
                    except (
                        RuntimeError,
                        OSError,
                        ValueError,
                        subprocess.SubprocessError,
                    ) as exc:
                        # Align with apply-path catch set so git timeouts
                        # classify as revert failure rather than worker crash.
                        logger.warning("revert after verify fail failed: %s", exc)
                        reverted_ok = False
                        result.error = f"{result.error or verr}; revert failed: {exc}"
                    result.reverted_ok = reverted_ok
                if result.adopted_dirty and reverted_ok and on_verify_fail == "revert":
                    # The leftovers were a killed run's own writes, never committed
                    # work: a failed verify leaves the repo at HEAD, not dirty again.
                    mine = frozenset(
                        rel
                        for rel, digest in adopted_hashes.items()
                        if _hash(ws.git_repo, rel) == digest
                    )
                    if _restore_paths_to_head(ws.git_repo, mine):
                        note = (
                            "adopted dirty manifests/lockfiles left by an earlier run "
                            "were reverted to HEAD"
                        )
                        result.error = f"{result.error or verr}; {note}"
                    else:
                        result.reverted_ok = False
                        note = "could not revert adopted dirty files to HEAD"
                        result.error = f"{result.error or verr}; {note}"
                if result.reverted_ok and on_verify_fail == "revert":
                    inflight.forget(ws.git_repo, {*result.owned_edits, *adopted_hashes})
                result.verify_fail_disposition = classify_verify_fail_disposition(
                    ws, before_snap, reverted_ok=result.reverted_ok
                )
                biome = next((c for c in result.changes if c.name == BIOME_PKG), None)
                if (
                    result.reverted_ok
                    and not biome_held
                    and biome is not None
                    and re.fullmatch(r"\d+(\.\d+){0,2}", biome.from_ver)
                ):
                    return _retry_with_biome_held(
                        result,
                        biome,
                        verr,
                        do_verify=do_verify,
                        allow_dirty=allow_dirty,
                        on_verify_fail=on_verify_fail,
                        repo_workspaces=repo_workspaces,
                    )
        return result

    if do_apply and do_verify and result.status != "fail" and not wrote_nothing:
        if deferred_verify is not None:
            deferred_verify.append(lambda: _verify_applied(True))
            return result
        return _verify_applied()
    return result


def _skipped_before_apply(result: WorkspaceResult) -> bool:
    """True when *result* never reached apply (exclude, dirty/foreign, detached HEAD)."""
    err = result.error or ""
    if result.status == "skip":
        return err == "excluded path" or DIRTY_SKIP_MARKER in err
    if result.status == "fail":
        return err.startswith("dirty:") or err.startswith("detached HEAD")
    return False


def _file_bytes(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


def _record_generate(result: WorkspaceResult) -> tuple[str | None, set[str]]:
    """Run ``[generate].run`` and record the paths it changed as *result*'s owned edits."""
    ws = result.workspace
    generate_error, generate_rels = run_generate(ws.git_repo)
    for rel in generate_rels:
        result.owned_edits[rel] = OwnedEdit(
            before=None, from_head=True, applied=_file_bytes(ws.git_repo / rel)
        )
    if generate_rels:
        result.verify_skipped = False
        inflight.record(ws.git_repo, {rel: _hash(ws.git_repo, rel) for rel in result.owned_edits})
    return generate_error, generate_rels


def finish_repo_generate(results: list[WorkspaceResult], *, do_verify: bool) -> None:
    """Run ``[generate].run`` once after the last workspace that reached apply.

    No-op when every workspace returned before apply. Error and changed paths
    land on that last applied result (verify failure, owned_edits/commit).
    """
    last = next((r for r in reversed(results) if not _skipped_before_apply(r)), None)
    if last is None:
        return
    if last.generated:
        return
    ws = last.workspace
    generate_error, generate_rels = _record_generate(last)
    if do_verify:
        verr = generate_error
        if not verr and generate_rels:
            try:
                verr = verify_mod.verify_workspace(ws, owned_edits=last.owned_edits)
            except Exception as exc:
                verr = str(exc)
        if verr:
            last.verify_error = verr
            last.status = "fail"


def _written_rel(ws: Workspace, result: WorkspaceResult, logged: set[Path]) -> set[str]:
    """Repo-relative paths apply wrote: its logged writes plus files remediations declared."""
    repo = ws.git_repo.resolve()
    paths = set(logged)
    for entry in result.remediations:
        if entry.get("status") == "applied":
            paths.update((ws.path / f).resolve() for f in entry.get("files") or [])
    out: set[str] = set()
    for p in paths:
        try:
            out.add(str(p.relative_to(repo)))
        except ValueError:
            continue
    return out


def filter_workspaces(
    workspaces: list[Workspace],
    eco_filter: str | None,
    manager_filter: str | None = None,
) -> list[Workspace]:
    result = workspaces
    if eco_filter:
        result = [w for w in result if w.ecosystem == eco_filter]
    if manager_filter:
        result = [w for w in result if w.manager == manager_filter]
    return result
