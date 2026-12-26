"""Package version-ceiling ("hold") rules — user-global, repo, and workspace scoped.

A hold rule caps a package at a maximum version, optionally until an
expiry date, so a specific major upgrade (e.g. TypeScript 7) can be held
back fleet-wide without holding back every
other package.

Config source: the ``hold`` array-of-tables key already returned by
``repo_ops_core.config.load_global_config`` (global,
``~/.config/repo-ops/config.toml``) and ``load_repo_config`` (per-repo,
``.repo-ops.toml``), both read-only; see ``config.py``.

    [[hold]]
    package = "typescript"      # exact name or fnmatch glob, e.g. "@types/*"
    max_version = "6"           # ceiling: "6" blocks major 7+, "5.9" blocks >5.9
    until = "2026-09-01"        # optional ISO date; omit = indefinite hold
    ecosystem = "node"          # optional filter (matches Workspace.ecosystem/.manager;
                                 # "js"/"javascript" and "python" are accepted aliases
                                 # for "node" and "py")
    workspace = "packages/legacy-app"  # optional fnmatch glob, relative to repo root
    reason = "TS7 breaking changes; wait for ecosystem to catch up"  # documentation only
"""

from __future__ import annotations

import fnmatch
import re
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date
from functools import cache
from pathlib import Path
from typing import Any, Protocol

from repo_ops_core.config import ConfigError, load_global_config, load_repo_config
from repo_ops_core.version_utils import is_go_pseudo_version, version_satisfies_ceiling
from repo_ops_models import Change


@dataclass(frozen=True)
class HoldRule:
    package: str
    max_version: str
    until: str | None = None
    ecosystem: str | None = None
    workspace: str | None = None
    reason: str | None = None
    source: str = "global"  # "global" | "repo" | "expo" | "vscode" — precedence + debugging only
    # Install spec to write instead of ``<=max_version`` when the source dictates one (Expo's bundled spec).
    spec: str | None = None


_CEILING_RE = re.compile(r"v?\d+(?:\.\d+){0,2}(?:-[0-9A-Za-z.+-]+)?")


def _parse_hold_table(raw: Any, *, source: str, where: Path) -> list[HoldRule]:
    """Parse a ``hold`` config value into rules.

    A shape error raises :class:`ConfigError`: dropping a mistyped hold would
    let the upgrade it guards go through.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError(where, "hold must be an array of tables ([[hold]])")
    rules: list[HoldRule] = []
    for entry in raw:
        package = str(entry.get("package") or "").strip() if isinstance(entry, dict) else ""
        max_version = str(entry.get("max_version") or "").strip() if isinstance(entry, dict) else ""
        if not package or not max_version:
            raise ConfigError(where, f"hold entry needs package and max_version: {entry!r}")
        if not (_CEILING_RE.fullmatch(max_version) or is_go_pseudo_version(max_version)):
            raise ConfigError(
                where, f"hold {package!r}: max_version {max_version!r} is not a version ceiling"
            )
        until = entry.get("until")
        if until:
            try:
                date.fromisoformat(str(until).strip())
            except ValueError:
                raise ConfigError(
                    where, f"hold {package!r}: until {until!r} is not an ISO date"
                ) from None
        ecosystem = entry.get("ecosystem")
        workspace = entry.get("workspace")
        reason = entry.get("reason")
        rules.append(
            HoldRule(
                package=package,
                max_version=max_version,
                until=str(until).strip() if until else None,
                ecosystem=str(ecosystem).strip() if ecosystem else None,
                workspace=str(workspace).strip() if workspace else None,
                reason=str(reason).strip() if reason else None,
                source=source,
            )
        )
    return rules


def load_global_holds() -> list[HoldRule]:
    """Load ``[[hold]]`` rules from the global config file."""
    return _parse_hold_table(
        load_global_config().get("hold"), source="global", where=Path("global config")
    )


def load_repo_holds(repo_root: Path) -> list[HoldRule]:
    """Load ``[[hold]]`` rules from the per-repo config (pyproject/.repo-ops.toml)."""
    return _parse_hold_table(
        load_repo_config(repo_root).get("hold"),
        source="repo",
        where=repo_root / ".repo-ops.toml",
    )


_warned_expired: set[tuple[str, str, str | None]] = set()


def _is_expired(rule: HoldRule, today: date) -> bool:
    if not rule.until:
        return False
    try:
        until_date = date.fromisoformat(rule.until)
    except ValueError:
        # Unparseable expiry: treat as non-expiring rather than silently
        # dropping the hold over a typo.
        return False
    expired = today > until_date
    if expired:
        key = (rule.package, rule.until, rule.workspace)
        if key not in _warned_expired:
            _warned_expired.add(key)
            print(
                f"repo-ops: hold on {rule.package!r} expired {rule.until} "
                "— treating as lifted (config file not modified)",
                file=sys.stderr,
            )
    return expired


def _package_key(name: str, ecosystem: str) -> str:
    """*name* as its registry compares it: PEP 503 for Python, case-blind for NuGet."""
    if ecosystem == "py":
        return re.sub(r"[-_.]+", "-", name).lower()
    return name.lower() if ecosystem == "dotnet" else name


def _matches_package(rule: HoldRule, package: str, ecosystem: str) -> bool:
    held, name = _package_key(rule.package, ecosystem), _package_key(package, ecosystem)
    return held == name or fnmatch.fnmatch(name, held)


# Discovery (repo_ops_upgrade/discovery.py) never assigns these — they're
# doc/config-authoring shorthand for the literal it does assign.
_ECOSYSTEM_ALIASES = {"js": "node", "javascript": "node", "python": "py"}

_KNOWN_ECOSYSTEMS = {
    "node",
    "go",
    "rust",
    "py",
    "deno",
    "dotnet",
    "container",
    "actions",
    "submodule",
}
_KNOWN_MANAGERS = {
    "actions",
    "bun",
    "container",
    "deno",
    "go",
    "npm",
    "nuget",
    "pnpm",
    "rust",
    "submodule",
    "yarn",
    "uv",
    "pdm",
    "pipenv",
    "pip-tools",
    "poetry",
}

_warned_dead_filter: set[str] = set()


def _normalize_ecosystem(value: str) -> str:
    value = value.strip().lower()
    return _ECOSYSTEM_ALIASES.get(value, value)


def _matches_ecosystem(rule: HoldRule, ecosystem: str, manager: str) -> bool:
    if not rule.ecosystem:
        return True
    target = _normalize_ecosystem(rule.ecosystem)
    if target not in _KNOWN_ECOSYSTEMS and target not in _KNOWN_MANAGERS:
        if target not in _warned_dead_filter:
            _warned_dead_filter.add(target)
            print(
                f"repo-ops: hold ecosystem filter {rule.ecosystem!r} matches no "
                "known ecosystem or manager — this hold can never apply",
                file=sys.stderr,
            )
        return False
    return target in (_normalize_ecosystem(ecosystem), _normalize_ecosystem(manager))


def _matches_workspace(rule: HoldRule, workspace_rel: str) -> bool:
    if not rule.workspace:
        return True
    return fnmatch.fnmatch(workspace_rel, rule.workspace)


def resolve_hold(
    rules: list[HoldRule],
    *,
    package: str,
    ecosystem: str,
    manager: str,
    workspace_rel: str,
    today: date | None = None,
) -> HoldRule | None:
    """Return the most specific active hold rule for *package*, or ``None``.

    Matching: exact/glob package name, optional ecosystem filter (matches
    either the broad ecosystem, e.g. ``"node"``, or the specific manager,
    e.g. ``"npm"``; ``"js"``/``"javascript"`` and ``"python"`` are accepted
    aliases for ``"node"`` and ``"py"``), optional workspace glob (relative
    to the repo root), and not expired. Among matches, the most specific wins: a
    workspace-scoped rule beats a repo-wide rule, and a repo-sourced rule
    beats a global-sourced rule at equal specificity — so per-repo config
    can narrow *or* override a global hold for one workspace.
    """
    today = today or date.today()
    candidates = [
        rule
        for rule in rules
        if _matches_package(rule, package, ecosystem)
        and _matches_ecosystem(rule, ecosystem, manager)
        and _matches_workspace(rule, workspace_rel)
        and not _is_expired(rule, today)
    ]
    if not candidates:
        return None

    def specificity(rule: HoldRule) -> tuple[int, int]:
        return (1 if rule.workspace else 0, 1 if rule.source == "repo" else 0)

    candidates.sort(key=specificity, reverse=True)
    return candidates[0]


@cache
def _global_holds_cached() -> tuple[HoldRule, ...]:
    return tuple(load_global_holds())


@cache
def _repo_holds_cached(repo_root: str) -> tuple[HoldRule, ...]:
    return tuple(load_repo_holds(Path(repo_root)))


def workspace_rel(ws: Any) -> str:
    """Workspace path relative to its repo root, or ``"."`` at the root."""
    try:
        rel = ws.path.resolve().relative_to(ws.git_repo.resolve()).as_posix()
    except ValueError:
        return "."
    return rel or "."


def resolve_package_hold(ws: Any, package: str) -> HoldRule | None:
    """Return the active hold rule for *package* in *ws*, or ``None``.

    Reads global + per-repo rules through a process-lifetime cache: every
    ecosystem plugin resolves holds per package across a whole sweep, so the
    config files would otherwise be re-read once per package per workspace.
    Call :func:`clear_hold_caches` after writing config in a test.

    ``ws`` is any object with ``path``, ``git_repo``, ``ecosystem`` and
    ``manager`` attributes (e.g. ``repo_ops_models.Workspace``).
    """
    repo_root = str(ws.git_repo.resolve())
    rules = [*_global_holds_cached(), *_repo_holds_cached(repo_root)]
    if not rules:
        return None
    return resolve_hold(
        rules,
        package=package,
        ecosystem=ws.ecosystem,
        manager=ws.manager,
        workspace_rel=workspace_rel(ws),
    )


def has_active_holds(ws: Any) -> bool:
    """Whether any rule applies to *ws*'s ecosystem and workspace, whatever the package."""
    repo_root = str(ws.git_repo.resolve())
    today = date.today()
    rel = workspace_rel(ws)
    return any(
        _matches_ecosystem(rule, ws.ecosystem, ws.manager)
        and _matches_workspace(rule, rel)
        and not _is_expired(rule, today)
        for rule in (*_global_holds_cached(), *_repo_holds_cached(repo_root))
    )


def clear_hold_caches() -> None:
    """Drop the cached global/per-repo hold rules."""
    _global_holds_cached.cache_clear()
    _repo_holds_cached.cache_clear()


def target_within_hold(target: str, rule: HoldRule | None) -> bool:
    """Return whether *target* is allowed by *rule* (``None`` = no active hold)."""
    return rule is None or version_satisfies_ceiling(target.lstrip("v"), rule.max_version)


def clamp_failed(name: str, max_version: str, eco: str, reason: str) -> RuntimeError:
    """The error for a held package whose clamp-down could not be run."""
    return RuntimeError(f"hold: failed to clamp {name} back to <={max_version} ({eco}): {reason}")


def clamp_unmet(name: str, now: str, max_version: str, eco: str) -> RuntimeError:
    """The error for a held package still above its ceiling after the clamp ran."""
    return RuntimeError(
        f"hold: {name} still at {now} after clamp attempt, expected <= {max_version} ({eco})"
    )


class _ClampResult(Protocol):
    returncode: int
    stderr: str


def enforce_holds(
    candidate_names: Iterable[str],
    *,
    manager: str,
    resolve: Callable[[str], HoldRule | None],
    current: Callable[[str, HoldRule], str | None],
    landed: Callable[[str], str | None],
    clamp: Callable[[str, HoldRule], _ClampResult],
) -> list[Change]:
    """Clamp held candidates above their ceilings and report corrections."""
    corrected: list[Change] = []
    for name in candidate_names:
        rule = resolve(name)
        if rule is None:
            continue
        before = current(name, rule)
        if before is None or version_satisfies_ceiling(before, rule.max_version):
            continue
        proc = clamp(name, rule)
        if proc.returncode != 0:
            raise clamp_failed(name, rule.max_version, manager, (proc.stderr or "").strip())
        after = landed(name)
        if after is None or not version_satisfies_ceiling(after, rule.max_version):
            raise clamp_unmet(name, after or before, rule.max_version, manager)
        corrected.append(Change(name, after, before))
    return corrected


def promote_unheld(ws: Any, changes: list[Any], behind: list[Any]) -> tuple[list[Any], list[Any]]:
    """Move range-blocked candidates the targeted bump can apply from *behind* into *changes*.

    Apply raises those ranges itself, so the plan counts them as upgrades; one
    whose target a hold forbids stays behind.
    """
    names = {c.name for c in changes}
    promoted = [
        c
        for c in behind
        if c.name not in names and target_within_hold(c.to, resolve_package_hold(ws, c.name))
    ]
    kept = [c for c in behind if not any(c is p for p in promoted)]
    return [*changes, *promoted], kept
