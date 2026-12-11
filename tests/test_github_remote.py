"""github_remote must match the host, not a substring of the URL."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

from repo_ops_core.git import _remote_urls, github_remote, remote_urls


def _init_repo(path: Path) -> Path:
    path.mkdir()
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True)
    return path


def _add_remote(repo: Path, name: str, url: str) -> None:
    subprocess.run(["git", "remote", "add", name, url], cwd=repo, check=True, capture_output=True)


def test_github_remote_rejects_lookalike_hosts(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "r")
    _add_remote(repo, "path", "https://evil.com/github.com/owner/repo.git")
    _add_remote(repo, "sub", "https://github.com.evil.com/owner/repo.git")
    _add_remote(repo, "scp", "git@evil.com:github.com/owner/repo.git")
    assert github_remote(repo) is None

    _add_remote(repo, "origin", "https://github.com/owner/repo.git")
    _remote_urls.cache_clear()  # remotes are read once per run; this test changes them
    got = github_remote(repo)
    assert got is not None
    assert got.startswith("git@github.com:") or urlparse(got).hostname == "github.com"


def test_github_remote_accepts_ssh_forms(tmp_path: Path) -> None:
    scp = _init_repo(tmp_path / "scp")
    _add_remote(scp, "origin", "git@github.com:owner/repo.git")
    assert github_remote(scp) == "git@github.com:owner/repo.git"

    ssh = _init_repo(tmp_path / "ssh")
    _add_remote(ssh, "origin", "ssh://git@github.com/owner/repo.git")
    assert github_remote(ssh) == "ssh://git@github.com/owner/repo.git"


def test_github_remote_is_origin_only(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "r")
    _add_remote(repo, "a-mirror", "git@github.com:stranger/x.git")
    _add_remote(repo, "origin", "git@github.com:Owned/x.git")
    assert github_remote(repo) == "git@github.com:Owned/x.git"
    mirror_only = _init_repo(tmp_path / "m")
    _add_remote(mirror_only, "mirror", "git@github.com:stranger/x.git")
    assert github_remote(mirror_only) is None


def test_remote_urls_reads_origin_and_upstream_in_one_cached_spawn(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "r")
    _add_remote(repo, "origin", "https://github.com/o/r.git")
    _add_remote(repo, "upstream", "https://x/y.git")
    assert remote_urls(repo) == {
        "origin": "https://github.com/o/r.git",
        "upstream": "https://x/y.git",
    }
    with patch("repo_ops_core.git.run_git", side_effect=AssertionError):
        assert github_remote(repo) == "https://github.com/o/r.git"
