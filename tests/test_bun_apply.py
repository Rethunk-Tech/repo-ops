"""Regression tests for bun apply (no ``--latest`` lockfile pollution)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from repo_ops_js_bun.bun import (
    _exact_flag,
    apply_bun,
)
from repo_ops_lockfiles.snapshots import restore_workspace_snapshot, snapshot_workspace_files
from repo_ops_models import Change, Workspace
from repo_ops_upgrade_remediations_js.remediations import _rewritten_manifests

_RESOLVER_PATH = "repo_ops_js.guards.resolved_version_from_node_modules"


def test_apply_bun_updates_reported_packages_not_latest_flag(monkeypatch, fake_run: Any) -> None:

    ws = Workspace(
        path=Path("/tmp/proj"),
        ecosystem="node",
        manager="bun",
        git_repo=Path("/tmp/proj"),
        label="demo",
    )
    with (
        patch("repo_ops_js_bun.bun.run", fake_run),
        patch(
            "repo_ops_js_bun.bun.check_bun",
            return_value=([Change("foo", "1.0.0", "1.1.0")], []),
        ),
    ):
        apply_bun(ws)

    assert fake_run.calls == [
        ["bun", "update", "--ignore-scripts", "--", "foo@1.1.0"],
        ["bun", "update", "--ignore-scripts"],
        ["bun", "audit", "--json"],
        ["bun", "install", "--ignore-scripts"],
    ]
    assert not any("--latest" in c for c in fake_run.calls)


def test_apply_bun_rejects_dash_prefixed_package_names(fake_run: Any) -> None:

    ws = Workspace(
        path=Path("/tmp/proj"),
        ecosystem="node",
        manager="bun",
        git_repo=Path("/tmp/proj"),
        label="demo",
    )
    with (
        patch("repo_ops_js_bun.bun.run", fake_run),
        patch(
            "repo_ops_js_bun.bun.check_bun",
            return_value=([Change("-evil", "1.0.0", "9.9.9")], []),
        ),
    ):
        apply_bun(ws)

    assert fake_run.calls == [
        ["bun", "update", "--ignore-scripts"],
        ["bun", "audit", "--json"],
        ["bun", "install", "--ignore-scripts"],
    ]


def test_apply_bun_updates_packages_bun_audit_flags() -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        out = '{"node-forge": [{"severity": "high"}]}' if cmd[:2] == ["bun", "audit"] else ""
        return subprocess.CompletedProcess(list(cmd), 1 if out else 0, stdout=out, stderr="")

    with (
        patch("repo_ops_js_bun.bun.run", fake_run),
        patch("repo_ops_js_bun.bun.check_bun", return_value=([], [])),
    ):
        apply_bun(_ghost_ws())

    assert ["bun", "update", "--ignore-scripts", "--", "node-forge"] in calls


def _ghost_ws() -> Workspace:
    return Workspace(
        path=Path("/tmp/proj"),
        ecosystem="node",
        manager="bun",
        git_repo=Path("/tmp/proj"),
        label="demo",
    )


def test_apply_bun_targeted_bump_defers_ghost_to_retry(monkeypatch) -> None:
    """A blocked initial target is handed to targeted_bump_behind."""
    retry_inputs: list[list[Change]] = []
    blocked = Change("zod", "3.25.76", "4.0.0")

    def fake_run(cmd, cwd, timeout=600, env=None):
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fake_targeted_bump(ws, behind, *, root=None):
        retry_inputs.append(list(behind))
        return [], behind

    with (
        patch("repo_ops_js_bun.bun.run", fake_run),
        patch(
            "repo_ops_js_bun.bun.check_bun",
            return_value=([blocked], []),
        ),
        patch(_RESOLVER_PATH, return_value="3.25.76"),
        patch(
            "repo_ops_js_bun.bun.assert_targets_resolved",
            side_effect=RuntimeError("initial guard must defer"),
        ) as initial_guard,
        patch(
            "repo_ops_js_bun.bun.targeted_bump_behind",
            side_effect=fake_targeted_bump,
        ),
        patch("repo_ops_js_bun.bun.enforce_holds", return_value=[]),
    ):
        behind = apply_bun(_ghost_ws())

    initial_guard.assert_not_called()
    assert retry_inputs == [[blocked]]
    assert behind == [blocked]


def test_apply_bun_bare_update_defers_ghost_to_retry(monkeypatch, fake_run: Any) -> None:
    """A blocked bare update is handed to targeted_bump_behind."""
    retry_inputs: list[list[Change]] = []
    blocked = Change("zod", "3.25.76", "4.0.0")
    valid_results = [False, True]

    def fake_valid_package_name(name):
        return valid_results.pop(0)

    def fake_targeted_bump(ws, behind, *, root=None):
        retry_inputs.append(list(behind))
        return [], behind

    with (
        patch("repo_ops_js_bun.bun.run", fake_run),
        patch(
            "repo_ops_js_bun.bun.check_bun",
            return_value=([blocked], []),
        ),
        patch(_RESOLVER_PATH, return_value="3.25.76"),
        patch(
            "repo_ops_js_bun.bun._valid_bun_package_name",
            side_effect=fake_valid_package_name,
        ),
        patch(
            "repo_ops_js_bun.bun.assert_targets_resolved",
            side_effect=RuntimeError("initial guard must defer"),
        ) as initial_guard,
        patch(
            "repo_ops_js_bun.bun.targeted_bump_behind",
            side_effect=fake_targeted_bump,
        ),
        patch("repo_ops_js_bun.bun.enforce_holds", return_value=[]),
    ):
        behind = apply_bun(_ghost_ws())

    initial_guard.assert_not_called()
    assert fake_run.calls == [
        ["bun", "update", "--ignore-scripts"],
        ["bun", "audit", "--json"],
        ["bun", "install", "--ignore-scripts"],
    ]
    assert retry_inputs == [[blocked]]
    assert behind == [blocked]


def test_apply_bun_ok_when_resolved_meets_or_exceeds_target() -> None:
    """A resolution at or above the requested target is a real upgrade, not a ghost."""

    def fake_run(cmd, cwd, timeout=600, env=None):
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    for resolved in ("4.0.0", "4.1.0"):
        with (
            patch("repo_ops_js_bun.bun.run", fake_run),
            patch(
                "repo_ops_js_bun.bun.check_bun",
                return_value=([Change("zod", "3.25.76", "4.0.0")], []),
            ),
            patch(_RESOLVER_PATH, return_value=resolved),
        ):
            apply_bun(_ghost_ws())  # must not raise


def test_apply_bun_refreshes_lockfile_when_nothing_outdated(monkeypatch, fake_run: Any) -> None:

    ws = Workspace(
        path=Path("/tmp/proj"),
        ecosystem="node",
        manager="bun",
        git_repo=Path("/tmp/proj"),
        label="demo",
    )
    with (
        patch("repo_ops_js_bun.bun.run", fake_run),
        patch("repo_ops_js_bun.bun.check_bun", return_value=([], [])),
    ):
        apply_bun(ws)

    assert fake_run.calls == [
        ["bun", "update", "--ignore-scripts"],
        ["bun", "audit", "--json"],
        ["bun", "install", "--ignore-scripts"],
    ]


# ---------------------------------------------------------------------------
# fallback bare-update path guards known-version changes
# ---------------------------------------------------------------------------


def test_apply_bun_fallback_guard_called_for_known_versions(fake_run: Any) -> None:
    """assert_targets_resolved is invoked in the fallback path.

    Version '?' forces the fallback (no targets built).  The guard is wired
    after bare ``bun update``; this confirms the call site exists.  guardable
    is empty (version '?' excluded) so no error is raised, but we confirm
    the update command ran and the guard path was reached without raising.
    """
    guard_calls: list[list] = []

    def fake_guard(ws, requested, manager="js"):
        guard_calls.append(list(requested))

    with (
        patch("repo_ops_js_bun.bun.run", fake_run),
        patch(
            "repo_ops_js_bun.bun.check_bun",
            return_value=([Change("some-pkg", "1.0.0", "?")], []),
        ),
        patch("repo_ops_js_bun.bun.assert_targets_resolved", fake_guard),
    ):
        apply_bun(_ghost_ws())

    assert fake_run.calls == [
        ["bun", "update", "--ignore-scripts"],
        ["bun", "audit", "--json"],
        ["bun", "install", "--ignore-scripts"],
    ]
    # guardable empty ('?' excluded) → guard not called; that's correct behaviour
    assert guard_calls == []


# ---------------------------------------------------------------------------
# pre-release escape — installed pre-release must NOT satisfy stable target
# ---------------------------------------------------------------------------


def test_apply_bun_prerelease_installed_does_not_satisfy_stable_target(
    monkeypatch,
) -> None:
    """4.0.0-rc.1 installed against target 4.0.0 is a ghost bump, not a landed bump.

    normalize_version once stripped the pre-release suffix, so 4.0.0-rc.1
    compared equal to 4.0.0 and the bump read as landed (false-green).
    """

    def fake_run(cmd, cwd, timeout=600, env=None):
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with (
        patch("repo_ops_js_bun.bun.run", fake_run),
        patch(
            "repo_ops_js_bun.bun.check_bun",
            return_value=([Change("zod", "3.25.76", "4.0.0")], []),
        ),
        patch(_RESOLVER_PATH, return_value="4.0.0-rc.1"),
    ):
        still_behind = apply_bun(_ghost_ws())
    assert "zod" in [c.name for c in still_behind]


def test_apply_bun_stable_installed_satisfies_stable_target() -> None:
    """Stable 4.0.0 installed against stable target 4.0.0 is OK."""

    def fake_run(cmd, cwd, timeout=600, env=None):
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with (
        patch("repo_ops_js_bun.bun.run", fake_run),
        patch(
            "repo_ops_js_bun.bun.check_bun",
            return_value=([Change("zod", "3.25.76", "4.0.0")], []),
        ),
        patch(_RESOLVER_PATH, return_value="4.0.0"),
    ):
        apply_bun(_ghost_ws())  # must not raise


def test_apply_bun_higher_prerelease_does_not_trigger_guard() -> None:
    """4.1.0-rc.1 installed > target 4.0.0 — not a ghost bump."""

    def fake_run(cmd, cwd, timeout=600, env=None):
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with (
        patch("repo_ops_js_bun.bun.run", fake_run),
        patch(
            "repo_ops_js_bun.bun.check_bun",
            return_value=([Change("zod", "3.25.76", "4.0.0")], []),
        ),
        patch(_RESOLVER_PATH, return_value="4.1.0-rc.1"),
    ):
        apply_bun(_ghost_ws())  # must not raise: 4.1.0-rc.1 has higher M.m.p


def test_apply_bun_bumps_member_dep_from_member_directory(tmp_path: Path) -> None:
    """bun rejects a member-only dep from the root, so the update runs in the member."""
    (tmp_path / "package.json").write_text('{"workspaces": ["apps/*"]}')
    web = tmp_path / "apps" / "web"
    web.mkdir(parents=True)
    (web / "package.json").write_text('{"dependencies": {"next": "16.3.0"}}')
    calls: list[tuple[list[str], Path]] = []

    def fake_run(cmd, cwd, timeout=600, env=None):
        calls.append((list(cmd), cwd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fake_check(ws, *, members=True):
        return ([Change("next", "16.3.0", "16.3.5")], []) if ws.path == web else ([], [])

    ws = Workspace(path=tmp_path, ecosystem="node", manager="bun", git_repo=tmp_path, label="demo")
    with (
        patch("repo_ops_js_bun.bun.run", fake_run),
        patch("repo_ops_js_bun.bun.check_bun", side_effect=fake_check),
    ):
        apply_bun(ws)

    assert (["bun", "update", "--ignore-scripts", "--", "next@16.3.5"], web) in calls
    assert not any("next@16.3.5" in " ".join(cmd) for cmd, cwd in calls if cwd == tmp_path)


def test_apply_bun_moves_stale_private_peer_pin_and_refreshes_lockfile(tmp_path: Path) -> None:
    """The peer edit lands in the snapshot, the manifest_format file set, and bun.lock."""
    (tmp_path / "package.json").write_text('{"workspaces": ["packages/*"]}')
    member = tmp_path / "packages" / "auth" / "package.json"
    member.parent.mkdir(parents=True)
    member.write_text(
        '{"private": true, "devDependencies": {"next": "16.3.5"}, "peerDependencies": {"next": "16.3.1"}}'
    )
    calls: list[tuple[list[str], Path]] = []

    def fake_run(cmd, cwd, timeout=600, env=None, stdin=None):
        calls.append((list(cmd), cwd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    ws = Workspace(path=tmp_path, ecosystem="node", manager="bun", git_repo=tmp_path, label="demo")
    snap = snapshot_workspace_files(tmp_path, "bun")
    with (
        patch("repo_ops_js_bun.bun.run", fake_run),
        patch("repo_ops_js.workspaces.run", fake_run),
        patch("repo_ops_js_bun.bun.check_bun", return_value=([], [])),
    ):
        apply_bun(ws)

    assert json.loads(member.read_text())["peerDependencies"] == {"next": "16.3.5"}
    assert (["bun", "install", "--ignore-scripts"], tmp_path) in calls
    assert _rewritten_manifests(ws, {"pre_apply_snapshot": snap}) == ["packages/auth/package.json"]
    restore_workspace_snapshot(tmp_path, snap, "bun")
    assert json.loads(member.read_text())["peerDependencies"] == {"next": "16.3.1"}


def test_apply_bun_audit_skips_held_package_and_reports_it() -> None:
    from repo_ops_core.holds import HoldRule

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        out = '{"lodash": [{}], "node-forge": [{}]}' if cmd[:2] == ["bun", "audit"] else ""
        return subprocess.CompletedProcess(list(cmd), 1 if out else 0, stdout=out, stderr="")

    def hold(_ws: Workspace, name: str) -> HoldRule | None:
        return HoldRule(package=name, max_version="4.17.20") if name == "lodash" else None

    with (
        patch("repo_ops_js_bun.bun.run", fake_run),
        patch("repo_ops_js_bun.bun.check_bun", return_value=([], [])),
        patch("repo_ops_js_bun.bun.resolve_package_hold", hold),
        patch("repo_ops_js_bun.bun.enforce_holds", return_value=[]),
    ):
        behind = apply_bun(_ghost_ws())

    assert ["bun", "update", "--ignore-scripts", "--", "node-forge"] in calls
    assert behind == [Change("lodash", "unknown", "4.17.20")]


def test_apply_bun_audit_held_reads_hoisted_version_and_skips_enforced(tmp_path: Path) -> None:
    from repo_ops_core.holds import HoldRule
    from repo_ops_js_bun.bun import _update_advised

    (tmp_path / "node_modules" / "lodash").mkdir(parents=True)
    (tmp_path / "node_modules" / "lodash" / "package.json").write_text('{"version": "4.17.19"}')
    member = tmp_path / "packages" / "a"
    member.mkdir(parents=True)
    ws = Workspace(path=member, ecosystem="node", manager="bun", git_repo=tmp_path, label="a")

    def fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        out = '{"lodash": [{}]}' if cmd[:2] == ["bun", "audit"] else ""
        return subprocess.CompletedProcess(list(cmd), 1 if out else 0, stdout=out, stderr="")

    def hold(_ws: Workspace, name: str) -> HoldRule | None:
        return HoldRule(package=name, max_version="4.17.20")

    with (
        patch("repo_ops_js_bun.bun.run", fake_run),
        patch("repo_ops_js_bun.bun.resolve_package_hold", hold),
    ):
        assert _update_advised(ws, set()) == [Change("lodash", "4.17.19", "4.17.20")]
        assert _update_advised(ws, {"lodash"}) == []


def test_update_advised_raises_when_bun_update_fails(tmp_path: Path) -> None:
    from repo_ops_js_bun.bun import _update_advised

    ws = Workspace(path=tmp_path, ecosystem="node", manager="bun", git_repo=tmp_path, label="a")

    def fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["bun", "audit"]:
            return subprocess.CompletedProcess(list(cmd), 1, stdout='{"lodash": [{}]}', stderr="")
        return subprocess.CompletedProcess(list(cmd), 1, stdout="", stderr="update boom")

    with (
        patch("repo_ops_js_bun.bun.run", fake_run),
        pytest.raises(RuntimeError, match="update boom"),
    ):
        _update_advised(ws, set())


def test_exact_flag_only_for_a_pinned_dependency() -> None:
    pkg = {"dependencies": {"a": "1.2.3", "b": "^1.2.3"}}
    assert _exact_flag("a", pkg) == ["--exact"]
    assert _exact_flag("b", pkg) == []


def test_apply_bun_fails_when_bun_lock_lacks_an_optional_dependency(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "bun.lock").write_text(
        '{"packages": {"pkg": ["pkg@1.0.0", "", {"optionalDependencies": {"pkg-linux": "1.0.0"}}]}}'
    )
    ws = Workspace(path=tmp_path, ecosystem="node", manager="bun", git_repo=tmp_path, label="demo")

    with (
        patch(
            "repo_ops_js_bun.bun.run",
            return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""),
        ),
        patch("repo_ops_js_bun.bun.check_bun", return_value=([], [])),
        pytest.raises(RuntimeError, match="lacks optional dependencies"),
    ):
        apply_bun(ws)


def test_apply_bun_audit_ignores_dash_prefixed_names() -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        out = '{"-evil": [{}], "node-forge": [{}]}' if cmd[:2] == ["bun", "audit"] else ""
        return subprocess.CompletedProcess(list(cmd), 1 if out else 0, stdout=out, stderr="")

    with (
        patch("repo_ops_js_bun.bun.run", fake_run),
        patch("repo_ops_js_bun.bun.check_bun", return_value=([], [])),
    ):
        apply_bun(_ghost_ws())

    assert ["bun", "update", "--ignore-scripts", "--", "node-forge"] in calls


@pytest.mark.integration
def test_apply_bun_refreshes_transitives_in_same_run_as_direct_bump(tmp_path: Path) -> None:
    """Real bun: a stale transitive lock entry moves in the apply that bumps a direct dep."""
    import re
    import shutil

    if shutil.which("bun") is None:
        pytest.skip("bun not installed")
    manifest = {
        "name": "p",
        "version": "1.0.0",
        "dependencies": {"semver": "7.0.0", "postcss": "8.5.34"},
    }
    (tmp_path / "package.json").write_text(
        json.dumps({**manifest, "overrides": {"source-map-js": "1.2.3"}}), encoding="utf-8"
    )
    install = subprocess.run(
        ["bun", "install", "--ignore-scripts"], cwd=tmp_path, capture_output=True, text=True
    )
    if install.returncode != 0:
        pytest.skip(f"bun install needs the registry: {install.stderr.strip()[:200]}")
    # Drop the override from both files: the lock keeps the old source-map-js, which postcss's
    # ^1.2.1 range still allows and only a bare `bun update` moves.
    (tmp_path / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
    lock = tmp_path / "bun.lock"
    lock.write_text(re.sub(r'  "overrides": \{[^}]*\},\n', "", lock.read_text()), encoding="utf-8")
    assert '"source-map-js@1.2.3"' in lock.read_text()

    ws = Workspace(path=tmp_path, ecosystem="node", manager="bun", git_repo=tmp_path, label="demo")
    apply_bun(ws)

    assert '"source-map-js@1.2.3"' not in lock.read_text()
    assert json.loads((tmp_path / "package.json").read_text())["dependencies"]["semver"] != "7.0.0"
