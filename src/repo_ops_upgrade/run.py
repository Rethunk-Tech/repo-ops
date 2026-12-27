"""Upgrade plan/apply orchestration (shared by console entry points)."""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import fcntl
import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import replace
from itertools import groupby
from pathlib import Path
from typing import IO

from repo_ops_core import archived, owned
from repo_ops_core.cli import (
    build_upgrade_parser,
    default_jobs,
    resolve_scan_roots,
    wire_verbose,
)
from repo_ops_core.config import (
    ConfigError,
    load_global_config,
    load_repo_config,
)
from repo_ops_core.exclude import (
    filter_repo_paths,
    merge_exclude_patterns,
    workspace_matches_exclude,
)
from repo_ops_core.filesystem import new_run_dir, norm_rel, runs_dir, write_json_atomic
from repo_ops_core.git import is_git_dirty, run_git
from repo_ops_core.parallel import run_bounded_pool
from repo_ops_core.process import isolate_user_config
from repo_ops_core.tee import tee_stdout_stderr
from repo_ops_core.text import first_error_line
from repo_ops_go import go as go_mod
from repo_ops_models import ActionBump, RepoBundle, Workspace, WorkspaceResult
from repo_ops_upgrade import (
    actions,
    orchestration,
    post_apply_commit,
    report,
    submodules,
    toolchains,
)
from repo_ops_upgrade import discovery as workspace_discovery
from repo_ops_upgrade.discovery import DiscoveryDiagnostics
from repo_ops_upgrade.post_apply import (
    FAILED_CLEAN,
    WorktreeState,
    capture_worktree_state,
    note_foreign_changes,
    note_retry_skipped,
    reinstall_from_lockfile,
    rollback_owned_edits,
    tree_diff,
)

_DIGEST_STATUSES = frozenset({"fail", "skip", "held"})
_RETRY_STATUSES = frozenset({"fail", "skip"})


def _has_actionable_work(bundles: dict[Path, RepoBundle]) -> bool:
    for bundle in bundles.values():
        for wr in bundle.workspaces:
            if wr.changes or wr.remediations or wr.status not in ("ok", "skip"):
                return True
        # ``warn`` (actionlint's shellcheck note), ``policy`` observations and
        # report-only "newer major" rows are not drift plan can act on; counting
        # them would turn every plan into a permanent exit 1.
        summary = bundle.actions_summary()
        if summary["failures"] or summary["bumps"]:
            return True
    return False


def _failure_exit_code(apply: bool) -> int:
    """Plan keeps 1 for drift, so its failures exit 3; apply failures stay 1."""
    return 1 if apply else 3


def _resolve_exit_code(
    bundles: dict[Path, RepoBundle],
    *,
    apply: bool,
    has_actionable_work: bool,
) -> int:
    if report.count_failures(bundles) > 0:
        return _failure_exit_code(apply)
    if not apply and has_actionable_work:
        return 1
    return 0


def _rollback_vetoed_repo(
    repo: Path,
    repo_before: WorktreeState | None,
    results: list[WorkspaceResult],
) -> None:
    """Undo the passing siblings of a failed workspace, touching only their own edits."""
    tree_ok = repo_before is not None
    # Newest first: two workspaces can edit one file (a root's bun and container updates), and
    # undoing the later edit is what uncovers the bytes the earlier one wrote. That includes a
    # verify-failed workspace, whose own revert had to leave such a file alone.
    for wr in reversed(results):
        if wr.status == "skip":
            continue
        tree_ok = rollback_owned_edits(repo, wr.owned_edits) and tree_ok
    foreign = tree_diff(repo, repo_before) if repo_before is not None else None
    if foreign is None:
        tree_ok = False
    failed = [wr for wr in results if wr.status == "fail"]
    if failed:
        labels = []
        for wr in failed:
            path = wr.workspace.path
            rel = path.relative_to(repo) if path.is_relative_to(repo) else path
            labels.append("." if str(rel) == "." else str(rel))
        print(
            "skip reverted: "
            + ", ".join(labels)
            + " failed; other workspaces in this repo rolled back"
        )
    if foreign:
        # One list for the repo; attaching it to every sibling skip row
        # reprinted the same files once per workspace.
        print(note_foreign_changes("", foreign).lstrip(" :"))
    lockfiles = {
        "bun": ("bun.lock", "bun.lockb"),
        "npm": ("npm-shrinkwrap.json", "package-lock.json"),
        "pnpm": ("pnpm-lock.yaml",),
        "yarn": ("yarn.lock",),
    }
    installed: dict[tuple[str, Path], bool] = {}
    for wr in results:
        # A verify-failed workspace that fully reverted has reinstalled itself.
        verify_failed = wr.verify_fail_disposition is not None
        if wr.status == "skip" or (verify_failed and wr.reverted_ok):
            continue
        ws = wr.workspace
        target = ws.path
        if ws.manager in lockfiles and ws.path.is_relative_to(ws.git_repo):
            for directory in (ws.path, *ws.path.parents):
                if any((directory / name).is_file() for name in lockfiles[ws.manager]):
                    target = directory
                    break
                if directory == ws.git_repo:
                    break
        key = (ws.manager, target)
        if key not in installed:
            installed[key] = reinstall_from_lockfile(replace(ws, path=target))
        installed_ok = installed[key]
        if wr.status == "ok":
            wr.status = "skip"
            wr.error = "reverted: another workspace in this repo failed"
        reverted = tree_ok and installed_ok and not foreign
        if verify_failed and reverted and not wr.adopted_dirty:
            wr.reverted_ok = True
            wr.verify_fail_disposition = FAILED_CLEAN
        else:
            wr.reverted_ok = wr.reverted_ok and reverted


def _drop_archived(
    bundles: dict[Path, RepoBundle],
    *,
    named_roots: set[Path],
    fleet: bool,
    lister: archived.ArchiveLister = archived.gh_archived_lister,
) -> bool:
    """Remove archived-upstream repos from *bundles*; True when a named path was refused."""
    repos = sorted({b.git_repo for b in bundles.values()})
    scan = archived.scan_archived(repos, lister)
    archived.print_archive_report(scan, checked=len(repos))
    refused = False
    for _, bundle in _pop_repos(bundles, lambda repo: repo in scan.archived):
        repo = bundle.git_repo
        if not fleet and repo.resolve() in named_roots:
            print(archived.archived_message(repo, scan.archived[repo]), file=sys.stderr)
            refused = True
    return refused


def _pop_repos(
    bundles: dict[Path, RepoBundle], pred: Callable[[Path], bool]
) -> list[tuple[Path, RepoBundle]]:
    """Remove and return every bundle whose git repo satisfies *pred*."""
    return [(p, bundles.pop(p)) for p in [p for p, b in bundles.items() if pred(b.git_repo)]]


def _try_lock(repo: Path) -> IO[str] | None:
    """Take *repo*'s apply lock; the open handle holds it. None when git names no git dir.

    Raises BlockingIOError when another apply holds it.
    """
    git_dir = run_git(repo, "rev-parse", "--absolute-git-dir").stdout.strip()
    if not git_dir:
        return None
    handle = (Path(git_dir) / "repo-ops.lock").open("a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise
    return handle


def _drop_locked(
    bundles: dict[Path, RepoBundle], *, named_roots: set[Path], fleet: bool
) -> tuple[list[IO[str]], bool]:
    """Take each repo's apply lock, dropping repos another apply holds.

    Returns the open lock files, which hold the locks until closed, and True when
    a named path was refused. Two applies in one checkout would install, roll back
    and commit over each other's edits.
    """
    held: dict[Path, IO[str]] = {}
    refused = False
    for path in list(bundles):
        repo = bundles[path].git_repo
        if repo in held:
            continue
        try:
            handle = _try_lock(repo)
        except BlockingIOError:
            _pop_repos(bundles, repo.__eq__)
            print(f"[skip] {repo}: another repo-ops apply is working in it", file=sys.stderr)
            refused = refused or (not fleet and repo.resolve() in named_roots)
            continue
        if handle is not None:
            held[repo] = handle
    return list(held.values()), refused


def _load_repo_configs(
    bundles: dict[Path, RepoBundle],
) -> tuple[dict[Path, dict], dict[Path, RepoBundle]]:
    """Load each repo's ``.repo-ops.toml``.

    Repos whose file does not parse leave *bundles* and come back with every
    workspace failed, unprocessed, for the report to list.
    """
    configs: dict[Path, dict] = {}
    bad: dict[Path, str] = {}
    for bundle in bundles.values():
        repo = bundle.git_repo
        if repo in configs or repo in bad:
            continue
        try:
            configs[repo] = load_repo_config(repo)
        except ConfigError as exc:
            bad[repo] = f"unreadable .repo-ops.toml: {exc.detail}"
            print(f"[fail] {repo}: {bad[repo]}", file=sys.stderr)
    failed: dict[Path, RepoBundle] = {}
    for path, bundle in _pop_repos(bundles, lambda repo: repo in bad):
        for wr in bundle.workspaces:
            wr.status, wr.error = "fail", bad[bundle.git_repo]
        failed[path] = bundle
    return configs, failed


def _drop_foreign(bundles: dict[Path, RepoBundle]) -> list[str]:
    """Remove repos outside our orgs and forks, however they were reached; return their paths."""
    kept = set(owned.filter_owned(sorted({b.git_repo for b in bundles.values()})))
    dropped = _pop_repos(bundles, lambda repo: repo not in kept)
    return sorted({str(p) for p, _ in dropped})


def _filter_submodule_parents(
    links: list[submodules.SubmoduleLink],
    *,
    bundles: dict[Path, RepoBundle],
    repo_cfgs: dict[Path, dict],
    exclude_patterns: list[str],
    named_roots: set[Path],
    repo_locks: list[IO[str]],
    apply: bool,
) -> list[submodules.SubmoduleLink]:
    """Keep links whose parent passes the owned, exclude and apply-lock checks bundles pass."""
    parents = sorted({link.parent for link in links})
    owned_parents = set(owned.filter_owned(parents))
    locked = {b.git_repo.resolve() for b in bundles.values()}
    kept: set[Path] = set()
    for parent in parents:
        if parent not in owned_parents:
            print(f"[skip] {parent}: submodules: not our org", file=sys.stderr)
            continue
        patterns = merge_exclude_patterns(
            exclude_patterns, repo_cfgs.get(parent, {}).get("exclude")
        )
        if parent.resolve() not in named_roots and filter_repo_paths([parent], patterns)[1]:
            print(f"[skip] {parent}: submodules: excluded", file=sys.stderr)
            continue
        if apply and parent.resolve() not in locked:
            try:
                handle = _try_lock(parent)
            except BlockingIOError:
                print(f"[skip] {parent}: another repo-ops apply is working in it", file=sys.stderr)
                continue
            if handle is not None:
                repo_locks.append(handle)
            locked.add(parent.resolve())
        kept.add(parent)
    return [link for link in links if link.parent in kept]


def _cli_flag(args: object, name: str) -> bool:
    """Return True only for an explicit True CLI flag.

    ``bool(getattr(...))`` is unsafe with bare ``MagicMock`` doubles: missing
    attributes auto-create truthy mocks. Identity ``is True`` matches argparse
    ``store_true`` and rejects mocks.
    """
    return getattr(args, name, False) is True


def _runs_root() -> Path:
    return runs_dir()


def _retry_failed_run(value: str) -> str:
    """Return RUN, or '' (newest run) when argparse stole a checkout as RUN.

    ``--retry-failed`` is ``nargs='?'``, so ``apply --retry-failed /checkout``
    binds the path as RUN instead of as a root.
    """
    if not value:
        return value
    p = Path(value).expanduser()
    if p.is_file() or (p.is_dir() and (p / "report.json").is_file()):
        return value
    named = _runs_root() / value
    if named.is_file() or (named.is_dir() and (named / "report.json").is_file()):
        return value
    if p.is_dir():
        return ""
    return value


def _resolve_report_path(run: str | None, *, apply_only: bool = False) -> Path:
    if run:
        p = Path(run).expanduser()
        if p.is_file():
            return p
        if p.is_dir() and (p / "report.json").is_file():
            return p / "report.json"
        named = _runs_root() / run
        if named.is_dir() and (named / "report.json").is_file():
            return named / "report.json"
        if named.is_file():
            return named
        raise FileNotFoundError(f"no report.json for run {run!r}")
    root = _runs_root()
    if not root.is_dir():
        raise FileNotFoundError(f"no runs directory at {root}")
    candidates = sorted(
        (
            p
            for p in root.iterdir()
            if p.is_dir()
            and (p / "report.json").is_file()
            and (not apply_only or p.name.endswith("-apply"))
        ),
        key=lambda p: p.name,
        reverse=True,
    )
    if not candidates:
        raise FileNotFoundError(f"no runs with report.json under {root}")
    # An apply outranks a later plan: it is the run whose failures need reading.
    newest_apply = next((p for p in candidates if p.name.endswith("-apply")), candidates[0])
    return newest_apply / "report.json"


def _workspace_dicts(payload: object) -> list[dict]:
    if not isinstance(payload, dict):
        return []
    found: list[dict] = []
    for repo in payload.get("repos") or []:
        if not isinstance(repo, dict):
            continue
        for ws in repo.get("workspaces") or []:
            if isinstance(ws, dict):
                found.append(ws)
    return found


def _package_digest_rows(payload: object) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    for ws in _workspace_dicts(payload):
        path = str(ws.get("path") or "")
        status = str(ws.get("status") or "")
        if status in _DIGEST_STATUSES and path:
            err = first_error_line(ws.get("error") or ws.get("verify_error"))
            rows.append((status, path, err))
        if not path:
            continue
        for entry in ws.get("behind_latest") or []:
            if not isinstance(entry, dict) or "held" not in entry:
                continue
            name = str(entry.get("name") or "")
            if not name:
                continue
            err = f"{name} held <= {entry['held']}"
            if until := entry.get("held_until"):
                err = f"{name} {entry.get('to')} held, too young until {until}"
            reason = entry.get("hold_reason")
            if reason:
                err = f"{err}, {reason}"
            rows.append(("held", path, err))
    return rows


def _failed_commits(payload: object) -> list[dict]:
    commits = payload.get("commits") if isinstance(payload, dict) else None
    return [c for c in commits or [] if isinstance(c, dict) and c.get("status") == "failed"]


def _gates_digest_lines(payload: dict) -> list[str]:
    lines = []
    for repo in payload.get("repos") or []:
        status = str(repo.get("status", ""))
        if status not in ("fail", "error"):
            continue
        failed = ", ".join(repo.get("failed") or []) or first_error_line(repo.get("detail"))
        logs = " ".join(repo.get("logs") or [])
        lines.append(
            f"{status.upper()} {repo.get('label') or repo.get('repo')}  {failed}  {logs}".rstrip()
        )
    return lines


def _digest_lines_from_payload(payload: object) -> list[str]:
    if isinstance(payload, dict) and payload.get("mode") == "gates":
        return _gates_digest_lines(payload)
    lines = []
    for c in _failed_commits(payload):
        err = first_error_line(c.get("detail"))
        lines.append(f"commit-fail {c.get('repo')}  {err}".rstrip())
    for status, path, err in _package_digest_rows(payload):
        lines.append(f"{status} {path}  {err}".rstrip())
    return lines


def _retry_paths_from_payload(payload: object) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for ws in _workspace_dicts(payload):
        status = str(ws.get("status", ""))
        if status not in _RETRY_STATUSES:
            continue
        path = str(ws.get("path") or "")
        if not path or path in seen:
            continue
        seen.add(path)
        out.append(path)
    for c in _failed_commits(payload):
        path = str(c.get("repo") or "")
        if path and path not in seen:
            seen.add(path)
            out.append(path)
    return out


def _retry_commit_plans(payload: object) -> dict[Path, post_apply_commit.CommitPlan]:
    plans = {}
    for c in _failed_commits(payload):
        files, message = c.get("files"), c.get("message")
        if files and message and c.get("repo"):
            repo = Path(str(c["repo"]))
            hashes = c.get("hashes")
            plans[repo.resolve()] = post_apply_commit.CommitPlan(
                repo,
                str(c.get("label") or repo.name),
                str(message),
                list(files),
                hashes=dict(hashes) if isinstance(hashes, dict) else {},
            )
    return plans


def _dirty_paths(repo: Path) -> set[str] | None:
    proc = run_git(repo, "status", "--porcelain", "-z", "--ignore-submodules=dirty", timeout=30)
    if proc.returncode != 0:
        return None
    return set(post_apply_commit._parse_porcelain(proc.stdout))


def _commit_only_plans(
    retry_commits: dict[Path, post_apply_commit.CommitPlan],
) -> list[post_apply_commit.CommitPlan]:
    """Failed commits whose checkout holds exactly the edits that commit was to record."""
    plans = []
    for repo, plan in retry_commits.items():
        if not repo.is_dir():
            print(f"[commit skip] {plan.label}: {repo} no longer exists", file=sys.stderr)
            continue
        if _commit_plan_current(plan):
            plans.append(plan)
    return plans


def _commit_plan_current(plan: post_apply_commit.CommitPlan) -> bool:
    """True when the checkout holds exactly the edits *plan* hashed, byte for byte."""
    if _dirty_paths(plan.git_repo) != set(plan.files):
        return False
    changed = [
        f
        for f in plan.files
        if plan.hashes.get(f) != post_apply_commit.content_hash(plan.git_repo, f)
    ]
    if changed:
        print(f"[commit skip] {plan.label}: changed since apply: {', '.join(changed)}")
    return not changed


def _print_report_digest(report_path: Path) -> None:
    payload = json.loads(report_path.read_text())
    for line in _digest_lines_from_payload(payload):
        print(line)


def _dirty_file_count(repo: Path) -> int:
    try:
        proc = run_git(repo, "status", "--porcelain", "--ignore-submodules=dirty", timeout=30)
    except subprocess.TimeoutExpired:
        return 0
    if proc.returncode != 0:
        return 0
    return sum(1 for line in proc.stdout.splitlines() if line.strip())


def _print_dirty_skip_table(bundles: dict[Path, RepoBundle]) -> None:
    rows: list[tuple[str, int, str]] = []
    seen: set[Path] = set()
    for bundle in bundles.values():
        repo = bundle.git_repo
        if repo in seen or not bundle.any_dirty_skip():
            continue
        seen.add(repo)
        count = _dirty_file_count(repo)
        rows.append((str(repo), count, f"repo-ops apply {repo}"))
    if not rows:
        return
    path_w = max(len("path"), max(len(r[0]) for r in rows))
    count_w = max(len("dirty"), max(len(str(r[1])) for r in rows))
    print("dirty-skipped repos:")
    print(f"{'path':<{path_w}}  {'dirty':>{count_w}}  re-run")
    for path, count, cmd in rows:
        print(f"{path:<{path_w}}  {count:>{count_w}}  {cmd}")


def _run_upgrade_body(
    *,
    apply: bool,
    args: argparse.Namespace,
    roots: list[str],
    fleet: bool = False,
    report_path: Path | None = None,
) -> int:
    # Apply commits each verified repo unless told not to; an unverified apply
    # never commits.
    go_mod.set_local_tags(apply and _cli_flag(args, "local_tags"))
    commit = apply and not _cli_flag(args, "no_commit") and not _cli_flag(args, "no_verify")
    if apply and _cli_flag(args, "no_verify") and not _cli_flag(args, "no_commit"):
        print("[commit skip]: verify was skipped so commit was skipped")
    # A fleet sweep (no roots named) leaves dirty repos alone and reverts a
    # failed repo so the retry below starts clean. Named roots are checkouts the
    # operator is working in: they are processed even when dirty, and a failed
    # verify keeps the changes for inspection.
    allow_dirty = not fleet
    on_verify_fail = "revert" if fleet else "keep"
    toolchains.reset_failed_pins()
    actions.reset_run_caches()
    diagnostics = DiscoveryDiagnostics()
    found: list[Workspace] = workspace_discovery.discover_all(roots, diagnostics=diagnostics)
    retry_paths = getattr(args, "retry_paths", None)
    if retry_paths:
        want = {Path(p).resolve() for p in retry_paths}
        commit_repos = set(getattr(args, "retry_commits", None) or {})
        found = [
            w for w in found if w.path.resolve() in want or w.git_repo.resolve() in commit_repos
        ]
    # A commit-failed repo still holding exactly its own applied edits needs only
    # its commit again; re-applying would sit on top of them and the dirty-skip
    # would refuse it.
    commit_only = (
        _commit_only_plans(getattr(args, "retry_commits", None) or {}) if commit and fleet else []
    )
    if commit_only:
        done = {p.git_repo.resolve() for p in commit_only}
        found = [w for w in found if w.git_repo.resolve() not in done]
    manager_filter = getattr(args, "manager_filter", None)
    if not isinstance(manager_filter, str):
        manager_filter = None
    found = orchestration.filter_workspaces(found, args.eco_filter, manager_filter)

    bundles = workspace_discovery.group_by_repo(found, roots)
    if args.eco_filter in (None, "actions") and manager_filter is None:
        bundles = workspace_discovery.merge_action_only_bundles(
            bundles, roots, diagnostics.repos, diagnostics.kept_repos
        )

    foreign_skipped = _drop_foreign(bundles)
    named = {str(Path(r).resolve()) for r in roots}
    foreign_refused = False if fleet else bool(named & set(foreign_skipped))
    if foreign_refused:
        print(
            "repo-ops: named root skipped: not our org or a fork: "
            + ", ".join(sorted(named & set(foreign_skipped))),
            file=sys.stderr,
        )
    archive_refused = _drop_archived(
        bundles, named_roots={Path(r).resolve() for r in roots}, fleet=fleet
    )

    _repo_cfgs, config_failed = _load_repo_configs(bundles)
    exclude_patterns: list[str] = getattr(args, "exclude_patterns", None) or []
    kept_paths: list[Path] = []
    excluded_count = 0
    excluded_repos: list[Path] = []
    # Exclude filters what discovery found, never a checkout named on the CLI.
    named_roots = set() if fleet else {Path(r).resolve() for r in roots}
    for path, bundle in bundles.items():
        if bundle.git_repo.resolve() in named_roots:
            kept_paths.append(path)
            continue
        repo_exclude = _repo_cfgs.get(bundle.git_repo, {}).get("exclude")
        bundle_exclude = merge_exclude_patterns(exclude_patterns, repo_exclude)
        bundle_kept, bundle_excluded = filter_repo_paths(
            [path],
            bundle_exclude,
            label_fn=lambda candidate: bundles[candidate].label,
        )
        kept_paths.extend(bundle_kept)
        excluded_count += bundle_excluded
        if bundle_excluded:
            excluded_repos.append(bundle.git_repo)
    bundles = {path: bundles[path] for path in kept_paths}
    diagnostics.drop_under(excluded_repos)
    for bundle in bundles.values():
        repo_exclude = _repo_cfgs.get(bundle.git_repo, {}).get("exclude")
        if isinstance(repo_exclude, str):
            repo_exclude = [repo_exclude]
        if repo_exclude:
            bundle.workspaces = [
                w
                for w in bundle.workspaces
                if not workspace_matches_exclude(bundle.git_repo, w.workspace.path, repo_exclude)
            ]

    repo_locks, lock_refused = (
        _drop_locked(bundles, named_roots={Path(r).resolve() for r in roots}, fleet=fleet)
        if apply
        else ([], False)
    )

    if commit:
        for bundle in bundles.values():
            bundle.pre_dirty = frozenset(
                norm_rel(p) for p in post_apply_commit.porcelain_changed_paths(bundle.git_repo)
            )

    submodule_links = _filter_submodule_parents(
        submodules.discover_submodules_under_roots(
            roots, [repo_s for repo_s, _ in diagnostics.kept_repos]
        ),
        bundles=bundles,
        repo_cfgs=_repo_cfgs,
        exclude_patterns=exclude_patterns,
        named_roots=named_roots,
        repo_locks=repo_locks,
        apply=apply,
    )
    submodules_json = submodules.submodules_to_json(submodule_links)

    bundle_order = list(bundles.keys())
    if apply and submodule_links:
        bundle_order = submodules.sort_bundles_children_first(
            bundle_order,
            submodule_links,
        )

    def _process_one(
        wr: WorkspaceResult,
        *,
        repo_started_dirty: bool | None = None,
        emit_progress: bool = True,
        repo_workspaces: Sequence[Workspace] = (),
        check_foreign: bool = True,
        deferred_verify: list[Callable[[], WorkspaceResult]] | None = None,
    ) -> WorkspaceResult:
        # Guard the worker body: a raising worker must surface as a FAILED
        # workspace, not get silently dropped from results and reported clean
        # with exit 0. Mutate and return the input result so its
        # workspace.path still matches in reconciliation below.
        try:
            return orchestration.process_workspace(
                wr,
                do_apply=apply,
                do_verify=apply and not _cli_flag(args, "no_verify"),
                allow_dirty=allow_dirty,
                on_verify_fail=on_verify_fail,
                repo_started_dirty=repo_started_dirty,
                emit_progress=emit_progress,
                repo_workspaces=repo_workspaces,
                check_foreign=check_foreign,
                deferred_verify=deferred_verify,
            )
        except Exception as exc:
            wr.status = "fail"
            wr.error = str(exc)
            return wr

    # One failed workspace vetoes its repo's commit, so under revert the passing
    # siblings roll back too; otherwise their edits stay behind uncommitted and
    # the next sweep skips the repo as dirty.
    rollback_on_veto = commit and fleet

    def _process_repo(bundle: RepoBundle) -> list[WorkspaceResult]:
        # One repo's unexpected error (its tree changing underfoot) fails that
        # repo, never the sweep.
        try:
            return _apply_repo(bundle)
        except Exception as exc:
            for wr in bundle.workspaces:
                wr.status = "fail"
                wr.error = str(exc)
            return bundle.workspaces

    def _apply_repo(bundle: RepoBundle) -> list[WorkspaceResult]:
        results: list[WorkspaceResult] = []
        # Dirtiness is judged right before each workspace, not once per bundle: a
        # concurrent writer can touch the checkout at any point of a long sweep,
        # and a rollback after that would otherwise sit on top of their edits.
        # Siblings' own applied-but-uncommitted edits are expected, so after the
        # first workspace the tree is compared with its state after the last one.
        # A tree found dirty is never that baseline: every later workspace is told
        # it is dirty too, unless the dirt was adopted as repo-ops' own leftover.
        found_dirty = False
        repo_before = capture_worktree_state(bundle.git_repo) if rollback_on_veto else None
        expected: WorktreeState | None = None
        started_dirty = is_git_dirty(bundle.git_repo) if apply and allow_dirty else None
        # Verify judges the repo's gate, so it waits until every sibling applied.
        pending: list[Callable[[], WorkspaceResult]] = []
        for wr in bundle.workspaces:
            dirty = started_dirty
            if apply and not allow_dirty:
                if found_dirty:
                    dirty = True
                elif expected is None:
                    dirty = is_git_dirty(bundle.git_repo)
                else:
                    dirty = capture_worktree_state(bundle.git_repo) != expected
            updated = _process_one(
                wr,
                repo_started_dirty=dirty,
                emit_progress=False,
                repo_workspaces=[w.workspace for w in bundle.workspaces],
                # A sibling's own uncommitted writes (go.work, a shared lockfile)
                # are not foreign dirt: only the tree as found is judged.
                check_foreign=not results,
                deferred_verify=pending,
            )
            results.append(updated)
            if apply and not allow_dirty:
                expected = capture_worktree_state(bundle.git_repo)
                found_dirty = found_dirty or bool(dirty and not updated.adopted_dirty)
        for verify in pending:
            verify()
        if apply:
            orchestration.finish_repo_generate(results, do_verify=not _cli_flag(args, "no_verify"))
        orchestration._emit_progress_grouped(results)
        if rollback_on_veto and any(r.status == "fail" for r in results):
            _rollback_vetoed_repo(bundle.git_repo, repo_before, results)
        return results

    # A repo with no workspace never reaches _process_repo's dirty check, and
    # children committed below move its gitlinks, so judge it before they run.
    dirty_actions_only = {
        b.git_repo
        for b in bundles.values()
        if apply and not allow_dirty and not b.workspaces and is_git_dirty(b.git_repo)
    }

    all_results: list[WorkspaceResult] = []
    if apply:
        ordered_bundles = [
            bundles[key] for key in bundle_order if key in bundles and bundles[key].workspaces
        ]
        pending_bundles = ordered_bundles

        if submodule_links:
            # Bundles at the same depth are independent and can run in parallel.
            pending_keys = [
                key for key in bundle_order if key in bundles and bundles[key].workspaces
            ]
            depth_map = submodules.bundle_depths(bundle_order, submodule_links)
            sorted_keys = sorted(pending_keys, key=lambda k: depth_map.get(k, 0))
            for _level, level_keys_iter in groupby(sorted_keys, key=lambda k: depth_map.get(k, 0)):
                level_bundles = [bundles[k] for k in level_keys_iter]
                with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as _level_pool:
                    for batch in run_bounded_pool(
                        _level_pool, level_bundles, _process_repo, max_in_flight=args.jobs
                    ):
                        all_results.extend(batch)
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
                for batch in run_bounded_pool(
                    pool, pending_bundles, _process_repo, max_in_flight=args.jobs
                ):
                    all_results.extend(batch)
    else:
        all_wrs = [wr for bundle in bundles.values() for wr in bundle.workspaces]
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
            all_results = run_bounded_pool(pool, all_wrs, _process_one, max_in_flight=args.jobs)

    # Retry each failed repo once, alone, after the parallel sweep. Rollback left
    # it at its pre-apply state, so the retry is a clean re-apply. Failures that
    # only exist under fleet-wide concurrency (a resolver blip in govulncheck,
    # golangci-lint's machine-wide runner lock, a test timeout under load) failed
    # 9 of 9 repos in one sweep, and all 9 passed when re-run one at a time.
    if rollback_on_veto:
        failed_repos = sorted({r.workspace.git_repo for r in all_results if r.status == "fail"})
        if failed_repos:
            print(f"retrying {len(failed_repos)} failed repo(s) one at a time")
            retry_set = set(failed_repos)
            failed_results = {
                key: [r for r in all_results if r.workspace.git_repo == key] for key in failed_repos
            }
            all_results = [r for r in all_results if r.workspace.git_repo not in retry_set]
            for key in failed_repos:
                bundle = bundles[key]
                if is_git_dirty(bundle.git_repo):
                    # Rollback left foreign edits, or someone started working
                    # here since: a re-apply would sit on top of them.
                    for r in failed_results[key]:
                        r.error = note_retry_skipped(r.error)
                    all_results.extend(failed_results[key])
                    continue
                bundle.workspaces = [
                    WorkspaceResult(workspace=wr.workspace) for wr in bundle.workspaces
                ]
                all_results.extend(_process_repo(bundle))

    # Key by (path, manager): a single directory can host multiple ecosystems
    # (e.g. npm + container). Path-only keys let the last worker overwrite the
    # earlier result, dropping non-container workspaces from the report.
    path_to_result = {(r.workspace.path, r.workspace.manager): r for r in all_results}
    for bundle in bundles.values():
        updated: list[WorkspaceResult] = []
        for wr in bundle.workspaces:
            result_key = (wr.workspace.path, wr.workspace.manager)
            if result_key in path_to_result:
                updated.append(path_to_result[result_key])
            else:
                # No result: the worker crashed and dropped
                # this workspace. Mark it failed rather than re-appending the
                # original (default-status) result as a silent clean pass.
                wr.status = "fail"
                wr.error = "worker crashed (no result returned)"
                updated.append(wr)
        bundle.workspaces = updated

    # One shared cache for the whole run so each (action, ref) is resolved
    # at most once across all repos — avoids redundant GitHub API calls.
    # The cache is shared across threads; we copy-in before each slow API
    # call and merge-in after under lock to avoid dict mutation races.
    run_tag_cache: dict[str, dict | None] = {}
    if args.eco_filter in (None, "actions") and manager_filter is None:
        actions.reset_failed_lookups()
        actions.load_tag_cache_into(run_tag_cache)
        lint_cache_path = actions._actionlint_cache_path()
        lint_cache = actions._load_lint_cache(lint_cache_path)
        actions._reset_canary_sweep()
        _tag_cache_lock = threading.Lock()
        _repo_action_files: dict[Path, tuple[list[Path], list[Path]]] = {}

        def _scan_one_bundle_actions(bundle: RepoBundle) -> None:
            # Fleet dirty-skip leaves the checkout untouched; do not apply
            # workflow pins on top of someone else's tree. A workspace fail
            # (including named-root keep-on-verify-fail) still scans Actions.
            if apply and (bundle.any_dirty_skip() or bundle.git_repo in dirty_actions_only):
                return
            # A vetoed sweep repo was rolled back and will not commit, so new
            # pins would be left behind as uncommitted edits: report them only.
            apply_pins = apply and not (rollback_on_veto and bundle.any_fail())
            local_cache: dict[str, dict | None] = {}
            with _tag_cache_lock:
                local_cache.update(run_tag_cache)
            repo_exclude = _repo_cfgs.get(bundle.git_repo, {}).get("exclude")
            if isinstance(repo_exclude, str):
                repo_exclude = [repo_exclude]
            try:
                bumps, count = actions.scan_actions(
                    bundle.git_repo,
                    apply=apply_pins,
                    tag_cache=local_cache,
                    exclude_patterns=repo_exclude or None,
                    lint_cache=lint_cache,
                    files=_repo_action_files.get(bundle.git_repo),
                )
            except Exception as exc:
                # Isolate: a non-WorkflowParseError (e.g. OSError writing a
                # workflow) must surface as a FAILED actions entry rather than
                # propagating through the pool and tearing down the whole run
                # AFTER lockfiles were already mutated on disk (#TASK-2).
                bundle.actions = [
                    ActionBump(
                        workflow="(error)",
                        action="(worker)",
                        pin="",
                        latest="",
                        status="fail",
                        detail=str(exc),
                    )
                ]
                bundle.actions_workflows_scanned = 0
                return
            with _tag_cache_lock:
                run_tag_cache.update(local_cache)
            bundle.actions = bumps
            bundle.actions_workflows_scanned = count

        # One batched lookup for every action the fleet references, before the pool
        # asks for them one at a time. Only repo names are needed here, so the
        # workflows are skimmed rather than parsed; scan_actions parses them
        # properly a moment later and a name this misses just takes the REST path.
        _all_uses: list[str] = []
        _gh_actions_repos: list[Path] = []
        for _bundle in bundles.values():
            _repo_uses_gh = False
            _wfs = actions.discover_workflow_files(_bundle.git_repo)
            _acts = actions.discover_action_files(_bundle.git_repo)
            _repo_action_files[_bundle.git_repo] = (_wfs, _acts)
            for _wf in _wfs + _acts:
                with contextlib.suppress(OSError):
                    _names = actions.skim_workflow_uses(_wf)
                    _all_uses.extend(_names)
                    if any(actions._is_gh_actions(n) for n in _names):
                        _repo_uses_gh = True
            # A repo the scan below leaves alone cannot stand in for the canary.
            _scan_skipped = apply and (
                _bundle.any_dirty_skip()
                or _bundle.git_repo in dirty_actions_only
                or (rollback_on_veto and _bundle.any_fail())
            )
            if _repo_uses_gh and not _scan_skipped:
                _gh_actions_repos.append(_bundle.git_repo)
        if _all_uses:
            actions.prefetch_tag_info(_all_uses, run_tag_cache)
        _pinned_unproven = actions._pinned_unproven_tags(_gh_actions_repos, _repo_action_files)
        actions._designate_canary(_gh_actions_repos, fleet=not args.roots, pinned=_pinned_unproven)
        actions._prove_latest_gh_actions_tag(_gh_actions_repos, _pinned_unproven)

        with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as _actions_pool:
            list(_actions_pool.map(_scan_one_bundle_actions, list(bundles.values())))
        actions._save_lint_cache(lint_cache_path, lint_cache)
        actions.save_tag_cache_from(run_tag_cache)

    # Submodule tag advances (apply-only).
    # Runs BEFORE pointer_hints so that staged gitlinks are visible to the
    # hint scan and are committed by the post-apply commit phase.
    submodule_gitlink_map: dict[Path, set[str]] = {}
    if (
        apply
        and submodule_links
        and args.eco_filter in (None, "submodules")
        and manager_filter is None
    ):
        try:
            _sub_bumps = submodules.apply_submodule_tag_advances(
                submodule_links,
                allow_dirty=allow_dirty,
            )
        except RuntimeError as exc:
            # A held-submodule clamp failure must not abort the run after
            # workspaces were already mutated: report it as a failed entry.
            _sub_bumps = []
            parents = {link.parent.resolve() for link in submodule_links}
            owner = next((b for b in bundles.values() if b.git_repo.resolve() in parents), None)
            if owner is not None:
                owner.actions.append(
                    ActionBump(
                        workflow="(error)",
                        action="git submodule",
                        pin="",
                        latest="",
                        status="fail",
                        detail=str(exc),
                    )
                )
        for _bump in _sub_bumps:
            if _bump.is_actionable:
                submodule_gitlink_map.setdefault(_bump.parent, set()).add(_bump.path)
                continue
            if "fetch failed" not in _bump.latest_tag and "checkout failed" not in _bump.latest_tag:
                continue
            for bundle in bundles.values():
                if bundle.git_repo.resolve() != _bump.parent.resolve():
                    continue
                bundle.actions.append(
                    ActionBump(
                        workflow=_bump.path,
                        action="git submodule",
                        pin=_bump.current_tag,
                        latest="",
                        status="fail",
                        detail=_bump.latest_tag,
                    )
                )
                break

    pointer_hints = submodules.parent_repos_needing_pointer_commit(submodule_links) or None

    bundles.update(config_failed)
    exit_code = _resolve_exit_code(
        bundles, apply=apply, has_actionable_work=_has_actionable_work(bundles)
    )
    lookups_failed = actions.failed_lookup_count()
    pins_failed = toolchains.failed_pin_count()
    fail_code = _failure_exit_code(apply)
    if (
        archive_refused
        or foreign_refused
        or lock_refused
        or config_failed
        or lookups_failed
        or pins_failed
    ):
        exit_code = fail_code

    report.print_human_report(bundles, dry_run=not apply)
    if submodules_json:
        report.print_submodule_section(submodules_json, pointer_hints=pointer_hints)

    commit_outcomes: list[post_apply_commit.CommitOutcome] | None = None
    if commit:
        retried = []
        for plan in commit_only:
            # These repos left the sweep, so they hold no apply lock yet; take it
            # and re-check the bytes, since the plan was read before the sweep ran.
            try:
                lock = _try_lock(plan.git_repo)
            except BlockingIOError:
                print(f"[commit skip] {plan.label}: another repo-ops apply is working in it")
                exit_code = 1
                continue
            try:
                if not _commit_plan_current(plan):
                    exit_code = 1
                    continue
                outcome = post_apply_commit.execute_commit_plan(plan)
            finally:
                if lock is not None:
                    lock.close()
            post_apply_commit._print_outcome(outcome)
            retried.append(outcome)
            if outcome.status == "failed":
                exit_code = 1
        child_outcomes, commit_exit = post_apply_commit.run_post_apply_commits(
            bundles,
            max_workers=args.jobs,
            submodule_gitlink_map=submodule_gitlink_map if submodule_gitlink_map else None,
        )
        commit_outcomes = retried + child_outcomes
        if commit_exit != 0:
            exit_code = 1 if exit_code == 0 else exit_code
        # Umbrella pointer-bump commits: after all child commits complete,
        # commit dirty gitlinks in umbrella repos for children that received
        # commits this run.
        if submodule_links:
            _, umbrella_exit = post_apply_commit.commit_umbrella_submodule_pointers(
                submodule_links, child_outcomes
            )
            if umbrella_exit != 0:
                exit_code = 1 if exit_code == 0 else exit_code
            # The footer reports what is still dirty, not the pre-commit state.
            pointer_hints = submodules.parent_repos_needing_pointer_commit(submodule_links) or None

    if excluded_count:
        print(f"excluded {excluded_count} repo(s) by exclude patterns", file=sys.stderr)
    summary = report.build_run_summary(
        bundles, diagnostics=diagnostics, excluded_count=excluded_count, commits=commit_outcomes
    )
    summary["actions_lookups_failed"] = lookups_failed
    summary["foreign_skipped"] = foreign_skipped
    report.print_run_footer(
        summary=summary,
        failures=report.collect_run_failures(bundles),
        exit_code=exit_code,
        submodule_pointer_hints=pointer_hints,
        discovery_skips=diagnostics.skipped,
        dry_run=not apply,
    )
    _print_dirty_skip_table(bundles)
    if taken := go_mod.local_pins_taken():
        print("---")
        print("Pins taken from unpushed local tags (Go)")
        for p in taken:
            print(f"  {p.module} {p.current} -> {p.tag} @ {p.sha}")
        print(
            "Push each tag from exactly that commit; a tag on any other commit makes go.sum wrong."
        )
    for bundle in bundles.values():
        for wr in bundle.workspaces:
            wr.owned_edits = {}
    if report_path is not None:
        write_json_atomic(
            report_path,
            report.build_json_payload(
                bundles,
                roots=roots,
                mode="apply" if apply else "plan",
                diagnostics=diagnostics,
                submodules=submodules_json,
                submodule_pointer_hints=pointer_hints,
                exit_code=exit_code,
                excluded_count=excluded_count,
                foreign_skipped=foreign_skipped,
                commits=commit_outcomes,
            ),
        )
    for handle in repo_locks:
        handle.close()
    return exit_code


def _cap_child_cpu(jobs: int) -> None:
    """Give each worker an equal share of the CPUs via the child environment.

    Go tooling (go build/test, govulncheck, golangci-lint) reads GOMAXPROCS and
    otherwise takes the whole machine per invocation. Uncapped, a sweep burned
    15% more CPU for a 9% wall gain, so the cap buys efficiency rather than
    stability. Setting it in the parent reaches every subprocess by inheritance.
    An explicit GOMAXPROCS from the caller wins.
    """
    share = max(1, (os.cpu_count() or 4) // max(1, jobs))
    os.environ.setdefault("GOMAXPROCS", str(share))


def run_upgrade(*, apply: bool, argv: list[str] | None = None) -> int:
    parser = build_upgrade_parser(apply=apply)
    args = parser.parse_args(argv)

    wire_verbose(args)
    try:
        load_global_config()
        owned.owned_orgs()
    except ConfigError as exc:
        print(f"repo-ops: {exc}", file=sys.stderr)
        return 2
    retry_ref = getattr(args, "retry_failed", None)
    if retry_ref is not None and args.roots:
        parser.error("--retry-failed retries a run's failed checkouts and takes no roots")
    roots = resolve_scan_roots(args.roots or None, parser) if retry_ref is None else []
    fleet = not args.roots
    args.retry_paths = None
    args.retry_commits = {}
    if apply and retry_ref is not None:
        named_run = _retry_failed_run(retry_ref)
        if retry_ref and not named_run:
            parser.error(
                f"--retry-failed takes a run id, not the checkout {retry_ref!r}; "
                "it retries a run's failed checkouts and takes no roots"
            )
        retry_ref = named_run
        try:
            prior_report = _resolve_report_path(retry_ref or None, apply_only=True)
        except FileNotFoundError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        retry_paths = _retry_paths_from_payload(json.loads(prior_report.read_text()))
        if not retry_paths:
            print("no failed or skipped packages to retry")
            return 0
        live_paths = []
        for path in retry_paths:
            if Path(path).is_dir():
                live_paths.append(path)
            else:
                print(f"skipping {path}: no longer exists", file=sys.stderr)
        if not live_paths:
            print("no failed or skipped packages to retry")
            return 0
        args.retry_paths = live_paths
        args.retry_commits = _retry_commit_plans(json.loads(prior_report.read_text()))
        roots = resolve_scan_roots(live_paths, parser)
        # A retry is still a sweep: it must skip dirty checkouts, honor excludes
        # and archived repos, and revert a failed verify, as the run it retries did.
        fleet = True
    if args.jobs is None:
        args.jobs = default_jobs()
    _cap_child_cpu(args.jobs)
    # The global exclude list joins --exclude here; each repo's own
    # .repo-ops.toml exclude is added per repo in the body.
    args.exclude_patterns = merge_exclude_patterns(
        args.exclude_patterns, load_global_config().get("exclude")
    )

    run_dir = new_run_dir("apply" if apply else "plan")
    isolate_user_config(run_dir / "env")
    log_path, report_path = run_dir / "log", run_dir / "report.json"
    with tee_stdout_stderr(log_path):
        code = _run_upgrade_body(
            apply=apply,
            args=args,
            roots=roots,
            fleet=fleet,
            report_path=report_path,
        )
    print(f"repo-ops: log {log_path}  report {report_path}")
    if apply:
        _print_report_digest(report_path)
    return code


def build_report_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="repo-ops report",
        description="Print one line per failed, skipped or held package from a run's report.json.",
        epilog="exit codes: 0 report read, 1 no matching run or report.json. "
        "Reference: docs/usage.md.",
    )
    parser.add_argument(
        "run",
        nargs="?",
        default=None,
        help="Run directory, report.json path, or run id (default: newest apply run, else newest run)",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List run ids, newest first, with mode and exit code, instead of one run's digest.",
    )
    return parser


def _print_run_list() -> None:
    for run in sorted(
        _runs_root().glob("*/report.json"), reverse=True, key=lambda p: p.parent.name
    ):
        try:
            payload = json.loads(run.read_text())
        except (OSError, ValueError):
            payload = {}
        print(
            f"{run.parent.name}  {payload.get('mode', '?')}  exit {payload.get('exit_code', '?')}"
        )


def main_report(argv: list[str] | None = None) -> int:
    parser = build_report_parser()
    args = parser.parse_args(argv)
    if args.list:
        _print_run_list()
        return 0
    try:
        report_path = _resolve_report_path(args.run)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    payload = json.loads(report_path.read_text())
    run_id = report_path.parent.name
    print(f"{run_id} ({payload.get('mode', 'unknown')})")
    lines = _digest_lines_from_payload(payload)
    for line in lines:
        print(line)
    if not lines:
        print(f"{run_id}: nothing failed, skipped or held")
    return 0


def main_plan(argv: list[str] | None = None) -> int:
    return run_upgrade(apply=False, argv=argv)


def main_apply(argv: list[str] | None = None) -> int:
    return run_upgrade(apply=True, argv=argv)
