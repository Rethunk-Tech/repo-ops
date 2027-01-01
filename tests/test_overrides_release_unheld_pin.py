"""Tests for releasing unheld Node package pins."""

from __future__ import annotations

import json
from pathlib import Path

from repo_ops_js.overrides import align_direct_overrides, release_unheld_pin


def _write_package(tmp_path: Path, data: dict[str, object]) -> Path:
    package_path = tmp_path / "package.json"
    package_path.write_text(json.dumps(data), encoding="utf-8")
    return package_path


def _read_package(package_path: Path) -> dict[str, object]:
    return json.loads(package_path.read_text(encoding="utf-8"))


def test_release_unheld_pin_removes_bare_resolution(tmp_path: Path) -> None:
    package_path = _write_package(
        tmp_path,
        {"resolutions": {"left-pad": "1.3.0"}},
    )

    assert release_unheld_pin(tmp_path, "left-pad") is True

    assert _read_package(package_path) == {}


def test_release_unheld_pin_removes_nested_override_key(tmp_path: Path) -> None:
    package_path = _write_package(
        tmp_path,
        {"overrides": {"foo>left-pad": "1.3.0"}},
    )

    assert release_unheld_pin(tmp_path, "left-pad") is True

    assert _read_package(package_path) == {}


def test_release_unheld_pin_removes_nested_workspace_pin(tmp_path: Path) -> None:
    _write_package(tmp_path, {"workspaces": ["packages/*"]})
    workspace_package = tmp_path / "packages" / "foo" / "package.json"
    workspace_package.parent.mkdir(parents=True)
    workspace_package.write_text(
        json.dumps({"name": "foo", "resolutions": {"left-pad": "1.3.0"}}),
        encoding="utf-8",
    )

    assert release_unheld_pin(tmp_path, "left-pad") is True

    assert _read_package(workspace_package) == {"name": "foo"}


def test_release_unheld_pin_removes_nested_workspace_override(tmp_path: Path) -> None:
    _write_package(tmp_path, {"workspaces": ["packages/*"]})
    workspace_package = tmp_path / "packages" / "foo" / "package.json"
    workspace_package.parent.mkdir(parents=True)
    workspace_package.write_text(
        json.dumps({"name": "foo", "overrides": {"left-pad": "1.3.0"}}),
        encoding="utf-8",
    )

    assert release_unheld_pin(tmp_path, "left-pad") is True

    assert _read_package(workspace_package) == {"name": "foo"}


def test_release_unheld_pin_removes_nested_workspace_pnpm_override(
    tmp_path: Path,
) -> None:
    _write_package(tmp_path, {"workspaces": ["packages/*"]})
    workspace_package = tmp_path / "packages" / "foo" / "package.json"
    workspace_package.parent.mkdir(parents=True)
    workspace_package.write_text(
        json.dumps({"name": "foo", "pnpm": {"overrides": {"left-pad": "1.3.0"}}}),
        encoding="utf-8",
    )

    assert release_unheld_pin(tmp_path, "left-pad") is True

    assert _read_package(workspace_package) == {"name": "foo", "pnpm": {}}


def test_release_unheld_pin_removes_pnpm_override(tmp_path: Path) -> None:
    package_path = _write_package(
        tmp_path,
        {"pnpm": {"overrides": {"left-pad": "1.3.0"}}},
    )

    assert release_unheld_pin(tmp_path, "left-pad") is True

    assert _read_package(package_path) == {"pnpm": {}}


def test_release_unheld_pin_does_not_write_through_workspace_symlink(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    victim = tmp_path / "outside" / "pkg" / "package.json"
    victim.parent.mkdir(parents=True)
    victim.write_text(
        json.dumps({"name": "pkg", "overrides": {"left-pad": "1.0.0"}}),
        encoding="utf-8",
    )
    original = victim.read_bytes()
    (repo / "packages").symlink_to(tmp_path / "outside")
    _write_package(repo, {"workspaces": ["packages/*"]})

    assert release_unheld_pin(repo, "left-pad") is False
    assert victim.read_bytes() == original


def test_release_unheld_pin_returns_false_when_absent(tmp_path: Path) -> None:
    package_path = _write_package(
        tmp_path,
        {"resolutions": {"is-odd": "3.0.1"}},
    )
    before = package_path.read_bytes()

    assert release_unheld_pin(tmp_path, "left-pad") is False

    assert package_path.read_bytes() == before


def test_release_unheld_pin_keeps_nested_block_siblings_and_manifest_format(
    tmp_path: Path,
) -> None:
    package_path = tmp_path / "package.json"
    data = {"overrides": {"foo": {".": "1.0.0", "bar": "2.3.4"}, "baz": "1.0.0"}, "n": "café"}
    package_path.write_text(json.dumps(data, indent="\t", ensure_ascii=False) + "\n")
    package_path.chmod(0o644)

    assert release_unheld_pin(tmp_path, "foo") is True

    assert _read_package(package_path)["overrides"] == {"foo": {"bar": "2.3.4"}, "baz": "1.0.0"}
    text = package_path.read_text(encoding="utf-8")
    assert '\n\t"n": "café"' in text and text.endswith("\n")
    assert package_path.stat().st_mode & 0o777 == 0o644


def test_align_direct_overrides_follows_the_direct_range(tmp_path: Path) -> None:
    pkg = tmp_path / "package.json"
    pkg.write_text(
        '{"dependencies": {"katex": "^0.19.4"},'
        ' "overrides": {"katex": "^0.19.1", "other": "1.0.0"}}'
    )
    align_direct_overrides(tmp_path)
    assert json.loads(pkg.read_text())["overrides"] == {"katex": "^0.19.4", "other": "1.0.0"}


def test_align_direct_overrides_keeps_exact_pin_on_held_package(tmp_path: Path) -> None:
    package_path = _write_package(
        tmp_path,
        {"dependencies": {"semver": "^6.3.0"}, "overrides": {"semver": "7.5.4"}},
    )

    align_direct_overrides(tmp_path, is_held=lambda name: name == "semver")

    data = _read_package(package_path)
    assert data["overrides"] == {"semver": "7.5.4"}
    assert data["dependencies"] == {"semver": "7.5.4"}


def test_align_direct_overrides_leaves_held_range_override_alone(tmp_path: Path) -> None:
    package_path = _write_package(
        tmp_path,
        {"dependencies": {"semver": "^7.5.4"}, "overrides": {"semver": "^7.5.0"}},
    )
    before = package_path.read_bytes()

    align_direct_overrides(tmp_path, is_held=lambda name: True)

    assert package_path.read_bytes() == before
