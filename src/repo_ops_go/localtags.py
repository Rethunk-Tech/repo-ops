"""Fleet Go pins that trail a sibling clone's newest local (unpushed) tag.

``plan``/``report`` only name them. ``apply --local-tags`` serves the tags from a
throwaway file proxy inside a temp dir, so go.mod/go.sum are the only files that
change and nothing is configured beyond the one run's environment.
"""

from __future__ import annotations

import functools
import io
import re
import subprocess
import sys
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from repo_ops_core import owned
from repo_ops_core.config import ConfigError
from repo_ops_core.constants import GIT_TIMEOUT, default_roots
from repo_ops_core.git import run_git
from repo_ops_core.version_utils import is_prerelease, semver_precedence

_MAJOR_RE = re.compile(r"/v([2-9]|[1-9]\d+)$")
_MODULE_LINE = re.compile(r"^module\s+(\S+)", re.MULTILINE)
_REMOTE_TIMEOUT = 20


@dataclass(frozen=True)
class LocalPin:
    module: str
    current: str
    tag: str
    sha: str
    clone: Path


@functools.cache
def clone_roots() -> tuple[str, ...]:
    return tuple(default_roots())


def _escape(path: str) -> str:
    return re.sub(r"[A-Z]", lambda c: "!" + c.group().lower(), path)


def _clone_for(module: str) -> tuple[str, Path] | None:
    """``(org, clone)`` of an owned-org GitHub module's sibling checkout, else None."""
    parts = module.split("/")
    if len(parts) < 3 or parts[0] != "github.com":
        return None
    org, repo = parts[1], parts[2]
    try:
        if org.lower() not in owned.owned_orgs():
            return None
    except ConfigError:
        return None
    for root in clone_roots():
        for cand in (
            Path(root) / org / repo,
            Path(root) / repo,
            Path(root) / "github.com" / org / repo,
        ):
            if (cand / ".git").exists() and owned.origin_slug(cand) == f"{org}/{repo}".lower():
                return org, cand
    return None


def _newest_local_tag(module: str, clone: Path) -> str | None:
    proc = run_git(clone, "tag", "--list", "v*", timeout=GIT_TIMEOUT)
    if proc.returncode != 0:
        return None
    major = _MAJOR_RE.search(module)
    want = f"v{major.group(1)}." if major else None
    tags = []
    for tag in proc.stdout.split():
        if is_prerelease(tag) or not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
            continue
        if (want and not tag.startswith(want)) or (not want and int(tag[1:].split(".")[0]) > 1):
            continue
        tags.append(tag)
    return max(tags, key=semver_precedence) if tags else None


def _on_remote(clone: Path, tag: str) -> bool:
    proc = run_git(
        clone, "ls-remote", "--tags", "origin", f"refs/tags/{tag}", timeout=_REMOTE_TIMEOUT
    )
    return proc.returncode == 0 and bool(proc.stdout.strip())


def local_pins(requires: dict[str, str]) -> list[LocalPin]:
    """Pins in *requires* below their module's newest local tag that is not on origin."""
    pins: list[LocalPin] = []
    for module, current in requires.items():
        found = _clone_for(module)
        if found is None or not current:
            continue
        clone = found[1]
        subdir = "/".join(_MAJOR_RE.sub("", module).split("/")[3:])
        if subdir:
            print(
                f"module {module} lives in a subdirectory ({subdir}): "
                "local tags are not supported, pin unchanged",
                file=sys.stderr,
            )
            continue
        mod = run_git(clone, "show", "HEAD:go.mod", timeout=GIT_TIMEOUT)
        m = _MODULE_LINE.search(mod.stdout) if mod.returncode == 0 else None
        if not m or m.group(1) != module:
            continue
        tag = _newest_local_tag(module, clone)
        if not tag or semver_precedence(tag) <= semver_precedence(current):
            continue
        if _on_remote(clone, tag):
            continue
        sha = run_git(clone, "rev-parse", f"{tag}^{{commit}}", timeout=GIT_TIMEOUT).stdout.strip()
        if sha:
            pins.append(LocalPin(module, current, tag, sha, clone))
    return pins


def refusal(pin: LocalPin) -> str | None:
    """Why *pin* must not be taken, or None."""
    if run_git(
        pin.clone, "status", "--porcelain", "--untracked-files=no", timeout=GIT_TIMEOUT
    ).stdout.strip():
        return f"{pin.clone} has uncommitted changes"
    anc = run_git(pin.clone, "merge-base", "--is-ancestor", pin.sha, "HEAD", timeout=GIT_TIMEOUT)
    if anc.returncode != 0:
        return f"{pin.tag} ({pin.sha[:12]}) is not an ancestor of {pin.clone} HEAD"
    return None


def _zip_bytes(pin: LocalPin) -> bytes:
    raw = subprocess.run(
        ["git", "-C", str(pin.clone), "archive", "--format=tar", pin.sha],
        capture_output=True,
        check=True,
        timeout=120,
    ).stdout
    prefix = f"{pin.module}@{pin.tag}"
    out = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(raw)) as src,
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst,
    ):
        members = [m for m in src.getmembers() if m.isfile()]
        nested = {
            str(PurePosixPath(m.name).parent)
            for m in members
            if PurePosixPath(m.name).name == "go.mod"
            and PurePosixPath(m.name).parent != PurePosixPath(".")
        }
        for m in sorted(members, key=lambda x: x.name):
            p = PurePosixPath(m.name)
            if "vendor" in p.parts[:-1] or ".git" in p.parts:
                continue
            if any(str(p).startswith(n + "/") for n in nested):
                continue
            info = zipfile.ZipInfo(f"{prefix}/{m.name}", (1980, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            file = src.extractfile(m)
            body = file.read() if file else b""
            dst.writestr(info, body, zipfile.ZIP_DEFLATED)
    return out.getvalue()


def build_proxy(pins: list[LocalPin], dest: Path) -> dict[str, str]:
    """Serve *pins* as a file GOPROXY under *dest*; the env one run needs to use it."""
    orgs = set()
    for pin in pins:
        esc = _escape(pin.module)
        vdir = dest / esc / "@v"
        vdir.mkdir(parents=True, exist_ok=True)
        date = run_git(pin.clone, "log", "-1", "--format=%cI", pin.sha).stdout.strip()
        (vdir / f"{pin.tag}.info").write_text(f'{{"Version":"{pin.tag}","Time":"{date}"}}')
        (vdir / f"{pin.tag}.mod").write_text(run_git(pin.clone, "show", f"{pin.sha}:go.mod").stdout)
        (vdir / f"{pin.tag}.zip").write_bytes(_zip_bytes(pin))
        with (vdir / "list").open("a") as fh:
            fh.write(pin.tag + "\n")
        orgs.add(pin.module.split("/")[1])
        # The file proxy URL-escapes "!" in a path, so serve both spellings.
        alt = dest / esc.replace("!", "%21")
        if "!" in esc and not alt.exists():
            alt.parent.mkdir(parents=True, exist_ok=True)
            alt.symlink_to(dest / esc, target_is_directory=True)
    return {
        "GOFLAGS": "-mod=mod",
        "GOPROXY": f"file://{dest},https://proxy.golang.org",
        "GONOPROXY": "none",
        "GONOSUMDB": ",".join(f"github.com/{o}/*" for o in sorted(orgs)),
    }
