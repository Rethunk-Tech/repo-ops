"""Git helpers shared by repo-ops commands."""

from __future__ import annotations

import functools
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlparse

from repo_ops_core.constants import GIT_TIMEOUT


def run_git(
    repo: Path | str,
    *args: str,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    repo_path = Path(repo)
    if not repo_path.is_dir():
        msg = f"git -C target is not a directory: {repo_path}"
        raise FileNotFoundError(msg)
    effective_timeout = timeout if timeout is not None else GIT_TIMEOUT
    # Paths come from the filesystem, so a directory named like `:(top)` must not read as pathspec magic.
    effective_env = {**os.environ, **(env or {}), "GIT_LITERAL_PATHSPECS": "1"}
    return subprocess.run(
        ["git", "-C", str(repo_path), *args],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=effective_timeout,
        env=effective_env,
    )


def git_repo_for(path: Path) -> Path | None:
    cur = path.resolve()
    for parent in [cur, *cur.parents]:
        if (parent / ".git").exists():
            return parent
    return None


def git_common_dir(repo: Path | str) -> str | None:
    repo_path = Path(repo)
    proc = run_git(repo_path, "rev-parse", "--git-common-dir")
    if proc.returncode != 0:
        return None
    raw = proc.stdout.strip()
    if not raw:
        return None
    common = Path(raw)
    if not common.is_absolute():
        common = repo_path / common
    return os.path.realpath(str(common))


def head_detached(repo: Path | str) -> bool:
    """True when *repo* has no branch checked out."""
    return run_git(repo, "symbolic-ref", "-q", "HEAD", timeout=30).returncode != 0


def is_submodule_checkout(repo: Path | str) -> bool:
    """True when *repo* is a submodule's working tree (its superproject names it)."""
    proc = run_git(repo, "rev-parse", "--show-superproject-working-tree", timeout=30)
    return proc.returncode == 0 and bool(proc.stdout.strip())


def is_git_dirty(repo: Path | str) -> bool:
    """True when the worktree has any unstaged or uncommitted changes.

    Uncommitted work inside a submodule is the child's own state (it gets its
    own dirty check); counting it here would skip an umbrella parent whenever a
    child had just been upgraded in the same run. Moved gitlinks still count.
    """
    try:
        proc = run_git(repo, "status", "--porcelain", "--ignore-submodules=dirty", timeout=30)
        if proc.returncode != 0 or proc.stdout.strip():
            return True
        # A rebase, merge, cherry-pick, revert or bisect can stop on a clean
        # tree; a commit made then lands inside the operator's operation.
        markers = run_git(
            repo,
            "rev-parse",
            *(a for m in _OPERATION_MARKERS for a in ("--git-path", m)),
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return True
    if markers.returncode != 0:
        return True
    return any((Path(repo) / p).exists() for p in markers.stdout.splitlines())


_OPERATION_MARKERS = (
    "rebase-merge",
    "rebase-apply",
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "BISECT_LOG",
)


def repo_label(repo: Path | str, roots: list[str]) -> str:
    repo_path = Path(repo).resolve()
    home = Path.home().resolve()
    for root in roots:
        root_path = Path(root).resolve()
        try:
            rel = repo_path.relative_to(root_path)
            if str(rel) == ".":
                return (
                    f"~/{repo_path.relative_to(home)}"
                    if repo_path.is_relative_to(home)
                    else repo_path.name
                )
            return str(rel)
        except ValueError:
            continue
    try:
        return f"~/{repo_path.relative_to(home)}"
    except ValueError:
        return str(repo_path)


@functools.cache
def _remote_urls(repo: str) -> tuple[tuple[str, str], ...]:
    # `git remote -v` (unlike `git config`) applies url.<base>.insteadOf rewriting.
    proc = run_git(repo, "remote", "-v")
    urls: dict[str, str] = {}
    for line in proc.stdout.splitlines() if proc.returncode == 0 else []:
        name, _, rest = line.partition("\t")
        url, _, kind = rest.rpartition(" ")
        if kind == "(fetch)" and name in ("origin", "upstream") and url.strip():
            urls[name] = url.strip()
    return tuple(urls.items())


def remote_urls(repo: Path | str) -> dict[str, str]:
    """``origin`` and ``upstream`` fetch URLs of *repo* that are set, one cached git spawn."""
    return dict(_remote_urls(str(repo)))


def github_remote(repo: Path | str) -> str | None:
    """Return the github.com URL of *repo*'s origin, or None.

    Only origin: the ownership gate vets origin, so a mirror remote must never
    name the repo a sweep acts on.
    """
    url = remote_urls(repo).get("origin", "")
    if url.startswith("git@github.com:") or urlparse(url).hostname == "github.com":
        return url
    return None


def github_owner_repo(remote_url: str) -> str | None:
    """Parse ``owner/repo`` from a github.com remote URL (HTTPS, SSH, or ssh://)."""
    m = re.search(r"github\.com(?::\d+)?[:/]([^/]+/[^/\s]+?)(?:\.git)?/?$", remote_url)
    return m.group(1) if m else None
