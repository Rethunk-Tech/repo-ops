"""Shared git-ls-remote tag resolution — matching, fetching, and SHA-refresh.

Submodule tags resolve upstream semver tags
the same way: fetch via ``git ls-remote``, filter to the current rev's
v-prefix style, and take the highest survivor above the current version.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess

from repo_ops_core.version_utils import semver_precedence, semver_tuple

logger = logging.getLogger(__name__)

#: Remote git calls: https/ssh only, and never prompt for credentials mid-sweep.
REMOTE_ENV = {"GIT_ALLOW_PROTOCOL": "https:ssh", "GIT_TERMINAL_PROMPT": "0"}

_SEMVER_TAG_RE = re.compile(r"^v?(\d+)(?:\.\d+)*(?:[-.][\w.]+)?$")


def is_semver_tag(tag: str) -> bool:
    """True when *tag* looks like a semver version (bare or ``v``-prefixed)."""
    return bool(_SEMVER_TAG_RE.match(tag))


def has_v_prefix(tag: str) -> bool:
    return tag.startswith("v")


def padded_semver(tag: str) -> tuple[int, ...]:
    parts = semver_tuple(tag.lstrip("v"))
    return parts + (0,) * (3 - len(parts))


def norm_sha(pin: str) -> str:
    """Lowercase *pin* without a leading ``sha`` marker."""
    return pin.lower().removeprefix("sha")


def sha_matches(pin: str, full_sha: str) -> bool:
    """True when *pin* is *full_sha* or, when short, a prefix of it."""
    normalized = norm_sha(pin)
    candidate = full_sha.lower()
    return candidate == normalized or (len(normalized) < 40 and candidate.startswith(normalized))


def sha_tags_for(pin: str, sha_to_tags: dict[str, list[str]]) -> tuple[str, list[str]] | None:
    """The ``(sha, tags)`` entry for *pin*: exact key, else a unique short-prefix match."""
    normalized = norm_sha(pin)
    if normalized in sha_to_tags:
        return normalized, sha_to_tags[normalized]
    if len(normalized) < 40:
        matches = [k for k in sha_to_tags if k.startswith(normalized)]
        if len(matches) == 1:
            return matches[0], sha_to_tags[matches[0]]
    return None


def matching_sha_tags(
    current_sha: str, refs: list[tuple[str, str]]
) -> list[tuple[tuple[int, ...], str, str]]:
    """Return semver tags attached to *current_sha*, as ``(version, tag, sha)``."""
    return [
        (padded_semver(tag), tag, tag_sha)
        for tag_sha, tag in refs
        if sha_matches(current_sha, tag_sha) and is_semver_tag(tag)
    ]


def _is_release(tag: str) -> bool:
    return re.fullmatch(r"v?\d+(?:\.\d+)*", tag) is not None


def _rank(tag: str) -> tuple:
    """Order by every numeric part, then SemVer precedence: a prerelease sorts below its release."""
    return (padded_semver(tag), *semver_precedence(tag)[1:])


def _candidate(tag: str, current: str) -> bool:
    """Same ``v`` style as *current*; a prerelease only when *current* is one too."""
    return (
        is_semver_tag(tag)
        and has_v_prefix(tag) == has_v_prefix(current)
        and (_is_release(tag) or not _is_release(current))
    )


def fetch_tag_refs(url: str, *, timeout: int) -> list[tuple[str, str]] | None:
    """Return ``(commit_sha, tag)`` pairs for *url* via ``git ls-remote --tags``.

    An annotated tag's own line carries the tag object id, so its peeled
    ``<tag>^{}`` line supplies the commit. Restricts ``GIT_ALLOW_PROTOCOL`` to
    https/ssh — *url* comes from repo-owned config (``.gitmodules``) that
    could point anywhere. Returns None on any error so callers degrade to
    report-only rather than raising.
    """
    try:
        proc = subprocess.run(
            ["git", "ls-remote", "--tags", "--", url],
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, **REMOTE_ENV},
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None

    refs: dict[str, str] = {}
    peeled: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[1].startswith("refs/tags/"):
            sha = parts[0].strip()
            tag = parts[1][len("refs/tags/") :]
            if not (sha and tag):
                continue
            if tag.endswith("^{}"):
                peeled[tag[:-3]] = sha
            else:
                refs[tag] = sha
    return [(peeled.get(tag, sha), tag) for tag, sha in refs.items()]


def resolve_latest_tag(current: str, candidates: list[str]) -> str | None:
    """Return the best candidate tag for *current* from *candidates*, or None.

    Matching rules:
    - *current* must be semver-like; returns None otherwise.
    - Candidates must share the same ``v``-prefix style as *current*, and are
      prereleases only when *current* is one.
    - The best across all majors wins.
    - Returns None when already at latest, or no suitable candidate exists.
    """
    if not is_semver_tag(current):
        return None

    current_rank = _rank(current)

    scored = [(_rank(tag), tag) for tag in candidates if _candidate(tag, current)]

    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)

    best_rank, best_tag = scored[0]
    if best_rank <= current_rank:
        return None  # already at latest
    return best_tag


def resolve_sha_refresh(
    current_sha: str, refs: list[tuple[str, str]], *, context: str
) -> tuple[str, str, str] | None:
    """Resolve a SHA pin to the newest digest within its tagged major.

    The tags attached to the pinned commit establish the version intent.
    Returns ``(latest_sha, current_tag, latest_tag)``, or None when no tag
    matches *current_sha* or no candidate advances past it. *context* names
    the caller in log text (e.g. ``"submodule"``).
    """
    matching = matching_sha_tags(current_sha, refs)
    if not matching:
        return None
    _, current_tag, _ = max(matching, key=lambda item: _rank(item[1]))
    current_version = padded_semver(current_tag)
    candidates: list[tuple[tuple[int, ...], str, str]] = []
    for tag_sha, tag in refs:
        if not _candidate(tag, current_tag):
            continue
        tag_version = padded_semver(tag)
        if tag_version[0] == current_version[0]:
            candidates.append((tag_version, tag, tag_sha))
    if not candidates:
        return None
    _, latest_tag, latest_sha = max(candidates, key=lambda item: _rank(item[1]))
    if sha_matches(current_sha, latest_sha):
        return None
    return latest_sha, current_tag, latest_tag
