"""Shared package version-ceiling ("hold") clamping helpers.

Submodule tags are matched against a hold
ceiling the same way: filter candidate tags to the current rev's v-prefix
style, keep only those within the ceiling, and take the highest survivor.
GitHub Actions pins use a different matching policy (always v-prefixed, no
bare-numeric tags) and are resolved separately in ``actions.py``.
"""

from __future__ import annotations

import logging

from repo_ops_core.holds import HoldRule
from repo_ops_core.version_utils import semver_tuple, version_satisfies_ceiling
from repo_ops_upgrade.tags import _candidate, _rank, matching_sha_tags
from repo_ops_upgrade.tags import is_semver_tag as _is_semver_tag

logger = logging.getLogger(__name__)


def resolve_hold_tag_target(
    current_rev: str, tags: list[str], rule: HoldRule, *, context: str
) -> str | None:
    """Return the highest *tags* entry at or below *rule*, or None.

    None when *current_rev* isn't semver-like, already satisfies the ceiling,
    or no candidate improves on it. *context* names the caller in log text
    (e.g. ``"submodule"``).
    """
    if not _is_semver_tag(current_rev):
        return None
    current_version = semver_tuple(current_rev.lstrip("v"))
    if version_satisfies_ceiling(current_rev.lstrip("v"), rule.max_version):
        return None

    candidates: list[tuple[tuple[int, ...], str]] = []
    for tag in tags:
        if not _candidate(tag, current_rev):
            continue
        tag_version = semver_tuple(tag.lstrip("v"))
        if version_satisfies_ceiling(tag.lstrip("v"), rule.max_version):
            candidates.append((tag_version, tag))

    if not candidates:
        return None
    target_version, target_tag = max(candidates, key=lambda item: _rank(item[1]))
    if target_version >= current_version:
        return None
    return target_tag


def resolve_hold_sha_target(
    current_sha: str, refs: list[tuple[str, str]], rule: HoldRule, *, context: str
) -> tuple[str, str] | None:
    """Return ``(target_tag, target_sha)`` for the highest held tag, or None."""
    matching_tags = matching_sha_tags(current_sha, refs, context=context)
    if not matching_tags:
        return None
    current_version, current_tag, _ = max(matching_tags, key=lambda item: _rank(item[1]))
    if version_satisfies_ceiling(current_tag.lstrip("v"), rule.max_version):
        return None

    candidates: list[tuple[tuple[int, ...], str, str]] = []
    for tag_sha, tag in refs:
        if not _candidate(tag, current_tag):
            continue
        tag_version = semver_tuple(tag.lstrip("v"))
        if version_satisfies_ceiling(tag.lstrip("v"), rule.max_version):
            candidates.append((tag_version, tag, tag_sha))

    if not candidates:
        return None
    target_version, target_tag, target_sha = max(candidates, key=lambda item: _rank(item[1]))
    if target_version >= current_version:
        return None
    return target_tag, target_sha
