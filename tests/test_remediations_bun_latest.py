"""bun stays current: nested pins, workflow inputs, and the host runtime."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from repo_ops_upgrade_remediations_js import remediations
from repo_ops_upgrade_remediations_js.remediations import _pm_registry_latest


def _manifest(path: Path, version: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"packageManager": f"bun@{version}"}, indent=2) + "\n")


def test_nested_manifests_outside_the_declared_workspaces_still_move(
    tmp_path: Path, make_proc, make_workspace
) -> None:
    """A fixture or app dir is nobody's workspace, so nothing else reaches its pin."""
    _manifest(tmp_path / "package.json", "1.4.2")
    fixtures = tmp_path / ".github" / "test-fixtures" / "a" / "package.json"
    _manifest(fixtures, "1.4.3")
    _manifest(tmp_path / "frontend" / "package.json", "1.4.3")

    with (
        patch.object(remediations, "_pm_runtime_version", return_value="1.4.2"),
        patch.object(remediations, "_pm_registry_latest", return_value="1.4.4"),
        patch.object(remediations, "run", return_value=make_proc()),
    ):
        assert (
            remediations.detect_pm_pin(
                make_workspace(tmp_path, ecosystem="node", manager="bun", label="test"), {}
            )
            is True
        )
        ok, detail = remediations.apply_pm_pin(
            make_workspace(tmp_path, ecosystem="node", manager="bun", label="test"), {}
        )

    assert ok is True
    assert "3 manifest(s)" in detail
    for path in (tmp_path / "package.json", fixtures, tmp_path / "frontend" / "package.json"):
        assert json.loads(path.read_text())["packageManager"] == "bun@1.4.4"


def test_node_modules_manifests_are_not_pins(tmp_path: Path, make_workspace) -> None:
    _manifest(tmp_path / "package.json", "1.4.4")
    _manifest(tmp_path / "node_modules" / "dep" / "package.json", "0.1.0")

    with (
        patch.object(remediations, "_pm_runtime_version", return_value="1.4.4"),
        patch.object(remediations, "_pm_registry_latest", return_value="1.4.4"),
    ):
        assert (
            remediations.detect_pm_pin(
                make_workspace(tmp_path, ecosystem="node", manager="bun", label="test"), {}
            )
            is False
        )


def test_engines_bun_floor_is_a_minimum_not_a_pin(tmp_path: Path, make_workspace) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"packageManager": "bun@1.4.4", "engines": {"bun": ">=1.0.0"}}) + "\n"
    )

    with (
        patch.object(remediations, "_pm_runtime_version", return_value="1.4.4"),
        patch.object(remediations, "_pm_registry_latest", return_value="1.4.4"),
    ):
        assert (
            remediations.detect_pm_pin(
                make_workspace(tmp_path, ecosystem="node", manager="bun", label="test"), {}
            )
            is False
        )
    assert ">=1.0.0" in (tmp_path / "package.json").read_text()


def test_bun_upgrade_runs_once_per_sweep_and_logs_both_versions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], make_proc, make_workspace
) -> None:
    _manifest(tmp_path / "package.json", "1.4.2")
    remediations._BUN_UPGRADE_DONE = False
    runtime = {"version": "1.4.2"}
    calls: list[list[str]] = []

    def fake_run(
        cmd: list[str], *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if cmd == ["bun", "upgrade"]:
            runtime["version"] = "1.4.4"
            return make_proc()
        return make_proc(stdout=runtime["version"])

    try:
        with (
            patch.object(remediations, "run", side_effect=fake_run),
            patch.object(remediations, "_pm_registry_latest", return_value="1.4.4"),
        ):
            remediations.apply_pm_pin(
                make_workspace(tmp_path, ecosystem="node", manager="bun", label="test"), {}
            )
            # A second workspace in the same sweep must not upgrade again.
            other = tmp_path / "other"
            _manifest(other / "package.json", "1.4.2")
            remediations.apply_pm_pin(
                make_workspace(other, ecosystem="node", manager="bun", label="test"), {}
            )
    finally:
        remediations._BUN_UPGRADE_DONE = False

    assert [c for c in calls if c == ["bun", "upgrade"]] == [["bun", "upgrade"]]
    assert "bun upgrade: 1.4.2 → 1.4.4" in capsys.readouterr().err


def test_bun_upgrade_is_skipped_when_the_local_runtime_is_current(
    tmp_path: Path, make_proc, make_workspace
) -> None:
    _manifest(tmp_path / "package.json", "1.4.3")
    remediations._BUN_UPGRADE_DONE = False
    calls: list[list[str]] = []

    def fake_run(
        cmd: list[str], *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return make_proc(stdout="1.4.4")

    try:
        with (
            patch.object(remediations, "run", side_effect=fake_run),
            patch.object(remediations, "_pm_registry_latest", return_value="1.4.4"),
        ):
            remediations.apply_pm_pin(
                make_workspace(tmp_path, ecosystem="node", manager="bun", label="test"), {}
            )
    finally:
        remediations._BUN_UPGRADE_DONE = False

    assert ["bun", "upgrade"] not in calls


def test_workflow_literal_bun_version_is_bumped_and_expressions_are_not(
    tmp_path: Path, make_workspace
) -> None:
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    literal = wf_dir / "ci.yml"
    literal.write_text(
        "jobs:\n  test:\n    steps:\n"
        "      - uses: oven-sh/setup-bun@v2\n"
        "        with:\n"
        "          bun-version: 1.4.3\n"
        "      - run: echo hi  # bun-version: 1.4.0 stays in the comment\n"
    )
    expression = wf_dir / "release.yml"
    expression.write_text(
        "jobs:\n  build:\n    steps:\n"
        "      - uses: oven-sh/setup-bun@v2\n"
        "        with:\n"
        "          bun-version: ${{ matrix.bun }}\n"
        "      - uses: oven-sh/setup-bun@v2\n"
        "        with:\n"
        "          bun-version: latest\n"
    )
    ws = make_workspace(tmp_path, ecosystem="node", manager="bun", label="test")

    with (
        patch.object(remediations, "_pm_runtime_version", return_value="1.4.4"),
        patch.object(remediations, "_pm_registry_latest", return_value="1.4.4"),
    ):
        assert remediations.detect_bun_workflow(ws, {}) is True
        ok, detail = remediations.apply_bun_workflow(ws, {})

    assert ok is True
    assert ".github/workflows/ci.yml" in detail
    assert "bun-version: 1.4.4" in literal.read_text()
    assert "bun-version: 1.4.0" in literal.read_text()
    assert expression.read_text().count("bun-version: ${{ matrix.bun }}") == 1
    assert "bun-version: latest" in expression.read_text()


def test_pin_rewrite_keeps_layout_and_non_ascii_text(
    tmp_path: Path, make_proc, make_workspace
) -> None:
    manifest = tmp_path / "package.json"
    manifest.write_text(
        '{\n\t"description": "A — B",\n\t"packageManager": "bun@1.4.2"\n}\n', encoding="utf-8"
    )

    with (
        patch.object(remediations, "_pm_runtime_version", return_value="1.4.2"),
        patch.object(remediations, "_pm_registry_latest", return_value="1.4.4"),
        patch.object(remediations, "run", return_value=make_proc()),
    ):
        remediations.apply_pm_pin(
            make_workspace(tmp_path, ecosystem="node", manager="bun", label="test"), {}
        )

    assert manifest.read_text(encoding="utf-8") == (
        '{\n\t"description": "A — B",\n\t"packageManager": "bun@1.4.4"\n}\n'
    )


def test_berry_yarn_pin_follows_the_registry_when_the_shim_reports_the_pin(
    tmp_path: Path, make_workspace
) -> None:
    (tmp_path / "package.json").write_text('{"packageManager": "yarn@4.17.0"}\n')
    ws = make_workspace(tmp_path, ecosystem="node", manager="yarn", label="t")

    with (
        patch.object(remediations, "_pm_runtime_version", return_value="4.17.0"),
        patch.object(remediations, "_pm_registry_latest", return_value="4.19.0"),
    ):
        assert remediations._pm_target_version("yarn", ws) == "4.19.0"
        assert remediations.detect_pm_pin(ws, {}) is True


def test_classic_yarn_pin_ignores_the_registry(tmp_path: Path, make_workspace) -> None:
    (tmp_path / "package.json").write_text('{"packageManager": "yarn@1.22.22"}\n')
    ws = make_workspace(tmp_path, ecosystem="node", manager="yarn", label="t")

    with (
        patch.object(remediations, "_pm_runtime_version", return_value="1.22.22"),
        patch.object(remediations, "_pm_registry_latest", return_value="4.19.0"),
    ):
        assert remediations._pm_target_version("yarn", ws) == "1.22.22"


def test_yarn_registry_latest_reads_the_berry_package() -> None:
    urls: list[str] = []

    def fake_open(url: str, **_kw: object) -> io.StringIO:
        urls.append(url)
        return io.StringIO('{"version": "4.19.0"}')

    with patch.object(remediations, "open_url", fake_open):
        assert _pm_registry_latest.__wrapped__("yarn") == "4.19.0"

    assert urls == ["https://registry.npmjs.org/@yarnpkg/cli-dist/latest"]


def test_bun_upgrade_does_not_repeat_when_the_host_is_still_behind(
    tmp_path: Path, make_proc, make_workspace
) -> None:
    remediations._BUN_UPGRADE_DONE = False
    calls: list[list[str]] = []

    def fake_run(
        cmd: list[str], *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return make_proc(stdout="1.4.2")

    try:
        with patch.object(remediations, "run", side_effect=fake_run):
            remediations._bun_upgrade(
                make_workspace(tmp_path, ecosystem="node", manager="bun", label="test"), "1.4.4"
            )
            remediations._bun_upgrade(
                make_workspace(tmp_path, ecosystem="node", manager="bun", label="test"), "1.4.4"
            )
    finally:
        remediations._BUN_UPGRADE_DONE = False

    assert calls.count(["bun", "upgrade"]) == 1


def test_workflow_bun_version_ahead_of_the_target_is_not_downgraded(
    tmp_path: Path, make_workspace
) -> None:
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    wf = wf_dir / "ci.yml"
    wf.write_text(
        "steps:\n  - with:\n      bun-version: 1.4.0\n  - with:\n      bun-version: 1.5.0\n"
    )

    with (
        patch.object(remediations, "_pm_runtime_version", return_value="1.4.4"),
        patch.object(remediations, "_pm_registry_latest", return_value="1.4.4"),
    ):
        remediations.apply_bun_workflow(
            make_workspace(tmp_path, ecosystem="node", manager="bun", label="test"), {}
        )

    assert wf.read_text() == (
        "steps:\n  - with:\n      bun-version: 1.4.4\n  - with:\n      bun-version: 1.5.0\n"
    )


def test_pm_pin_files_omit_a_missing_workspace_manifest(tmp_path: Path, make_workspace) -> None:
    assert (
        remediations._pm_pin_files(
            make_workspace(tmp_path, ecosystem="node", manager="bun", label="test")
        )
        == []
    )


def test_bun_manifest_paths_skip_git_ignored_dirs(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("tmp/\n")
    _manifest(tmp_path / "package.json", "1.4.2")
    _manifest(tmp_path / "tmp" / "copy" / "package.json", "1.4.2")
    remediations._bun_manifest_paths.cache_clear()

    assert remediations._bun_manifest_paths(tmp_path) == (tmp_path / "package.json",)


def test_bun_manifest_cache_refreshes_after_pin_and_external_writes(tmp_path: Path) -> None:
    manifest = tmp_path / "package.json"
    _manifest(manifest, "1.4.2")
    read = remediations.read_json_file
    with patch.object(remediations, "read_json_file", wraps=read) as reads:
        assert remediations._bun_manifests(tmp_path)[0][2] == "1.4.2"
        assert remediations._bun_manifests(tmp_path)[0][2] == "1.4.2"
        assert reads.call_count == 1
        remediations._write_pm_pin(manifest, "bun", "1.4.4", tmp_path)
        assert remediations._bun_manifests(tmp_path)[0][2] == "1.4.4"
        _manifest(manifest, "1.5.0")
        assert remediations._bun_manifests(tmp_path)[0][2] == "1.5.0"


def test_pm_runtime_version_is_cached_per_workspace(
    tmp_path: Path, make_proc, make_workspace
) -> None:
    ws = make_workspace(tmp_path, ecosystem="node", manager="bun", label="test")
    remediations._PM_RUNTIME_VERSIONS.clear()
    with patch.object(remediations, "run", return_value=make_proc(stdout="v1.4.2\n")) as run:
        assert remediations._pm_runtime_version("bun", ws) == "1.4.2"
        assert remediations._pm_runtime_version("bun", ws) == "1.4.2"
    assert run.call_count == 1
    remediations._PM_RUNTIME_VERSIONS.clear()


def test_bun_upgrade_binds_the_bun_dir_and_warns_when_the_version_did_not_move(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    make_proc,
    make_workspace,
) -> None:
    bun_dir = tmp_path / "bun-install"
    bun_dir.mkdir()
    monkeypatch.setenv("BUN_INSTALL", str(bun_dir))
    remediations._BUN_UPGRADE_DONE = False
    seen: list[dict[str, object]] = []

    def fake_run(cmd: list[str], *args: object, **kwargs: object):
        if cmd == ["bun", "upgrade"]:
            seen.append(kwargs)
        return make_proc(stdout="1.4.2")

    try:
        with (
            patch.object(remediations, "run", side_effect=fake_run),
            patch.object(remediations, "_PM_RUNTIME_VERSIONS", {}),
        ):
            remediations._bun_upgrade(
                make_workspace(tmp_path, ecosystem="node", manager="bun", label="test"), "1.4.4"
            )
    finally:
        remediations._BUN_UPGRADE_DONE = False

    assert seen[0]["writable"] == (str(bun_dir),)
    assert "WARN bun upgrade exited 0 but bun is still 1.4.2" in capsys.readouterr().err
