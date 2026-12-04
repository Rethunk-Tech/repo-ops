"""Persistent run-state store for repo-ops.

Stores a small JSON document at ``$XDG_CACHE_HOME/repo-ops/state.json``
(default ``~/.cache/repo-ops/state.json``) using atomic tmp+rename writes.

Schema (version 1)::

    {
      "version": 1,
      "dirty_skips": {
        "<abs repo path>": {"first_seen": "YYYY-MM-DD", "runs": N}
      },
      "behind_latest": {
        "<abs repo path>": {
          "first_behind": "YYYY-MM-DD",
          "prev_total": N,
          "by_manager": {"<manager>": N},
          "runs": N
        }
      }
    }

A module-level lazy cache (``_CACHE``) is populated on first access and
flushed to disk via an ``atexit`` handler registered on first write, so
callers that cannot pass a state dict around (e.g. workers in run.py)
get persistence automatically.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import threading
from datetime import date
from pathlib import Path
from typing import Any

from repo_ops_core.filesystem import write_json_atomic

logger = logging.getLogger(__name__)

# Module-level lazy state cache.  None = not yet loaded.
_CACHE: dict[str, Any] | None = None
_DIRTY: bool = False  # True once any write has been made to _CACHE
_LOCK: threading.Lock = threading.Lock()
# (section, repo key) pairs this process wrote; only those are merged over a sibling's file.
_TOUCHED: set[tuple[str, str]] = set()

#: Schema version stamped into state.json on every write.
STATE_SCHEMA_VERSION = 1


def _stamp_version(state: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of *state* with ``version`` set for disk writes."""
    stamped = dict(state)
    stamped["version"] = STATE_SCHEMA_VERSION
    return stamped


def _state_path() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME", "")
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "repo-ops" / "state.json"


def _ensure_loaded() -> dict[str, Any]:
    """Return the module-level cache, loading from disk on first call.

    Uses a double-checked locking pattern so concurrent threads in
    run.py's bounded pool only pay the lock cost on the very first call.
    """
    global _CACHE
    if _CACHE is None:
        with _LOCK:
            if _CACHE is None:
                _CACHE = _read_from_disk()
    return _CACHE


def _read_from_disk() -> dict[str, Any]:
    """Read state.json from disk; empty when it is missing or unreadable."""
    path = _state_path()
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
        if isinstance(data, dict):
            return data
        return {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("ignoring unreadable state cache %s: %s", path, exc)
        return {}


def _flush_cache() -> None:
    """atexit hook: persist the in-memory cache to disk if it was modified."""
    if not (_DIRTY and _CACHE is not None):
        return
    merged = _read_from_disk()
    for section, key in _TOUCHED:
        entries = merged.setdefault(section, {})
        mine = (_CACHE.get(section) or {}).get(key)
        if mine is None:
            entries.pop(key, None)
        else:
            entries[key] = mine
    _write_to_disk(merged)


atexit.register(_flush_cache)


def _write_to_disk(state: dict[str, Any]) -> None:
    """Atomic tmp+rename write; a disk failure is logged, not raised, so the run finishes."""
    try:
        write_json_atomic(_state_path(), _stamp_version(state))
    except OSError as exc:
        logger.warning("could not write state cache: %s", exc)


# ---------------------------------------------------------------------------
# Public API: explicit state-dict form (for callers that own the dict)
# ---------------------------------------------------------------------------


def record_dirty_skip(
    state: dict[str, Any],
    repo_path: str | Path,
    today: date,
) -> date | None:
    """Record a dirty-skip event for *repo_path* in *state*.

    Increments the run counter and sets ``first_seen`` on the first call.
    Returns the ``first_seen`` date.
    """
    key = str(repo_path)
    dirty_skips: dict[str, Any] = state.setdefault("dirty_skips", {})
    entry: dict[str, Any] | None = dirty_skips.get(key)
    if entry is None:
        entry = {"first_seen": today.isoformat(), "runs": 0}
        dirty_skips[key] = entry
    entry["runs"] = entry.get("runs", 0) + 1
    return date.fromisoformat(entry["first_seen"])


def clear_dirty_skip(
    state: dict[str, Any],
    repo_path: str | Path,
) -> None:
    """Remove any dirty-skip tracking entry for *repo_path* from *state*.

    No-op when the entry does not exist.
    """
    dirty_skips = state.get("dirty_skips", {})
    dirty_skips.pop(str(repo_path), None)


# ---------------------------------------------------------------------------
# Module-cache form: used by orchestration workers that share no dict
# ---------------------------------------------------------------------------


def cache_record_dirty_skip(repo_path: str | Path, today: date) -> date | None:
    """Record a dirty-skip against the module-level cache.

    Returns ``first_seen`` date or ``None`` when disabled.
    The cache is flushed to disk at process exit via ``atexit``.
    """
    global _DIRTY
    state = _ensure_loaded()
    with _LOCK:
        first_seen = record_dirty_skip(state, repo_path, today)
        _TOUCHED.add(("dirty_skips", str(repo_path)))
        _DIRTY = True
    return first_seen


def cache_clear_dirty_skip(repo_path: str | Path) -> None:
    """Remove any dirty-skip entry for *repo_path* from the module-level cache."""
    global _DIRTY
    state = _ensure_loaded()
    key = str(repo_path)
    with _LOCK:
        if key in state.get("dirty_skips", {}):
            clear_dirty_skip(state, repo_path)
            _TOUCHED.add(("dirty_skips", key))
            _DIRTY = True


def cache_get_dirty_skip(repo_path: str | Path) -> dict[str, Any] | None:
    """Return the raw dirty-skip entry for *repo_path*, or ``None``."""
    state = _ensure_loaded()
    dirty_skips: dict[str, Any] = state.get("dirty_skips") or {}
    entry = dirty_skips.get(str(repo_path))
    if isinstance(entry, dict):
        return entry
    return None


# ---------------------------------------------------------------------------
# Behind-latest staleness tracking
# ---------------------------------------------------------------------------
#
# Mirrors the dirty-skip pattern: orchestration records per-workspace
# behind-latest counts as workspaces complete; report enrichment reads the
# per-repo roll-up back out.  Only what scoring needs is kept — the date a
# repo was first seen behind (``first_behind``), the last run's per-manager
# behind counts (``by_manager``), the previous run's total (``prev_total``,
# for the since-last-run delta), and a run counter — never unbounded history.
#
# Entries are only created for repos that actually report packages behind
# latest, and a repo whose last run reported zero behind has its
# ``first_behind`` reset (popped) at the next run's rotation, so a repo that
# catches up and later falls behind again ages from the new date.

# Repos whose behind-latest entry has been rotated this process ("this run").
# The first workspace of a repo in a run rotates the previous run's totals
# into ``prev_total``; subsequent workspaces of the same repo accumulate.
_BEHIND_RUN_SEEN: set[str] = set()


def record_behind_latest(
    state: dict[str, Any],
    repo_path: str | Path,
    manager: str,
    count: int,
    today: date,
    *,
    new_run: bool,
) -> dict[str, Any] | None:
    """Record a workspace's behind-latest *count* for *repo_path* in *state*.

    ``new_run=True`` rotates the entry first: the prior run total moves
    to ``prev_total``, per-manager counts reset, the run counter increments,
    and ``first_behind`` is popped when ``prev_total`` was 0.
    A rotated entry with nothing behind, ``prev_total`` of 0,
    and no first-behind date is pruned entirely.

    Never creates an entry for a repo with nothing behind.  Returns the
    surviving entry, or ``None`` when pruned, absent, or state is disabled.
    """
    key = str(repo_path)
    table: dict[str, Any] = state.setdefault("behind_latest", {})
    entry: dict[str, Any] | None = table.get(key)
    if entry is None:
        if count <= 0:
            return None
        entry = {"prev_total": 0, "by_manager": {}, "runs": 0}
        table[key] = entry
        new_run = True
    if new_run:
        old: dict[str, Any] = entry.get("by_manager") or {}
        old_total = sum(v for v in old.values() if isinstance(v, int))
        if old_total == 0:
            # Previous run reported nothing behind — restart the aging clock.
            entry.pop("first_behind", None)
        entry["prev_total"] = old_total
        entry["by_manager"] = {}
        entry["runs"] = entry.get("runs", 0) + 1
        if count <= 0 and old_total == 0 and "first_behind" not in entry:
            # Fully caught up for two runs — nothing left worth scoring.
            del table[key]
            return None
    if count > 0:
        by_manager: dict[str, Any] = entry["by_manager"]
        by_manager[manager] = by_manager.get(manager, 0) + count
        entry.setdefault("first_behind", today.isoformat())
    return entry


def cache_record_behind_latest(
    repo_path: str | Path,
    manager: str,
    count: int,
    today: date,
) -> None:
    """Record a workspace's behind-latest count against the module-level cache.

    The first call for a repo in this process rotates the previous run's
    totals; later calls (other workspaces of the same repo) accumulate.
    No-op — and leaves the store untouched — when the repo has no existing
    entry and *count* is 0, so clean repos never bloat the state file.
    """
    global _DIRTY
    state = _ensure_loaded()
    key = str(repo_path)
    with _LOCK:
        existing = state.get("behind_latest") or {}
        if key not in existing and count <= 0:
            return
        new_run = key not in _BEHIND_RUN_SEEN
        entry = record_behind_latest(state, repo_path, manager, count, today, new_run=new_run)
        if entry is not None:
            _BEHIND_RUN_SEEN.add(key)
        _TOUCHED.add(("behind_latest", key))
        _DIRTY = True


def cache_get_staleness(repo_path: str | Path, today: date) -> dict[str, Any] | None:
    """Return computed staleness for *repo_path*, or ``None`` when untracked.

    Read-only.  The result dict carries:

    - ``total_behind`` — last recorded run's total behind-latest count
    - ``by_manager`` — that total split per package manager
    - ``first_behind`` — ISO date the repo was first seen behind (``None``
      when nothing is currently behind)
    - ``runs`` — number of runs recorded for the repo
    - ``staleness_score`` — ``total_behind * days_since_first_behind``,
      rounded to 1 decimal; ``0.0`` when nothing is behind
    - ``new_behind_since_last_run`` — ``max(0, total - previous run total)``
    """
    state = _ensure_loaded()
    with _LOCK:
        table = state.get("behind_latest") or {}
        entry = table.get(str(repo_path))
        if not isinstance(entry, dict):
            return None
        by_manager = {
            str(k): v for k, v in (entry.get("by_manager") or {}).items() if isinstance(v, int)
        }
        total = sum(by_manager.values())
        first_behind = entry.get("first_behind") if total > 0 else None
        score = 0.0
        if total > 0 and isinstance(first_behind, str):
            try:
                days = max(0, (today - date.fromisoformat(first_behind)).days)
            except ValueError:
                days = 0
            score = round(float(total * days), 1)
        prev = entry.get("prev_total")
        prev_total = prev if isinstance(prev, int) else 0
        runs = entry.get("runs")
        return {
            "total_behind": total,
            "by_manager": by_manager,
            "first_behind": first_behind if isinstance(first_behind, str) else None,
            "runs": runs if isinstance(runs, int) else 0,
            "staleness_score": score,
            "new_behind_since_last_run": max(0, total - prev_total),
        }
