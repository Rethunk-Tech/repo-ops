"""Shared stubs for tests that drive ``_run_upgrade_body`` (imported by name, never via conftest)."""

from __future__ import annotations

from typing import Any

import pytest

from repo_ops_upgrade import discovery as disc_mod
from repo_ops_upgrade import orchestration as orch_mod


def stub_discovery(
    monkeypatch: pytest.MonkeyPatch, found: list[Any], bundles: dict[Any, Any]
) -> None:
    """Make discovery yield ``found`` workspaces grouped as ``bundles``, unfiltered and unmerged."""
    monkeypatch.setattr(disc_mod, "discover_all", lambda *a, **kw: found)
    monkeypatch.setattr(orch_mod, "filter_workspaces", lambda f, *a, **kw: f)
    monkeypatch.setattr(disc_mod, "group_by_repo", lambda *a, **kw: bundles)
    monkeypatch.setattr(disc_mod, "merge_action_only_bundles", lambda b, *a, **kw: b)
