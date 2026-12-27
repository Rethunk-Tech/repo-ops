"""Directory walks for upgrade discovery."""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

from repo_ops_core.constants import FIND_TIMEOUT, SKIP_DIRS
from repo_ops_core.filesystem import should_exclude
from repo_ops_core.process import run

_GIT_IGNORED_DIRS_CACHE: dict[Path, frozenset[str]] = {}
_GIT_IGNORED_DIRS_LOCK = threading.Lock()


def iter_scanned_dirs(
    root: Path,
    *,
    prune: frozenset[str] | set[str] | None = None,
    skip: frozenset[str] | set[str] = frozenset(),
    prune_nested_repos: bool = False,
) -> Iterator[tuple[Path, set[str]]]:
    """Walk *root*, pruning SKIP_DIRS and excluded paths.

    *prune* holds realpath-normalised directories to skip entirely, along with
    everything beneath them. Callers use it to keep a nested checkout's files
    out of its parent's totals, so a repo and its submodules are not both
    credited with the same manifests. *skip* names extra directory names to
    prune; *prune_nested_repos* drops any subdirectory holding its own ``.git``.

    Yields ``(directory, filenames)`` for each visited directory.
    """
    if not root.is_dir() or should_exclude(str(root)):
        return
    pruned = prune or frozenset()
    if pruned and os.path.realpath(str(root)) in pruned:
        return
    for dirpath, dirnames, filenames in os.walk(root):
        mdir = Path(dirpath)
        dirnames[:] = [
            d
            for d in dirnames
            if d not in SKIP_DIRS
            and d not in skip
            and not (prune_nested_repos and (mdir / d / ".git").exists())
        ]
        if should_exclude(str(mdir)):
            dirnames.clear()
            continue
        if pruned:
            dirnames[:] = [
                d for d in dirnames if os.path.realpath(os.path.join(dirpath, d)) not in pruned
            ]
        yield mdir, set(filenames)


def git_ignored_dirs(repo: Path) -> frozenset[str]:
    """Realpaths of the directories *repo* ignores: build output, vendored trees, caches.

    A manifest there is a copy (a release tree's package.json, say), not a project,
    and would otherwise be swept or reported as unactionable.
    """
    key = repo.resolve()
    with _GIT_IGNORED_DIRS_LOCK:
        if key not in _GIT_IGNORED_DIRS_CACHE:
            proc = run(
                [
                    "git",
                    "ls-files",
                    "--others",
                    "--ignored",
                    "--exclude-standard",
                    "--directory",
                    "-z",
                ],
                repo,
                timeout=FIND_TIMEOUT,
            )
            if proc.returncode != 0 and (key / ".git").exists():
                # Ignored trees cannot be told apart: leave the repo out of this
                # walk, uncached, rather than edit files in its caches.
                print(
                    f"repo-ops: skipping {repo}: git cannot list its ignored directories: "
                    f"{(proc.stderr or '').strip()}",
                    file=sys.stderr,
                )
                return frozenset({os.path.realpath(repo)})
            _GIT_IGNORED_DIRS_CACHE[key] = (
                frozenset(
                    os.path.realpath(repo / entry)
                    for entry in proc.stdout.split("\0")
                    if entry.endswith("/")
                )
                if proc.returncode == 0
                else frozenset()
            )
        return _GIT_IGNORED_DIRS_CACHE[key]


def reset_git_ignored_dirs_cache() -> None:
    with _GIT_IGNORED_DIRS_LOCK:
        _GIT_IGNORED_DIRS_CACHE.clear()
