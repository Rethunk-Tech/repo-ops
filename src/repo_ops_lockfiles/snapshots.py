"""Lockfile snapshots and diff helpers shared across node ecosystems."""

from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Callable
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from repo_ops_core.filesystem import guarded_write, is_under_root, read_json_file
from repo_ops_core.git import git_repo_for
from repo_ops_core.version_utils import normalize_version, semver_tuple
from repo_ops_lockfiles.constants import (
    DENO_LOCKFILES,
    GO_LOCKFILES,
    NODE_LOCKFILES,
    PY_LOCKFILES,
    RUST_LOCKFILES,
    manifest_names_for_manager,
)
from repo_ops_lockfiles.parsers import split_name_version
from repo_ops_models import Change

# Coarse Change entries for lockfiles that lack structured per-package diffs.
# package.json and yarn.lock are handled with dedicated parsers above.
_COARSE_DIFF_LOCKFILES = frozenset(
    {
        *NODE_LOCKFILES,
        *PY_LOCKFILES,
        *GO_LOCKFILES,
        *RUST_LOCKFILES,
        *DENO_LOCKFILES,
    }
    - {"package.json", "yarn.lock", "go.mod", "go.sum"}
)

_GO_REQUIRE_RE = re.compile(r"^\s*(?:require\s+)?([^\s()/]+\.[^\s()]+)\s+(v\S+)", re.MULTILINE)


def _go_mod_versions(data: bytes) -> dict[str, set[str]]:
    text = data.decode("utf-8", errors="replace")
    out: dict[str, set[str]] = {}
    for module, version in _GO_REQUIRE_RE.findall(text):
        out.setdefault(module, set()).add(version)
    return out


def _versions_via_parser(parser: Callable[[Path], set[str]], name: str, data: bytes):
    """``name@version`` entries of a lockfile held as bytes, parsed by its path-based reader."""
    with tempfile.TemporaryDirectory(prefix="repo-ops-lock-") as td:
        path = Path(td) / name
        path.write_bytes(data)
        out: dict[str, set[str]] = {}
        for entry in parser(path):
            pkg, _, version = entry.rpartition("@")
            if pkg:
                out.setdefault(pkg, set()).add(version)
        return out


def _version_moves(b_map: dict[str, set[str]], a_map: dict[str, set[str]]) -> list[Change]:
    return [
        Change(name, ", ".join(sorted(b_map.get(name, ()))) or "?", ", ".join(sorted(a_map[name])))
        for name in sorted(a_map)
        if a_map[name] != b_map.get(name)
    ]


def _lockfile_moves(name: str, before: bytes, after: bytes) -> list[Change] | None:
    """Per-package moves for a lockfile with a structured reader; None when it has none or fails to parse."""
    from repo_ops_lockfiles import parsers

    readers: dict[str, Callable[[Path], set[str]]] = {
        "package-lock.json": parsers.versions_npm_lock,
        "uv.lock": parsers.versions_uv_lock,
        "pdm.lock": parsers.versions_pdm_lock,
        "poetry.lock": parsers.versions_poetry_lock,
        "deno.lock": parsers.versions_deno_lock,
    }
    try:
        if name == "go.mod":
            b_map, a_map = _go_mod_versions(before), _go_mod_versions(after)
        elif (reader := readers.get(name)) is not None:
            b_map = _versions_via_parser(reader, name, before)
            a_map = _versions_via_parser(reader, name, after)
        else:
            return None
        # A file neither side of which parses keeps its coarse row.
        return _version_moves(b_map, a_map) if b_map or a_map else None
    except (ValueError, OSError):
        return None


def resolved_version_from_node_modules(mdir: Path, name: str) -> str | None:
    """Read installed package version from node_modules (flat or scoped layout)."""
    candidates = [
        mdir / "node_modules" / name / "package.json",
    ]
    if name.startswith("@") and "/" in name:
        scope, pkg = name.split("/", 1)
        candidates.append(mdir / "node_modules" / scope / pkg / "package.json")
    for p in candidates:
        d = read_json_file(p)
        if d and d.get("version"):
            return str(d["version"])
    return None


def _snapshot_root(mdir: Path) -> Path:
    """The repo *mdir* belongs to: a link that stays inside it is ours to restore.

    Falls back to *mdir* outside git, where there is no wider tree to own.
    """
    return git_repo_for(mdir) or mdir


def package_json_paths(ws_path: Path) -> list[Path]:
    """Return root plus workspace-member ``package.json`` paths.

    Mirrors yarn's workspace glob walk so monorepo pins in ``packages/*/package.json``
    are visible to :func:`overrides_audit`.
    """
    root_pkg = ws_path / "package.json"
    root = _snapshot_root(ws_path)
    if not root_pkg.is_file() or not is_under_root(root, root_pkg):
        return []
    paths = [root_pkg]
    try:
        data = json.loads(root_pkg.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return paths
    workspaces = data.get("workspaces")
    if isinstance(workspaces, dict):
        patterns = list(workspaces.get("packages") or [])
    elif isinstance(workspaces, list):
        patterns = list(workspaces)
    else:
        patterns = []
    pnpm_ws = ws_path / "pnpm-workspace.yaml"
    if pnpm_ws.is_file():
        try:
            pnpm_data = YAML(typ="safe").load(pnpm_ws)
        except (OSError, YAMLError):
            pnpm_data = None
        if isinstance(pnpm_data, dict) and isinstance(pnpm_data.get("packages"), list):
            patterns.extend(pnpm_data["packages"])
    for pattern in patterns:
        # A leading "!" is an exclusion, which Path.glob cannot express.
        if not isinstance(pattern, str) or pattern.startswith("!"):
            continue
        for match in ws_path.glob(pattern):
            pkg = match / "package.json" if match.is_dir() else match
            if (
                pkg.is_file()
                and pkg not in paths
                and is_under_root(root, pkg)
                and "node_modules" not in pkg.relative_to(ws_path).parts
            ):
                paths.append(pkg)
    return paths


def _parse_yarn_lock_versions(text: str) -> dict[str, str]:
    """Return {range_header: resolved_version} for each block in a yarn.lock text."""
    import re

    out: dict[str, str] = {}
    current_hdr: str | None = None
    for line in text.splitlines():
        if not line or line.startswith("#"):
            current_hdr = None
            continue
        if not line[0].isspace():
            # Header line: may be one or more comma-separated range specs followed by ":"
            raw = line.rstrip(":")
            # Use the first descriptor as the canonical key
            hdr = raw.split(",")[0].strip().strip('"')
            current_hdr = hdr if "@" in hdr else None
        elif current_hdr is not None:
            m = re.match(r'^\s+version[:\s]+["\']?([^"\']+)["\']?', line)
            if m:
                out[current_hdr] = m.group(1).strip()
                current_hdr = None  # version captured; stop scanning this block
    return out


def _versions_by_name(text: str) -> dict[str, set[str]]:
    by_name: dict[str, set[str]] = {}
    for descriptor, version in _parse_yarn_lock_versions(text).items():
        by_name.setdefault(split_name_version(descriptor)[0], set()).add(version)
    return by_name


def _diff_lock_text(before: str, after: str) -> list[Change]:
    """One row per package whose locked versions changed, sorted by name.

    Yarn merges blocks when it dedupes, so a block vanishing is a removal only
    when no block of that package survives.
    """
    b_map = _versions_by_name(before)
    a_map = _versions_by_name(after)
    changes: list[Change] = []
    for name in sorted(set(a_map) | set(b_map)):
        b_vers = b_map.get(name, set())
        a_vers = a_map.get(name, set())
        gone = sorted(b_vers - a_vers, key=semver_tuple)
        new = sorted(a_vers - b_vers, key=semver_tuple)
        if not a_vers:
            changes.append(Change(name, gone[0], "removed"))
        elif new:
            changes.append(Change(name, gone[0] if gone else "?", new[-1]))
    return changes[:50]


def snapshot_workspace_files(mdir: Path, manager: str) -> dict[Path, bytes]:
    if manager == "container":
        # Container files are discovered, not a fixed basename set (compose
        # ``build:`` keys can point at Dockerfiles the directory listing misses),
        # so ask the container module rather than duplicating the rules here.
        from repo_ops_container.container import find_container_files

        return {
            p: p.read_bytes()
            for p in find_container_files(mdir)
            if p.is_file() and not p.is_symlink()
        }
    if manager == "nuget":
        from repo_ops_nuget.nuget import find_nuget_files

        return {p: p.read_bytes() for p in find_nuget_files(mdir)}
    names: tuple[str, ...]
    if manager in ("yarn", "npm", "pnpm", "bun"):
        names = NODE_LOCKFILES
    elif manager in ("uv", "hatch", "pip-tools", "poetry", "pdm", "pipenv"):
        names = PY_LOCKFILES
    elif manager == "go":
        names = GO_LOCKFILES
    elif manager == "rust":
        names = RUST_LOCKFILES
    elif manager == "deno":
        names = DENO_LOCKFILES
    else:
        names = ()
    names = (*names, *sorted(manifest_names_for_manager(manager) - set(names)))
    out: dict[Path, bytes] = {}
    root = _snapshot_root(mdir)
    for name in names:
        p = mdir / name
        # A link staying inside the repo is captured through to its target, so a
        # rollback rewrites bytes an apply reached; one leaving it is not ours.
        if p.exists() and (not p.is_symlink() or is_under_root(root, p)):
            out[p] = p.read_bytes()
    if manager == "rust":
        from repo_ops_rust.rust import cargo_manifests

        for p in cargo_manifests(mdir):
            if p.is_file():
                out[p] = p.read_bytes()
    if manager in ("yarn", "npm", "pnpm", "bun"):
        # Workspace-member manifests: a monorepo apply edits them, and a revert
        # that skipped them would leave a bumped range beside a restored lockfile.
        for p in package_json_paths(mdir)[1:]:
            out[p] = p.read_bytes()
    return out


def _cargo_lock_changes(before: bytes, after: bytes) -> list[Change] | None:
    """Per-crate moves between two ``Cargo.lock`` texts; None when either fails to parse."""
    import tomllib

    def versions(data: bytes) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for pkg in tomllib.loads(data.decode("utf-8")).get("package", []):
            out.setdefault(str(pkg.get("name")), set()).add(str(pkg.get("version")))
        return out

    try:
        b_map, a_map = versions(before), versions(after)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    return [
        Change(name, ", ".join(sorted(b_map.get(name, ()))) or "?", ", ".join(sorted(a_map[name])))
        for name in sorted(a_map)
        if a_map[name] != b_map.get(name)
    ]


def _pkg_json_dep_changes(before: bytes, after: bytes) -> list[Change]:
    try:
        b_pkg = json.loads(before.decode("utf-8", errors="replace"))
        a_pkg = json.loads(after.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return []
    changes: list[Change] = []
    for section in (
        "dependencies",
        "devDependencies",
        "peerDependencies",
        "optionalDependencies",
    ):
        b_sec = (b_pkg.get(section) or {}) if isinstance(b_pkg, dict) else {}
        a_sec = (a_pkg.get(section) or {}) if isinstance(a_pkg, dict) else {}
        for name in set(b_sec) | set(a_sec):
            bv = normalize_version(str(b_sec.get(name, ""))) if b_sec.get(name) else None
            av = normalize_version(str(a_sec.get(name, ""))) if a_sec.get(name) else None
            if bv != av and av:
                changes.append(Change(name, bv or "?", av))
    return changes


def restore_workspace_snapshot(
    mdir: Path,
    before: dict[Path, bytes],
    manager: str,
) -> None:
    """Restore lockfile/manifest bytes captured before apply."""
    after = snapshot_workspace_files(mdir, manager)
    root = _snapshot_root(mdir)
    for path in set(before) | set(after):
        # The path was a regular file at capture and may be a link now: writing
        # through one planted since would land outside the repo.
        if not is_under_root(root, path):
            continue
        if path in before:
            guarded_write(path, before[path], root, appender="snapshot")
        elif path.exists():
            path.unlink()


def diff_workspace_snapshots(
    before: dict[Path, bytes],
    after: dict[Path, bytes],
    manager: str,
) -> list[Change]:
    if manager == "nuget":
        from repo_ops_nuget.nuget import nuget_snapshot_changes

        return nuget_snapshot_changes(before, after)
    changes: list[Change] = []
    seen: set[str] = set()
    for path in set(before) | set(after):
        b = before.get(path, b"")
        a = after.get(path, b"")
        if b == a:
            continue
        if path.name == "package.json":
            for c in _pkg_json_dep_changes(b, a):
                if c.name not in seen:
                    seen.add(c.name)
                    changes.append(c)
        elif path.name == "yarn.lock":
            for c in _diff_lock_text(
                b.decode("utf-8", errors="replace"),
                a.decode("utf-8", errors="replace"),
            ):
                if c.name not in seen:
                    seen.add(c.name)
                    changes.append(c)
        elif manager == "container" and path.name not in seen:
            # Container files carry image pins, not packages; report the file so
            # the entry names what actually moved instead of falling through to
            # the post-apply fallback, which reports the workspace's lockfiles.
            seen.add(path.name)
            changes.append(Change(path.name, "changed", "changed"))
        elif (path.name == "Cargo.lock" and (moves := _cargo_lock_changes(b, a)) is not None) or (
            moves := _lockfile_moves(path.name, b, a)
        ) is not None:
            for c in moves:
                if c.name not in seen:
                    seen.add(c.name)
                    changes.append(c)
        elif path.name in _COARSE_DIFF_LOCKFILES and path.name not in seen:
            seen.add(path.name)
            changes.append(Change(path.name, "changed", "changed"))
    return changes
