"""Plain helper functions shared by unit tests (fixtures live in conftest.py)."""

from __future__ import annotations

import contextlib
import io
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch


@contextlib.contextmanager
def actions_run(*args: Any, **kwargs: Any) -> Any:
    """Patch ``actions.run`` and route its ``gh`` calls (``run_gh*``) through the same mock.

    The mock sees ``["gh", *args]`` as ``cmd`` either way, so one fake covers both spawn paths.
    """
    with patch("repo_ops_upgrade.actions.run", *args, **kwargs) as mock:

        def checked(gh_args: list[str], *, timeout: float, stdin: str | None = None) -> Any:
            extra = {} if stdin is None else {"stdin": stdin}
            return mock(["gh", *gh_args], Path.cwd(), timeout=timeout, **extra), ""

        with (
            patch("repo_ops_upgrade.actions.run_gh_checked", checked),
            patch("repo_ops_upgrade.actions.run_gh", lambda *a, **k: checked(*a, **k)[0]),
        ):
            yield mock


def held_rule(package: str = "typescript", max_version: str = "6", **overrides: Any) -> Any:
    """A ``HoldRule`` ceiling (importable: non-fixture tests build rules inside patch stacks)."""
    from repo_ops_core.holds import HoldRule

    return HoldRule(package=package, max_version=max_version, **overrides)


def patch_global_holds(*rules: Any) -> Any:
    """Patch the cached global hold list to exactly ``rules``."""
    return patch("repo_ops_core.holds._global_holds_cached", return_value=tuple(rules))


def write_global_hold(tmp_path: Path, **fields: str) -> None:
    """Write ``[[hold]]`` with *fields* to the global config under ``tmp_path/repo-ops``."""
    cfg_dir = tmp_path / "repo-ops"
    cfg_dir.mkdir(exist_ok=True)
    lines = ["[[hold]]", *(f'{key} = "{value}"' for key, value in fields.items())]
    (cfg_dir / "config.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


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


def render(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> str:
    """Call a report printer and return what it wrote to stdout."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn(*args, **kwargs)
    return buf.getvalue()


def completed_proc(returncode: int = 0, stdout: str = "", stderr: str = "") -> Any:
    """A real ``CompletedProcess`` for ``run()`` patches (the make_proc fixture's plain-function twin)."""
    import subprocess

    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)
