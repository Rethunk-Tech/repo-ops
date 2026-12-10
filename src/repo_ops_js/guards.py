"""Post-apply ghost-bump resolution guard (shared across JS package managers).

A ``bun update`` (or ``npm update`` / ``pnpm update``) can churn the
lockfile while an ``overrides``/``resolutions``/``pnpm.overrides`` entry or an
exact-pin dependency range keeps the OLD version installed.  ``verify``
(build/test) then passes against the un-upgraded tree and the bump is reported
green when nothing actually moved.

This module exposes :func:`assert_targets_resolved` which every JS apply path
calls after running the package-manager update command.  It reads the resolved
version from ``node_modules`` and raises a clear ``RuntimeError`` when any
requested target is still behind, so ``apply_workspace`` marks the workspace
``fail`` instead of silently lying.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from repo_ops_core.version_utils import semver_precedence
from repo_ops_lockfiles.snapshots import resolved_version_from_node_modules
from repo_ops_models import Change, Workspace


def _semver_lt_pre(installed: str, target: str) -> bool:
    """True when *installed* is strictly behind *target*, prerelease identifiers included.

    Leading range operators (``^``, ``~``, ``>=``, ...) are stripped first.
    """

    def clean(v: str) -> str:
        return re.sub(r"^[\s^~>=<!]+", "", (v or "").strip())

    return semver_precedence(clean(installed)) < semver_precedence(clean(target))


# ---------------------------------------------------------------------------
# Public guard
# ---------------------------------------------------------------------------


def unresolved_targets(
    ws: Workspace,
    requested: list[Change],
    *,
    fallback_resolver: Callable[[Workspace, str], str | None] | None = None,
) -> list[tuple[Change, str]]:
    """Return the subset of ``requested`` still behind their target, unraised.

    Pure check (no raise) shared by :func:`assert_targets_resolved` and by
    callers that have a fallback for a blocked target — e.g. an apply path
    with ``--*-targeted-bump`` enabled defers to the per-package retry loop
    (which can also release a legacy, non-held ``resolutions``/``overrides``
    pin — see ``repo_ops_js.overrides.release_unheld_pin``) instead of
    hard-failing the whole workspace on the first pass. Each returned tuple
    is ``(change, resolved_version)`` so callers can build a message or a
    ``Change`` for a retry list without re-reading ``node_modules``.
    """
    blocked: list[tuple[Change, str]] = []
    for ch in requested:
        target_raw = (ch.to or "").strip()
        if not target_raw or target_raw in ("?", "latest"):
            continue
        resolved = resolved_version_from_node_modules(ws.path, ch.name)
        if resolved is None and ws.git_repo and ws.git_repo != ws.path:
            resolved = resolved_version_from_node_modules(ws.git_repo, ch.name)
        if resolved is None and fallback_resolver is not None:
            resolved = fallback_resolver(ws, ch.name)
        if resolved is None:
            continue
        # ``<`` not ``!=``: a legitimate higher in-range resolution is a
        # success, not a ghost bump.  Only a version left behind the
        # requested target is a ghost.  Pre-release of the same version
        # numbers counts as behind (semver §11.3).
        if _semver_lt_pre(resolved, target_raw):
            blocked.append((ch, resolved))
    return blocked


def fold_blocked_into_behind(
    blocked: list[tuple[Change, str]], behind: list[Change]
) -> list[Change]:
    """Merge :func:`unresolved_targets`' output into ``behind`` by name.

    Used when a manager's targeted-bump flag is enabled so a ghost-bumped
    package gets a per-package retry instead of failing the whole workspace
    outright. Callers run their own ``unresolved_targets(ws, guardable)``
    first (kept local so a test can patch that call per manager module) and
    pass the result in here for the merge.
    """
    if not blocked:
        return behind
    behind_names = {c.name for c in behind}
    merged = list(behind)
    for change, _resolved in blocked:
        if change.name not in behind_names:
            merged.append(change)
            behind_names.add(change.name)
    return merged


def assert_targets_resolved(
    ws: Workspace,
    requested: list[Change],
    manager: str = "js",
    *,
    fallback_resolver: Callable[[Workspace, str], str | None] | None = None,
) -> None:
    """Guard against ghost bumps.

    An ``overrides``/``resolutions`` entry, an exact-pin dependency range, or
    a peer/transitive constraint can shadow a package-manager update command:
    the lockfile churns but the OLD version stays installed.  ``verify``
    (build/test) then passes against the un-upgraded tree and the bump is
    reported green when nothing moved.

    Compare each requested target against the version actually resolved on
    disk; if any is still behind, raise so ``apply_workspace`` marks the
    workspace ``fail`` (which both vetoes the repo commit by default and stops
    the summary from lying) instead of reporting a successful upgrade that
    never happened.

    Resolution is read from ``node_modules`` (the workspace dir, then the
    repo root for a hoisted/workspace layout).  Deno callers may provide a
    lockfile fallback resolver for npm specifiers because Deno does not
    populate ``node_modules``.  When the version can't be read at all, we
    don't manufacture a failure — a layout we can't see is left to the
    existing ``overrides_audit`` warnings.

    Pre-release note: an installed ``X.Y.Z-rc.1`` does NOT satisfy a stable
    target ``X.Y.Z`` — it is still behind the stable release (semver §11.3).
    """
    blocked = unresolved_targets(
        ws,
        requested,
        fallback_resolver=fallback_resolver if manager == "deno" else None,
    )
    if blocked:
        detail = "; ".join(
            f"{ch.name} still at {resolved}, expected >= {(ch.to or '').strip()} (check overrides/resolutions/pins)"
            for ch, resolved in blocked
        )
        raise RuntimeError(
            f"ghost bump: {manager} upgrade blocked (override/resolution/pin/constraint), "
            "lockfile churned but dependency did not move: " + detail
        )
