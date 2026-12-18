"""GitHub Actions workflow pin audit and apply."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from repo_ops_core import owned
from repo_ops_core.config import ConfigError
from repo_ops_core.exclude import workspace_matches_exclude
from repo_ops_core.filesystem import (
    cache_dir,
    is_under_root,
    read_json_file,
    state_dir,
    write_json_atomic,
)
from repo_ops_core.gh import run_gh, run_gh_checked
from repo_ops_core.git import github_owner_repo, github_remote, run_git
from repo_ops_core.holds import HoldRule, clamp_failed, resolve_package_hold, target_within_hold
from repo_ops_core.process import once_cached, run
from repo_ops_core.version_utils import is_prerelease, semver_tuple, version_satisfies_ceiling
from repo_ops_core.walk import (
    git_ignored_dirs,
    iter_scanned_dirs,
    reset_git_ignored_dirs_cache,
)
from repo_ops_models import ActionBump
from repo_ops_upgrade import tool_pins
from repo_ops_upgrade.tags import padded_semver as _tag_version
from repo_ops_upgrade.tags import sha_matches, sha_tags_for
from repo_ops_upgrade.workflow_uses import (
    PinReplacement,
    WorkflowParseError,
    is_sha_pin,
    parse_workflow_uses,
    update_workflow_pins,
)

logger = logging.getLogger(__name__)

_TAG_CACHE: dict[str, dict | None] = {}
# Repos whose lookup errored (rate limit, auth, network) rather than answered
# "no tags"; never persisted, and surfaced in the run summary.
_FAILED_LOOKUPS: set[str] = set()
# Action tags move on release cadence, not on sweep cadence, so a few hours of
# reuse costs at most one sweep's delay on a bump and saves a `gh api` round
# trip per action on every run.
_TAG_CACHE_MAX_AGE_S = 6 * 60 * 60
# Entries past the cap are dropped oldest first, like the actionlint cache.
_TAG_CACHE_MAX_ENTRIES = 1024
_GITHUB_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")


def _tag_cache_path() -> Path:
    """Return ``$XDG_CACHE_HOME/repo-ops/action-tags.json``."""
    return cache_dir() / "action-tags.json"


def _tag_from_disk(raw: dict) -> dict | None:
    """Rebuild the in-memory shape (sets) from the JSON-safe stored shape."""
    if raw.get("miss"):
        return None
    return {
        "bare_majors": set(raw.get("bare_majors") or []),
        "max_major": raw.get("max_major"),
        "all_tags": set(raw.get("all_tags") or []),
        "sha_to_tags": raw.get("sha_to_tags") or {},
        "truncated": bool(raw.get("truncated")),
    }


def _tag_to_disk(info: dict | None) -> dict:
    if info is None:
        return {"miss": True, "ts": time.time()}
    return {
        "bare_majors": sorted(info["bare_majors"]),
        "max_major": info["max_major"],
        "all_tags": sorted(info["all_tags"]),
        "sha_to_tags": info["sha_to_tags"],
        "truncated": info.get("truncated", False),
        "ts": time.time(),
    }


def reset_failed_lookups() -> None:
    _FAILED_LOOKUPS.clear()


def failed_lookup_count() -> int:
    return len(_FAILED_LOOKUPS)


def load_tag_cache_into(store: dict[str, dict | None]) -> None:
    """Seed *store* from disk, dropping entries older than the max age."""
    path = _tag_cache_path()
    data = read_json_file(path)
    if data is None:
        return
    now = time.time()
    for repo, raw in data.items():
        if isinstance(raw, dict) and now - raw.get("ts", 0) <= _TAG_CACHE_MAX_AGE_S:
            store[repo] = _tag_from_disk(raw)


def save_tag_cache_from(store: dict[str, dict | None]) -> None:
    """Persist *store*, merged over unexpired entries already on disk."""
    if not store:
        return
    path = _tag_cache_path()
    merged: dict[str, dict] = {}
    existing = read_json_file(path) or {}
    now = time.time()
    merged = {
        k: v
        for k, v in existing.items()
        if isinstance(v, dict) and now - v.get("ts", 0) <= _TAG_CACHE_MAX_AGE_S
    }
    for repo, info in store.items():
        if repo in _FAILED_LOOKUPS:
            continue
        fresh = _tag_to_disk(info)
        # An entry read back unchanged keeps its fetch time; restamping it on
        # every save would let a stale tag list outlive the max age forever.
        old = merged.get(repo)
        if old is not None and {**old, "ts": 0} == {**fresh, "ts": 0}:
            continue
        merged[repo] = fresh
    if len(merged) > _TAG_CACHE_MAX_ENTRIES:
        newest = sorted(merged, key=lambda k: merged[k].get("ts", 0), reverse=True)
        merged = {k: merged[k] for k in newest[:_TAG_CACHE_MAX_ENTRIES]}
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(path, merged)


# A new Rethunk-Tech/gh-actions tag has shipped broken defaults (v1.30's
# Windows compile). Until some repo's default-branch CI is green on that
# tag, only one fleet repo per sweep may move to it.
_GH_ACTIONS_REPO = "Rethunk-Tech/gh-actions"


def _state_dir() -> Path:
    # gate's rule (internal/result StateDir): GATE_STATE_DIR when absolute, then XDG_STATE_HOME.
    gate_state = os.environ.get("GATE_STATE_DIR", "")
    return Path(gate_state) / "repo-ops" if os.path.isabs(gate_state) else state_dir()


def _proven_tags_path() -> Path:
    return _state_dir() / "gh-actions-proven.json"


def _new_canary_sweep() -> dict[str, Any]:
    return {"canary_slug": None, "ci_checks": 0, "proven": None, "checked": set()}


_NO_CANARY = ""
_CANARY_SWEEP: dict[str, Any] = _new_canary_sweep()
_CANARY_LOCK = threading.Lock()


def _reset_canary_sweep() -> None:
    with _CANARY_LOCK:
        _CANARY_SWEEP.clear()
        _CANARY_SWEEP.update(_new_canary_sweep())


def _is_gh_actions(action: str) -> bool:
    return "/".join(action.split("/")[:2]) == _GH_ACTIONS_REPO


def _repo_slug(repo: Path) -> str:
    url = github_remote(repo)
    owner_repo = github_owner_repo(url) if url else None
    return owner_repo or repo.name


def _default_branch(repo: Path) -> str:
    try:
        proc = run_git(repo, "rev-parse", "--abbrev-ref", "origin/HEAD", timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return "main"
    if proc.returncode != 0 or not proc.stdout.strip():
        return "main"
    return proc.stdout.strip().rsplit("/", 1)[-1]


def _proven_tags() -> set[str]:
    cached = _CANARY_SWEEP.get("proven")
    if cached is not None:
        return cached
    proven = _read_proven_file()
    _CANARY_SWEEP["proven"] = proven
    return proven


def _read_proven_file() -> set[str]:
    data = read_json_file(_proven_tags_path()) or {}
    return set(data.get("proven") or [])


def _save_proven_tags(proven: set[str]) -> None:
    # Another process may have proved tags since this one cached its view.
    proven = proven | _read_proven_file()
    _CANARY_SWEEP["proven"] = proven
    path = _proven_tags_path()
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(path, {"proven": sorted(proven)})


_GH_PIN_TAG_RE = re.compile(r"(?:@|#\s*)(v\d+\.\d+(?:\.\d+)?)\b")


def _gh_pinned_tags(lines: Iterable[str]) -> set[str]:
    return {
        m.group(1)
        for line in lines
        if _GH_ACTIONS_REPO in line
        for m in _GH_PIN_TAG_RE.finditer(line)
    }


def _commit_gh_actions_tags(repo: Path, shas: list[str]) -> set[str]:
    if not shas:
        return set()
    try:
        proc = run_git(repo, "grep", "-F", _GH_ACTIONS_REPO, *shas, "--", ".github", timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return set()
    if proc.returncode != 0:
        return set()
    return _gh_pinned_tags(proc.stdout.splitlines())


# Default-branch runs listed to find a green commit; CodeQL and Scorecard runs
# share the page, so it is sized well past a push burst.
_CI_RUN_PAGE = "100"

_SECURITY_WORKFLOWS = frozenset({"codeql", "scorecard", "scorecard supply-chain security"})


def _ci_green_gh_actions_tags(repo: Path) -> set[str]:
    """Every gh-actions tag pinned by a default-branch commit whose CI went green."""
    if not shutil.which("gh"):
        return set()
    slug = _repo_slug(repo)
    if "/" not in slug:
        return set()
    proc = run_gh(
        [
            "run",
            "list",
            "-R",
            slug,
            "-b",
            _default_branch(repo),
            "-L",
            _CI_RUN_PAGE,
            "--json",
            "conclusion,headSha,workflowName",
        ],
        timeout=30,
    )
    if proc is None:
        return set()
    if proc.returncode != 0 or not proc.stdout.strip():
        return set()
    try:
        runs = json.loads(proc.stdout)
    except ValueError:
        return set()
    if not isinstance(runs, list):
        return set()
    # A SHA is green only when a non-security workflow succeeded on it and no
    # run on it failed or was cancelled: CodeQL and Scorecard pass on red CI.
    ok: set[str] = set()
    bad: set[str] = set()
    for item in runs:
        if not isinstance(item, dict) or not isinstance(item.get("headSha"), str):
            continue
        sha = item["headSha"]
        conclusion = item.get("conclusion")
        if conclusion in ("failure", "cancelled", "timed_out"):
            bad.add(sha)
        elif conclusion == "success" and str(item.get("workflowName", "")).lower() not in (
            _SECURITY_WORKFLOWS
        ):
            ok.add(sha)
    green = sorted(ok - bad)
    return _commit_gh_actions_tags(repo, green) if green else set()


def _note_gh_actions_user(repo: Path) -> None:
    with _CANARY_LOCK:
        if _CANARY_SWEEP.get("canary_slug") is None:
            _CANARY_SWEEP["canary_slug"] = _repo_slug(repo)


_CI_CHECKS_PER_SWEEP = 3


def _maybe_prove_gh_actions_tag(repo: Path, tag: str) -> None:
    """Record every tag the repo's green default-branch commits pin, not only *tag*."""
    if not _EXACT_TAG_RE.fullmatch(tag):
        return
    with _CANARY_LOCK:
        proven = _proven_tags()
        if (
            tag in proven
            or repo in _CANARY_SWEEP["checked"]
            or _CANARY_SWEEP["ci_checks"] >= _CI_CHECKS_PER_SWEEP
        ):
            return
        _CANARY_SWEEP["checked"].add(repo)
        # Bounded gh run lists per sweep: a miss still consumes a slot so a red
        # canary cannot fan out into per-repo polling.
        _CANARY_SWEEP["ci_checks"] += 1
    green = _ci_green_gh_actions_tags(repo)
    if green:
        with _CANARY_LOCK:
            _save_proven_tags(_proven_tags() | green)


def _tree_gh_actions_tags(
    repo: Path, files: tuple[list[Path], list[Path]] | None = None
) -> set[str]:
    workflows, action_files = files or (discover_workflow_files(repo), discover_action_files(repo))
    tags: set[str] = set()
    for wf in workflows + action_files:
        try:
            text = wf.read_text(encoding="utf-8")
        except OSError:
            continue
        tags |= _gh_pinned_tags(text.splitlines())
    return tags


def _pinned_unproven_tags(
    repos: list[Path], files: dict[Path, tuple[list[Path], list[Path]]] | None = None
) -> dict[Path, str]:
    proven = _proven_tags()
    floor = max((_tag_version(t) for t in proven), default=())
    pinned: dict[Path, str] = {}
    for repo in repos:
        fresh = [
            t
            for t in _tree_gh_actions_tags(repo, (files or {}).get(repo))
            if t not in proven and _tag_version(t) > floor
        ]
        if fresh:
            pinned[repo] = max(fresh, key=_tag_version)
    return pinned


def _designate_canary(
    repos: list[Path], *, fleet: bool, pinned: dict[Path, str] | None = None
) -> None:
    """The canary pins the highest unproven tag; else the first repo of a fleet sweep.

    A single-clone run that is neither holds: it must not canary an unproven tag.
    *pinned* is :func:`_pinned_unproven_tags` of *repos* when the caller already has it.
    """
    if not repos:
        return
    if pinned is None:
        pinned = _pinned_unproven_tags(repos)
    if pinned:
        pick = max(pinned, key=lambda r: _tag_version(pinned[r]))
    elif fleet and repos:
        pick = repos[0]
    else:
        pick = None
    with _CANARY_LOCK:
        _CANARY_SWEEP["canary_slug"] = _repo_slug(pick) if pick else _NO_CANARY


def _prove_latest_gh_actions_tag(repos: list[Path], pinned: dict[Path, str] | None = None) -> None:
    """Prove tags from the repos pinning the highest unproven gh-actions tags."""
    if pinned is None:
        pinned = _pinned_unproven_tags(repos)
    for repo in sorted(pinned, key=lambda r: _tag_version(pinned[r]), reverse=True):
        _maybe_prove_gh_actions_tag(repo, pinned[repo])


def _ref_names_tag(pin: str, comment: str | None, tag: str) -> bool:
    return pin == tag or comment == tag


def _act_stamped_head() -> str | None:
    """The gh-actions commit nomad-hud's act-callers run stamped, when it is a full sha."""
    try:
        stamp = (Path.home() / ".cache" / "nomad-hud" / "act-stamp").read_text().strip()
    except OSError:
        return None
    return stamp.lower() if re.fullmatch(r"[0-9a-fA-F]{40}", stamp) else None


def _is_ahead_of(base: str, head: str) -> bool:
    """True when gh-actions *head* is a descendant of *base* (GitHub compare says ``ahead``)."""
    proc = run_gh(
        ["api", f"repos/{_GH_ACTIONS_REPO}/compare/{base}...{head}", "--jq", ".status"], timeout=60
    )
    return proc is not None and proc.returncode == 0 and proc.stdout.strip() == "ahead"


def _prefer_proven_gh_actions(
    repo: Path, action: str, info: dict, digest: tuple[str, str] | None
) -> tuple[str, str] | None:
    """A non-canary repo moves to the highest proven tag of the major while the newest is unproven."""
    if digest is None or not _is_gh_actions(action) or digest[1] in _proven_tags():
        return digest
    _note_gh_actions_user(repo)
    if _repo_slug(repo) == _CANARY_SWEEP["canary_slug"]:
        return digest
    stamped = _act_stamped_head()
    if stamped and stamped not in info.get("sha_to_tags", {}) and _is_ahead_of(digest[0], stamped):
        # The guard refuses a pin the stamp does not cover; an untagged stamped HEAD is the one it accepts.
        return (stamped, stamped)
    major = _exact_tag_major(digest[1])
    best: tuple[tuple[int, ...], str, str] | None = None
    for sha, tags in info.get("sha_to_tags", {}).items():
        for t in tags:
            if t in _proven_tags() and _exact_tag_major(t) == major and not is_prerelease(t):
                cand = (_tag_version(t), sha, t)
                if best is None or cand[0] > best[0]:
                    best = cand
    return (best[1], best[2]) if best else digest


def _gh_actions_hold(
    repo: Path,
    action: str,
    tag: str,
    *,
    pin: str,
    comment: str | None = None,
) -> str | None:
    """Why *action* may not move to *tag* this sweep, or None when it may."""
    if not _is_gh_actions(action) or not _EXACT_TAG_RE.fullmatch(tag):
        return None
    if _ref_names_tag(pin, comment, tag):
        _maybe_prove_gh_actions_tag(repo, tag)
        return None
    if tag in _proven_tags():
        return None
    _note_gh_actions_user(repo)
    canary = _CANARY_SWEEP.get("canary_slug")
    if _repo_slug(repo) == canary:
        return None
    return f"{tag} held for canary ({canary or 'none this run'}); report only"


_MAJOR_TAG_RE = re.compile(r"^v(\d+)(?:\.|$)")
# A release tag names at least major.minor (Rethunk-Tech/gh-actions ships v1.10, not v1.10.0).
# A bare vN floats between releases, so it never counts as one.
_EXACT_TAG_RE = re.compile(r"v(\d+)\.\d+(?:[.+-].*)?")

# ---------------------------------------------------------------------------
# actionlint severity classification
# ---------------------------------------------------------------------------

# Matches the shellcheck severity token inside an actionlint finding line,
# e.g. "SC2034:warning:" or "SC1009:error:".
_SC_SEVERITY_RE = re.compile(r"\bSC\d+:(error|warning|info|style):")

# Matches the leading "file:line:col: " header that every actionlint diagnostic
# line begins with, e.g. ".github/workflows/ci.yml:26:7: ".
_FINDING_HEADER_RE = re.compile(r"^.+?:\d+:\d+: ")


_ACTION_TOO_OLD_RE = re.compile(r'the runner of "[^"]+" action is too old')


def _classify_actionlint_severity(output: str) -> str:
    """Classify a non-zero actionlint result as 'error' or 'warning'.

    Returns 'warning' (non-fatal) ONLY when every recognizable diagnostic is a
    shellcheck finding of warning/info/style severity.  Native actionlint
    findings (bar "action too old", which a pin bump resolves), shellcheck :error: findings, and unrecognized output stay 'error'
    (fatal).
    """
    text = (output or "").strip()
    if not text:
        return "error"
    finding_lines = [ln for ln in text.splitlines() if _FINDING_HEADER_RE.match(ln)]
    if not finding_lines:
        return "error"  # unrecognized (e.g. "actionlint timed out") → fatal
    for ln in finding_lines:
        if _ACTION_TOO_OLD_RE.search(ln):
            continue  # the pin bump this run makes is the fix for it
        if "shellcheck reported issue" not in ln:
            return "error"  # native actionlint finding → fatal
        m = _SC_SEVERITY_RE.search(ln)
        if not m or m.group(1) == "error":
            return "error"  # shellcheck error or unparseable severity → fatal
    return "warning"


# ---------------------------------------------------------------------------
# Actionlint result cache
# ---------------------------------------------------------------------------

# Maximum age (seconds) for a cache entry before it is pruned on write.
_LINT_CACHE_MAX_AGE_S: int = 90 * 24 * 3600  # 90 days

# Maximum number of entries kept in the cache file (simple LRU-by-touch).
_LINT_CACHE_MAX_ENTRIES: int = 4096
_GATE_POLICY_CACHE: dict[Path, dict[str, list[dict[str, Any]]]] = {}


def _actionlint_cache_path() -> Path:
    """Return ``$XDG_CACHE_HOME/repo-ops/actionlint-cache.json``."""
    return cache_dir() / "actionlint-cache.json"


def _load_lint_cache(path: Path) -> dict[str, dict]:
    """Load the actionlint cache JSON.  Returns ``{}`` on any error."""
    return read_json_file(path) or {}


def _save_lint_cache(path: Path, cache: dict[str, dict]) -> None:
    """Atomically write *cache* to *path*, pruning old entries first."""
    now = time.time()
    # Drop entries older than the max age.
    pruned = {
        k: v
        for k, v in cache.items()
        if isinstance(v, dict) and now - v.get("ts", 0) <= _LINT_CACHE_MAX_AGE_S
    }
    # Cap total entries (drop oldest by timestamp).
    if len(pruned) > _LINT_CACHE_MAX_ENTRIES:
        sorted_keys = sorted(pruned, key=lambda k: pruned[k].get("ts", 0), reverse=True)
        pruned = {k: pruned[k] for k in sorted_keys[:_LINT_CACHE_MAX_ENTRIES]}
    try:
        write_json_atomic(path, pruned)
    except (OSError, TypeError) as exc:
        # Non-fatal: the cache is a speed-up, so a failed write only costs a
        # re-lint next run.
        logger.debug("actionlint cache write failed for %s: %s", path, exc)


def _lint_cache_key(wf_bytes: bytes, version: str, config_bytes: bytes = b"") -> str:
    """Return a cache key: sha256 of workflow bytes, version and the repo's actionlint config."""
    h = hashlib.sha256()
    h.update(wf_bytes)
    h.update(b"\x00")
    h.update(version.encode())
    h.update(b"\x00")
    h.update(config_bytes)
    return h.hexdigest()


def _actionlint_config_bytes(repo: Path) -> bytes:
    """Bytes of the repo's ``.github/actionlint.y[a]ml``, which actionlint reads on its own."""
    for name in ("actionlint.yaml", "actionlint.yml"):
        try:
            return (repo / ".github" / name).read_bytes()
        except OSError:
            continue
    return b""


@once_cached
def _get_actionlint_version() -> str:
    """Return the ``actionlint --version`` string, cached in-process."""
    try:
        proc = run(["actionlint", "--version"], Path.cwd(), timeout=10)
        return (proc.stdout.strip() or proc.stderr.strip() or "unknown").splitlines()[0]
    except (OSError, subprocess.TimeoutExpired, IndexError):
        return "unknown"


def _gate_policy_findings(repo: Path) -> dict[str, list[dict[str, Any]]]:
    """``gate actions-allowed --json`` findings for *repo*, grouped by workflow file.

    gate judges every ``uses:`` against the repository's own allowed-actions
    settings. An absent gate, an unreadable answer or no GitHub origin yields
    no rows: policy is report-only.
    """
    repo = repo.resolve()
    if repo in _GATE_POLICY_CACHE:
        return _GATE_POLICY_CACHE[repo]
    if not shutil.which("gate"):
        _GATE_POLICY_CACHE[repo] = {}
        return _GATE_POLICY_CACHE[repo]
    try:
        proc = run(["gate", "actions-allowed", "--json"], repo, timeout=60)
        rows = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        _GATE_POLICY_CACHE[repo] = {}
        return _GATE_POLICY_CACHE[repo]
    by_file: dict[str, list[dict[str, Any]]] = {}
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("file"), str):
                by_file.setdefault(row["file"], []).append(row)
    _GATE_POLICY_CACHE[repo] = by_file
    return by_file


def reset_run_caches() -> None:
    _GATE_POLICY_CACHE.clear()
    reset_git_ignored_dirs_cache()


def discover_workflow_files(repo: Path) -> list[Path]:
    wf_dir = repo / ".github" / "workflows"
    if not wf_dir.is_dir():
        return []
    return sorted(
        p
        for p in wf_dir.iterdir()
        if p.suffix in (".yml", ".yaml") and p.is_file() and is_under_root(repo, p)
    )


def discover_action_files(repo: Path) -> list[Path]:
    """Return every composite-action manifest under *repo*.

    A composite action's ``action.yml``/``action.yaml`` can live anywhere in
    the tree (a package's own root, ``.github/actions/*/``, …), unlike
    workflows which only live in ``.github/workflows/``, so this walks the
    whole repo rather than a fixed directory.

    The walk prunes :data:`SKIP_DIRS`, the directories the repo ignores and any
    nested checkout (a submodule or a scratch clone): another repo's
    ``action.yml``, an installed dependency's or a ``vendor/`` tree's, is not
    ours to rewrite.
    """
    found: list[Path] = []
    for directory, filenames in iter_scanned_dirs(
        repo, prune=git_ignored_dirs(repo), prune_nested_repos=True
    ):
        for name in ("action.yml", "action.yaml"):
            if name in filenames:
                found.append(directory / name)
    return [p for p in sorted(found) if p.is_file() and is_under_root(repo, p)]


def _filter_excluded(paths: list[Path], repo: Path, patterns: list[str] | None) -> list[Path]:
    """Drop paths whose repo-relative directory matches an exclude glob."""
    if not patterns:
        return paths
    return [p for p in paths if not workspace_matches_exclude(repo, p.parent, patterns)]


# The newest tags answer everything a bump needs: the highest major, which
# majors have a bare vN, and the tag list. sha_to_tags only resolves a SHA pin
# whose `# vN` comment is missing, and a pin without one cannot be bumped
# safely anyway, so a page of recent tags is the whole job -- walking all 906
# tags of an action to learn its latest major was the cost with nothing behind it.
_GRAPHQL_TAG_PAGE = 100
# Aliases per request: above the 52 unique action repos measured across the
# fleet, so the whole fleet fits in one round trip.
_GRAPHQL_BATCH = 64


def _tag_info_from_pairs(pairs: list[tuple[str, str]], *, truncated: bool = False) -> dict:
    """Build the action_tag_info shape from ``(tag name, commit sha)`` pairs."""
    bare_majors: set[int] = set()
    all_majors: set[int] = set()
    all_tags: set[str] = set()
    sha_to_tags: dict[str, list[str]] = {}
    for name, sha in pairs:
        sha_to_tags.setdefault(sha.lower(), []).append(name)
        if re.fullmatch(r"v\d+", name):
            with contextlib.suppress(ValueError):
                bare_majors.add(int(name[1:]))
        m = _MAJOR_TAG_RE.match(name)
        if m:
            all_tags.add(name)
            with contextlib.suppress(ValueError):
                all_majors.add(int(m.group(1)))
    return {
        "bare_majors": bare_majors,
        "max_major": max(all_majors) if all_majors else None,
        "all_tags": all_tags,
        "sha_to_tags": sha_to_tags,
        # Older majors may sit past the page, so a "no bare vN" answer for a
        # major below the newest one is unknown rather than no.
        "truncated": truncated,
    }


def _tag_nodes_to_info(nodes: list[dict], *, truncated: bool = False) -> dict:
    """Build the action_tag_info shape from GraphQL ref nodes."""
    pairs: list[tuple[str, str]] = []
    for node in nodes:
        name = (node or {}).get("name")
        target = (node or {}).get("target") or {}
        # An annotated tag's own oid is the tag object; the commit is one hop in,
        # and that is what the REST tags endpoint reports as commit.sha.
        inner = target.get("target") or {}
        sha = inner.get("oid") or target.get("oid")
        if name and sha:
            pairs.append((name, sha))
    return _tag_info_from_pairs(pairs, truncated=truncated)


# A leading ./ marks a composite action inside the repo, which has no GitHub
# repository to look up; matching it sent owner "." into the batch.
_SKIM_USES = re.compile(
    r"^\s*-?\s*uses\s*:\s*['\"]?"
    r"([A-Za-z0-9_][A-Za-z0-9_.-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*)",
    re.MULTILINE,
)


def skim_workflow_uses(path: Path, *, text: str | None = None) -> list[str]:
    """Owner/repo for every ``uses:`` in *path*, by regex rather than YAML parse.

    Only feeds the batched tag prefetch, so a miss costs a REST call and a
    false hit costs one wasted alias; neither needs the real parser's care.
    """
    if text is None:
        text = path.read_text(encoding="utf-8", errors="replace")
    return _SKIM_USES.findall(text)


def prefetch_tag_info(action_names: list[str], store: dict[str, dict | None]) -> None:
    """Fill *store* for many actions in one GraphQL round trip each batch.

    One REST call per action costs a round trip apiece; aliasing them into a
    single query collapses the fleet into one. Anything this cannot answer
    (over a page of tags, an unresolvable repo, any error at all) is simply
    left out, and the per-action REST path fills it in as before.
    """
    if not shutil.which("gh"):
        return
    repos = sorted(
        {"/".join(a.split("/")[:2]) for a in action_names if a.count("/") >= 1} - set(store)
    )
    for start in range(0, len(repos), _GRAPHQL_BATCH):
        chunk = repos[start : start + _GRAPHQL_BATCH]
        parts = []
        for idx, repo in enumerate(chunk):
            owner, _, name = repo.partition("/")
            if not owner or not name:
                continue
            parts.append(
                f'a{idx}: repository(owner: "{owner}", name: "{name}") {{ '
                f'refs(refPrefix: "refs/tags/", first: {_GRAPHQL_TAG_PAGE}, '
                "orderBy: {field: TAG_COMMIT_DATE, direction: DESC}) "
                "{ totalCount nodes { name target { oid ... on Tag { target { oid } } } } } }"
            )
        if not parts:
            continue
        proc = run_gh(
            ["api", "graphql", "-F", "query=@-"],
            timeout=60,
            stdin="query {" + " ".join(parts) + "}",
        )
        if proc is None:
            continue
        try:
            # A single unresolvable alias fails the whole request, and the
            # resolved ones still come back in `data` beside the errors.
            data = (json.loads(proc.stdout) or {}).get("data") or {}
        except ValueError:
            continue
        for idx, repo in enumerate(chunk):
            node = data.get(f"a{idx}")
            refs = (node or {}).get("refs") or {}
            nodes = refs.get("nodes") or []
            if not node or not nodes:
                continue
            store[repo] = _tag_nodes_to_info(
                nodes, truncated=refs.get("totalCount", 0) > _GRAPHQL_TAG_PAGE
            )


def action_tag_info(action: str, *, cache: dict[str, dict | None] | None = None) -> dict | None:
    """Return tag info dict for a GitHub Action via ``gh api repos/<action>/tags``.

    Returns a dict with:
      - ``bare_majors``: set of integer majors that have a bare ``vN`` tag.
      - ``max_major``: maximum integer major across all version tags, or None.
      - ``all_tags``: set of every version tag name seen (``vN``, ``vN.M.P`` …).
      - ``sha_to_tags``: mapping of commit SHA → list of tag names.

    Returns None when ``gh`` is absent or the API call fails (caller should skip
    the pin — mirrors old graceful degradation).
    """
    if not shutil.which("gh"):
        return None
    store = _TAG_CACHE if cache is None else cache
    # Sub-path actions (owner/repo/setup-go) are tagged on owner/repo; the full path 404s.
    repo = "/".join(action.split("/")[:2])
    if repo in store:
        return store[repo]
    proc, reason = run_gh_checked(
        [
            "api",
            f"repos/{repo}/tags",
            "--paginate",
            "--jq",
            r'.[] | "\(.name) \(.commit.sha)"',
        ],
        timeout=60,
    )
    if proc is None:
        print(f"WARN: {reason} for {action}", file=sys.stderr)
        _FAILED_LOOKUPS.add(repo)
        return None
    elif proc.returncode != 0 and "not found" not in proc.stderr.lower():
        _FAILED_LOOKUPS.add(repo)
        return None
    elif proc.returncode == 0 and proc.stdout.strip():
        pairs: list[tuple[str, str]] = []
        for raw_line in proc.stdout.splitlines():
            parts = raw_line.split()
            if len(parts) == 2:
                pairs.append((parts[0], parts[1]))
        result = _tag_info_from_pairs(pairs)
        store[repo] = result
        return result
    store[repo] = None
    return None


def _resolve_sha_major(sha: str, *, comment_hint: str | None, info: dict | None) -> int | None:
    """Resolve the floating major (integer N) a SHA pin belongs to.

    Prefers the ``# vN`` comment hint, else looks the SHA up in the tags API (full SHA or unique short-prefix). Returns
    ``None`` when the major cannot be determined.
    """
    if comment_hint:
        m = re.match(r"^v(\d+)", comment_hint)
        if m:
            return int(m.group(1))
    if info is None:
        return None
    found = sha_tags_for(sha, info.get("sha_to_tags", {}))
    tags_for_sha = found[1] if found else []
    best_tuple: tuple[int, ...] = ()
    best_major: int | None = None
    for t in tags_for_sha:
        m2 = _MAJOR_TAG_RE.match(t)
        if not m2:
            continue
        tup = semver_tuple(t)
        if tup > best_tuple:
            best_tuple = tup
            best_major = int(m2.group(1))
    return best_major


def _exact_tag_major(tag: str) -> int | None:
    m = _EXACT_TAG_RE.fullmatch(tag)
    return int(m.group(1)) if m else None


def _highest_exact_digest_in_major(info: dict, major: int) -> tuple[str, str] | None:
    """Return ``(commit_sha, tag)`` for the highest exact release tag within ``major``, prereleases excluded.

    Used by SHA-pin digest refresh: keeps an action digest-pinned but
    advances the SHA to the newest release within its current major, matching how
    Dependabot security-pins by commit. ``None`` when no exact tag exists in major.
    """
    best_tag: str | None = None
    best_sha: str | None = None
    best_tup: tuple[int, ...] = ()
    for sha, tags in info.get("sha_to_tags", {}).items():
        for t in tags:
            # A prerelease is not a release to pin, even when it is the newest tag.
            if _exact_tag_major(t) != major or is_prerelease(t):
                continue
            tup = _tag_version(t)
            if tup > best_tup:
                best_tup = tup
                best_tag = t
                best_sha = sha
    if best_sha and best_tag:
        return best_sha, best_tag
    return None


def _pin_target_major(repo: Path, action: str, info: dict, current_major: int) -> int:
    """The newest major with a real release the action's hold allows, else *current_major*.

    A newer major whose newest release is over the hold ceiling must not stop the
    pin from advancing within the highest major the hold does allow.
    """
    latest = info.get("max_major")
    if (
        latest is None
        or latest <= current_major
        or _highest_exact_digest_in_major(info, latest) is None
    ):
        return current_major
    for major in range(latest, current_major, -1):
        digest = _highest_exact_digest_in_major(info, major)
        if digest is not None and _target_within_hold(repo, action, digest[1]):
            return major
    return current_major


def _pin_version(pin: str, comment: str | None, info: dict) -> tuple[int, ...] | None:
    """The release a SHA pin already carries: its dotted ``# vN.M`` comment, else the exact tags on its commit."""
    if comment and _EXACT_TAG_RE.fullmatch(comment):
        return _tag_version(comment)
    found = sha_tags_for(pin, info.get("sha_to_tags", {}))
    tags = [t for t in (found[1] if found else []) if _exact_tag_major(t) is not None]
    return max((_tag_version(t) for t in tags), default=None)


def _comment_rewrite_for(comment: str | None, tag: str) -> tuple[str, str] | None:
    """Return the ``(old, new)`` version-hint rewrite so the comment names *tag*.

    A bare ``vN`` hint stays bare; a dotted hint becomes the full tag.
    """
    m = _MAJOR_TAG_RE.match(tag)
    if not comment or m is None:
        return None
    new = tag if "." in comment else f"v{m.group(1)}"
    return None if new == comment else (comment, new)


def _resolve_latest_target(info: dict) -> str | None:
    """Resolve the rewrite target for a cross-major bump.

    The floating ``v{max_major}`` is targeted only when a bare ``v{max_major}``
    tag exists upstream. Returns ``None`` when no major can be safely targeted
    (caller keeps report-only).
    """
    max_major = info.get("max_major")
    if max_major is None:
        return None
    if max_major in info.get("bare_majors", set()):
        return f"v{max_major}"
    return None


# ---------------------------------------------------------------------------
# Package version-ceiling ("hold") rules
# ---------------------------------------------------------------------------


def _resolve_actions_hold(repo: Path, package: str) -> HoldRule | None:
    """Return the active Actions hold for *package*, if any.

    Actions pins are resolved at the repo root, not per-directory workspace,
    so ``path`` and ``git_repo`` are the same resolved repo root.
    """
    repo_root = repo.resolve()
    ws = SimpleNamespace(path=repo_root, git_repo=repo_root, ecosystem="actions", manager="actions")
    return resolve_package_hold(ws, package)


def _target_within_hold(repo: Path, package: str, target_version: str) -> bool:
    """Return whether a resolved action tag is allowed by its active hold."""
    return target_within_hold(target_version, _resolve_actions_hold(repo, package))


def _action_tag_version(tag: str) -> tuple[int, ...] | None:
    if not _MAJOR_TAG_RE.match(tag):
        return None
    try:
        return _tag_version(tag)
    except Exception:
        return None


def _resolve_hold_action_tag_target(current_ref: str, tags: set[str], rule: HoldRule) -> str | None:
    """Return the highest action tag at or below *rule* when held back."""
    current_version = _action_tag_version(current_ref)
    if current_version is None or version_satisfies_ceiling(current_ref, rule.max_version):
        return None

    candidates: list[tuple[tuple[int, ...], str]] = []
    for tag in tags:
        tag_version = _action_tag_version(tag)
        # A prerelease is a target only for a pin already on one.
        if tag_version is None or (is_prerelease(tag) and not is_prerelease(current_ref)):
            continue
        if version_satisfies_ceiling(tag, rule.max_version):
            candidates.append((tag_version, tag))
    if not candidates:
        return None
    target_version, target_tag = max(candidates, key=lambda item: (item[0], item[1]))
    if target_version >= current_version:
        return None
    return target_tag


def _matching_action_sha_tags(
    current_sha: str, info: dict
) -> list[tuple[tuple[int, ...], str, str]]:
    """Return exact release tags attached to *current_sha* (a floating ``vN`` names no release)."""
    found = sha_tags_for(current_sha, info.get("sha_to_tags", {}))
    if found is None:
        return []
    sha, tags = found
    return [(_tag_version(tag), tag, sha) for tag in tags if _exact_tag_major(tag) is not None]


def _resolve_hold_action_sha_target(
    current_sha: str, info: dict, rule: HoldRule
) -> tuple[str, str, str] | None:
    """Return ``(target_sha, current_tag, target_tag)`` for a held SHA pin."""
    matching_tags = _matching_action_sha_tags(current_sha, info)
    if not matching_tags:
        return None
    current_version, current_tag, _ = max(matching_tags, key=lambda item: (item[0], item[1]))
    if version_satisfies_ceiling(current_tag, rule.max_version):
        return None

    candidates: list[tuple[tuple[int, ...], str, str]] = []
    for sha, tags in info.get("sha_to_tags", {}).items():
        for tag in tags:
            if _exact_tag_major(tag) is None or (
                is_prerelease(tag) and not is_prerelease(current_tag)
            ):
                continue
            if version_satisfies_ceiling(tag, rule.max_version):
                candidates.append((_tag_version(tag), tag, sha))
    if not candidates:
        return None
    target_version, target_tag, target_sha = max(candidates, key=lambda item: (item[0], item[1]))
    if target_version >= current_version:
        return None
    return target_sha, current_tag, target_tag


def _enforce_version_ceilings(
    repo: Path,
    pins: list[Any],
    *,
    tag_cache: dict[str, dict | None] | None = None,
) -> list[PinReplacement]:
    """Return replacements that clamp held Actions pins."""
    replacements: list[PinReplacement] = []
    for uses in pins:
        action, pin = uses.action, uses.pin
        rule = _resolve_actions_hold(repo, action)
        if rule is None:
            continue

        info = action_tag_info(action, cache=tag_cache)
        if is_sha_pin(pin):
            if info is None:
                raise clamp_failed(
                    action, rule.max_version, "actions", "tag fetch failed while resolving SHA pin"
                )
            resolved = _resolve_hold_action_sha_target(pin, info, rule)
            if resolved is None:
                matching_tags = _matching_action_sha_tags(pin, info)
                if matching_tags:
                    _, current_tag, _ = max(matching_tags, key=lambda item: (item[0], item[1]))
                    if not version_satisfies_ceiling(current_tag, rule.max_version):
                        raise clamp_failed(
                            action,
                            rule.max_version,
                            "actions",
                            "no available tag satisfies ceiling",
                        )
                continue
            target_sha, _, target_tag = resolved
            replacements.append(
                PinReplacement(
                    action=action,
                    pin=pin,
                    latest=target_sha,
                    line=uses.line,
                    comment_rewrite=_comment_rewrite_for(uses.comment, target_tag),
                )
            )
            continue

        current_version = _action_tag_version(pin)
        if current_version is None or version_satisfies_ceiling(pin, rule.max_version):
            continue
        if info is None:
            raise clamp_failed(
                action, rule.max_version, "actions", "tag fetch failed while resolving tag pin"
            )
        target = _resolve_hold_action_tag_target(pin, info.get("all_tags", set()), rule)
        if target is None:
            raise clamp_failed(
                action, rule.max_version, "actions", "no available tag satisfies ceiling"
            )
        replacements.append(
            PinReplacement(
                action=action,
                pin=pin,
                latest=target,
                line=uses.line,
            )
        )
    return replacements


_LOCAL_USES_RE = re.compile(r"""\buses:\s*['"]?(\./[^\s'"#]+)""")


def _local_uses_bytes(wf_bytes: bytes, repo: Path) -> bytes:
    """Bytes of each local action.yml and reusable workflow *wf_bytes* references, which actionlint reads.

    Follows ``uses: ./`` references inside those files too, so a composite that calls another
    local action keys on the inner one.
    """
    out = b""
    seen: set[str] = set()
    pending = [wf_bytes]
    while pending:
        text = pending.pop().decode("utf-8", errors="replace")
        for ref in sorted(set(_LOCAL_USES_RE.findall(text)) - seen):
            seen.add(ref)
            target = (repo / ref).resolve()
            files = (
                [target]
                if target.suffix in (".yml", ".yaml")
                else [target / "action.yml", target / "action.yaml"]
            )
            for f in files:
                if not is_under_root(repo, f):
                    continue
                try:
                    data = f.read_bytes()
                except OSError:
                    continue
                out += ref.encode() + b"\x00" + data + b"\x00"
                pending.append(data)
    return out


def _run_actionlint(
    wf: Path,
    repo: Path,
    *,
    lint_cache: dict[str, dict] | None = None,
) -> tuple[str, str] | None:
    """Return ``(message, severity)`` on a finding, or None when lint passes/unavailable.

    *severity* is ``"error"`` (fatal) or ``"warning"`` (non-fatal shellcheck-only
    finding).  See :func:`_classify_actionlint_severity` for the classification
    logic.

    When *lint_cache* is provided,
    the result is looked up by content-hash before invoking the subprocess and
    stored after a cache miss.  The cache dict is mutated in place; the caller
    is responsible for persisting it to disk at the end of the run.
    """
    if not shutil.which("actionlint"):
        return None

    use_cache = lint_cache is not None

    wf_bytes: bytes | None = None
    cache_key: str | None = None

    if use_cache:
        try:
            wf_bytes = wf.read_bytes()
        except OSError:
            use_cache = False

    if use_cache and wf_bytes is not None:
        version = _get_actionlint_version()
        cache_key = _lint_cache_key(
            wf_bytes, version, _actionlint_config_bytes(repo) + _local_uses_bytes(wf_bytes, repo)
        )
        entry = lint_cache.get(cache_key) if lint_cache is not None else None
        if entry is not None:
            # Severity is derived anew so a classifier change applies to cached messages.
            entry["ts"] = time.time()
            raw = entry.get("result")
            if isinstance(raw, str) and raw:
                return (raw, _classify_actionlint_severity(raw))
            return None

    # Cache miss (or cache disabled) — run the subprocess.
    try:
        proc = run(["actionlint", str(wf)], repo, timeout=60)
    except subprocess.TimeoutExpired:
        return ("actionlint timed out", "error")

    result_msg: str | None
    severity: str | None
    if proc.returncode != 0:
        result_msg = proc.stderr.strip() or proc.stdout.strip() or "actionlint failed"
        severity = _classify_actionlint_severity(result_msg)
    else:
        result_msg = None
        severity = None

    if use_cache and cache_key is not None and lint_cache is not None:
        lint_cache[cache_key] = {
            "result": result_msg,
            "ts": time.time(),
        }

    if result_msg is not None and severity is not None:
        return (result_msg, severity)
    return None


def _run_actionlint_batch(
    workflows: list[Path], repo: Path, lint_cache: dict[str, dict]
) -> dict[Path, tuple[str, str] | None]:
    """Lint uncached workflows in one subprocess and return findings by file."""
    if not workflows or not shutil.which("actionlint"):
        return {}
    version = _get_actionlint_version()
    config = _actionlint_config_bytes(repo)
    results: dict[Path, tuple[str, str] | None] = {}
    keys: dict[Path, str] = {}
    uncached: list[Path] = []
    for wf in workflows:
        try:
            data = wf.read_bytes()
        except OSError:
            continue
        key = _lint_cache_key(data, version, config + _local_uses_bytes(data, repo))
        keys[wf] = key
        entry = lint_cache.get(key)
        if entry is None:
            uncached.append(wf)
            continue
        entry["ts"] = time.time()
        raw = entry.get("result")
        results[wf] = (raw, _classify_actionlint_severity(raw)) if isinstance(raw, str) else None
    if not uncached:
        return results

    try:
        proc = run(
            ["actionlint", *(str(wf.relative_to(repo)) for wf in uncached)],
            repo,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        return {**results, **dict.fromkeys(uncached, ("actionlint timed out", "error"))}

    output = proc.stderr.strip() or proc.stdout.strip()
    by_file: dict[Path, list[str]] = {wf: [] for wf in uncached}
    unassigned: list[str] = []
    for line in output.splitlines():
        target = next(
            (
                wf
                for wf in uncached
                if line.startswith(f"{wf.relative_to(repo)}:") or line.startswith(f"{wf}:")
            ),
            None,
        )
        (by_file[target] if target is not None else unassigned).append(line)

    for wf in uncached:
        lines = [*by_file[wf], *unassigned]
        raw = "\n".join(lines) or ("actionlint failed" if proc.returncode else "")
        result = (raw, _classify_actionlint_severity(raw)) if raw else None
        results[wf] = result
        lint_cache[keys[wf]] = {"result": raw or None, "ts": time.time()}
    return results


def _owned_orgs_or_empty() -> set[str]:
    try:
        return owned.owned_orgs()
    except ConfigError:
        return set()


def scan_actions(
    repo: Path,
    apply: bool,
    *,
    tag_cache: dict[str, dict | None] | None = None,
    exclude_patterns: list[str] | None = None,
    lint_cache: dict[str, dict] | None = None,
    files: tuple[list[Path], list[Path]] | None = None,
) -> tuple[list[ActionBump], int]:
    """Scan GitHub Actions workflow and composite-action files for bump recommendations.

    Parameters
    ----------
    repo:
        Repository root (parent of ``.github/workflows/``).
    apply:
        When True, rewrite workflow/action files for actionable bumps.
    tag_cache:
        Optional shared cache dict mapping action name → tag info (or None on
        failure).  When provided, entries are reused across calls so each
        (action, ref) is resolved at most once per run.  When omitted, a fresh
        per-call dict is used (preserves test isolation).
    exclude_patterns:
        Repo-relative glob patterns (the repo's own ``.repo-ops.toml``
        ``exclude``) whose matching workflow/action files are neither scanned
        nor rewritten.
    lint_cache:
        Shared actionlint result cache; the caller loads and saves it. When
        omitted, this call loads and saves the cache file itself.
    files:
        The repo's ``(workflow files, composite-action files)`` when the caller
        already discovered them; omitted, this call discovers them.
    """
    if not shutil.which("actionlint"):
        print("WARN: actionlint not on PATH; skipping action validation", file=sys.stderr)
    found_workflows, found_actions = files or (
        discover_workflow_files(repo),
        discover_action_files(repo),
    )
    workflows = _filter_excluded(found_workflows, repo, exclude_patterns)
    action_files = _filter_excluded(found_actions, repo, exclude_patterns)
    targets: list[tuple[Path, bool]] = [(w, True) for w in workflows] + [
        (a, False) for a in action_files
    ]
    workflow_texts: dict[Path, str] = {}
    workflow_read_errors: dict[Path, Exception] = {}
    for wf, _ in targets:
        try:
            workflow_texts[wf] = wf.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            workflow_read_errors[wf] = exc
    if any(
        _is_gh_actions(name)
        for wf, _ in targets
        if wf in workflow_texts
        for name in skim_workflow_uses(wf, text=workflow_texts[wf])
    ):
        _note_gh_actions_user(repo)
    bumps: list[ActionBump] = []
    _cache: dict[str, dict | None] = tag_cache if tag_cache is not None else {}

    # Allowed-actions policy rows: report-only, judged by gate.
    _policy = _gate_policy_findings(repo)

    _own_lint_cache = lint_cache is None
    _lint_cache_path = _actionlint_cache_path()
    _lint_cache = _load_lint_cache(_lint_cache_path) if lint_cache is None else lint_cache
    lint_results = _run_actionlint_batch(
        [wf for wf, is_workflow in targets if is_workflow and wf not in workflow_read_errors],
        repo,
        _lint_cache,
    )

    for wf, is_workflow in targets:
        rel = str(wf.relative_to(repo))
        if wf in workflow_read_errors:
            bumps.append(
                ActionBump(
                    workflow=rel,
                    action="(yaml)",
                    pin="",
                    latest="",
                    status="fail",
                    detail=f"{rel}: {workflow_read_errors[wf]}",
                )
            )
            continue
        text = workflow_texts[wf]
        # actionlint validates workflow YAML shape (jobs/steps); a composite
        # action.yml has a different top-level shape (runs.steps) and is not
        # a lint target, but its `uses:` pins are scanned the same way.
        lint_res = lint_results.get(wf) if is_workflow else None
        if lint_res:
            lint_msg, lint_sev = lint_res
            fatal = lint_sev == "error"
            bumps.append(
                ActionBump(
                    workflow=rel,
                    action="(actionlint)",
                    pin="",
                    latest="",
                    status="fail" if fatal else "warn",
                    detail=lint_msg,
                )
            )
            if fatal:
                print(
                    f"WARN: {rel}: actionlint reported errors; pin bumps skipped for this workflow",
                    file=sys.stderr,
                )
                continue
            # Warning-class finding: record the warn row and proceed.
            print(
                f"WARN: {rel}: actionlint reported warnings only; proceeding with pin bumps",
                file=sys.stderr,
            )
        try:
            pins = parse_workflow_uses(wf, workflow_rel=rel, text=text)
        except WorkflowParseError as exc:
            bumps.append(
                ActionBump(
                    workflow=rel,
                    action="(yaml)",
                    pin="",
                    latest="",
                    status="fail",
                    detail=str(exc),
                )
            )
            continue
        replacements: list[PinReplacement] = []
        for uses in pins:
            action, pin = uses.action, uses.pin
            # SHA-pinned: refresh the digest, staying SHA-pinned.
            if is_sha_pin(pin):
                # Digest refresh: stay SHA-pinned but advance the digest
                # to the newest in-major release, preserving the # vN comment.
                info = action_tag_info(action, cache=_cache)
                major = (
                    _resolve_sha_major(pin, comment_hint=uses.comment, info=info)
                    if info is not None
                    else None
                )
                if major is None and info is not None and info.get("truncated"):
                    # The SHA may sit past the GraphQL page: re-resolve over
                    # full REST pagination (kept in the cache for later pins).
                    _cache.pop("/".join(action.split("/")[:2]), None)
                    info = action_tag_info(action, cache=_cache)
                    major = (
                        _resolve_sha_major(pin, comment_hint=uses.comment, info=info)
                        if info is not None
                        else None
                    )
                # Cross-major SHA refresh: advance to max_major if it has a
                # real vN.M.P release.
                # Falls back to the current major when the newest major has
                # no exact tag.
                target_major = major
                if info is not None and major is not None:
                    target_major = _pin_target_major(repo, action, info, major)
                digest = (
                    _highest_exact_digest_in_major(info, target_major)
                    if info is not None and target_major is not None
                    else None
                )
                newest = digest
                if info is not None:
                    digest = _prefer_proven_gh_actions(repo, action, info, digest)
                if digest is not None:
                    new_sha, tag = digest
                    already_current = sha_matches(pin, new_sha)
                    # A tag list older than the pin (a cache filled before a release) must not move it back.
                    carried = _pin_version(pin, uses.comment, info) if info is not None else None
                    if carried is not None and tag != new_sha and carried >= _tag_version(tag):
                        already_current = True
                    if already_current:
                        _maybe_prove_gh_actions_tag(repo, tag)
                    hold = (
                        None
                        if already_current or not _target_within_hold(repo, action, tag)
                        else _gh_actions_hold(repo, action, tag, pin=pin, comment=uses.comment)
                    )
                    if hold:
                        bumps.append(
                            ActionBump(
                                workflow=rel, action=action, pin=pin, latest=tag, detail=hold
                            )
                        )
                    elif not already_current and _target_within_hold(repo, action, tag):
                        cross_major = (
                            target_major is not None and major is not None and target_major != major
                        )
                        if cross_major:
                            detail_desc = (
                                f"cross-major SHA re-pin to {tag} "
                                f"(v{major} -> v{target_major}, {new_sha[:12]})"
                            )
                        else:
                            detail_desc = (
                                f"refresh SHA digest to {tag} within v{major} ({new_sha[:12]})"
                            )
                        bumps.append(
                            ActionBump(
                                workflow=rel,
                                action=action,
                                pin=pin,
                                latest=new_sha,
                                status="ok",
                                detail=detail_desc,
                            )
                        )
                        if apply:
                            replacements.append(
                                PinReplacement(
                                    action=action,
                                    pin=pin,
                                    latest=new_sha,
                                    line=uses.line,
                                    comment_rewrite=_comment_rewrite_for(uses.comment, tag),
                                    # An untagged stamped sha has no release name for the old hint.
                                    set_comment="# act-stamped" if tag == new_sha else None,
                                )
                            )
                        continue
                if newest is not None and newest != digest and info is not None:
                    # Pinned at the newest proven tag while a newer one waits for the canary.
                    carried = _pin_version(pin, uses.comment, info)
                    if (
                        carried is not None
                        and carried < _tag_version(newest[1])
                        and (
                            hold := _gh_actions_hold(
                                repo, action, newest[1], pin=pin, comment=uses.comment
                            )
                        )
                    ):
                        bumps.append(
                            ActionBump(
                                workflow=rel,
                                action=action,
                                pin=pin,
                                latest=newest[1],
                                detail=hold,
                            )
                        )
                        continue
                # Unresolvable major / no newer digest → report only below.
                info = action_tag_info(action, cache=_cache)
                hold_rule = _resolve_actions_hold(repo, action)
                if info is not None and hold_rule is not None:
                    hold_resolution = _resolve_hold_action_sha_target(pin, info, hold_rule)
                    if hold_resolution is not None:
                        target_sha, current_tag, target_tag = hold_resolution
                        bumps.append(
                            ActionBump(
                                workflow=rel,
                                action=action,
                                pin=pin,
                                latest=target_sha,
                                status="ok",
                                detail=(
                                    f"hold clamp {current_tag} -> {target_tag} "
                                    f"(<={hold_rule.max_version})"
                                ),
                            )
                        )
                        continue
                bumps.append(
                    ActionBump(
                        workflow=rel,
                        action=action,
                        pin=pin,
                        latest=pin,
                        status="ok",
                        detail="SHA-pinned; report only",
                    )
                )
                continue

            # Parse current major from pin (vN, vN.x.y). Skip non-version refs.
            m = re.match(r"^v(\d+)", pin)
            if not m:
                continue
            M = int(m.group(1))
            desired = f"v{M}"

            info = action_tag_info(action, cache=_cache)
            if info is None:
                # gh absent or API failed — skip this pin.
                continue

            # Pin a floating tag to a commit SHA, crossing to the newest major
            # when it has a real vN.M.P release. Runs before the tag-normalize
            # logic below; once SHA-pinned, the refresh path above owns it.
            target_major = _pin_target_major(repo, action, info, M)
            digest = _prefer_proven_gh_actions(
                repo, action, info, _highest_exact_digest_in_major(info, target_major)
            )
            if digest is not None:
                new_sha, tag_label = digest
                if _target_within_hold(repo, action, tag_label):
                    if hold := _gh_actions_hold(
                        repo, action, tag_label, pin=pin, comment=uses.comment
                    ):
                        bumps.append(
                            ActionBump(
                                workflow=rel,
                                action=action,
                                pin=pin,
                                latest=tag_label,
                                detail=hold,
                            )
                        )
                        continue
                    bumps.append(
                        ActionBump(
                            workflow=rel,
                            action=action,
                            pin=pin,
                            latest=new_sha,
                            status="ok",
                            detail=f"pin floating {pin} to SHA ({tag_label}, {new_sha[:12]})",
                        )
                    )
                    if apply:
                        replacements.append(
                            PinReplacement(
                                action=action,
                                pin=pin,
                                latest=new_sha,
                                line=uses.line,
                                set_comment=f"# {tag_label}",
                            )
                        )
                    continue
            # Unresolvable digest for this major — fall through to the
            # tag-normalize logic below (report only; stays tag-pinned).

            if (
                info.get("truncated")
                and info.get("max_major") != M
                and M not in info["bare_majors"]
            ):
                _cache.pop("/".join(action.split("/")[:2]), None)
                full = action_tag_info(action, cache=_cache)
                if full is not None:
                    info = full
            bare_major_exists = M in info["bare_majors"]
            max_major = info["max_major"]
            hold_rule = _resolve_actions_hold(repo, action)
            if hold_rule is not None:
                hold_target = _resolve_hold_action_tag_target(
                    pin, info.get("all_tags", set()), hold_rule
                )
                if hold_target is not None:
                    bumps.append(
                        ActionBump(
                            workflow=rel,
                            action=action,
                            pin=pin,
                            latest=hold_target,
                            status="ok",
                            detail=(
                                f"hold clamp {pin} -> {hold_target} (<={hold_rule.max_version})"
                            ),
                        )
                    )
                    continue

            # A newer major upstream is rewritten (not just reported),
            # provided it can be safely targeted.
            newer_major = max_major is not None and max_major > M
            latest_target = _resolve_latest_target(info) if newer_major else None
            if latest_target and not _target_within_hold(repo, action, latest_target):
                latest_target = None

            if latest_target and latest_target != pin:
                if hold := _gh_actions_hold(
                    repo, action, latest_target, pin=pin, comment=uses.comment
                ):
                    bumps.append(
                        ActionBump(
                            workflow=rel,
                            action=action,
                            pin=pin,
                            latest=latest_target,
                            detail=hold,
                        )
                    )
                    continue
                bumps.append(
                    ActionBump(
                        workflow=rel,
                        action=action,
                        pin=pin,
                        latest=latest_target,
                        status="ok",
                        detail=f"cross-major {pin} -> {latest_target}",
                    )
                )
                if apply:
                    replacements.append(
                        PinReplacement(
                            action=action,
                            pin=pin,
                            latest=latest_target,
                            line=uses.line,
                        )
                    )
            elif pin == desired:
                # Already at floating major. Report newer major if available.
                if newer_major:
                    bumps.append(
                        ActionBump(
                            workflow=rel,
                            action=action,
                            pin=pin,
                            latest=f"v{max_major}",
                            status="ok",
                            detail=f"newer major v{max_major} available; not auto-applied (report only)",
                        )
                    )
                # else: up to date, emit nothing
            else:
                # Exact/minor pin (e.g. v3.19.0) — try to collapse to floating major.
                hold_has_finer_ceiling = (
                    hold_rule is not None and len(semver_tuple(hold_rule.max_version)) > 1
                )
                if (
                    bare_major_exists
                    and not hold_has_finer_ceiling
                    and _target_within_hold(repo, action, desired)
                ):
                    detail = f"normalize to floating major v{M}"
                    if newer_major:
                        detail += f"; newer major v{max_major} available"
                    bumps.append(
                        ActionBump(
                            workflow=rel,
                            action=action,
                            pin=pin,
                            latest=desired,
                            status="ok",
                            detail=detail,
                        )
                    )
                    if apply:
                        replacements.append(
                            PinReplacement(
                                action=action,
                                pin=pin,
                                latest=desired,
                                line=uses.line,
                            )
                        )
                else:
                    bumps.append(
                        ActionBump(
                            workflow=rel,
                            action=action,
                            pin=pin,
                            latest=pin,
                            status="ok",
                            detail="no floating major tag upstream; report only",
                        )
                    )
        if apply:
            replacements.extend(_enforce_version_ceilings(repo, pins, tag_cache=_cache))
        bumps.extend(
            tool_pins.bump_tool_pins(wf, rel, apply=apply, owned=_owned_orgs_or_empty(), text=text)
        )
        if apply and replacements:
            try:
                update_workflow_pins(wf, replacements)
            except WorkflowParseError as exc:
                bumps.append(
                    ActionBump(
                        workflow=rel,
                        action="(yaml)",
                        pin="",
                        latest="",
                        status="fail",
                        detail=str(exc),
                    )
                )

        # Allowed-actions policy rows from gate.
        for row in _policy.get(rel, []):
            ref = str(row.get("ref", ""))
            action, _, pin = ref.rpartition("@")
            bumps.append(
                ActionBump(
                    workflow=rel,
                    action=action or ref,
                    pin=pin,
                    latest=pin,
                    status="policy" if row.get("level") == "fail" else "warn",
                    detail=str(row.get("reason", "")),
                )
            )

    if _own_lint_cache:
        _save_lint_cache(_lint_cache_path, _lint_cache)

    return bumps, len(targets)
