"""cache_dir and state_dir follow the XDG rule: a relative value is ignored."""

from __future__ import annotations

from pathlib import Path

import pytest

from repo_ops_core.filesystem import cache_dir, state_dir


def test_absolute_xdg_is_used(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "c"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    assert cache_dir() == tmp_path / "c" / "repo-ops"
    assert state_dir() == tmp_path / "s" / "repo-ops"


def test_relative_or_empty_xdg_falls_back_to_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", "rel/cache")
    monkeypatch.setenv("XDG_STATE_HOME", "")
    assert cache_dir() == tmp_path / ".cache" / "repo-ops"
    assert state_dir() == tmp_path / ".local" / "state" / "repo-ops"
