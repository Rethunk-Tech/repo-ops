"""Shared behind-latest single-package retry.

Every JS package manager runs the same reversible retry when a bulk update
leaves a direct dependency behind: snapshot, pick a target version, release
any legacy pin, run the manager-specific bump, and keep it only if the
resolved version actually advanced past ``change.from_ver``. Manager-specific
mechanics — save-flag detection, an isolated-copy directory, a lockfile vs
``node_modules`` read, a catalog rewrite — stay with the caller via closures.

``release_pin`` and ``verify`` are passed in rather than imported here so each
caller's own module-level reference is what actually runs — tests patch
``repo_ops_js_npm.npm.release_unheld_pin`` / ``...assert_targets_resolved``
(and the bun/pnpm equivalents) expecting that patch to take effect.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from repo_ops_core.version_utils import semver_precedence
from repo_ops_js.holds import hold_install_spec, resolve_package_hold
from repo_ops_lockfiles.snapshots import (
    resolved_version_from_node_modules,
    restore_workspace_snapshot,
    snapshot_workspace_files,
)
from repo_ops_models import Change, Workspace


def run_targeted_bump(
    ws: Workspace | None,
    mdir: Path,
    change: Change,
    *,
    manager: str,
    run_bump: Callable[[str, str], bool],
    resolve_landed: Callable[[str], str | None],
    release_pin: Callable[[Path, str], object],
    verify: Callable[[Workspace, list[Change], str], None] | None,
) -> Change | None:
    """Attempt one behind-latest bump; return the landed ``Change`` or ``None``.

    Target: an active hold ceiling, else registry latest. On any failure,
    no-op, or ghost bump (the resolved version didn't actually advance, or
    *verify* still finds it unresolved) the snapshot is restored and ``None``
    is returned so the caller keeps *change* in its behind list.

    ``verify`` re-checks the landed version against ``node_modules`` before
    trusting it; pass ``None`` to skip (yarn: its own *resolve_landed* already
    reads the freshly-written lockfile, a different — and for Plug'n'Play
    workspaces, absent — source of truth).
    """
    snap = snapshot_workspace_files(mdir, manager)
    held_rule = None if ws is None else resolve_package_hold(ws, change.name)
    target_ver = (
        "latest"
        if held_rule is None or ws is None
        else hold_install_spec(ws, change.name, held_rule)
    )
    if held_rule is None:
        release_pin(mdir, change.name)
    ok = run_bump(change.name, target_ver)
    landed = resolve_landed(change.name) if ok else None
    advanced = False
    if landed:
        try:
            advanced = semver_precedence(landed) > semver_precedence(change.from_ver)
        except (TypeError, ValueError):
            advanced = landed != change.from_ver
    if landed and advanced:
        resolved_change = Change(change.name, change.from_ver, landed)
        if verify is not None and ws is not None:
            try:
                verify(ws, [resolved_change], manager)
            except RuntimeError:
                # Ghost bump: the guard itself found the target unresolved
                # (e.g. a second read disagrees with the first). Restore the
                # snapshot instead of leaving a corrupted lockfile on disk.
                restore_workspace_snapshot(mdir, snap, manager)
                return None
        return resolved_change
    restore_workspace_snapshot(mdir, snap, manager)
    return None


def run_targeted_bumps(
    ws: Workspace | None,
    mdir: Path,
    behind: list[Change],
    *,
    manager: str,
    run_bump: Callable[[str, str], bool],
    release_pin: Callable[[Path, str], object],
    verify: Callable[[Workspace, list[Change], str], None] | None,
    resolve_landed: Callable[[str], str | None] | None = None,
) -> tuple[list[Change], list[Change]]:
    """:func:`run_targeted_bump` over *behind*; returns ``(applied, still_behind)``.

    The default *resolve_landed* reads ``node_modules`` in the workspace, then in
    *mdir* (the monorepo root holding the hoisted copy).
    """
    if resolve_landed is None:
        if ws is None:
            raise ValueError("a default resolve_landed needs a workspace")
        member = ws

        def resolve_landed(name: str) -> str | None:
            return resolved_version_from_node_modules(
                member.path, name
            ) or resolved_version_from_node_modules(mdir, name)

    applied: list[Change] = []
    still_behind: list[Change] = []
    for change in behind:
        resolved = run_targeted_bump(
            ws,
            mdir,
            change,
            manager=manager,
            run_bump=run_bump,
            resolve_landed=resolve_landed,
            release_pin=release_pin,
            verify=verify,
        )
        if resolved is None:
            still_behind.append(change)
        else:
            applied.append(resolved)
    return applied, still_behind
