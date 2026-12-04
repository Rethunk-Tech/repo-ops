"""Post-apply change detection."""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path
from typing import NamedTuple

from repo_ops_core.constants import TIMEOUT_APPLY
from repo_ops_core.filesystem import contained_path, guarded_write
from repo_ops_core.process import run
from repo_ops_core.version_utils import normalize_version
from repo_ops_lockfiles.constants import (
    DENO_LOCKFILES,
    GO_LOCKFILES,
    NODE_LOCKFILES,
    PY_LOCKFILES,
    RUST_LOCKFILES,
)
from repo_ops_lockfiles.snapshots import (
    diff_workspace_snapshots,
    snapshot_workspace_files,
)
from repo_ops_models import Change, OwnedEdit, Workspace

logger = logging.getLogger(__name__)

FAILED_WITH_CHANGES = "FAILED_WITH_CHANGES"
FAILED_CLEAN = "FAILED_CLEAN"

# Install commands that rebuild a dependency tree from the lockfile alone, and
# the tree they rebuild. Verify installs the upgraded lockfile, so restoring the
# lockfile without reinstalling leaves the upgraded packages installed.
_REINSTALL: dict[str, tuple[list[str], str]] = {
    "bun": (["bun", "install", "--frozen-lockfile", "--ignore-scripts"], "node_modules"),
    "pnpm": (["pnpm", "install", "--frozen-lockfile", "--ignore-scripts"], "node_modules"),
    "npm": (["npm", "ci", "--ignore-scripts"], "node_modules"),
    "yarn": (["yarn", "install", "--immutable", "--mode", "skip-build"], "node_modules"),
    "uv": (["uv", "sync", "--locked"], ".venv"),
    "hatch": (["uv", "sync", "--locked"], ".venv"),
    "pdm": (["pdm", "sync", "--clean"], ".venv"),
    "poetry": (["poetry", "install", "--sync"], ".venv"),
    "pipenv": (["pipenv", "sync"], ".venv"),
    "rust": (["cargo", "fetch", "--locked"], "target"),
    "go": (["go", "mod", "vendor"], "vendor"),
    "deno": (["deno", "install", "--frozen"], "node_modules"),
}


class FileDigest(NamedTuple):
    """Content digest of a snapshot file too large to keep in memory."""

    sha256: str


# A capture keeps bytes for what a rollback could restore; past this total, the
# rest of the dirty tree is only digested. Capture runs once per workspace, in
# parallel, and an unignored build tree would otherwise pin its whole size in
# RSS until verify finishes.
_STATE_BYTE_BUDGET = 8 * 1024 * 1024
_DIGEST_CHUNK = 1024 * 1024

WorktreeState = dict[str, bytes | FileDigest | None]

_NODE_DEP_SECTIONS = frozenset(
    ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
)
_DENO_IMPORT_SECTIONS = frozenset(("imports", "scopes"))
# Manifests apply rewrites that are not lockfile snapshot members.
_POST_APPLY_MANIFESTS = ("deno.json", "deno.jsonc", "Cargo.toml")


def _json_section_string_adds(diff_text: str, sections: frozenset[str]) -> list[Change]:
    """Added ``"key": "value"`` rows inside named JSON object sections of a diff."""
    changes: list[Change] = []
    in_section = False
    brace_depth = 0
    section_depth = -1
    for diff_line in diff_text.splitlines():
        sec_m = re.match(r'^[ +]\s*"([^"]+)":\s*\{', diff_line)
        if sec_m:
            brace_depth += 1
            if sec_m.group(1) in sections:
                in_section = True
                section_depth = brace_depth
            elif not in_section:
                section_depth = -1
            continue
        if re.match(r"^[ +]\s*\}", diff_line):
            if in_section and brace_depth == section_depth:
                in_section = False
                section_depth = -1
            brace_depth = max(0, brace_depth - 1)
            continue
        if not in_section:
            continue
        dep_m = re.match(r'^\+\s*"([^"]+)":\s*"([^"]+)"', diff_line)
        if dep_m:
            changes.append(Change(dep_m.group(1), "?", normalize_version(dep_m.group(2))))
    return changes


def collect_changes_after_apply(ws: Workspace) -> list[Change]:
    """Lightweight post-apply change detection for remediation context.

    Only reports changes evidenced by the git diff of lockfiles/manifests.
    Never falls back to the ecosystem checker: checker output is "updates
    still available", not "changes applied", and reporting it here counted
    graph-only upgrades that go mod tidy had already dropped.
    """
    repo = ws.git_repo
    try:
        rel = ws.path.relative_to(repo)
    except ValueError:
        rel = ws.path
    rel_s = str(rel)
    lock_names = (
        list(NODE_LOCKFILES)
        + list(PY_LOCKFILES)
        + list(GO_LOCKFILES)
        + list(RUST_LOCKFILES)
        + list(DENO_LOCKFILES)
    )
    tracked = [*lock_names, *_POST_APPLY_MANIFESTS]
    if rel_s != ".":
        tracked = [f"{rel_s}/{name}" for name in tracked]
    lock_name_set = set(lock_names)

    proc = run(
        ["git", "diff", "--name-only", "--", *tracked],
        repo,
        timeout=60,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        changes: list[Change] = []
        for line in proc.stdout.splitlines():
            p = line.strip()
            if rel_s != "." and not p.startswith(rel_s + "/"):
                continue
            fname = Path(p).name
            if fname == "package.json":
                proc2 = run(
                    ["git", "diff", "--", p],
                    repo,
                    timeout=60,
                )
                if proc2.returncode == 0:
                    changes.extend(_json_section_string_adds(proc2.stdout, _NODE_DEP_SECTIONS))
            elif fname in ("deno.json", "deno.jsonc"):
                proc2 = run(
                    ["git", "diff", "--", p],
                    repo,
                    timeout=60,
                )
                if proc2.returncode == 0:
                    import_adds = _json_section_string_adds(proc2.stdout, _DENO_IMPORT_SECTIONS)
                    if import_adds:
                        changes.extend(import_adds)
                    elif any(
                        line.startswith("+") and not line.startswith("+++")
                        for line in proc2.stdout.splitlines()
                    ):
                        # Nested import/scope edits that are not `"k": "v"` rows.
                        changes.append(Change(fname, "changed", "updated"))
            elif fname == "Cargo.toml" or fname in lock_name_set:
                changes.append(Change(fname, "changed", "updated"))
        if changes:
            return changes
    return []


def _workspace_git_pathspec(ws: Workspace) -> str:
    try:
        rel = ws.path.resolve().relative_to(ws.git_repo.resolve())
    except ValueError:
        return "."
    return "." if rel == Path(".") else str(rel)


def workspace_has_apply_artifacts(
    ws: Workspace,
    before_snap: dict[Path, bytes],
) -> bool:
    """True when apply left lockfile/manifest or git changes under the workspace."""
    after_snap = snapshot_workspace_files(ws.path, ws.manager)
    if diff_workspace_snapshots(before_snap, after_snap, ws.manager):
        return True
    pathspec = _workspace_git_pathspec(ws)
    proc = run(
        ["git", "status", "--porcelain", "--", pathspec],
        ws.git_repo,
        timeout=60,
    )
    return proc.returncode == 0 and bool(proc.stdout.strip())


def classify_verify_fail_disposition(
    ws: Workspace,
    before_snap: dict[Path, bytes],
    *,
    reverted_ok: bool = True,
) -> str:
    if not reverted_ok:
        return FAILED_WITH_CHANGES
    if workspace_has_apply_artifacts(ws, before_snap):
        return FAILED_WITH_CHANGES
    return FAILED_CLEAN


def _dirty_paths(repo: Path) -> dict[str, str] | None:
    """Repo-relative dirty path -> porcelain status code, or None if git failed.

    Untracked files are listed individually so a file apply created inside a new
    directory is seen. Submodules are ignored: their pointers move under their
    own commits, possibly in a parallel bundle, never under this repo's apply.
    """
    proc = run(
        [
            "git",
            "status",
            "--porcelain",
            "-z",
            "--untracked-files=all",
            "--ignore-submodules=all",
        ],
        repo,
        timeout=60,
    )
    if proc.returncode != 0:
        return None
    out: dict[str, str] = {}
    fields = proc.stdout.split("\0")
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if len(entry) < 4:
            continue
        if "R" in entry[:2] or "C" in entry[:2]:
            i += 1  # rename origin field
        out[entry[3:]] = entry[:2]
    return out


def _digest_file(path: Path) -> FileDigest:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_DIGEST_CHUNK), b""):
            digest.update(chunk)
    return FileDigest(digest.hexdigest())


def capture_worktree_state(repo: Path) -> WorktreeState | None:
    """Snapshot of every dirty file in *repo* (None for a deleted one).

    Everything else in the worktree equals HEAD, so this plus HEAD is the full
    pre-apply content of every tracked or untracked, non-ignored file. Files
    are kept as bytes while the capture's budget lasts and digested after it,
    so the snapshot of a large unignored tree stays bounded.
    """
    dirty = _dirty_paths(repo)
    if dirty is None:
        return None
    state: WorktreeState = {}
    budget = _STATE_BYTE_BUDGET
    for rel in dirty:
        p = contained_path(repo, rel)
        if p is None or p.is_dir():
            continue  # nested repository or path that escapes the checkout
        try:
            if not p.is_file():
                state[rel] = None
            elif p.stat().st_size > budget:
                state[rel] = _digest_file(p)
            else:
                data = p.read_bytes()
                state[rel] = data
                budget -= len(data)
        except OSError as exc:
            logger.warning("could not snapshot %s: %s", p, exc)
    return state


def _tree_state(tree: WorktreeState, rel: str) -> tuple[bool, bytes | FileDigest | None]:
    """(dirty, content) of *rel* in a captured tree; a path absent from it equals HEAD."""
    return (rel in tree, tree.get(rel))


def _digest_of(value: bytes | FileDigest) -> str:
    return value.sha256 if isinstance(value, FileDigest) else hashlib.sha256(value).hexdigest()


def _same_content(left: bytes | FileDigest | None, right: bytes | FileDigest | None) -> bool:
    """Equality that does not depend on which side was kept as bytes and which as a digest."""
    if isinstance(left, bytes) and isinstance(right, bytes):
        return left == right
    if left is None or right is None:
        return left is right
    return _digest_of(left) == _digest_of(right)


def tree_diff(
    repo: Path, expected: WorktreeState, *, ignore_new_untracked: bool = False
) -> list[str] | None:
    """Repo-relative paths whose state differs from *expected*, None if git failed.

    With *ignore_new_untracked*, a file that did not exist in *expected* and is
    untracked now does not count: a verify's own build output is not a writer.
    """
    now = capture_worktree_state(repo)
    if now is None:
        return None
    new_untracked: set[str] = set()
    if ignore_new_untracked:
        dirty = _dirty_paths(repo) or {}
        new_untracked = {rel for rel, code in dirty.items() if code == "??" and rel not in expected}
    return sorted(
        rel
        for rel in set(now) | set(expected)
        if rel not in new_untracked
        and (
            _tree_state(now, rel)[0] != _tree_state(expected, rel)[0]
            or not _same_content(_tree_state(now, rel)[1], _tree_state(expected, rel)[1])
        )
    )


def record_owned_edits(
    ws: Workspace,
    before_snap: dict[Path, bytes],
    before_tree: WorktreeState | None,
    applied_tree: WorktreeState | None,
    written: set[str] | None = None,
    foreign: list[str] | None = None,
) -> dict[str, OwnedEdit]:
    """The paths *ws*'s apply (and remediations) wrote, with their bytes on both sides.

    Taken once the writes are done, so a rollback can tell what repo-ops wrote
    from what another process wrote afterwards. Lockfiles the repo gitignores
    are absent from git's view and come from the manifest/lockfile snapshots.
    With *written* (the repo-relative paths apply and its remediations declared
    or wrote), a changed path outside it was written by someone else: it is
    appended to *foreign* and never owned.
    """
    if before_tree is None or applied_tree is None:
        return {}
    repo = ws.git_repo.resolve()
    after_snap = snapshot_workspace_files(ws.path, ws.manager)
    snap_changed: set[str] = set()
    for path in set(before_snap) | set(after_snap):
        if before_snap.get(path) != after_snap.get(path):
            try:
                snap_changed.add(str(path.resolve().relative_to(repo)))
            except ValueError:
                continue
    edits: dict[str, OwnedEdit] = {}
    for rel in sorted(set(applied_tree) | set(before_tree)):
        before = _tree_state(before_tree, rel)
        applied = _tree_state(applied_tree, rel)
        if before == applied:
            continue
        if written is not None and rel not in written and rel not in snap_changed:
            if foreign is not None:
                foreign.append(rel)
            continue
        if isinstance(before[1], FileDigest) or isinstance(applied[1], FileDigest):
            # Past the capture budget only a digest is kept, so these bytes
            # cannot be restored; such paths are never lockfiles or manifests.
            logger.warning("not recording %s as an owned edit: snapshot is a digest", rel)
            continue
        edits[rel] = OwnedEdit(before=before[1], from_head=not before[0], applied=applied[1])
    for path in set(before_snap) | set(after_snap):
        if before_snap.get(path) == after_snap.get(path):
            continue
        try:
            rel = str(path.resolve().relative_to(repo))
        except ValueError:
            continue
        edits.setdefault(
            rel,
            OwnedEdit(before=before_snap.get(path), from_head=False, applied=after_snap.get(path)),
        )
    return edits


def rollback_owned_edits(repo: Path, edits: dict[str, OwnedEdit]) -> bool:
    """Undo *edits*, touching no path that is not one of them.

    A path whose bytes no longer equal what repo-ops wrote was changed by
    someone else since, and is left alone. Returns False when git failed.
    """
    head_restore: list[str] = []
    for rel, edit in edits.items():
        p = contained_path(repo, rel)
        if p is None:
            continue
        try:
            cur = p.read_bytes() if p.is_file() else None
        except OSError:
            continue
        if cur != edit.applied:
            continue
        if edit.from_head:
            head_restore.append(rel)
        elif edit.before is None:
            p.unlink(missing_ok=True)
        else:
            guarded_write(p, edit.before, repo, appender="rollback")
    if not head_restore:
        return True
    tracked = run(
        ["git", "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", *head_restore],
        repo,
        timeout=60,
    )
    if tracked.returncode != 0:
        return False
    in_head = set(tracked.stdout.split("\0")) - {""}
    for rel in head_restore:
        if rel not in in_head:
            p = contained_path(repo, rel)
            if p is not None:
                p.unlink(missing_ok=True)
    if not in_head:
        return True
    proc = run(["git", "checkout", "HEAD", "--", *sorted(in_head)], repo, timeout=120)
    if proc.returncode != 0:
        logger.warning(
            "git checkout failed during revert for %s (rc=%d): %s",
            repo,
            proc.returncode,
            (proc.stderr or proc.stdout).strip(),
        )
        return False
    return True


def reinstall_from_lockfile(ws: Workspace) -> bool:
    """Rebuild *ws*'s installed dependency tree from its (restored) lockfile.

    Skipped when the tree does not exist: nothing installed means nothing stale.
    """
    spec = _REINSTALL.get(ws.manager)
    if spec is None or not (ws.path / spec[1]).is_dir():
        return True
    cmd = spec[0]
    if ws.manager in ("uv", "hatch") and not (ws.path / "uv.lock").is_file():
        return True
    proc = run(cmd, ws.path, timeout=TIMEOUT_APPLY)
    if proc.returncode != 0:
        logger.warning(
            "%s failed during revert for %s (rc=%d): %s",
            " ".join(cmd),
            ws.path,
            proc.returncode,
            (proc.stderr or proc.stdout).strip(),
        )
        return False
    return True


def note_foreign_changes(error: str | None, foreign: list[str]) -> str:
    note = f"left in place, changed by another writer: {', '.join(foreign)}"
    return f"{error}; {note}" if error else note


def note_retry_skipped(error: str | None) -> str:
    note = "not retried: the checkout is dirty"
    return f"{error}; {note}" if error else note


class RevertOutcome(NamedTuple):
    ok: bool
    # Paths still differing from the pre-apply tree: another writer's edits,
    # which rollback never touches.
    foreign: list[str]


def revert_workspace_after_verify_fail(
    ws: Workspace,
    edits: dict[str, OwnedEdit],
    before_tree: WorktreeState | None,
) -> RevertOutcome:
    """Undo what *ws*'s apply wrote, then reinstall from the restored lockfile.

    Only the paths in *edits* are touched. Whatever else differs from
    *before_tree* afterwards belongs to a concurrent writer and is reported.
    """
    if before_tree is None:
        logger.warning("no pre-apply worktree state for %s; git revert skipped", ws.git_repo)
        return RevertOutcome(False, [])
    git_ok = rollback_owned_edits(ws.git_repo, edits)
    foreign = tree_diff(ws.git_repo, before_tree, ignore_new_untracked=True)
    reinstalled = reinstall_from_lockfile(ws)
    return RevertOutcome(git_ok and reinstalled and foreign == [], foreign or [])
