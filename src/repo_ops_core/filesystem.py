"""Filesystem helpers shared by repo-ops commands."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from repo_ops_core.constants import EXCLUDE_PATH_FRAGMENTS
from repo_ops_core.git import run_git

if TYPE_CHECKING:
    from ruamel.yaml import YAML

logger = logging.getLogger(__name__)


def contained_path(root: Path, rel: str) -> Path | None:
    """Resolve *rel* under *root* when it cannot escape *root*.

    Returns None for empty, NUL, absolute, or ``..``-bearing relative paths,
    and for any path whose resolved location is not inside *root*.
    """
    if not rel or "\0" in rel:
        return None
    candidate = Path(rel)
    if candidate.is_absolute() or os.pardir in candidate.parts:
        return None
    root_res = root.resolve()
    full = (root_res / candidate).resolve()
    try:
        full.relative_to(root_res)
    except ValueError:
        return None
    return full


def is_under_root(root: Path, path: Path) -> bool:
    """True when *path* resolves inside *root* (symlinks followed)."""
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


_write_log = threading.local()


def begin_write_log() -> None:
    """Start recording the paths :func:`guarded_write` writes on this thread."""
    _write_log.paths = set()


def end_write_log() -> set[Path]:
    """Stop recording; the resolved paths written since :func:`begin_write_log`."""
    paths = getattr(_write_log, "paths", None) or set()
    _write_log.paths = None
    return paths


def note_write(path: Path) -> None:
    """Record a write a subprocess made, so the run owns it like a guarded write."""
    log = getattr(_write_log, "paths", None)
    if log is not None:
        log.add(path.resolve())


class OutsideRepoError(RuntimeError):
    """A write would resolve outside the repo root it is confined to."""


# Read once at import: os.umask can only be read by setting it, which races other threads.
_UMASK = os.umask(0)
os.umask(_UMASK)


def guarded_write(
    path: Path,
    data: bytes,
    root: Path,
    *,
    appender: str | None = None,
) -> None:
    """Write *data* to *path*, refusing a target that resolves outside *root*.

    *appender* names the calling applier so the message says which one skipped;
    a refused write raises :class:`OutsideRepoError` (a ``RuntimeError``, so
    ``apply_workspace`` records it as a workspace failure).
    """
    if not is_under_root(root, path):
        raise OutsideRepoError(
            f"{appender + ': ' if appender else ''}{path} resolves outside the repo {root}"
        )
    # Replace the link's target, not the link; the write log keeps the caller's path.
    target = path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = target.stat().st_mode & 0o7777
    except FileNotFoundError:
        # mkstemp creates 0600; a new file gets what a plain open() would have.
        mode = 0o666 & ~_UMASK
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            os.fchmod(handle.fileno(), mode)
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    note_write(path)


def warn_skip(appender: str, reason: str) -> None:
    """Log the workspace-skip line appliers print when a guard refuses a write."""
    print(f"WARN {appender}: {reason}; skipping", file=sys.stderr)


def guard_tool_writes(root: Path, applier: str, *paths: Path) -> bool:
    """True when every manifest/lockfile a tool run rewrites resolves inside *root*.

    Package managers and formatters write through a symlinked manifest, and the
    snapshot step skips links, so a rollback could not put an outside file back.
    A path that does not exist yet resolves through its parent, which is what a
    missing lockfile needs: the guard covers the directory the tool will write in.
    Prints the workspace-skip line and returns False for the first escape.
    """
    for path in paths:
        if not is_under_root(root, path):
            warn_skip(applier, f"{path.name} resolves outside the repo")
            return False
    return True


def guard_tree_writes(root: Path, applier: str, tree: Path | None = None) -> bool:
    """True when no symlink under *tree* (tracked, in a submodule, or untracked and not ignored) resolves outside *root*.

    A formatter or codegen step walks a tree and writes every file it meets,
    following any link it finds, while the snapshot step skips links: a rollback
    could not put an outside file back. *tree* defaults to *root* and only
    narrows which links are inspected, not which ones count as inside.
    Prints the workspace-skip line and returns False for the first escape.
    """
    scope = (tree or root).resolve()
    # Submodules keep their own index, and a tool walks untracked files too.
    proc = run_git(scope, "ls-files", "-s", "-z", "--recurse-submodules")
    if proc.returncode != 0:
        return True
    links = []
    for record in proc.stdout.split("\0"):
        meta, _, rel = record.partition("\t")
        fields = meta.split()
        if rel and len(fields) >= 2 and fields[0] == "120000":
            links.append(rel)
    pending = [(scope, Path())]
    while pending:
        current, prefix = pending.pop()
        others = run_git(current, "ls-files", "-o", "--exclude-standard", "-z")
        if others.returncode == 0:
            links += [
                str(prefix / rel)
                for rel in others.stdout.split("\0")
                if rel and (current / rel).is_symlink()
            ]
        staged = run_git(current, "ls-files", "-s", "-z")
        if staged.returncode == 0:
            for record in staged.stdout.split("\0"):
                meta, _, rel = record.partition("\t")
                fields = meta.split()
                submodule = current / rel
                if (
                    rel
                    and len(fields) >= 2
                    and fields[0] == "160000"
                    and (submodule / ".git").exists()
                ):
                    pending.append((submodule, prefix / rel))
    for rel in links:
        if is_under_root(root, scope / rel):
            continue
        warn_skip(applier, f"link {rel} resolves outside the repo")
        return False
    return True


def round_trip_yaml() -> YAML:
    """Round-trip YAML that rewrites with the quoting, width and sequence indent of the source."""
    from ruamel.yaml import YAML

    yaml = YAML(typ="rt")
    yaml.preserve_quotes = True
    yaml.width = 4096
    # Round-trip mode preserves most formatting on a no-op load+dump, but
    # block-sequence indent is a dump-time setting, not inferred from the
    # loaded document — without this, rewriting pnpm-workspace.yaml would
    # reformat every block sequence to ruamel's default (offset=0) instead
    # of leaving it untouched.
    yaml.indent(mapping=2, sequence=4, offset=2)
    return yaml


def read_text_exact(path: Path, *, errors: str = "strict") -> str:
    """Read UTF-8 text without universal-newline translation, so CRLF survives a rewrite."""
    return path.read_bytes().decode("utf-8", errors=errors)


def write_json_atomic(path: Path, payload: Any) -> Path:
    """Serialise ``payload`` to ``path`` via temp file + atomic rename; returns the path.

    Only the parent is resolved, so a symlink at *path* is replaced rather than
    followed.
    """
    path = Path(path).expanduser()
    parent = path.parent.resolve()
    dest = parent / path.name
    parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=parent,
        prefix=f".{dest.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(tmp_path, dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return dest.resolve()


_RUNS_KEPT = 50
_RUNS_HARD_CAP = 200
# Recent completed runs get a grace period unless the hard cap is exceeded.
_RUNS_GRACE_S = 30 * 60


def _run_alive(run: Path) -> bool:
    """True when the pid in the ``<stamp>-<pid>-<command>`` name is a live process."""
    parts = run.name.split("-", 2)
    if len(parts) < 3 or not parts[1].isdigit():
        return False
    try:
        os.kill(int(parts[1]), 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _prune_runs(runs: Path) -> None:
    """Prune old excess runs and cap recent runs without deleting live owners.

    Each command is counted on its own, so frequent plans never evict an apply.
    """
    try:
        dirs = sorted(p for p in runs.iterdir() if p.is_dir())
    except OSError:
        return
    now = time.time()
    for run in dirs:
        # Seeded configs carry credentials a later sandbox could read under $HOME;
        # a live owner is still using them, however long it has run.
        if not _run_alive(run):
            shutil.rmtree(run / "env", ignore_errors=True)
    kinds: dict[str, list[Path]] = {}
    for run in dirs:
        kinds.setdefault(run.name.rsplit("-", 1)[-1], []).append(run)
    for same_kind in kinds.values():
        _prune_kind(same_kind, now)


def _prune_kind(dirs: list[Path], now: float) -> None:
    remaining = len(dirs)
    for index, old in enumerate(dirs):
        if _run_alive(old):
            continue
        try:
            aged_excess = index < len(dirs) - _RUNS_KEPT and (
                now - old.stat().st_mtime >= _RUNS_GRACE_S
            )
            if not aged_excess and remaining <= _RUNS_HARD_CAP:
                continue
        except OSError:
            # A sibling pruned it already; nothing to do.
            remaining -= 1
            continue
        shutil.rmtree(old, ignore_errors=True)
        if not old.exists():
            remaining -= 1


def xdg_base(var: str, default: str) -> Path:
    """``$var`` when it is an absolute path (the XDG rule), else ``~/<default>``."""
    value = os.environ.get(var, "")
    return Path(value) if os.path.isabs(value) else Path.home() / default


def cache_dir() -> Path:
    """repo-ops' own directory under ``$XDG_CACHE_HOME``."""
    return xdg_base("XDG_CACHE_HOME", ".cache") / "repo-ops"


def state_dir() -> Path:
    """repo-ops' own directory under ``$XDG_STATE_HOME``."""
    return xdg_base("XDG_STATE_HOME", ".local/state") / "repo-ops"


def runs_dir() -> Path:
    """``$XDG_STATE_HOME/repo-ops/runs``: one directory per plan/apply run."""
    return state_dir() / "runs"


def norm_rel(path: str) -> str:
    """Repo-relative path with forward slashes."""
    return path.replace("\\", "/")


def new_run_dir(command: str) -> Path:
    """Create ``$XDG_STATE_HOME/repo-ops/runs/<utc>-<command>/`` and prune old runs.

    Every plan/apply writes its transcript and JSON report here, so no run needs
    a flag to be inspectable afterwards. Recent runs have a grace period up to
    the hard cap; runs with live owners are never pruned.
    """
    runs = runs_dir()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    # pid: concurrent runs can share a microsecond stamp.
    run_dir = runs / f"{stamp}-{os.getpid()}-{command}"
    run_dir.mkdir(parents=True)
    _prune_runs(runs)
    return run_dir


def is_workspace_member(mdir: Path, root: Path, patterns: set[str]) -> bool:
    """True when *mdir* is a workspace member of *root* under one of *patterns*.

    Patterns are the manager's member globs (npm/yarn ``workspaces``, uv and
    Cargo ``members``). Matching is separator-aware, so ``packages/foo`` never
    matches the sibling ``packages/foobar``.
    """
    try:
        rel = mdir.relative_to(root).as_posix()
    except ValueError:
        return False
    for pattern in patterns:
        if "*" in pattern:
            if _workspace_glob_match(rel, pattern):
                return True
        elif _under(rel, pattern):
            return True
    return False


def _workspace_glob_match(rel: str, pattern: str) -> bool:
    """npm/yarn workspace glob: ``*`` is one path segment, ``**`` is any depth."""
    i = 0
    parts: list[str] = []
    while i < len(pattern):
        if pattern.startswith("**", i):
            rest_idx = i + 2
            if rest_idx < len(pattern) and pattern[rest_idx] == "/":
                parts.append("(?:.*/)?")
                i = rest_idx + 1
            else:
                parts.append(".*")
                i = rest_idx
            continue
        if pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
            continue
        j = i + 1
        while j < len(pattern) and pattern[j] != "*":
            j += 1
        parts.append(re.escape(pattern[i:j]))
        i = j
    return re.fullmatch("".join(parts), rel) is not None


def _under(rel: str, prefix: str) -> bool:
    prefix = prefix.rstrip("/")
    return rel == prefix or rel.startswith(prefix + "/")


def should_exclude(path: str) -> bool:
    return any(fragment in path for fragment in EXCLUDE_PATH_FRAGMENTS)


def read_json_file(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("unreadable JSON %s: %s", path, exc)
        return None
    return data if isinstance(data, dict) else None


def read_toml_file(path: Path) -> dict[str, Any] | None:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8", errors="replace"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("unreadable TOML %s: %s", path, exc)
        return None
    return data if isinstance(data, dict) else None


def snapshot_file(path: Path, root: Path) -> bytes | None:
    """Capture *path* for a later :func:`restore_file`, or ``None`` if absent.

    A symlink resolving inside *root* is captured through to its target, so the
    rollback writes the bytes back and leaves the link in place. One resolving
    outside *root* yields ``None``: writing through it would touch a file the
    run does not own.
    """
    if path.is_symlink() and not is_under_root(root, path):
        return None
    if not path.is_file():
        return None
    return path.read_bytes()


def restore_file(path: Path, snapshot: bytes | None, root: Path) -> None:
    """Undo a targeted-bump/clamp attempt: restore *path* to its pre-attempt state."""
    if path.is_symlink():
        if is_under_root(root, path):
            path = path.resolve()
        elif snapshot is None:
            # An escaping link is never snapshotted, so it is not ours to remove.
            return
        else:
            path.unlink()
    if snapshot is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(snapshot)
