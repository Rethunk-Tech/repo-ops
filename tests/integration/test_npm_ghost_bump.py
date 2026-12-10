"""Integration test: npm and pnpm ghost-bump guard.

Exercises ``assert_targets_resolved`` against a real ``node_modules`` directory
populated by ``npm install``.  The guard is the core of the ghost-bump fix; this
test confirms it reads the real installed version from disk and raises when the
installed version is behind the requested target.

We call ``assert_targets_resolved`` directly with the Change that npm "would have"
attempted, because npm (unlike bun) has no ``overrides`` mechanism that lets
``npm update`` exit 0 while leaving node_modules behind.  Mocking the package
manager itself is explicitly disallowed (it defeats the tier's purpose); mocking
only the *reported target* while keeping the real node_modules read is the correct
integration boundary for npm.

pnpm v9+ reads override pins from ``pnpm-workspace.yaml`` (the root
``package.json`` also carries ``pnpm.overrides``); with an override active
``pnpm outdated`` reports ``wanted == current``, so ``apply_pnpm`` plans no bump and
the unit tier in ``tests/test_pnpm_apply.py`` covers the apply wiring.

Network: ~1 small package download (is-odd, no install scripts).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import IS_ODD_PIN, ghost_workspace, read_is_odd_version

from repo_ops_js.guards import assert_targets_resolved

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("manager", ["npm", "pnpm"])
def test_guard_fires_when_node_modules_behind_target(
    manager: str,
    request: pytest.FixtureRequest,
    is_odd_ghost_change,
) -> None:
    """assert_targets_resolved raises ghost-bump when node_modules has old version."""
    root: Path = request.getfixturevalue(f"{manager}_ghost_root")
    installed_ver = read_is_odd_version(root)
    assert installed_ver == IS_ODD_PIN, f"pre-condition: {manager} installed exact pin"

    ws = ghost_workspace(root, manager=manager, label=f"{manager}-ghost-test")

    with pytest.raises(RuntimeError, match="ghost bump"):
        assert_targets_resolved(ws, is_odd_ghost_change, manager=manager)
