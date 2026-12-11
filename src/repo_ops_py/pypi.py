"""Shared PyPI JSON API lookup for direct-dependency latest-version checks.

Used by the pip ecosystems that have no lockfile-native "latest" query
(poetry/pipenv/pip-tools all resolve a manifest's direct dependencies
against PyPI the same way).
"""

from __future__ import annotations

from urllib.parse import quote

from repo_ops_core.constants import TIMEOUT_CHECK
from repo_ops_core.http import get_json
from repo_ops_core.version_utils import semver_tuple

_Summary = tuple[str | None, dict[str, bool]]

_summaries: dict[str, _Summary] = {}


def _pypi_summary(package: str) -> _Summary | None:
    """(info.version, {release: has an unyanked file}); only a successful fetch is cached."""
    cached = _summaries.get(package)
    if cached is not None:
        return cached
    document = _fetch_document(package)
    if document is None:
        return None
    info = document.get("info")
    latest = info.get("version") if isinstance(info, dict) else None
    releases = document.get("releases")
    unyanked = (
        {v: _unyanked(files) for v, files in releases.items() if isinstance(v, str)}
        if isinstance(releases, dict)
        else {}
    )
    summary = (latest if isinstance(latest, str) else None, unyanked)
    _summaries[package] = summary
    return summary


def _fetch_document(package: str) -> dict | None:
    try:
        document = get_json(
            f"https://pypi.org/pypi/{quote(package, safe='')}/json",
            timeout=TIMEOUT_CHECK,
            headers={"User-Agent": "repo-ops"},
            allowed_host="pypi.org",
        )
    except (OSError, UnicodeError, ValueError, TypeError):
        return None
    return document if isinstance(document, dict) else None


def _unyanked(files: object) -> bool:
    return not isinstance(files, list) or any(
        isinstance(file, dict) and file.get("yanked") is not True for file in files
    )


def pypi_releases(package: str) -> list[str]:
    """Published, unyanked release versions of *package* (empty when the lookup fails)."""
    summary = _pypi_summary(package)
    return [v for v, ok in summary[1].items() if ok] if summary else []


def pypi_latest(package: str) -> str | None:
    summary = _pypi_summary(package)
    if summary is None:
        return None
    latest, releases = summary
    if latest is not None:
        return latest
    return max((v for v, ok in releases.items() if ok), key=semver_tuple, default=None)
