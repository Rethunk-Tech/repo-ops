"""targeted_bump_behind for npm and pnpm: a landed bump is kept, anything else is reverted."""

from __future__ import annotations

import importlib
import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from repo_ops_models import Change

_RESOLVER_PATH = "repo_ops_lockfiles.snapshots.resolved_version_from_node_modules"

# manager -> (module, lockfile, package, old, new, command that installs the target)
_MANAGERS = {
    "npm": (
        "repo_ops_js_npm.npm",
        "package-lock.json",
        "react",
        ("18.0.0", "19.0.0"),
        lambda cmd: "install" in cmd and "react@latest" in " ".join(cmd),
    ),
    "pnpm": (
        "repo_ops_js_pnpm.pnpm",
        "pnpm-lock.yaml",
        "vue",
        ("3.0.0", "4.0.0"),
        lambda cmd: cmd[:3] == ["pnpm", "update", "--latest"],
    ),
}


@pytest.mark.parametrize("manager", _MANAGERS)
@pytest.mark.parametrize(
    ("install_rc", "resolved", "lands"),
    [
        pytest.param(0, "new", True, id="moves-the-gap"),
        pytest.param(1, None, False, id="reverts-when-install-fails"),
        pytest.param(0, "old", False, id="reverts-ghost-bump"),
        pytest.param(0, None, False, id="reverts-when-resolver-returns-none"),
    ],
)
def test_targeted_bump(
    manager: str,
    install_rc: int,
    resolved: str | None,
    lands: bool,
    tmp_path: Path,
    make_workspace: Any,
) -> None:
    module, lockfile, pkg, (old, new), is_install = _MANAGERS[manager]
    targeted_bump_behind = importlib.import_module(module).targeted_bump_behind
    behind = [Change(pkg, old, new)]
    (tmp_path / "package.json").write_text(
        json.dumps({"dependencies": {pkg: f"^{old}"}}), encoding="utf-8"
    )
    (tmp_path / lockfile).write_text("{}", encoding="utf-8")
    original_lock = (tmp_path / lockfile).read_bytes()

    def run(cmd, cwd, timeout=600, env=None):
        rc = install_rc if is_install(cmd) else 0
        if lands and is_install(cmd):
            (tmp_path / "node_modules" / pkg).mkdir(parents=True, exist_ok=True)
            (tmp_path / "node_modules" / pkg / "package.json").write_text(
                json.dumps({"version": new}), encoding="utf-8"
            )
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="")

    ws = make_workspace(tmp_path, ecosystem="node", manager=manager, label="demo")
    resolved_version = {"new": new, "old": old, None: None}[resolved]
    with (
        patch(f"{module}.run", side_effect=run),
        patch(_RESOLVER_PATH, return_value=resolved_version),
    ):
        applied, still_behind = targeted_bump_behind(ws, behind)

    assert applied == (behind if lands else [])
    assert still_behind == ([] if lands else behind)
    if not lands:
        assert (tmp_path / lockfile).read_bytes() == original_lock
