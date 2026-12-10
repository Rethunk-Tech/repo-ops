"""The ghost-bump guard wired into npm/pnpm/bun apply: when it must stay quiet."""

from __future__ import annotations

import importlib
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from repo_ops_models import Change

_RESOLVER_PATH = "repo_ops_js.guards.resolved_version_from_node_modules"

# manager -> (module, apply fn, the outdated/check fn apply asks what to bump)
_MANAGERS = {
    "npm": ("repo_ops_js_npm.npm", "apply_npm", "_npm_outdated"),
    "pnpm": ("repo_ops_js_pnpm.pnpm", "apply_pnpm", "_pnpm_outdated"),
    "bun": ("repo_ops_js_bun.bun", "apply_bun", "check_bun"),
}


def _fake_run_ok(cmd, cwd, timeout=600, env=None):
    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


def _apply_with_resolved(manager: str, tmp_path: Path, make_workspace: Any, resolved: str | None):
    module, apply_name, outdated = _MANAGERS[manager]
    apply = getattr(importlib.import_module(module), apply_name)
    ws = make_workspace(tmp_path, ecosystem="node", manager=manager, label="demo")
    with (
        patch(f"{module}.run", _fake_run_ok),
        patch(f"{module}.{outdated}", return_value=([Change("zod", "3.25.76", "4.0.0")], [])),
        patch(_RESOLVER_PATH, return_value=resolved),
    ):
        apply(ws)  # must not raise


@pytest.mark.parametrize("manager", _MANAGERS)
@pytest.mark.parametrize("resolved", ["4.0.0", "4.1.0", None])
def test_apply_guard_stays_quiet_unless_resolved_is_behind_target(
    manager: str, resolved: str | None, tmp_path: Path, make_workspace: Any
) -> None:
    """Resolved at/above the target is a real upgrade; no resolver answer skips the guard."""
    _apply_with_resolved(manager, tmp_path, make_workspace, resolved)
