from __future__ import annotations

from pathlib import Path

from repo_ops_js.guards import unresolved_targets
from repo_ops_models import Change


def test_unresolved_targets_accepts_resolved_target(
    tmp_path: Path, monkeypatch, make_workspace
) -> None:
    monkeypatch.setattr(
        "repo_ops_js.guards.resolved_version_from_node_modules",
        lambda _path, _name: "2.1.0",
    )
    change = Change("pkg", "1.0.0", "2.0.0")

    assert (
        unresolved_targets(
            make_workspace(tmp_path, ecosystem="node", manager="npm", label="demo"), [change]
        )
        == []
    )


def test_unresolved_targets_reports_ghost_blocked_target(
    tmp_path: Path, monkeypatch, make_workspace
) -> None:
    monkeypatch.setattr(
        "repo_ops_js.guards.resolved_version_from_node_modules",
        lambda _path, _name: "1.9.0",
    )
    change = Change("pkg", "1.0.0", "2.0.0")

    assert unresolved_targets(
        make_workspace(tmp_path, ecosystem="node", manager="npm", label="demo"), [change]
    ) == [(change, "1.9.0")]


def test_unresolved_targets_reports_installed_prerelease_before_stable_target(
    tmp_path: Path, monkeypatch, make_workspace
) -> None:
    monkeypatch.setattr(
        "repo_ops_js.guards.resolved_version_from_node_modules",
        lambda _path, _name: "4.0.0-rc.1",
    )
    change = Change("pkg", "3.0.0", "4.0.0")

    assert unresolved_targets(
        make_workspace(tmp_path, ecosystem="node", manager="npm", label="demo"), [change]
    ) == [(change, "4.0.0-rc.1")]


def test_unresolved_targets_compares_prerelease_identifiers(
    tmp_path: Path, monkeypatch, make_workspace
) -> None:
    monkeypatch.setattr(
        "repo_ops_js.guards.resolved_version_from_node_modules",
        lambda _path, _name: "4.0.0-rc.1",
    )
    change = Change("pkg", "3.0.0", "4.0.0-rc.2")

    assert unresolved_targets(
        make_workspace(tmp_path, ecosystem="node", manager="npm", label="demo"), [change]
    ) == [(change, "4.0.0-rc.1")]


def test_unresolved_targets_skips_empty_and_unknown_targets(
    tmp_path: Path, monkeypatch, make_workspace
) -> None:
    def resolver(_path: Path, _name: str) -> str:
        raise AssertionError("skipped targets must not resolve node_modules")

    monkeypatch.setattr("repo_ops_js.guards.resolved_version_from_node_modules", resolver)

    requested = [
        Change("empty-target", "1.0.0", ""),
        Change("unknown-target", "1.0.0", "?"),
    ]

    assert (
        unresolved_targets(
            make_workspace(tmp_path, ecosystem="node", manager="npm", label="demo"), requested
        )
        == []
    )
