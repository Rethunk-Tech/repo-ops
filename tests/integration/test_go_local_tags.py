"""Integration: a Go pin behind an unpushed local tag is reported, and ``--local-tags`` takes it.

Real ``go`` and real temp git repos, served by the temporary file proxy (no network
is needed for the leaf module); only the origin-tag lookup is stubbed.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from _git import git

from repo_ops_core import owned
from repo_ops_go import go, localtags
from repo_ops_models import Workspace

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("go") is None, reason="go not on PATH"),
]


def _commit_all(repo: Path, msg: str) -> None:
    git(repo, "add", "-A")
    git(
        repo,
        *("-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"),
        *("commit", "-qm", msg),
    )


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Workspace]:
    roots = tmp_path / "roots"
    leaf = roots / "acme" / "leaf"
    leaf.mkdir(parents=True)
    git(leaf, "init", "-q")
    git(leaf, "remote", "add", "origin", "https://github.com/acme/leaf.git")
    (leaf / "go.mod").write_text("module github.com/acme/leaf\n\ngo 1.21\n")
    (leaf / "leaf.go").write_text("package leaf\n\nconst V = 1\n")
    _commit_all(leaf, "one")
    git(leaf, "tag", "v1.0.0")
    (leaf / "leaf.go").write_text("package leaf\n\nconst V = 2\n")
    _commit_all(leaf, "two")
    git(leaf, "tag", "v1.1.0")

    # Without gate the sandbox keeps only the caches named in the environment, and the fake module
    # stays out of the operator's own cache.
    for var in ("GOMODCACHE", "GOCACHE"):
        monkeypatch.setenv(var, str(tmp_path / var))
    monkeypatch.setattr(owned, "owned_orgs", lambda: {"acme"})
    monkeypatch.setattr(localtags, "clone_roots", lambda: (str(roots),))
    monkeypatch.setattr(localtags, "_on_remote", lambda clone, tag: False)

    app = tmp_path / "app"
    app.mkdir()
    git(app, "init", "-q")
    (app / "go.mod").write_text(
        "module example.com/app\n\ngo 1.21\n\nrequire github.com/acme/leaf v1.0.0\n"
    )
    (app / "main.go").write_text(
        'package main\n\nimport "github.com/acme/leaf"\n\nfunc main() { _ = leaf.V }\n'
    )
    sha = git(leaf, "rev-parse", "v1.0.0^{commit}").strip()
    env = localtags.build_proxy(
        [localtags.LocalPin("github.com/acme/leaf", "", "v1.0.0", sha, leaf)], tmp_path / "seed"
    )
    token = go._extra_env.set({**env, "GOPROXY": env["GOPROXY"].split(",")[0]})
    try:
        assert go._go(["mod", "tidy"], app, 120).returncode == 0
    finally:
        go._extra_env.reset(token)
    _commit_all(app, "app")
    return leaf, Workspace(path=app, ecosystem="go", manager="go", git_repo=app, label="app")


def test_plan_names_the_unpushed_tag_and_apply_takes_it(fleet: tuple[Path, Workspace]) -> None:
    leaf, ws = fleet
    _, behind = go.check_go(ws)
    rows = [(c.name, c.from_ver, c.to) for c in behind if "local tag" in c.to]
    assert rows == [("github.com/acme/leaf", "v1.0.0", "pin behind local tag v1.1.0 (unpushed)")]

    go.set_local_tags(True)
    try:
        go.apply_go(ws)
        taken = go.local_pins_taken()
    finally:
        go.set_local_tags(False)
    sha = git(leaf, "rev-parse", "v1.1.0^{commit}").strip()
    assert [(p.tag, p.sha) for p in taken] == [("v1.1.0", sha)]
    assert "leaf v1.1.0" in (ws.path / "go.mod").read_text()
    assert "github.com/acme/leaf v1.1.0 h1:" in (ws.path / "go.sum").read_text()
    changed = {line[3:] for line in git(ws.path, "status", "--porcelain").splitlines()}
    assert changed == {"go.mod", "go.sum"}


def test_dirty_clone_is_refused(fleet: tuple[Path, Workspace]) -> None:
    leaf, ws = fleet
    (leaf / "leaf.go").write_text("package leaf\n\nconst V = 3\n")
    go.set_local_tags(True)
    try:
        go.apply_go(ws)
        assert go.local_pins_taken() == []
    finally:
        go.set_local_tags(False)
    assert "v1.0.0" in (ws.path / "go.mod").read_text()


def test_subdirectory_module_is_refused(
    fleet: tuple[Path, Workspace], capsys: pytest.CaptureFixture[str]
) -> None:
    assert localtags.local_pins({"github.com/acme/leaf/sub": "v1.0.0"}) == []
    assert "lives in a subdirectory (sub): local tags are not supported" in capsys.readouterr().err
