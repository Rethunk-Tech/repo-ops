"""Post-upgrade remediation hooks for the Python (py) ecosystem.

Gating: every hook checks ``ws.ecosystem == "py"`` first so it is always a
clean no-op for node/go/rust/container workspaces.

Included hooks
--------------
ruff_fix
    Run ``ruff check --fix`` + ``ruff format`` after a dependency bump in a
    project that has a ruff configuration (``ruff.toml`` or ``[tool.ruff]``
    in ``pyproject.toml``).  Skipped when ruff is not configured or when the
    ``ruff`` binary is not installed.
"""

from __future__ import annotations

import shutil
import tomllib
from pathlib import Path
from typing import Any

from repo_ops_core.filesystem import guard_tree_writes
from repo_ops_core.process import run
from repo_ops_models import Workspace
from repo_ops_upgrade_remediations_core.remediations import (
    ApplyResult,
    RemediationHook,
    changed_files_since_head,
    register,
    stderr_tail,
)


def _has_ruff_config(path: Path) -> bool:
    """True when *path* contains a ruff configuration."""
    if (path / "ruff.toml").exists() or (path / ".ruff.toml").exists():
        return True
    pyproject = path / "pyproject.toml"
    if pyproject.exists():
        try:
            return "[tool.ruff]" in pyproject.read_text(encoding="utf-8")
        except OSError:
            return False
    return False


def _ruff_argv(ws: Workspace) -> list[str] | None:
    """The ruff this project locks (its venv, else ``uv tool run``), else the one on PATH, else None.

    A bump that moves ruff changes formatting, so the hook must run the version
    the bump just locked, not whatever the host has. ``uv run`` would fall back
    to the host's ruff when the lock keeps ruff outside the default groups.
    """
    venv_ruff = ws.path / ".venv" / "bin" / "ruff"
    if venv_ruff.is_file():
        return [str(venv_ruff)]
    lock = ws.path / "uv.lock"
    if shutil.which("uv") and lock.is_file():
        try:
            packages = tomllib.loads(lock.read_text(encoding="utf-8")).get("package", [])
        except (OSError, tomllib.TOMLDecodeError):
            packages = []
        for pkg in packages:
            if pkg.get("name") == "ruff" and pkg.get("version"):
                return ["uv", "tool", "run", f"ruff@{pkg['version']}"]
    return ["ruff"] if shutil.which("ruff") else None


def detect_ruff(ws: Workspace, ctx: dict[str, Any]) -> bool:
    """Detect when ruff remediation should run.

    Applies only to Python (``ecosystem == "py"``) workspaces that already
    have a ruff configuration.  The presence of any dependency change is
    sufficient trigger — a version bump may introduce new lint rules or
    formatting requirements that ruff can fix automatically.  Skipped when
    ``ruff`` is not installed.
    """
    if ws.ecosystem != "py":
        return False
    if not _has_ruff_config(ws.path):
        return False
    if _ruff_argv(ws) is None:
        return False  # tool not available — skip, do not fail
    # Only trigger when something actually changed (apply) or when in plan mode
    # with at least one change candidate.
    changes = ctx.get("changes", [])
    return bool(changes)


def report_ruff(ws: Workspace, ctx: dict[str, Any]) -> list[str]:
    return ["REMEDIATE ruff: would run ruff check --fix (auto-fixable lint) + ruff format"]


def ruff_files(ws: Workspace) -> list[str]:
    """Workspace-relative ``.py`` paths ruff wrote (or would write), vs HEAD."""
    changed = changed_files_since_head(ws, (".py",))
    if not changed:
        return []
    out: list[str] = []
    for abs_s in changed:
        try:
            out.append(str(Path(abs_s).relative_to(ws.path)))
        except ValueError:
            continue
    return out


def apply_ruff(ws: Workspace, ctx: dict[str, Any]) -> ApplyResult:
    """Run ``ruff check --fix`` then ``ruff format`` in the workspace root."""
    if not guard_tree_writes(ws.git_repo, "ruff", ws.path):
        return True, "ruff (skipped: a link resolves outside the repo)"
    ruff = _ruff_argv(ws) or ["ruff"]
    fix_proc = run(
        [*ruff, "check", "--fix", "."], ws.path, timeout=120, network=False, scrub_auth=True
    )
    fmt_proc = run([*ruff, "format", "."], ws.path, timeout=120, network=False, scrub_auth=True)
    if fix_proc.returncode == 0 and fmt_proc.returncode == 0:
        return True, "ruff check --fix && ruff format (ok)"
    err_parts: list[str] = []
    if fix_proc.returncode != 0:
        err_parts.append(f"check --fix: {stderr_tail(fix_proc.stderr or fix_proc.stdout or '')}")
    if fmt_proc.returncode != 0:
        err_parts.append(f"format: {stderr_tail(fmt_proc.stderr or fmt_proc.stdout or '')}")
    return False, f"ruff (failed: {'; '.join(err_parts)})"


REMEDIATIONS: list[RemediationHook] = [
    RemediationHook("ruff_fix", detect_ruff, report_ruff, apply_ruff, files=ruff_files),
]

# Register all Python hooks in the global cross-ecosystem registry on import.
for _hook in REMEDIATIONS:
    register(_hook)
