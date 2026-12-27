"""Bump pins of owned-org tools that live in workflow ``run:`` text, not in ``uses:``.

Three shapes: ``go install github.com/ORG/REPO/cmd/x@vX``, the same pinned to a
commit with a ``# vX`` comment, and ``releases/download/vX/ASSET`` followed by a
line carrying the asset's sha256 (taken from the release's SHA256SUMS).
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

from repo_ops_core.filesystem import cache_dir, read_json_file, write_json_atomic
from repo_ops_core.gh import run_gh
from repo_ops_core.version_utils import semver_tuple
from repo_ops_models import ActionBump

_GH_TIMEOUT = 30
_RELEASE_CACHE_MAX_AGE_S = 15 * 60
_GO_INSTALL_RE = re.compile(
    r"(github\.com/(?P<slug>[\w.-]+/[\w.-]+)(?:/[\w./-]+)?@)"
    r"(?P<ref>v\d[\w.+-]*|[0-9a-f]{40})(?P<comment>[ \t]*#[ \t]*v\d[\w.+-]*)?"
)
_DOWNLOAD_RE = re.compile(
    r"github\.com/(?P<slug>[\w.-]+/[\w.-]+)/releases/download/(?P<tag>[\w.+-]+)/(?P<asset>[^\s\"']+)"
)
_SHA256_RE = re.compile(r"\b[0-9a-f]{64}\b")


@dataclass(frozen=True)
class Release:
    tag: str
    sha: str
    sums: dict[str, str]


# One lookup per owned repo per process: a sweep reads the same few releases for every repo.
RELEASES: dict[str, Release | None] = {}


def _gh_out(args: list[str]) -> str | None:
    proc = run_gh(args, timeout=_GH_TIMEOUT)
    return proc.stdout.strip() if proc is not None and proc.returncode == 0 else None


def _release_cache_path() -> Path:
    return cache_dir() / "tool-pins.json"


def _save_release(slug: str, release: Release) -> None:
    path = _release_cache_path()
    now = time.time()
    cached = read_json_file(path) or {}
    if not isinstance(cached, dict):
        cached = {}
    cached = {
        key: value
        for key, value in cached.items()
        if isinstance(value, dict) and now - value.get("ts", 0) <= _RELEASE_CACHE_MAX_AGE_S
    }
    cached[slug] = {
        "tag": release.tag,
        "sha": release.sha,
        "sums": release.sums,
        "ts": now,
    }
    with contextlib.suppress(OSError, TypeError):
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(path, cached)


def latest_release(slug: str, cache: dict[str, Release | None]) -> Release | None:
    """Latest release of *slug* with its commit and SHA256SUMS; None when gh cannot say."""
    if slug in cache:
        return cache[slug]
    cached = read_json_file(_release_cache_path()) or {}
    if not isinstance(cached, dict):
        cached = {}
    item = cached.get(slug)
    if (
        isinstance(item, dict)
        and time.time() - item.get("ts", 0) <= _RELEASE_CACHE_MAX_AGE_S
        and isinstance(item.get("tag"), str)
        and isinstance(item.get("sha"), str)
        and isinstance(item.get("sums"), dict)
    ):
        rel = Release(item["tag"], item["sha"], item["sums"])
        cache[slug] = rel
        return rel

    owner, _, repo = slug.partition("/")
    query = (
        "query { repository(owner: "
        + json.dumps(owner)
        + ", name: "
        + json.dumps(repo)
        + ") { latestRelease { tagName tagCommit { oid } } } }"
    )
    proc = run_gh(["api", "graphql", "-F", "query=@-"], timeout=_GH_TIMEOUT, stdin=query)
    if proc is None or proc.returncode != 0:
        return None
    try:
        release = (
            (json.loads(proc.stdout).get("data") or {}).get("repository", {}).get("latestRelease")
        )
    except (AttributeError, TypeError, ValueError):
        return None
    if not isinstance(release, dict):
        return None
    commit = release.get("tagCommit")
    if not isinstance(commit, dict):
        return None
    tag, sha = release.get("tagName"), commit.get("oid")
    if not isinstance(tag, str) or not isinstance(sha, str):
        return None

    raw = _gh_out(["release", "download", tag, "-R", slug, "-p", "SHA256SUMS", "-O", "-"])
    sums: dict[str, str] = {}
    for line in (raw or "").splitlines():
        parts = line.split()
        if len(parts) == 2:
            sums[parts[1].lstrip("*")] = parts[0]
    rel = Release(tag, sha, sums)
    cache[slug] = rel
    _save_release(slug, rel)
    return rel


def _not_older(latest: str, pinned: str) -> bool:
    """A cached or lagging "latest" must never lower a pin."""
    return semver_tuple(latest) >= semver_tuple(pinned)


def bump_tool_pins(
    path: Path,
    rel_path: str,
    *,
    apply: bool,
    owned: set[str],
    cache: dict[str, Release | None] | None = None,
    text: str | None = None,
) -> list[ActionBump]:
    """Bump owned-org tool pins in one workflow or composite-action file."""
    cache = RELEASES if cache is None else cache
    text = path.read_text(encoding="utf-8") if text is None else text
    if "github.com/" not in text:
        return []
    lines = text.splitlines(keepends=True)
    bumps: list[ActionBump] = []

    def note(slug: str, old: str, new: str) -> None:
        bumps.append(
            ActionBump(
                workflow=rel_path,
                action=slug,
                pin=old,
                latest=new,
                detail=f"tool pin {old} -> {new}",
            )
        )

    def release_for(slug: str) -> Release | None:
        return latest_release(slug, cache) if slug.split("/")[0].lower() in owned else None

    pending_sha: str | None = None
    for i, line in enumerate(lines):
        if pending_sha is not None:
            if m := _SHA256_RE.search(line):
                lines[i] = line[: m.start()] + pending_sha + line[m.end() :]
            pending_sha = None
        if m := _DOWNLOAD_RE.search(line):
            slug = m.group("slug")
            rel = release_for(slug)
            if rel and _not_older(rel.tag, m.group("tag")):
                note(slug, m.group("tag"), rel.tag)
                lines[i] = line[: m.start("tag")] + rel.tag + line[m.end("tag") :]
                pending_sha = rel.sums.get(m.group("asset"))
            continue
        if m := _GO_INSTALL_RE.search(line):
            slug, ref = m.group("slug"), m.group("ref")
            rel = release_for(slug)
            if not rel:
                continue
            is_sha = not ref.startswith("v")
            new_ref = rel.sha if is_sha else rel.tag
            pinned = (m.group("comment") or "").strip(" \t#") if is_sha else ref
            if new_ref == ref or (pinned and not _not_older(rel.tag, pinned)):
                continue
            note(slug, ref, new_ref)
            new = new_ref + (
                f" # {rel.tag}" if is_sha and m.group("comment") else m.group("comment") or ""
            )
            lines[i] = line[: m.start("ref")] + new + line[m.end() :]
    if apply and bumps:
        path.write_text("".join(lines), encoding="utf-8")
    return bumps
