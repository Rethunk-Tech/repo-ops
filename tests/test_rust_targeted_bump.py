from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from repo_ops_core.holds import HoldRule
from repo_ops_rust import rust
from repo_ops_rust.rust import (
    _cargo_bumped_requirement,
    _cargo_latest_direct_changes,
    _cargo_manifest_dependencies,
    _locked_spec,
    _replace_cargo_requirement,
    apply_rust,
    check_rust,
)


def test_check_rust_reports_direct_dependency_behind_latest(
    tmp_path: Path, monkeypatch, make_workspace, make_proc
) -> None:
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\n\n[dependencies]\nserde = "^1.0"\n',
        encoding="utf-8",
    )
    ws = make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")

    with (
        patch(
            "repo_ops_rust.rust.run",
            return_value=make_proc(),
        ),
        patch(
            "repo_ops_rust.rust._cargo_registry_versions",
            return_value=("2.0.0",),
        ),
    ):
        result = check_rust(ws)

    assert isinstance(result, tuple)
    changes, behind = result
    assert behind == []
    assert [(change.name, change.from_ver, change.to) for change in changes] == [
        ("serde", "^1.0", "2.0.0")
    ]


def test_cargo_latest_changes_cache_keys_on_manifest_digest(tmp_path: Path, make_workspace) -> None:
    manifest = tmp_path / "Cargo.toml"
    initial = b'[package]\nname = "demo"\nversion = "0.1.0"\n\n[dependencies]\nserde = "1.0"\n'
    replacement = initial.replace(b"serde", b"regex")
    manifest.write_bytes(initial)
    original_stat = manifest.stat()

    with patch(
        "repo_ops_rust.rust._cargo_registry_versions",
        return_value=("2.0.0",),
    ):
        first = _cargo_latest_direct_changes(
            make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
        )
        manifest.write_bytes(replacement)
        os.utime(
            manifest,
            ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
        )
        replacement_stat = manifest.stat()
        second = _cargo_latest_direct_changes(
            make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
        )

    assert replacement_stat.st_mtime_ns == original_stat.st_mtime_ns
    assert replacement_stat.st_size == original_stat.st_size
    assert [(change.name, change.to) for change in first] == [("serde", "2.0.0")]
    assert [(change.name, change.to) for change in second] == [("regex", "2.0.0")]


def test_rust_manifest_and_lock_parsers_reuse_only_matching_file_state(tmp_path: Path) -> None:
    manifest = tmp_path / "Cargo.toml"
    manifest.write_text('[dependencies]\nserde = "1.0"\n', encoding="utf-8")
    lock = b'[[package]]\nname = "serde"\nversion = "1.0.0"\n'
    original_loads = rust.tomllib.loads
    with patch.object(rust.tomllib, "loads", wraps=original_loads) as loads:
        assert _cargo_manifest_dependencies(manifest) == _cargo_manifest_dependencies(manifest)
        assert loads.call_count == 1

        manifest.write_text('[dependencies]\nserde = "2.0"\n', encoding="utf-8")
        assert _cargo_manifest_dependencies(manifest)["serde"] == [("serde", "2.0")]
        assert loads.call_count == 2

        assert _locked_spec(lock, "serde", ["1.0"]) == "serde@1.0.0"
        assert _locked_spec(lock, "serde", ["1.0"]) == "serde@1.0.0"
        assert loads.call_count == 3
        updated_lock = lock.replace(b"1.0.0", b"2.0.0")
        assert _locked_spec(updated_lock, "serde", ["2.0"]) == "serde@2.0.0"
        assert loads.call_count == 4


def test_workspace_dependency_targeted_bump_checks_and_rewrites(
    tmp_path: Path, monkeypatch, make_workspace, make_proc
) -> None:
    manifest = tmp_path / "Cargo.toml"
    lockfile = tmp_path / "Cargo.lock"
    manifest.write_text(
        '[workspace]\nmembers = ["member"]\n\n[workspace.dependencies]\nserde = "1.0"\n',
        encoding="utf-8",
    )
    lockfile.write_text("serde 1.0.0\n", encoding="utf-8")
    ws = make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")

    with (
        patch(
            "repo_ops_rust.rust.run",
            return_value=make_proc(),
        ),
        patch(
            "repo_ops_rust.rust._cargo_registry_versions",
            return_value=("2.0.0",),
        ),
    ):
        result = check_rust(ws)

    assert isinstance(result, tuple)
    assert [(change.name, change.to) for change in result[0]] == [("serde", "2.0.0")]

    def fake_run(cmd, cwd, timeout=0, env=None):
        if cmd == ["cargo", "update", "-p", "serde", "--precise", "2.0.0"]:
            lockfile.write_text("serde 2.0.0\n", encoding="utf-8")
        return make_proc()

    with (
        patch("repo_ops_rust.rust.run", side_effect=fake_run),
        patch(
            "repo_ops_rust.rust._cargo_registry_versions",
            return_value=("2.0.0",),
        ),
    ):
        assert apply_rust(ws) == []

    assert 'serde = "2.0.0"' in manifest.read_text(encoding="utf-8")


def test_apply_rust_reuses_check_registry_lookup(
    tmp_path: Path, monkeypatch, make_workspace, make_proc
) -> None:
    manifest = tmp_path / "Cargo.toml"
    lockfile = tmp_path / "Cargo.lock"
    manifest.write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\n\n[dependencies]\nserde = "1.0"\n',
        encoding="utf-8",
    )
    lockfile.write_text("serde 1.0.0\n", encoding="utf-8")
    registry_calls: list[str] = []

    def registry(crate_name: str) -> tuple[str, ...]:
        registry_calls.append(crate_name)
        return ("2.0.0",)

    def fake_run(cmd, cwd, timeout=0, env=None):
        if cmd == ["cargo", "update", "-p", "serde", "--precise", "2.0.0"]:
            lockfile.write_text("serde 2.0.0\n", encoding="utf-8")
        return make_proc()

    ws = make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
    with (
        patch("repo_ops_rust.rust.run", side_effect=fake_run),
        patch(
            "repo_ops_rust.rust._cargo_registry_versions",
            side_effect=registry,
        ),
    ):
        result = check_rust(ws)
        assert isinstance(result, tuple)
        assert apply_rust(ws) == []

    assert registry_calls == ["serde"]


def test_held_crate_stays_behind_latest_and_manifest_unchanged(
    tmp_path: Path, monkeypatch, make_workspace, make_proc
) -> None:
    manifest = tmp_path / "Cargo.toml"
    manifest.write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\n\n[dependencies]\nserde = "1.0"\n',
        encoding="utf-8",
    )
    lockfile = tmp_path / "Cargo.lock"
    lockfile.write_text("serde 1.0.0\n", encoding="utf-8")
    original_manifest = manifest.read_text(encoding="utf-8")
    hold = HoldRule(package="serde", max_version="1")
    ws = make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")

    with (
        patch("repo_ops_core.holds._global_holds_cached", return_value=(hold,)),
        patch("repo_ops_core.holds._repo_holds_cached", return_value=()),
        patch(
            "repo_ops_rust.rust.run",
            return_value=make_proc(),
        ),
        patch(
            "repo_ops_rust.rust._cargo_registry_versions",
            return_value=("2.0.0",),
        ),
    ):
        result = check_rust(ws)

    assert isinstance(result, tuple)
    assert [(change.name, change.to) for change in result[1]] == [("serde", "2.0.0")]

    with (
        patch("repo_ops_core.holds._global_holds_cached", return_value=(hold,)),
        patch("repo_ops_core.holds._repo_holds_cached", return_value=()),
        patch(
            "repo_ops_rust.rust.run",
            side_effect=lambda cmd, *_a, **_k: make_proc(stdout='{"packages": []}'),
        ),
        patch(
            "repo_ops_rust.rust._cargo_registry_versions",
            return_value=("2.0.0",),
        ),
    ):
        remaining = apply_rust(ws)

    assert [(change.name, change.to) for change in remaining or []] == [("serde", "2.0.0")]
    assert manifest.read_text(encoding="utf-8") == original_manifest
    assert lockfile.read_text(encoding="utf-8") == "serde 1.0.0\n"


def test_apply_rust_bumps_manifest_and_precise_updates_lock(
    tmp_path: Path, monkeypatch, make_workspace, make_proc
) -> None:
    manifest = tmp_path / "Cargo.toml"
    lockfile = tmp_path / "Cargo.lock"
    manifest.write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\n\n[dependencies]\nserde = "^1.0"\n',
        encoding="utf-8",
    )
    lockfile.write_text("serde 1.0.0\n", encoding="utf-8")
    calls: list[list[str]] = []

    def fake_run(cmd, cwd, timeout=0, env=None):
        calls.append(list(cmd))
        if cmd == ["cargo", "update", "-p", "serde", "--precise", "2.0.0"]:
            lockfile.write_text("serde 2.0.0\n", encoding="utf-8")
        return make_proc()

    with (
        patch("repo_ops_rust.rust.run", side_effect=fake_run),
        patch(
            "repo_ops_rust.rust._cargo_registry_versions",
            return_value=("2.0.0",),
        ),
    ):
        remaining = apply_rust(
            make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
        )

    assert remaining == []
    assert 'serde = "^2.0.0"' in manifest.read_text(encoding="utf-8")
    assert calls == [
        ["cargo", "update"],
        ["cargo", "update", "-p", "serde", "--precise", "2.0.0"],
        ["cargo", "update"],
    ]


def test_apply_rust_restores_manifest_and_lock_on_precise_failure(
    tmp_path: Path, monkeypatch, make_workspace, make_proc
) -> None:
    manifest = tmp_path / "Cargo.toml"
    lockfile = tmp_path / "Cargo.lock"
    original_manifest = (
        '[package]\nname = "demo"\nversion = "0.1.0"\n\n'
        '[dependencies]\nserde = { version = "~1.0", features = ["derive"] }\n'
    )
    original_lock = "serde 1.0.0\n"
    manifest.write_text(original_manifest, encoding="utf-8")
    lockfile.write_text(original_lock, encoding="utf-8")

    calls: list[list[str]] = []

    def fake_run(cmd, cwd, timeout=0, env=None):
        calls.append(list(cmd))
        if cmd == ["cargo", "update", "-p", "serde", "--precise", "2.0.0"]:
            return make_proc(1, stderr="constraint conflict")
        return make_proc()

    with (
        patch("repo_ops_rust.rust.run", side_effect=fake_run),
        patch(
            "repo_ops_rust.rust._cargo_registry_versions",
            return_value=("2.0.0",),
        ),
    ):
        remaining = apply_rust(
            make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
        )

    assert [(change.name, change.to) for change in remaining or []] == [("serde", "2.0.0")]
    assert manifest.read_text(encoding="utf-8") == original_manifest
    assert lockfile.read_text(encoding="utf-8") == original_lock
    assert calls.count(["cargo", "update"]) == 1


def test_apply_rust_without_targeted_bumps_skips_second_update_and_metadata(
    tmp_path: Path, make_workspace, make_proc
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd, cwd, timeout=0, env=None):
        calls.append(list(cmd))
        return make_proc()

    with (
        patch("repo_ops_rust.rust.run", side_effect=fake_run),
        patch("repo_ops_rust.rust._cargo_latest_direct_changes", return_value=[]),
    ):
        assert (
            apply_rust(make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate"))
            == []
        )

    assert calls == [["cargo", "update"]]


def test_rust_targeted_bump_skips_non_registry_dependencies(
    tmp_path: Path, monkeypatch, make_workspace, make_proc
) -> None:
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\n\n'
        "[dependencies]\n"
        'pathdep = { path = "../pathdep", version = "1.0" }\n'
        'gitdep = { git = "https://example.invalid/gitdep", version = "1.0" }\n'
        "workspace_dep = { workspace = true }\n"
        'renamed = { package = "actual", version = "1.0" }\n',
        encoding="utf-8",
    )
    registry_calls: list[str] = []

    def registry(crate_name: str) -> tuple[str, ...]:
        registry_calls.append(crate_name)
        return ("2.0.0",)

    with (
        patch(
            "repo_ops_rust.rust.run",
            return_value=make_proc(),
        ),
        patch(
            "repo_ops_rust.rust._cargo_registry_versions",
            side_effect=registry,
        ),
    ):
        result = check_rust(
            make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
        )

    assert result == ([], [])
    assert registry_calls == []


def test_cargo_latest_skips_prereleases_unless_requirement_opts_in(
    tmp_path: Path, make_workspace
) -> None:
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\n\n'
        '[dependencies]\nlibc = "0.2"\nalpha = "0.9.0-beta.1"\n',
        encoding="utf-8",
    )
    registry = {
        "libc": ("0.2.180", "1.0.0-alpha.4"),
        "alpha": ("0.9.0-beta.1", "1.0.0-rc.1"),
    }
    with patch("repo_ops_rust.rust._cargo_registry_versions", side_effect=registry.__getitem__):
        changes = _cargo_latest_direct_changes(
            make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
        )

    assert [(change.name, change.to) for change in changes] == [("alpha", "1.0.0-rc.1")]


def test_apply_rust_falls_back_when_old_major_is_still_required(
    tmp_path: Path, make_workspace, make_proc
) -> None:
    manifest = tmp_path / "Cargo.toml"
    lockfile = tmp_path / "Cargo.lock"
    manifest.write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\n\n[dependencies]\nserde = "1"\n',
        encoding="utf-8",
    )
    lockfile.write_text("serde 1.0.0\n", encoding="utf-8")

    def fake_run(cmd, cwd, timeout=0, env=None):
        if cmd == ["cargo", "update", "-p", "serde", "--precise", "2.0.0"]:
            return make_proc(101, stderr='failed to select a version for `serde = "^1"`')
        if cmd == ["cargo", "update", "-p", "serde"]:
            lockfile.write_text("serde 1.0.0\nserde 2.0.0\n", encoding="utf-8")
        return make_proc()

    with (
        patch("repo_ops_rust.rust.run", side_effect=fake_run),
        patch("repo_ops_rust.rust._cargo_registry_versions", return_value=("2.0.0",)),
    ):
        remaining = apply_rust(
            make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
        )

    assert remaining == []
    assert 'serde = "2.0.0"' in manifest.read_text(encoding="utf-8")


def test_latest_below_the_requirement_is_never_a_target(tmp_path: Path, make_workspace) -> None:
    # Every release at or above the floor yanked: the newest left is lower.
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\n\n[dependencies]\nserde = "1.0.200"\n',
        encoding="utf-8",
    )
    with patch("repo_ops_rust.rust._cargo_registry_versions", return_value=("1.0.150",)):
        changes = _cargo_latest_direct_changes(
            make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
        )
    assert changes == []


def test_requirement_rewrite_keeps_every_line_ending(tmp_path: Path) -> None:
    manifest = tmp_path / "Cargo.toml"
    manifest.write_text(
        '[dependencies]\nitoa = "0.4"\nmemchr = { version = "2.4", default-features = false }\n'
        '\n[dependencies.serde]\nversion = "1.0"\nfeatures = ["derive"]\n',
        encoding="utf-8",
    )
    for crate, old, new in (("itoa", "0.4", "1.0.19"), ("memchr", "2.4", "3.0.0")):
        assert _replace_cargo_requirement(manifest, crate, old, new, tmp_path)
    assert _replace_cargo_requirement(manifest, "serde", "1.0", "2.0.0", tmp_path)
    assert manifest.read_text(encoding="utf-8") == (
        '[dependencies]\nitoa = "1.0.19"\nmemchr = { version = "3.0.0", default-features = false }\n'
        '\n[dependencies.serde]\nversion = "2.0.0"\nfeatures = ["derive"]\n'
    )


def _member_workspace(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["crates/*"]\nexclude = ["crates/skip"]\nresolver = "2"\n',
        encoding="utf-8",
    )
    for name, dep in (
        ("a", 'serde = "1.0"'),
        ("b", 'regex = { version = "1.0" }'),
        ("skip", 'rand = "0.8"'),
    ):
        member = tmp_path / "crates" / name
        member.mkdir(parents=True)
        (member / "Cargo.toml").write_text(
            f'[package]\nname = "{name}"\nversion = "0.1.0"\n\n[dependencies]\n{dep}\n',
            encoding="utf-8",
        )


def test_workspace_members_are_scanned_and_bumped(
    tmp_path: Path, make_workspace, make_proc
) -> None:
    _member_workspace(tmp_path)
    lockfile = tmp_path / "Cargo.lock"
    lockfile.write_text("old\n", encoding="utf-8")
    ws = make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")

    def fake_run(cmd, cwd, timeout=0, env=None):
        if cmd[:3] == ["cargo", "update", "-p"] and "--precise" in cmd:
            lockfile.write_text(f"{lockfile.read_text()}{cmd[3]}\n", encoding="utf-8")
        return make_proc()

    with (
        patch("repo_ops_rust.rust.run", side_effect=fake_run),
        patch("repo_ops_rust.rust._cargo_registry_versions", return_value=("2.0.0",)),
    ):
        changes, behind = check_rust(ws)
        assert behind == []
        assert sorted(change.name for change in changes) == ["regex", "serde"]
        assert apply_rust(ws) == []

    assert 'serde = "2.0.0"' in (tmp_path / "crates/a/Cargo.toml").read_text(encoding="utf-8")
    assert 'version = "2.0.0"' in (tmp_path / "crates/b/Cargo.toml").read_text(encoding="utf-8")
    assert 'rand = "0.8"' in (tmp_path / "crates/skip/Cargo.toml").read_text(encoding="utf-8")


def test_applied_cargo_bumps_are_reported_per_crate(tmp_path: Path) -> None:
    from repo_ops_lockfiles.snapshots import diff_workspace_snapshots, snapshot_workspace_files

    _member_workspace(tmp_path)
    lockfile = tmp_path / "Cargo.lock"
    lockfile.write_text(
        '[[package]]\nname = "serde"\nversion = "1.0.0"\n\n'
        '[[package]]\nname = "regex"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    before = snapshot_workspace_files(tmp_path, "rust")
    assert tmp_path / "crates/a/Cargo.toml" in before
    lockfile.write_text(
        '[[package]]\nname = "serde"\nversion = "2.0.0"\n\n'
        '[[package]]\nname = "regex"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    after = snapshot_workspace_files(tmp_path, "rust")

    changes = diff_workspace_snapshots(before, after, "rust")

    assert [(c.name, c.from_ver, c.to) for c in changes] == [("serde", "1.0.0", "2.0.0")]


def test_private_registry_dependency_is_never_looked_up_on_crates_io(
    tmp_path: Path, make_workspace
) -> None:
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\n\n[dependencies]\n'
        'corp-crate = { version = "1", registry = "corp" }\n',
        encoding="utf-8",
    )
    ws = make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
    with patch("repo_ops_rust.rust._cargo_registry_versions", side_effect=AssertionError):
        assert _cargo_latest_direct_changes(ws) == []


def test_apply_rust_fails_on_a_registry_error_before_cargo_update(
    tmp_path: Path, make_workspace
) -> None:
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\n\n[dependencies]\nserde = "1.0"\n',
        encoding="utf-8",
    )
    ws = make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
    with (
        patch("repo_ops_rust.rust.run") as run,
        patch("repo_ops_rust.rust._cargo_registry_versions", side_effect=RuntimeError("HTTP 500")),
    ):
        try:
            apply_rust(ws)
        except RuntimeError:
            pass
        else:
            raise AssertionError("expected RuntimeError")
    run.assert_not_called()


def test_held_crate_advances_to_the_highest_release_within_the_ceiling(
    tmp_path: Path, make_workspace
) -> None:
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\n\n[dependencies]\nitoa = "0.3"\n',
        encoding="utf-8",
    )
    ws = make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
    rule = HoldRule(package="itoa", max_version="0.4")
    with (
        patch("repo_ops_rust.rust._resolve_crate_hold", return_value=rule),
        patch(
            "repo_ops_rust.rust._cargo_registry_versions",
            return_value=("0.3.4", "0.4.8", "0.5.0-rc.1", "1.0.11"),
        ),
    ):
        changes = _cargo_latest_direct_changes(ws)
    assert [(c.name, c.to) for c in changes] == [("itoa", "0.4.8")]


def test_cargo_bumped_requirement_keeps_exact_pin_exact() -> None:
    assert _cargo_bumped_requirement("=0.2.130", "0.2.131") == "=0.2.131"


def test_cargo_bumped_requirement_keeps_tilde_and_caret() -> None:
    assert _cargo_bumped_requirement("~1.2", "1.3.0") == "~1.3.0"
    assert _cargo_bumped_requirement("^1.2", "1.3.0") == "^1.3.0"
    assert _cargo_bumped_requirement("1.2", "1.3.0") == "1.3.0"


def test_check_rust_raises_when_the_dry_run_fails(
    tmp_path: Path, make_workspace, make_proc
) -> None:
    ws = make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
    with (
        patch("repo_ops_rust.rust.run", return_value=make_proc(returncode=1, stderr="no index")),
        pytest.raises(RuntimeError, match="no index"),
    ):
        check_rust(ws)


def test_apply_rust_raises_when_the_bulk_update_fails(
    tmp_path: Path, make_workspace, make_proc
) -> None:
    ws = make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
    with (
        patch("repo_ops_rust.rust.run", return_value=make_proc(returncode=1, stderr="lock busy")),
        patch("repo_ops_rust.rust._cargo_latest_direct_changes", return_value=[]),
        pytest.raises(RuntimeError, match="lock busy"),
    ):
        apply_rust(ws)


def test_check_rust_keeps_prerelease_updates(tmp_path: Path, make_workspace, make_proc) -> None:
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    ws = make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
    out = "Updating foo v1.0.0-beta.1 -> v1.0.0-beta.2\n"
    with (
        patch("repo_ops_rust.rust.run", return_value=make_proc(stderr=out)),
        patch("repo_ops_rust.rust._cargo_registry_versions", return_value=()),
    ):
        result = check_rust(ws)
    changes = result[0] if isinstance(result, tuple) else result
    assert [(c.name, c.from_ver, c.to) for c in changes] == [
        ("foo", "1.0.0-beta.1", "1.0.0-beta.2")
    ]


@pytest.mark.parametrize("restores", [True, False])
def test_apply_rust_puts_back_a_crate_cargo_update_lowered(
    tmp_path: Path, make_workspace, make_proc, restores: bool
) -> None:
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    lock = tmp_path / "Cargo.lock"

    def write_lock(libc: str, rand: str) -> None:
        # Two majors of rand: the older one leaving is not a downgrade.
        lock.write_text(
            f'version = 4\n\n[[package]]\nname = "libc"\nversion = "{libc}"\n\n'
            f'[[package]]\nname = "rand"\nversion = "{rand}"\n',
            encoding="utf-8",
        )

    write_lock("0.2.192", "0.9.1")
    calls: list[list[str]] = []

    def fake_run(cmd, *_args, env=None, **_kwargs):
        calls.append(cmd)
        allowed = (env or {}).get("CARGO_RESOLVER_INCOMPATIBLE_PUBLISH_AGE") == "allow"
        if cmd == ["cargo", "update"]:
            write_lock("0.2.191", "0.10.0")
        elif "--precise" in cmd and allowed and restores:
            write_lock(cmd[-1], "0.10.0")
        return make_proc()

    ws = make_workspace(tmp_path, ecosystem="rust", manager="rust", label="crate")
    with (
        patch("repo_ops_rust.rust.run", side_effect=fake_run),
        patch("repo_ops_rust.rust._cargo_latest_direct_changes", return_value=[]),
    ):
        if restores:
            apply_rust(ws)
            assert 'version = "0.2.192"' in lock.read_text(encoding="utf-8")
        else:
            with pytest.raises(RuntimeError, match=r"libc 0\.2\.192 -> 0\.2\.191"):
                apply_rust(ws)
    assert ["cargo", "update", "-p", "libc@0.2.191", "--precise", "0.2.192"] in calls
    assert not any("rand" in part for cmd in calls for part in cmd)


def test_check_rust_holds_releases_under_min_publish_age(
    tmp_path: Path, monkeypatch, make_workspace, make_proc
) -> None:
    monkeypatch.delenv("CARGO_REGISTRY_GLOBAL_MIN_PUBLISH_AGE", raising=False)
    (tmp_path / ".cargo").mkdir()
    config = tmp_path / ".cargo" / "config.toml"
    config.write_text('[registry]\nglobal-min-publish-age = "7 days"\n', encoding="utf-8")
    crate = tmp_path / "crate"
    crate.mkdir()
    (crate / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\n\n[dependencies]\nserde = "=1.0.0"\n',
        encoding="utf-8",
    )
    ws = make_workspace(crate, ecosystem="rust", manager="rust", label="crate")
    releases = {"1.0.1": "2000-01-01T00:00:00Z", "1.0.2": "2999-01-01T00:00:00Z"}

    with (
        patch("repo_ops_rust.rust.run", return_value=make_proc()),
        patch("repo_ops_rust.rust._cargo_registry_versions", return_value=releases),
    ):
        changes, behind = check_rust(ws)
        config.write_text('[registry]\nglobal-min-publish-age = "a week"\n', encoding="utf-8")
        with pytest.raises(RuntimeError, match="cannot parse"):
            check_rust(ws)

    assert [(c.to, c.held_until) for c in changes] == [("1.0.1", "")]
    assert [(c.to, c.held_until) for c in behind] == [("1.0.2", "2999-01-08")]
