#!/usr/bin/env python3
"""List or close Dependabot PRs that are already superseded by local manifests/lockfiles.

For each repo discovered under the default roots that has a github.com remote, list
open Dependabot PRs via ``gh pr list``.  For each PR, parse the bump (package,
old version, new version) from the title and check whether the repo's current
lockfiles/manifests already satisfy >= the target version.  If so, the PR is a
candidate to close.

Default mode: dry-run (print the "would-close" list).  Pass ``--close`` to
actually close PRs via ``gh pr close``.

Title patterns handled
----------------------
- ``Bump X from A to B``  (standard Dependabot single-package)
- ``Bumps X from A to B``  (grammatical variant)
- ``bump X from A to B``  (lowercase)
- ``bump X from A to B in /path``  (monorepo sub-path)
- ``chore(deps): bump X from A to B``  (conventional-commit prefix)
- ``build(deps-dev): bump X from A to B``  (build-scope prefix)
- ``[Security] Bump X from A to B``  (security advisory; ``is_security=True``)
- ``Bump the <group-name> group [across N directories] with N updates``  (grouped PR; body parsed)
- ``Bump X to B``  (no from-version; ``from_ver`` is empty)

Grouped PRs
-----------
When the title matches the group pattern, the PR body is fetched via
``gh pr view --json body``.  Each row of the Markdown update table is parsed to
extract (package, from_version, to_version).  A grouped PR is eligible for
auto-close **only** when **all** rows are satisfied with high-confidence
lockfile/manifest matches.  Body parse failures produce ``is_unparseable=True``
and the PR is never auto-closed.

Satisfaction precision
----------------------
- **High-confidence**: resolved version read from a lockfile parser (npm-lock,
  yarn-lock, pnpm-lock, bun-lock, uv-lock, poetry.lock, pdm.lock, Pipfile.lock)
  or from go.mod / Cargo.lock.
  Auto-close eligible when ``version >= target``.
- **Low-confidence** (``low_confidence=True``): text-search fallback used when no
  lockfile parser returned a result.  These matches are **never** auto-closed
  regardless of ``--close``.

Precision caveats
-----------------
- The lockfile parsers are the same ones used by the upgrade subcommand.  They
  may miss workspace-hoisted packages.
- ``gh`` must be authenticated and on PATH; if not, all repos are skipped.

Console entry point: ``repo-ops dependabot`` (see ``--help`` for flags).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from repo_ops_container.container import _parse_image_refs, find_container_files
from repo_ops_core import owned
from repo_ops_core.cli import add_scan_arguments, resolve_scan_roots, wire_verbose
from repo_ops_core.config import ConfigError, load_global_config, load_repo_config
from repo_ops_core.constants import SKIP_DIRS
from repo_ops_core.discovery import discover_repos
from repo_ops_core.exclude import filter_repo_paths, merge_exclude_patterns
from repo_ops_core.git import github_owner_repo as _owner_repo
from repo_ops_core.git import github_remote as _github_remote
from repo_ops_core.git import repo_label, run_git
from repo_ops_core.version_utils import pep440_precedence, semver_tuple
from repo_ops_core.walk import iter_scanned_dirs
from repo_ops_lockfiles.parsers import (
    split_name_version,
    versions_bun_lock,
    versions_deno_lock,
    versions_npm_lock,
    versions_pdm_lock,
    versions_pipenv_lock,
    versions_pnpm_lock,
    versions_poetry_lock,
    versions_uv_lock,
    versions_yarn_lock,
)

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

# Conventional-commit prefixes (chore(deps): / build(deps-dev): / etc.)
_CC_PREFIX = r"(?:[a-zA-Z]+(?:\([^)]*\))*:\s*)?"

# [Security] prefix
_SEC_PREFIX = r"(?:\[Security\]\s*)?"

# Core bump pattern: "Bump(s) X from A to B [in /path]"
_BUMP_RE = re.compile(
    r"^"
    + _CC_PREFIX
    + _SEC_PREFIX
    + r"[Bb]umps?\s+(.+?)(?:\s+from\s+(\S+))?\s+to\s+(\S+)"
    + r"(?:\s+in\s+\S+)?",
    re.IGNORECASE,
)

# Grouped PR: "Bump the <group-name> group with N updates"
_GROUP_RE = re.compile(
    r"^"
    + _CC_PREFIX
    + r"[Bb]ump\s+the\s+(.+?)\s+group\s+(?:across\s+\d+\s+directories\s+)?with\s+(\d+)\s+update",
    re.IGNORECASE,
)

# Detect [Security] prefix
_SEC_RE = re.compile(r"^\[Security\]", re.IGNORECASE)

# Normalise version strings: strip leading "v"
_VER_RE = re.compile(r"^v?(\d.*)$")

# Workflow step `uses: owner/repo[/path]@ref  # vX.Y`
_USES_PIN_RE = re.compile(
    r"^\s*-?\s*uses\s*:\s*['\"]?([A-Za-z0-9_.-]+/[^@\s'\"]+)@([^\s'\"#]+)['\"]?(?:\s*#\s*(\S+))?",
    re.MULTILINE,
)
_SHA_PIN_RE = re.compile(r"[0-9a-f]{40}")


def _strip_v(ver: str) -> str:
    m = _VER_RE.match(ver.strip())
    return m.group(1) if m else ver.strip()


@dataclass
class BumpInfo:
    package: str
    from_ver: str
    to_ver: str
    # The rest of an "X and Y from A to B" title; each must be superseded too.
    also: list[str] = field(default_factory=list)


@dataclass
class GroupRow:
    """Single row from a grouped PR update table."""

    package: str
    from_ver: str
    to_ver: str
    superseded: bool | None = None  # None = unknown
    current_ver: str | None = None
    low_confidence: bool = False


@dataclass
class DependabotPR:
    number: int
    title: str
    head_ref: str
    repo_path: str
    repo_label_str: str
    bump: BumpInfo | None = None
    # Grouped PR fields
    is_grouped: bool = False
    group_rows: list[GroupRow] = field(default_factory=list)
    # Security advisory flag
    is_security: bool = False
    # Supersession result (single-package PRs)
    superseded: bool | None = None  # None = unknown (unparseable / no lockfile)
    current_ver: str | None = None  # resolved from lockfile when superseded=True
    low_confidence: bool = False  # True = text-search fallback, never auto-close
    # Parse / body-fetch failure
    is_unparseable: bool = False
    unparseable_reason: str = ""
    close_error: str = ""


@dataclass
class RepoResult:
    label: str
    path: str
    remote: str
    prs: list[DependabotPR] = field(default_factory=list)
    gh_error: str = ""


# ---------------------------------------------------------------------------
# gh subprocess calls
# ---------------------------------------------------------------------------

_GH_TIMEOUT = 30


def _gh(args: list[str]) -> tuple[subprocess.CompletedProcess[str] | None, str]:
    """Run ``gh *args``; return (completed_process, error).

    *error* is non-empty (and the process ``None``) only when ``gh`` itself
    could not be run (missing from PATH or timed out) — a non-zero exit from
    a *successful* invocation is left for the caller to interpret.
    """
    if shutil.which("gh") is None:
        return None, "gh not on PATH"
    try:
        proc = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            timeout=_GH_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return None, f"gh timed out after {_GH_TIMEOUT}s"
    except FileNotFoundError:
        return None, "gh not found"
    return proc, ""


def _gh_list_dependabot_prs(
    owner_repo: str,
) -> tuple[list[dict[str, str | int]], str]:
    """Return (list_of_pr_dicts, error_string)."""
    proc, err = _gh(
        [
            "pr",
            "list",
            "--repo",
            owner_repo,
            "--author",
            "app/dependabot",
            "--state",
            "open",
            "--json",
            "number,title,headRefName,baseRefName",
            "--limit",
            "1000",
        ]
    )
    if proc is None:
        return [], err
    if proc.returncode != 0:
        return [], (proc.stderr or proc.stdout or "gh pr list failed").strip()[:200]
    try:
        data = json.loads(proc.stdout)
        if not isinstance(data, list):
            return [], "unexpected gh output (not a list)"
        return data, ""
    except (json.JSONDecodeError, ValueError) as exc:
        return [], f"gh output parse error: {exc}"


def _gh_pr_body(owner_repo: str, pr_number: int) -> tuple[str, str]:
    """Return (body_text, error_string) for the given PR."""
    proc, err = _gh(["pr", "view", str(pr_number), "--repo", owner_repo, "--json", "body"])
    if proc is None:
        return "", err
    if proc.returncode != 0:
        return "", (proc.stderr or proc.stdout or "gh pr view failed").strip()[:200]
    try:
        data = json.loads(proc.stdout)
        return str(data.get("body") or ""), ""
    except (json.JSONDecodeError, ValueError) as exc:
        return "", f"gh pr view parse error: {exc}"


def _gh_close_pr(owner_repo: str, pr_number: int, comment: str) -> str:
    """Close *pr_number* with *comment*; return error string (empty = success)."""
    proc, err = _gh(["pr", "close", str(pr_number), "--repo", owner_repo, "--comment", comment])
    if proc is None:
        return err
    if proc.returncode != 0:
        return (proc.stderr or proc.stdout or "gh pr close failed").strip()[:200]
    return ""


# ---------------------------------------------------------------------------
# Lockfile version resolution (high-confidence via parser)
# ---------------------------------------------------------------------------


def _lockfile_entry_parsers():
    """(filename, parser) pairs shared by the highest-version resolver and the
    raw-entry scanner below; deno.lock is resolver-only (see
    _lockfile_resolved) so they're walked separately.

    Built fresh on each call (rather than a module-level constant) so tests
    that monkeypatch e.g. ``dependabot.versions_poetry_lock`` see it applied.
    """
    return (
        ("package-lock.json", versions_npm_lock),
        ("yarn.lock", versions_yarn_lock),
        ("pnpm-lock.yaml", versions_pnpm_lock),
        ("bun.lock", versions_bun_lock),
        ("uv.lock", versions_uv_lock),
        ("poetry.lock", versions_poetry_lock),
        ("pdm.lock", versions_pdm_lock),
        ("Pipfile.lock", versions_pipenv_lock),
    )


def _in_skip_dir(root: Path, lockfile: Path) -> bool:
    """True when *lockfile* sits in a SKIP_DIRS directory inside *root*.

    Only the path below *root* counts: a repo checked out under ``build/`` or
    ``.claude/worktrees/`` would otherwise have every lockfile skipped.
    """
    return any(part in SKIP_DIRS for part in lockfile.relative_to(root).parts)


def _iter_lockfile_entries(root: Path, filename: str, parser):
    """Yield raw ``name@version`` entries from every *filename* under *root*.

    Parse failures on an individual lockfile are swallowed so one malformed
    file doesn't block the rest of a monorepo scan.
    """
    for lockfile in root.rglob(filename):
        if _in_skip_dir(root, lockfile):
            continue
        with contextlib.suppress(Exception):
            yield from parser(lockfile)


def _lockfile_resolved(repo: str) -> dict[str, str]:
    """Return {name: version} of all packages resolved in lockfiles under *repo*.

    Uses the same lockfile parsers as the upgrade subcommand.  The returned dict
    maps package name (lowercased) to the highest resolved version seen.  When
    multiple lockfiles exist (monorepo), the highest semver wins.

    Confidence: **high** — parsed directly from the lockfile structure.
    """
    root = Path(repo)
    resolved: dict[str, str] = {}

    def _update(name: str, ver: str) -> None:
        key = name.lower()
        if key not in resolved or _version_gte(ver, resolved[key]):
            resolved[key] = ver

    for filename, parser in _lockfile_entry_parsers():
        for entry in _iter_lockfile_entries(root, filename, parser):
            if "@" in entry:
                pkg, ver = _split_name_ver(entry)
                if pkg:
                    _update(pkg, ver)

    # deno.lock entries carry an npm:/jsr: prefix; a jsr-scoped package also
    # registers under its unscoped name since Dependabot's PR title uses it.
    for lockfile in root.rglob("deno.lock"):
        if _in_skip_dir(root, lockfile):
            continue
        with contextlib.suppress(Exception):
            for entry in versions_deno_lock(lockfile):
                prefix = ""
                if entry.startswith(("npm:", "jsr:")):
                    prefix, entry = entry.split(":", 1)
                if "@" in entry:
                    pkg, ver = _split_name_ver(entry)
                    if pkg:
                        _update(pkg, ver)
                        if prefix == "jsr" and pkg.startswith("@"):
                            _update(pkg[1:], ver)

    return resolved


# Kept as a module-level name (rather than calling split_name_version
# directly) since tests import it from here.
_split_name_ver = split_name_version


def _lockfile_versions(repo: str) -> set[str]:
    """Return all name@version strings visible in lockfiles under *repo*.

    Precision note: this is a text-search across lockfile contents; it does not
    fully parse manifests.  Workspace-hoisted packages may not appear per-workspace.
    """
    root = Path(repo)
    versions: set[str] = set()
    for filename, parser in _lockfile_entry_parsers():
        versions.update(_iter_lockfile_entries(root, filename, parser))
    versions.update(f"{name}@{ver}" for name, ver in _cargo_lock_entries(root))
    return versions


def _cargo_lock_entries(root: Path):
    """Yield (name, version) for every ``[[package]]`` in every Cargo.lock under *root*."""
    for cargo_lock in root.rglob("Cargo.lock"):
        if _in_skip_dir(root, cargo_lock):
            continue
        with contextlib.suppress(Exception):
            text = cargo_lock.read_text(encoding="utf-8", errors="replace")
            for block in re.split(r"\[\[package\]\]", text)[1:]:
                name_m = re.search(r'name\s*=\s*"([^"]+)"', block)
                ver_m = re.search(r'version\s*=\s*"([^"]+)"', block)
                if name_m and ver_m:
                    yield name_m.group(1), ver_m.group(1)


def _read_container_pins(directory: Path, result: dict[str, str]) -> None:
    """Image pins in FROM lines.

    Dependabot names these by image ("node", "oven/bun"), and the tag carries the
    version; a suffixed tag like 26.9.0-slim compares correctly because
    semver_tuple drops the suffix.  Keep the highest tag when a multi-stage file
    pins one image more than once, so a stale early stage cannot mask a current one.
    """
    for cf in find_container_files(directory):
        for ref in _parse_image_refs(cf):
            if ref["is_stage_ref"] or not ref["tag"]:
                continue
            image, tag = ref["image"], ref["tag"]
            seen = result.get(image)
            if seen is None or semver_tuple(tag) > semver_tuple(seen):
                result[image] = tag


def _read_actions_pins(directory: Path, filenames: set[str], result: dict[str, str]) -> None:
    """GitHub Actions pins.

    Dependabot names these by the full `uses:` path (owner/repo/sub/path).  A SHA
    pin carries its version in the trailing `# vX.Y` comment; a SHA with no
    comment has no comparable version.
    """
    in_workflows = directory.parts[-2:] == (".github", "workflows")
    for name in sorted(filenames):
        if not (
            name in ("action.yml", "action.yaml")
            or (in_workflows and name.endswith((".yml", ".yaml")))
        ):
            continue
        text = (directory / name).read_text(encoding="utf-8", errors="replace")
        for m in _USES_PIN_RE.finditer(text):
            action, ref, comment = m.groups()
            tag = comment if _SHA_PIN_RE.fullmatch(ref) else ref
            if not tag or not _VER_RE.match(tag):
                continue
            ver = _strip_v(tag)
            seen = result.get(action)
            if seen is None or semver_tuple(ver) > semver_tuple(seen):
                result[action] = ver


def _manifest_versions(repo: str) -> dict[str, str]:
    """Scan go.mod, Cargo.lock, Dockerfiles and Actions `uses:` pins for declared versions.

    Returns {package_name: version} for packages explicitly declared in manifests.
    This is a best-effort extraction; complex constraints are not fully evaluated.
    """
    root = Path(repo)
    result: dict[str, str] = {}

    # Go: parse go.mod "require" lines. A vendored module's go.mod declares the
    # dependency's own requirements, not this repo's; treating those as current
    # versions makes a live Dependabot PR look superseded.
    for go_mod in root.rglob("go.mod"):
        if _in_skip_dir(root, go_mod):
            continue
        with contextlib.suppress(Exception):
            text = go_mod.read_text(encoding="utf-8", errors="replace")
            result.update(_go_mod_requires(text))

    # Rust: Cargo.lock may hold one crate at several versions; keep the highest.
    for name, ver in _cargo_lock_entries(root):
        if name not in result or _version_gte(ver, result[name]):
            result[name] = ver

    # One pass over the scanned directories (vendored trees pruned) feeds both
    # readers below.
    for mdir, filenames in iter_scanned_dirs(root):
        with contextlib.suppress(Exception):
            _read_container_pins(mdir, result)
        with contextlib.suppress(Exception):
            _read_actions_pins(mdir, filenames, result)

    return result


def _go_mod_requires(text: str) -> dict[str, str]:
    """Module -> version from go.mod ``require`` directives only.

    exclude, replace and retract directives name versions too; none of them is
    what the module builds with.
    """
    requires: dict[str, str] = {}
    directive = ""
    for raw in text.splitlines():
        line = raw.split("//", 1)[0].strip()
        if directive:
            if line == ")":
                directive = ""
                continue
            fields = line.split()
        else:
            fields = line.split()
            if not fields:
                continue
            if fields[-1] == "(":
                directive = fields[0]
                continue
            if fields[0] != "require":
                continue
            fields = fields[1:]
        if directive in ("", "require") and len(fields) == 2 and fields[1].startswith("v"):
            requires[fields[0]] = _strip_v(fields[1])
    return requires


def _version_gte(current: str, target: str) -> bool:
    """Return True when *current* >= *target*; a prerelease sorts below its release."""
    return pep440_precedence(current) >= pep440_precedence(target)


def _module_path_version(pkg: str, names: dict[str, str]) -> str | None:
    """Version for *pkg* from a module-path key that lacks its leading host segments.

    A Go module path is looked up whole first. The fallback exists for trees
    whose lockfile/manifest key is a trailing part of the PR's path (``x/text``
    for ``golang.org/x/text``), and it only ever compares module paths with
    module paths: an entry named ``bar`` no longer answers for
    ``github.com/foo/bar``.
    """
    parts = pkg.split("/")
    # Only Go-style module paths (dotted host, no npm scope) have this shape.
    if len(parts) < 2 or "." not in parts[0] or pkg.startswith("@"):
        return None
    lowered_pkg = pkg.lower()
    for name, version in names.items():
        lowered = name.lower()
        if "/" in lowered and lowered_pkg.endswith("/" + lowered):
            return version
    return None


def _resolve_package_version(
    pkg: str,
    lockfile_resolved: dict[str, str],
    lockfile_versions: set[str],
    manifest_versions: dict[str, str],
) -> tuple[str | None, bool]:
    """Return (current_version, is_high_confidence) for *pkg*, or (None, False).

    Lookup order:
    1. High-confidence: lockfile_resolved (parsed by lockfile parsers).
    2. High-confidence: manifest_versions (go.mod / Cargo.lock).
    3. Low-confidence: text-search lockfile_versions set.
    """
    pkg_lower = pkg.lower()

    # 1. Lockfile parser result (high confidence)
    if pkg_lower in lockfile_resolved:
        return lockfile_resolved[pkg_lower], True

    # PEP 503 normalization for Python packages: uv.lock stores names
    # lowercased with hyphens, while PR titles may use underscores/dots.
    pep503_pkg = re.sub(r"[-_.]+", "-", pkg_lower)
    if pep503_pkg != pkg_lower and pep503_pkg in lockfile_resolved:
        return lockfile_resolved[pep503_pkg], True

    # 2. Manifest versions (go.mod, Cargo.lock) — high confidence
    if pkg in manifest_versions:
        return manifest_versions[pkg], True
    for names in (manifest_versions, lockfile_resolved):
        module_version = _module_path_version(pkg, names)
        if module_version is not None:
            return module_version, True

    # 3. Text-search lockfile_versions (low confidence)
    for entry in lockfile_versions:
        if entry.startswith(f"{pkg}@"):
            current = entry[len(pkg) + 1 :]
            return current, False
        if entry.lower().startswith(f"{pkg_lower}@"):
            current = entry[len(pkg_lower) + 1 :]
            return current, False

    return None, False


def _check_superseded(
    pr: DependabotPR,
    lockfile_versions: set[str],
    manifest_versions: dict[str, str],
    lockfile_resolved: dict[str, str] | None = None,
) -> tuple[bool | None, str | None]:
    """Return (superseded, current_version) for *pr*.

    Returns (None, None) when the PR title is unparseable or the package
    cannot be found in any lockfile or manifest.

    When *lockfile_resolved* is provided, high-confidence parser results are
    preferred over text-search.  Sets ``pr.low_confidence`` when the match came
    from text-search only.
    """
    if pr.bump is None:
        return None, None

    for other in pr.bump.also:
        sub = DependabotPR(pr.number, pr.title, pr.head_ref, pr.repo_path, pr.repo_label_str)
        sub.bump = BumpInfo(other, pr.bump.from_ver, pr.bump.to_ver)
        sup, cur = _check_superseded(sub, lockfile_versions, manifest_versions, lockfile_resolved)
        if sup is not True or sub.low_confidence:
            pr.low_confidence = sub.low_confidence
            return sup, cur

    pkg = pr.bump.package
    target = _strip_v(pr.bump.to_ver)
    resolved = lockfile_resolved or {}

    current_ver, high_conf = _resolve_package_version(
        pkg, resolved, lockfile_versions, manifest_versions
    )
    if current_ver is None:
        return None, None

    pr.low_confidence = not high_conf
    if not _version_gte(current_ver, target):
        return False, current_ver
    # The highest copy reaching the target says nothing about the copy the PR
    # bumps: a nested or duplicate copy still in [from, target) keeps it live.
    if pr.bump.from_ver:
        from_ver = _strip_v(pr.bump.from_ver)
        key = _pep503(pkg)
        for entry in lockfile_versions:
            name, ver = _split_name_ver(entry)
            if (
                _pep503(name) == key
                and _version_gte(ver, from_ver)
                and not _version_gte(ver, target)
            ):
                return False, ver
    return True, current_ver


def _pep503(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.lower())


# ---------------------------------------------------------------------------
# PR title parsing
# ---------------------------------------------------------------------------


def _is_security_title(title: str) -> bool:
    """Return True when the title has a [Security] prefix."""
    return bool(_SEC_RE.match(title.strip()))


def _parse_bump(title: str) -> BumpInfo | None:
    """Parse a single-package bump title.  Returns None for group/unparseable."""
    # Reject group titles early
    if _GROUP_RE.match(title.strip()):
        return None
    m = _BUMP_RE.match(title.strip())
    if not m:
        return None
    raw_pkg = m.group(1).strip()
    # Multi-package titles: "X and Y" — take first package name
    first_pkg, *others = (p.strip() for p in re.split(r"\s+and\s+|,\s*", raw_pkg))
    return BumpInfo(
        package=first_pkg,
        from_ver=(m.group(2) or "").strip(),
        to_ver=m.group(3).strip(),
        also=others,
    )


# Markdown update table row patterns (grouped PR body).
# Two variants seen in practice:
#   | package-name | from `A` | to `B` |
#   | package-name | `A` → `B` |
_TABLE_ROW_RE = re.compile(
    r"^\|\s*`?([^`|]+?)`?\s*\|"  # package name cell
    r"\s*`?([^`|\n→]+?)`?\s*"  # from-version or combined cell
    r"(?:(?:→|->|to)\s*`?([^`|\n]+?)`?\s*)?"  # optional to-version
    r"\|",
    re.IGNORECASE,
)

# Alternative: explicit "from X to Y" in table cells
_TABLE_FROM_TO_RE = re.compile(
    r"^\|\s*`?([^`|]+?)`?\s*\|"  # package
    r"\s*`?([^`|]+?)`?\s*\|"  # from
    r"\s*`?([^`|]+?)`?\s*\|",  # to
    re.IGNORECASE,
)


# A group with a single update has no table, only a sentence:
#   Updated UnityEngine.Modules from 6000.5.11 to 6000.6.2.
_SENTENCE_RE = re.compile(
    r"^(?:Updated|Updates|Bumps)\s+\[?`?([^\s`\]]+)`?\]?(?:\([^)]*\))?"
    r"\s+from\s+`?([^\s`]+?)`?\s+to\s+`?([^\s`]+?)`?\.?$",
    re.IGNORECASE,
)


def _parse_group_body(body: str) -> list[GroupRow] | None:
    """Parse the update table from a grouped Dependabot PR body.

    Returns None when the body does not contain a recognisable update table.
    Returns an empty list when the table was found but had no parseable rows
    (caller treats this as unparseable).
    """
    rows: list[GroupRow] = []
    in_table = False

    for line in body.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            if in_table and rows:
                # Table ended; we have our rows
                break
            continue

        # Skip separator rows (|---|---|)
        if re.match(r"^\|[\s\-|:]+\|$", stripped):
            in_table = True
            continue

        in_table = True

        # Try 3-cell format: | pkg | from | to |
        m3 = _TABLE_FROM_TO_RE.match(stripped)
        if m3:
            pkg = m3.group(1).strip().strip("`").strip()
            frm = m3.group(2).strip().strip("`").strip()
            to_ = m3.group(3).strip().strip("`").strip()
            if pkg and frm and to_ and not re.match(r"package|dependency|name", pkg, re.I):
                rows.append(GroupRow(package=pkg, from_ver=frm, to_ver=to_))
            continue

        # Try 2-cell format: | pkg | from → to |
        m2 = _TABLE_ROW_RE.match(stripped)
        if m2:
            pkg = m2.group(1).strip().strip("`").strip()
            frm = m2.group(2).strip().strip("`").strip()
            to_ = (m2.group(3) or "").strip().strip("`").strip()
            if pkg and frm and to_ and not re.match(r"package|dependency|name", pkg, re.I):
                rows.append(GroupRow(package=pkg, from_ver=frm, to_ver=to_))

    if not in_table:
        sentences = [
            GroupRow(package=m.group(1), from_ver=m.group(2), to_ver=m.group(3))
            for line in body.splitlines()
            if (m := _SENTENCE_RE.match(line.strip()))
        ]
        return sentences or None
    return rows


# ---------------------------------------------------------------------------
# Main scan
# ---------------------------------------------------------------------------


def _discover_repo_paths(
    roots: list[str],
    *,
    exclude_patterns: list[str] | None = None,
) -> tuple[list[str], int]:
    common_to_repo = discover_repos(roots)
    kept: list[Path] = []
    excluded_count = 0
    for repo in (Path(r) for r in common_to_repo.values()):
        patterns = merge_exclude_patterns(exclude_patterns, load_repo_config(repo).get("exclude"))
        _, excluded = filter_repo_paths(
            [repo], patterns, label_fn=lambda path: repo_label(str(path), roots)
        )
        if excluded:
            excluded_count += 1
        else:
            kept.append(repo)
    return sorted(str(repo) for repo in kept), excluded_count


def _close_blocker(repo: str, default_branch: str | None) -> str:
    """Why this checkout's files cannot speak for the remote branch ("" when they can).

    Supersession is read from the working tree; a bump that is only local
    (unpushed commit, uncommitted edit) has superseded nothing on GitHub.
    """
    ref = f"origin/{default_branch}" if default_branch else "@{upstream}"
    if run_git(repo, "merge-base", "--is-ancestor", "HEAD", ref, timeout=10).returncode != 0:
        return f"checkout has commits not on {ref}"
    status = run_git(repo, "status", "--porcelain", "--ignore-submodules=dirty", timeout=30)
    if status.returncode != 0 or status.stdout.strip():
        return "checkout has uncommitted changes"
    return ""


def scan_repos(
    roots: list[str],
    *,
    do_close: bool = False,
    repo_paths: list[str] | None = None,
) -> list[RepoResult]:
    """Discover repos, list Dependabot PRs, check supersession."""
    if repo_paths is None:
        repo_paths = list(discover_repos(roots).values())
    results: list[RepoResult] = []

    for repo in sorted(repo_paths):
        remote_url = _github_remote(repo)
        if not remote_url:
            continue  # not a github.com repo
        owner_repo_str = _owner_repo(remote_url)
        if not owner_repo_str:
            continue

        label = repo_label(repo, roots)
        rr = RepoResult(label=label, path=repo, remote=owner_repo_str)
        results.append(rr)

        pr_dicts, gh_err = _gh_list_dependabot_prs(owner_repo_str)
        if gh_err:
            rr.gh_error = gh_err
            continue

        # Pre-compute lockfile/manifest versions for this repo once
        lockfile_resolved_map = _lockfile_resolved(repo)
        lockfile_vers = _lockfile_versions(repo)
        manifest_vers = _manifest_versions(repo)

        # Resolve the default branch name for close comments.  None when
        # resolution fails — never assume "main" (wrong on master/trunk repos).
        default_branch: str | None = None
        proc = run_git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", timeout=5)
        if proc.returncode == 0 and proc.stdout.strip():
            default_branch = proc.stdout.strip().removeprefix("origin/")

        for pr_dict in pr_dicts:
            pr = DependabotPR(
                number=int(str(pr_dict.get("number", 0))),
                title=str(pr_dict.get("title", "")),
                head_ref=str(pr_dict.get("headRefName", "")),
                repo_path=repo,
                repo_label_str=label,
            )
            pr.is_security = _is_security_title(pr.title)

            # Supersession compares the default branch's files; a PR into
            # another base (release/1.x) cannot be judged by them.
            base = str(pr_dict.get("baseRefName") or "")
            if default_branch and base and base != default_branch:
                pr.is_unparseable = True
                pr.unparseable_reason = f"targets {base}, not {default_branch}"
                rr.prs.append(pr)
                continue

            # Detect grouped PR
            group_m = _GROUP_RE.match(pr.title.strip())
            if group_m:
                pr.is_grouped = True
                body, body_err = _gh_pr_body(owner_repo_str, pr.number)
                if body_err:
                    pr.is_unparseable = True
                    pr.unparseable_reason = f"body fetch failed: {body_err}"
                else:
                    parsed_rows = _parse_group_body(body)
                    if parsed_rows is None or len(parsed_rows) == 0:
                        pr.is_unparseable = True
                        pr.unparseable_reason = "could not parse update table in PR body"
                    else:
                        pr.group_rows = parsed_rows
                        # Check each row
                        for row in pr.group_rows:
                            row_bump = BumpInfo(
                                package=row.package,
                                from_ver=row.from_ver,
                                to_ver=row.to_ver,
                            )
                            fake_pr = DependabotPR(
                                number=pr.number,
                                title=pr.title,
                                head_ref=pr.head_ref,
                                repo_path=repo,
                                repo_label_str=label,
                                bump=row_bump,
                            )
                            sup, cur = _check_superseded(
                                fake_pr,
                                lockfile_vers,
                                manifest_vers,
                                lockfile_resolved_map,
                            )
                            row.superseded = sup
                            row.current_ver = cur
                            row.low_confidence = fake_pr.low_confidence
                # Grouped PR: superseded only when ALL rows high-confidence satisfied
                if pr.is_unparseable or not pr.group_rows:
                    pr.superseded = None
                else:
                    all_ok = all(
                        row.superseded is True and not row.low_confidence for row in pr.group_rows
                    )
                    pr.superseded = bool(all_ok)
            else:
                # Single-package PR
                pr.bump = _parse_bump(pr.title)
                if pr.bump is None:
                    pr.is_unparseable = True
                    pr.unparseable_reason = "title did not match any known bump pattern"
                    pr.superseded = None
                else:
                    pr.superseded, pr.current_ver = _check_superseded(
                        pr, lockfile_vers, manifest_vers, lockfile_resolved_map
                    )

            rr.prs.append(pr)

        blocker = _close_blocker(repo, default_branch) if do_close else ""
        if do_close:
            for pr in rr.prs:
                # Safety: never close unparseable, low-confidence, or not-superseded
                if pr.is_unparseable:
                    continue
                if not pr.superseded:
                    continue
                if pr.low_confidence:
                    continue
                if blocker:
                    pr.close_error = f"not closed: {blocker}"
                    continue
                pkg_name = pr.bump.package if pr.bump else "dependency group"
                current_ver = pr.current_ver or "unknown"
                branch_clause = (
                    f" on {default_branch}"
                    if default_branch
                    else " (could not resolve default branch)"
                )
                if pr.is_grouped:
                    comment = (
                        f"Superseded by repo-ops: all {len(pr.group_rows)} packages "
                        f"in this group are at target versions{branch_clause}"
                    )
                else:
                    comment = (
                        f"Superseded by repo-ops: {pkg_name} is at {current_ver}{branch_clause}"
                    )
                err = _gh_close_pr(owner_repo_str, pr.number, comment)
                pr.close_error = err

    return results


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def print_dependabot_report(
    results: list[RepoResult],
    *,
    do_close: bool,
    excluded_count: int = 0,
    exclude_patterns: list[str] | None = None,
) -> None:
    action_verb = "Closed" if do_close else "Would close"
    total_prs = sum(len(r.prs) for r in results)
    superseded = sum(
        1 for r in results for pr in r.prs if pr.superseded is True and not pr.low_confidence
    )
    not_superseded = sum(1 for r in results for pr in r.prs if pr.superseded is False)
    unknown = sum(1 for r in results for pr in r.prs if pr.superseded is None or pr.is_unparseable)
    low_conf = sum(
        1 for r in results for pr in r.prs if pr.superseded is True and pr.low_confidence
    )

    print(f"Dependabot PR sweep across {len(results)} github.com repo(s); {total_prs} open PR(s)")
    if exclude_patterns or excluded_count:
        print(f"  excluded: {excluded_count} repo(s)")
    print(
        f"  superseded: {superseded}, not yet: {not_superseded}, "
        f"unparseable/unknown: {unknown}"
        + (f", low-confidence (report-only): {low_conf}" if low_conf else "")
    )
    print()

    for rr in results:
        if rr.gh_error:
            print(f"[{rr.label}] gh error: {rr.gh_error}")
            continue
        if not rr.prs:
            continue

        print(f"[{rr.label}]  ({rr.remote})")
        for pr in rr.prs:
            if pr.is_unparseable:
                superseded_str = f"unparseable: {pr.unparseable_reason}"
            elif pr.superseded is True and pr.low_confidence:
                superseded_str = "superseded (low-confidence)"
            elif pr.superseded is True:
                superseded_str = "superseded"
            elif pr.superseded is False:
                superseded_str = "not yet"
            else:
                superseded_str = "unknown"
            current_str = f" (current: {pr.current_ver})" if pr.current_ver else ""
            security_str = " [SECURITY]" if pr.is_security else ""
            grouped_str = " [grouped]" if pr.is_grouped else ""
            close_str = ""
            if do_close and pr.superseded and not pr.low_confidence and not pr.is_unparseable:
                if not pr.close_error:
                    close_str = " → closed"
                elif pr.close_error.startswith("not closed"):
                    close_str = f" → {pr.close_error}"
                else:
                    close_str = f" → close FAILED: {pr.close_error}"
            print(
                f"  #{pr.number:5d}  [{superseded_str}]{current_str}{security_str}"
                f"{grouped_str}  {pr.title}{close_str}"
            )
            if pr.is_grouped and pr.group_rows:
                for row in pr.group_rows:
                    row_sup = (
                        "ok" if row.superseded else ("pending" if row.superseded is False else "?")
                    )
                    lc_str = " [low-conf]" if row.low_confidence else ""
                    print(
                        f"           {row.package} {row.from_ver}→{row.to_ver} [{row_sup}{lc_str}]"
                    )
        print()

    if superseded > 0 and not do_close:
        print(f"{action_verb} {superseded} PR(s).  Re-run with --close to close them.")
    if low_conf > 0:
        print(
            f"Note: {low_conf} low-confidence match(es) reported but never auto-closed. "
            "Verify manually."
        )


def build_dependabot_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="repo-ops dependabot",
        description=(
            "List open Dependabot PRs and identify those superseded by the "
            "current lockfiles/manifests on the default branch."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
exit codes:
  0  success (including the default dry run)
  1  unexpected error (gh unavailable, etc.)

precision:
  High-confidence: lockfile parser (npm/yarn/pnpm/bun/uv.lock/poetry.lock/
  pdm.lock/Pipfile.lock) or go.mod/Cargo.lock.
  Low-confidence: text-search fallback.  Low-confidence matches are NEVER
  auto-closed regardless of --close.

  Grouped PRs: closed only when ALL rows are high-confidence satisfied.
  Unparseable titles/bodies: always report-only, never closed.
""",
    )
    add_scan_arguments(parser)
    parser.add_argument(
        "--close",
        action="store_true",
        help=(
            "Actually close superseded Dependabot PRs via gh pr close. "
            "Default: dry-run only (print the would-close list)."
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_dependabot_parser()
    args = parser.parse_args(argv)
    wire_verbose(args)
    do_close = bool(args.close)

    exclude_patterns: list[str] = []
    excluded_count = 0
    try:
        global_config = load_global_config()
        exclude_patterns = merge_exclude_patterns(
            args.exclude_patterns, global_config.get("exclude")
        )
        roots = resolve_scan_roots(args.roots or None, parser)
        repo_paths, excluded_count = _discover_repo_paths(roots, exclude_patterns=exclude_patterns)
        repo_paths = [str(r) for r in owned.filter_owned([Path(p) for p in repo_paths])]

        results = scan_repos(
            roots,
            do_close=do_close,
            repo_paths=repo_paths,
        )
    except ConfigError as exc:
        print(f"repo-ops dependabot: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"repo-ops dependabot: unexpected error: {exc}", file=sys.stderr)
        return 1

    print_dependabot_report(
        results,
        do_close=do_close,
        excluded_count=excluded_count,
        exclude_patterns=exclude_patterns,
    )
    failed = any(
        r.gh_error
        or any(p.close_error and not p.close_error.startswith("not closed") for p in r.prs)
        for r in results
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
