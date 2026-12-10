"""Keep a repo's SOUP inventory table in step with a dependency bump.

The new version is the one the workspace lockfile resolved after the install, not
the manifest range. When the lockfile does not name a landed version, that row
is left alone.

Opt-in with ``[soup] path = "docs/SOUP.md"`` in the repo's ``.repo-ops.toml``. Rows look like
``| `name` | `1.2.3` | ... |``; only the Version cell of a row whose package was bumped is rewritten.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from repo_ops_core.config import load_repo_config
from repo_ops_core.filesystem import contained_path, guarded_write
from repo_ops_core.version_utils import semver_tuple
from repo_ops_lockfiles.parsers import (
    split_name_version,
    versions_bun_lock,
    versions_npm_lock,
    versions_pnpm_lock,
    versions_uv_lock,
    versions_yarn_lock,
)
from repo_ops_models import Change

_ROW = re.compile(r"^(\|\s*`(?P<name>[^`]+)`\s*\|\s*`)(?P<version>[^`]+)(`\s*\|)")
_RANGE_PREFIX = re.compile(r"^[\^~>=<v\s]+")
_VERSION = re.compile(r"^\d+(\.\d+)*([-+][0-9A-Za-z.+-]+)?$")


def _bumped_names(changes: list[Change]) -> set[str]:
    return {change.name for change in changes}


def _entries_to_versions(entries: set[str]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for entry in entries:
        name, ver = split_name_version(entry)
        if name and ver:
            out.setdefault(name, set()).add(ver)
    return out


# The lockfile each package manager owns; a workspace's manager picks its own, never a stale sibling.
_MANAGER_LOCKFILE = {
    "bun": "bun.lock",
    "npm": "package-lock.json",
    "pnpm": "pnpm-lock.yaml",
    "yarn": "yarn.lock",
    "uv": "uv.lock",
}


def _lockfile_versions(directory: Path, manager: str | None = None) -> dict[str, set[str]]:
    if not directory.is_dir():
        return {}
    parsers: tuple[tuple[str, Callable[[Path], dict[str, set[str]]]], ...] = (
        ("bun.lock", lambda p: _entries_to_versions(versions_bun_lock(p))),
        ("package-lock.json", lambda p: _entries_to_versions(versions_npm_lock(p))),
        ("pnpm-lock.yaml", lambda p: _entries_to_versions(versions_pnpm_lock(p))),
        ("yarn.lock", lambda p: _entries_to_versions(versions_yarn_lock(p))),
        ("uv.lock", lambda p: _entries_to_versions(versions_uv_lock(p))),
    )
    owned = _MANAGER_LOCKFILE.get(manager or "")
    for name, parse in parsers:
        if owned and name != owned:
            continue
        path = directory / name
        if path.is_file():
            return parse(path)
    return {}


def _resolved_versions(lock_dirs: list[Path], manager: str | None = None) -> dict[str, set[str]]:
    """Package name to the versions the workspace lockfile resolved for it."""
    for directory in lock_dirs:
        found = _lockfile_versions(directory, manager)
        if found:
            return found
    return {}


def _realign_version_column(lines: list[str], changed: set[int]) -> list[str]:
    """Pad the Version column of each padded table holding a rewritten row to its widest cell.

    A version that grows or shrinks by a digit would otherwise leave the table unformatted,
    and a repo whose formatter checks Markdown fails its lint on the bump.
    """
    out = list(lines)
    i = 0
    while i < len(out):
        if not out[i].startswith("|"):
            i += 1
            continue
        end = i
        while end < len(out) and out[end].startswith("|"):
            end += 1
        block = range(i, end)
        parts = [out[j].split("|", 3) for j in block]
        # Only a table that was padded before (every untouched Version cell one width) is re-padded.
        widths = {
            len(p[2]) for j, p in zip(block, parts, strict=True) if j not in changed and len(p) == 4
        }
        if changed.intersection(block) and all(len(p) == 4 for p in parts) and len(widths) == 1:
            cells = [p[2].strip() for p in parts]
            is_rule = [re.fullmatch(r":?-+:?", c) is not None for c in cells]
            width = max(len(c) for c, rule in zip(cells, is_rule, strict=True) if not rule)
            for j, p, c, rule in zip(block, parts, cells, is_rule, strict=True):
                if rule:
                    left, right = c[0] if c[0] == ":" else "-", c[-1] if c[-1] == ":" else "-"
                    c = left + "-" * (width - 2) + right
                out[j] = f"{p[0]}|{p[1]}| {c.ljust(width)} |{p[3]}"
        i = end
    return out


def with_original_eol(path: Path, text: str) -> str:
    """*text* (read with universal newlines) with CRLF restored when *path* uses it."""
    return text.replace("\n", "\r\n") if b"\r\n" in path.read_bytes() else text


def sync_soup_versions(
    repo_root: Path,
    changes: list[Change],
    lock_dirs: list[Path] | None = None,
    manager: str | None = None,
) -> bool:
    """Rewrite Version cells in the configured SOUP table; True when the file changed."""
    table = load_repo_config(repo_root).get("soup")
    rel = table.get("path") if isinstance(table, dict) else None
    if not isinstance(rel, str) or not rel:
        return False
    path = contained_path(repo_root, rel)
    if path is None:
        return False
    names = _bumped_names(changes)
    if not names or not path.is_file():
        return False
    resolved = _resolved_versions(lock_dirs or [repo_root], manager)
    landed = {
        name: version
        for name, versions in resolved.items()
        if _VERSION.match(
            _RANGE_PREFIX.sub("", version := max(versions, key=semver_tuple, default=""))
        )
    }

    def rewrite(line: str) -> str:
        m = _ROW.match(line)
        new = landed.get(m["name"]) if m else None
        if m is None or new is None or m["version"] == new:
            return line
        # A dependency's bump can move a package the report never lists, like a peer
        # pinned exactly by the bumped one; its row is stale once the lockfile drops it.
        if m["name"] not in names and m["version"] in resolved[m["name"]]:
            return line
        return f"{m.group(1)}{new}{m.group(4)}{line[m.end() :]}"

    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    out = [rewrite(line) for line in lines]
    changed = {i for i, (old, new) in enumerate(zip(lines, out, strict=True)) if old != new}
    updated = "".join(_realign_version_column(out, changed))
    if updated == text:
        return False
    guarded_write(
        path, with_original_eol(path, updated).encode("utf-8"), repo_root, appender="soup"
    )
    return True
