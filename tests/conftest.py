"""Shared pytest fixtures for the top-level test suite.

Isolates the persistent state store: ``process_workspace`` records
behind-latest history through ``repo_ops_core.state`` (atexit-flushed to
``$XDG_CACHE_HOME/repo-ops/state.json``), so without a per-test cache dir
any test driving it would pollute the developer's real state file.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from repo_ops_core.holds import clear_hold_caches
from repo_ops_go import vulndb
from repo_ops_models.models import Change, Workspace
from repo_ops_upgrade.submodules import SubmoduleLink, _clear_submodule_tag_cache


@pytest.fixture
def make_change() -> Any:
    """Factory fixture: build a ``Change`` for tests that only care about ``.name``.

    Same conftest/fixture-not-import rationale as ``make_workspace`` above.
    """

    def _factory(name: str, from_ver: str = "1.0.0", to: str = "2.0.0") -> Change:
        return Change(name=name, from_ver=from_ver, to=to)

    return _factory


@pytest.fixture
def make_proc() -> Any:
    """Factory fixture: a real ``subprocess.CompletedProcess`` for ``run()`` patches.

    Stands in for what ``run()`` actually returns — a hand-rolled
    ``MagicMock``/``type()`` shim only coincidentally has the right shape
    and drifts silently if the code under test starts reading another
    ``CompletedProcess`` attribute.
    """

    def _factory(
        returncode: int = 0, stdout: str = "", stderr: str = ""
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)

    return _factory


@pytest.fixture
def init_git_repo() -> Any:
    """Factory fixture: ``git init`` + a throwaway committer identity.

    Same conftest/fixture-not-import rationale as ``make_workspace`` above.

    With ``commit=True``, also stages and commits *filename* and returns the
    resulting HEAD SHA; otherwise returns ``None``. The committer identity is
    always configured (even when the caller never commits) because it is
    cheap and lets a test add its own commit later without repeating it.
    """

    def _factory(
        path: Path,
        *,
        commit: bool = False,
        filename: str = "README.md",
        content: str = "init\n",
    ) -> str | None:
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q"], cwd=path, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "test"],
            cwd=path,
            check=True,
            capture_output=True,
        )
        if not commit:
            return None
        (path / filename).write_text(content, encoding="utf-8")
        subprocess.run(["git", "add", filename], cwd=path, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", "init"],
            cwd=path,
            check=True,
            capture_output=True,
        )
        return subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    return _factory


@pytest.fixture(autouse=True)
def _clear_submodule_cache() -> Iterator[None]:
    """The in-process submodule tag cache must not leak between tests."""
    _clear_submodule_tag_cache()
    yield
    _clear_submodule_tag_cache()


@pytest.fixture
def make_submodule_link() -> Any:
    """Factory fixture: a ``SubmoduleLink`` for ``tmp_path/<path>`` under ``tmp_path``."""

    def _factory(
        root: Path, *, path: str = "sub", url: str = "https://example.com/sub.git"
    ) -> SubmoduleLink:
        git_repo = (root / path).resolve()
        git_repo.mkdir(parents=True, exist_ok=True)
        return SubmoduleLink(path=path, git_repo=git_repo, parent=root.resolve(), url=url)

    return _factory


@pytest.fixture
def make_tags_proc(make_proc: Any) -> Any:
    """Factory fixture: the ``gh`` tags listing, one ``name sha`` (or name) line each."""

    def _factory(*lines: str) -> subprocess.CompletedProcess[str]:
        return make_proc(stdout="\n".join(lines) + "\n")

    return _factory


@pytest.fixture
def write_workflow() -> Any:
    """Factory fixture: write ``<root>/.github/workflows/ci.yml`` and return its path."""

    def _factory(root: Path, content: str) -> Path:
        wf_dir = root / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        wf = wf_dir / "ci.yml"
        wf.write_text(content, encoding="utf-8")
        return wf

    return _factory


@pytest.fixture
def gh_run() -> Any:
    """Context-manager factory: ``gh`` is on PATH and ``actions.run`` returns ``proc``."""

    @contextlib.contextmanager
    def _ctx(proc: Any) -> Iterator[Any]:
        with (
            patch("repo_ops_upgrade.actions.shutil.which", return_value="/usr/bin/gh"),
            patch("repo_ops_upgrade.actions.run", return_value=proc) as run_mock,
        ):
            yield run_mock

    return _ctx


@pytest.fixture
def make_workspace() -> Any:
    """Factory fixture: build a ``Workspace`` with common test defaults.

    A plain module-level helper would collide at import time with the other
    ``conftest.py`` under ``tests/integration`` (both resolve to the bare
    name ``conftest``, and whichever loads last wins in ``sys.modules``) —
    so this is exposed as a fixture instead; tests take ``make_workspace``
    as a parameter rather than importing it.

    Call as ``make_workspace(tmp_path, **overrides)`` — any ``Workspace``
    field can be overridden by keyword; ``path``/``git_repo`` default to the
    first positional argument.
    """

    def _factory(root: Path, **overrides: Any) -> Workspace:
        fields: dict[str, Any] = {
            "path": root,
            "ecosystem": "node",
            "manager": "npm",
            "git_repo": root,
            "label": "test",
        }
        fields.update(overrides)
        return Workspace(**fields)

    return _factory


@pytest.fixture
def root_npm_repo(init_git_repo: Any) -> Any:
    """Factory fixture: a git repo whose root is a bare npm package (uncommitted)."""

    def _factory(path: Path) -> None:
        init_git_repo(path)
        (path / "package.json").write_text(
            '{"name":"root","packageManager":"npm@10.0.0"}', encoding="utf-8"
        )
        (path / "package-lock.json").write_text("{}", encoding="utf-8")

    return _factory


@pytest.fixture
def isolated_hold_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Point the global hold config at ``tmp_path`` and drop the process cache.

    ``_global_holds_cached``/``_repo_holds_cached`` are ``@cache``d for the
    process lifetime, so without this every test after the first would keep
    reusing whatever the first one loaded.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    clear_hold_caches()
    yield
    clear_hold_caches()


@pytest.fixture
def make_container_workspace(make_workspace: Any) -> Any:
    """Factory fixture: ``make_workspace`` preset to the container ecosystem."""

    def _factory(root: Path, **overrides: Any) -> Workspace:
        return make_workspace(
            root, **{"ecosystem": "container", "manager": "container", "label": "", **overrides}
        )

    return _factory


@pytest.fixture(autouse=True)
def _no_repo_holds(request: pytest.FixtureRequest) -> Iterator[None]:
    """Patch away repo-level hold overrides for any module defining ``_REPO_HOLDS_CACHE``.

    Each ecosystem's holds tests patch a different ``<pkg>._repo_holds_cached``
    target (already a module-level constant in every such file, reused
    elsewhere in the same module); this fixture reads that constant off the
    test module itself so one shared autouse fixture covers all of them
    instead of an identical 3-line copy per file. A module with no such
    constant is unaffected (no-op) — most test modules don't define one.
    """
    target = getattr(request.module, "_REPO_HOLDS_CACHE", None)
    if target is None:
        yield
        return
    with patch(target, return_value=()):
        yield


@pytest.fixture(scope="session")
def _signing_gitconfig(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A git config with a throwaway SSH signing key, so ``git commit -S`` works anywhere, CI included."""
    home = tmp_path_factory.mktemp("git-signing")
    key = home / "signing_ed25519"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "repo-ops-tests", "-f", str(key)],
        check=True,
    )
    config = home / "gitconfig"
    config.write_text(
        "[user]\n\tname = test\n\temail = test@example.com\n"
        f"\tsigningkey = {key}.pub\n"
        "[gpg]\n\tformat = ssh\n"
        "[init]\n\tdefaultBranch = main\n",
        encoding="utf-8",
    )
    return config


@pytest.fixture(autouse=True)
def _isolate_git_config(_signing_gitconfig: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every git call in a test reads the test config, never the operator's own."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(_signing_gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture(autouse=True)
def _fresh_process_facts() -> Iterator[None]:
    """The sandbox asks gate, uv and systemd-run once per process; a test sets its own answers."""
    from repo_ops_core import process

    for fact in (process._gate_isolate_env, process._uv_tool_dir, process._no_expand_flag):
        fact.cache_clear()
    yield


OWNED_ORGS = [
    "Rethunk-Tech",
    "Rethunk-AI",
    "Albino-Geek-Services",
    "Citadel-Inc",
    "PeleOs-LLC",
    "AlbinoGeek",
    "LethalModding",
    "Totative",
]


@pytest.fixture(autouse=True)
def _isolate_state_store(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Point the XDG cache (and thus the repo-ops state store) at a tmp dir.

    Tests that care about the store's location still override
    ``XDG_CACHE_HOME`` themselves; this just guarantees no test ever reads
    or flushes into the real ``~/.cache/repo-ops/state.json``. The module's
    in-memory cache is also reset — the path redirect alone would let one
    test's loaded state leak into the next via ``_CACHE``.
    """
    from repo_ops_core import state as state_mod

    state_mod._CACHE = None
    state_mod._DIRTY = False
    state_mod._BEHIND_RUN_SEEN.clear()
    state_mod._TOUCHED.clear()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    # Same reasoning for the config dir: the operator's real
    # ~/.config/repo-ops/config.toml must never reach a test's settings.
    # Outside tmp_path: a test's repo is tmp_path and the file would dirty it.
    xdg_config = tmp_path_factory.mktemp("xdg-config")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_config))
    # owned_orgs has no built-in list; tests that exercise a missing key rewrite this file.
    cfg = xdg_config / "repo-ops" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text(f"owned_orgs = {OWNED_ORGS!r}\n".replace("'", '"'))
    # Every plan/apply writes a run dir under XDG_STATE_HOME.
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    # gate exports its own state dir, which outranks XDG_STATE_HOME and is shared by every test.
    monkeypatch.delenv("GATE_STATE_DIR", raising=False)


@pytest.fixture
def run_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Pin the run dir plan/apply write their log and report.json into."""
    d = tmp_path / "run"
    d.mkdir()
    monkeypatch.setattr("repo_ops_upgrade.run.new_run_dir", lambda _command: d)
    return d


@pytest.fixture(autouse=True)
def _never_real_roots(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test that scans without naming its roots must fail, not walk the operator's fleet.

    Root discovery shells out to the real ``bosun roots`` (or the built-in list
    under ``/usr/local/src``); a test that wants default roots patches
    ``repo_ops_core.cli.default_roots`` itself.
    """

    def _refuse() -> list[str]:
        raise AssertionError("test reached real root discovery; pass explicit roots")

    monkeypatch.setattr("repo_ops_core.cli.default_roots", _refuse)


@pytest.fixture(autouse=True)
def _disable_ambient_color() -> Iterator[None]:
    """Neutralise colour-forcing env so help-text assertions are deterministic.

    Python 3.14's argparse colourises usage output and honours ``FORCE_COLOR``,
    so a developer whose terminal exports it sees ANSI-wrapped help while CI
    sees plain text, and substring assertions pass in one place and fail in the
    other.
    """
    names = ("FORCE_COLOR", "CLICOLOR_FORCE", "COLORTERM", "NO_COLOR")
    before = {k: os.environ[k] for k in names if k in os.environ}
    for name in names:
        os.environ.pop(name, None)
    os.environ["NO_COLOR"] = "1"
    try:
        yield
    finally:
        for name in names:
            os.environ.pop(name, None)
        os.environ.update(before)


@pytest.fixture
def upgrade_args() -> Any:
    """Build real plan/apply args from the parser, so tests cannot drift from it.

    Defaults to ``jobs=1`` and no verify/commit (a unit test of the run body
    should not shell out to gates or git); pass overrides to change any field.
    """
    from repo_ops_core.cli import build_upgrade_parser

    def _build(**overrides: Any) -> Any:
        args = build_upgrade_parser(apply=True).parse_args([])
        args.jobs = 1
        args.no_verify = True
        args.no_commit = True
        for key, value in overrides.items():
            setattr(args, key, value)
        return args

    return _build


class _FakeRun:
    """A ``run()`` stand-in that records each argv in ``calls`` and succeeds.

    ``gate --json`` answers with one declared gate, ``test``.
    """

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.kwargs: list[dict[str, Any]] = []

    def __call__(
        self, cmd: list[str], *args: Any, **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(cmd))
        self.kwargs.append(kwargs)
        stdout = ""
        if cmd == ["gate", "--json", "record"]:
            stdout = '{"fresh": true, "reason": null}'
        elif cmd[:2] == ["gate", "--json"]:
            stdout = '{"gates": [{"name": "test"}]}'
        return subprocess.CompletedProcess(list(cmd), 0, stdout=stdout, stderr="")


@pytest.fixture
def fake_run() -> _FakeRun:
    """Patch target for ``run()`` when a test only needs the commands it issued.

    The ~100 local ``fake_run`` definitions left in tests script per-command
    output; folding them into a scripted fixture was measured and declined.
    """
    return _FakeRun()


@pytest.fixture
def gate_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every binary ``verify`` looks up, ``gate`` included, resolve on PATH."""
    monkeypatch.setattr("repo_ops_upgrade.verify.shutil.which", lambda name: f"/usr/bin/{name}")


@pytest.fixture(autouse=True)
def _offline_pm_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the packageManager pin remediation off the npm registry."""
    monkeypatch.setattr(
        "repo_ops_upgrade_remediations_js.remediations._pm_registry_latest", lambda name: None
    )


@pytest.fixture(autouse=True)
def _offline_go_vulndb(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep Go upgrade screening off vuln.go.dev: no advisories unless a test supplies them."""
    monkeypatch.setattr("repo_ops_go.vulndb._fetch_json", lambda url: [])
    vulndb._module_advisories.cache_clear()
    vulndb._affected_ranges.cache_clear()


@pytest.fixture(autouse=True)
def _offline_toolchains(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep toolchain pin lookups off the network."""
    monkeypatch.setattr("repo_ops_upgrade.toolchains._fetch", lambda url: None)


@pytest.fixture(autouse=True)
def _fresh_isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start each test without the seeded tool config an earlier test in this worker isolated."""
    monkeypatch.setattr("repo_ops_core.process._ISOLATED_ENV", {})


@pytest.fixture(autouse=True)
def _no_registry_ceiling_lookup() -> Iterator[None]:
    """Hold ceilings resolve through the npm registry; tests name the answer when they need one."""
    with patch("repo_ops_js.holds.ceiling_version", return_value=None):
        yield


@pytest.fixture(autouse=True)
def _no_live_tag_prefetch(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test never runs the GitHub tag-info graphql prefetch."""
    monkeypatch.setattr("repo_ops_upgrade.actions.prefetch_tag_info", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _no_live_fork_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test never asks GitHub whether a fixture origin is a fork."""
    monkeypatch.setattr(
        "repo_ops_core.owned.gh_fork_lookup", lambda slugs: dict.fromkeys(slugs, False)
    )


@pytest.fixture
def isolated_hold_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Point the global hold config at a tmp dir and drop the process cache.

    ``_global_holds_cached``/``_repo_holds_cached`` are ``@cache``d for the
    process lifetime, so without this every test after the first would keep
    reusing whatever the first one loaded.
    """
    from repo_ops_core.holds import clear_hold_caches

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    clear_hold_caches()
    yield
    clear_hold_caches()


def held_rule(package: str = "typescript", max_version: str = "6", **overrides: Any) -> Any:
    """A ``HoldRule`` ceiling (importable: non-fixture tests build rules inside patch stacks)."""
    from repo_ops_core.holds import HoldRule

    return HoldRule(package=package, max_version=max_version, **overrides)


def patch_global_holds(*rules: Any) -> Any:
    """Patch the cached global hold list to exactly ``rules``."""
    return patch("repo_ops_core.holds._global_holds_cached", return_value=tuple(rules))


def make_bundle(
    tmp_path: Path,
    *,
    label: str = "demo",
    workspaces: list[Any] | None = None,
    actions: list[Any] | None = None,
    workflows_scanned: int = 0,
) -> Any:
    """A ``RepoBundle`` rooted at ``tmp_path`` (importable: called from helpers, not just tests)."""
    from repo_ops_models import RepoBundle

    return RepoBundle(
        git_repo=tmp_path,
        label=label,
        workspaces=workspaces or [],
        actions=actions or [],
        actions_workflows_scanned=workflows_scanned,
    )
