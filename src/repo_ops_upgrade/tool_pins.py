"""Bump pins of owned-org tools that live in workflow ``run:`` text, not in ``uses:``.

Three shapes: ``go install github.com/ORG/REPO/cmd/x@vX``, the same pinned to a
commit with a ``# vX`` comment, and ``releases/download/vX/ASSET`` followed by a
line carrying the asset's sha256 (taken from the release's SHA256SUMS).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from repo_ops_core.gh import run_gh
from repo_ops_models import ActionBump

_GH_TIMEOUT = 30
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


def latest_release(slug: str, cache: dict[str, Release | None]) -> Release | None:
    """Latest release of *slug* with its commit and SHA256SUMS; None when gh cannot say."""
    if slug in cache:
        return cache[slug]
    rel: Release | None = None
    if tag := _gh_out(["api", f"repos/{slug}/releases/latest", "--jq", ".tag_name"]):
        sha = _gh_out(["api", f"repos/{slug}/commits/{tag}", "--jq", ".sha"])
        raw = _gh_out(["release", "download", tag, "-R", slug, "-p", "SHA256SUMS", "-O", "-"])
        sums: dict[str, str] = {}
        for line in (raw or "").splitlines():
            parts = line.split()
            if len(parts) == 2:
                sums[parts[1].lstrip("*")] = parts[0]
        if sha:
            rel = Release(tag, sha, sums)
    cache[slug] = rel
    return rel


def bump_tool_pins(
    path: Path,
    rel_path: str,
    *,
    apply: bool,
    owned: set[str],
    cache: dict[str, Release | None] | None = None,
) -> list[ActionBump]:
    """Bump owned-org tool pins in one workflow or composite-action file."""
    cache = RELEASES if cache is None else cache
    text = path.read_text(encoding="utf-8")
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
            if rel and rel.tag != m.group("tag"):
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
            if new_ref == ref:
                continue
            note(slug, ref, new_ref)
            new = new_ref + (
                f" # {rel.tag}" if is_sha and m.group("comment") else m.group("comment") or ""
            )
            lines[i] = line[: m.start("ref")] + new + line[m.end() :]
    if apply and bumps:
        path.write_text("".join(lines), encoding="utf-8")
    return bumps
