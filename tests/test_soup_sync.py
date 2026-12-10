from pathlib import Path

from repo_ops_models import Change
from repo_ops_upgrade.soup import sync_soup_versions

TABLE = """| Package | Version | Licence |
| --- | --- | --- |
| `next` | `16.3.0` | `MIT` |
| `zod` | `4.6.5` | `MIT` |
"""


def _repo(tmp_path: Path, config: str = '[soup]\npath = "docs/SOUP.md"\n') -> Path:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/SOUP.md").write_text(TABLE)
    (tmp_path / ".repo-ops.toml").write_text(config)
    return tmp_path


def test_bumped_row_version_cell_is_rewritten(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "package-lock.json").write_text(
        '{"packages":{"node_modules/next":{"version":"16.4.0"}}}',
        encoding="utf-8",
    )
    assert sync_soup_versions(repo, [Change("next", "^16.3.0", "^16.4.0")])
    assert (repo / "docs/SOUP.md").read_text() == TABLE.replace("16.3.0", "16.4.0")


def test_workspace_manager_picks_its_own_lockfile_over_a_stale_bun_lock(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "package-lock.json").write_text(
        '{"packages":{"node_modules/next":{"version":"16.4.0"}}}', encoding="utf-8"
    )
    (repo / "bun.lock").write_text(
        '{"lockfileVersion":1,"packages":{"next":["next@16.1.0",""]}}', encoding="utf-8"
    )
    assert sync_soup_versions(repo, [Change("next", "16.3.0", "16.4.0")], manager="npm")
    assert "`16.4.0`" in (repo / "docs/SOUP.md").read_text()


PADDED = """| Package | Version  | Licence |
| ------- | -------- | ------- |
| `next`  | `16.3.0` | `MIT`   |
| `zod`   | `4.6.5`  | `MIT`   |
"""


def test_padded_table_keeps_its_version_column_aligned(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "docs/SOUP.md").write_text(PADDED)
    (repo / "package-lock.json").write_text(
        '{"packages":{"node_modules/next":{"version":"16.10.0"},'
        '"node_modules/zod":{"version":"4.6.10"}}}',
        encoding="utf-8",
    )
    changes = [Change("next", "^16.3.0", "^16.10.0"), Change("zod", "^4.6.5", "^4.6.10")]
    assert sync_soup_versions(repo, changes)
    assert (repo / "docs/SOUP.md").read_text() == (
        "| Package | Version   | Licence |\n"
        "| ------- | --------- | ------- |\n"
        "| `next`  | `16.10.0` | `MIT`   |\n"
        "| `zod`   | `4.6.10`  | `MIT`   |\n"
    )


def test_package_absent_from_table_changes_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    assert not sync_soup_versions(repo, [Change("left-pad", "1.0.0", "1.1.0")])
    assert (repo / "docs/SOUP.md").read_text() == TABLE


def test_not_configured_is_a_no_op(tmp_path: Path) -> None:
    repo = _repo(tmp_path, config="")
    assert not sync_soup_versions(repo, [Change("next", "16.3.0", "16.4.0")])
    assert (repo / "docs/SOUP.md").read_text() == TABLE


def test_soup_path_outside_repo_is_not_written(tmp_path: Path) -> None:
    victim = tmp_path / "outside.md"
    victim.write_text(TABLE)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".repo-ops.toml").write_text(f'[soup]\npath = "{victim}"\n')
    assert not sync_soup_versions(repo, [Change("next", "16.3.0", "16.4.0")])
    assert victim.read_text() == TABLE


def test_soup_skips_when_landed_version_is_unknown(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    assert not sync_soup_versions(repo, [Change("next", "^16.3.0", "^16.4.0")])
    assert (repo / "docs/SOUP.md").read_text() == TABLE


def test_version_cell_takes_npm_lockfile_resolution(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "package-lock.json").write_text(
        '{"packages":{"node_modules/next":{"name":"next","version":"16.4.2"}}}',
        encoding="utf-8",
    )
    assert sync_soup_versions(repo, [Change("next", "^16.3.0", "^16.4.0")])
    assert (repo / "docs/SOUP.md").read_text() == TABLE.replace("16.3.0", "16.4.2")


def test_version_cell_takes_the_lockfile_resolution_over_the_manifest_range(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "bun.lock").write_text(
        '{\n  "packages": {\n    "next": ["next@16.4.2", "", {}, "sha"],\n'
        '    "x/next": ["next@15.0.0", "", {}, "sha"],\n  },\n}\n'
    )
    assert sync_soup_versions(repo, [Change("next", "^16.3.0", "^16.4.0")])
    assert (repo / "docs/SOUP.md").read_text() == TABLE.replace("16.3.0", "16.4.2")


def _lock_next(repo: Path, zod: str) -> None:
    (repo / "package-lock.json").write_text(
        '{"packages":{"node_modules/next":{"version":"16.4.0"},'
        f'"node_modules/zod":{{"version":"{zod}"}}}}}}',
        encoding="utf-8",
    )


def test_row_moved_by_another_packages_bump_follows_the_lockfile(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _lock_next(repo, "4.6.6")
    assert sync_soup_versions(repo, [Change("next", "^16.3.0", "^16.4.0")])
    assert "| `zod` | `4.6.6` |" in (repo / "docs/SOUP.md").read_text()


def test_unbumped_row_the_lockfile_still_holds_is_left_alone(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _lock_next(repo, "4.6.5")
    assert sync_soup_versions(repo, [Change("next", "^16.3.0", "^16.4.0")])
    assert "| `zod` | `4.6.5` |" in (repo / "docs/SOUP.md").read_text()


def test_crlf_table_keeps_its_line_endings(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "docs/SOUP.md").write_bytes(TABLE.replace("\n", "\r\n").encode())
    (repo / "package-lock.json").write_text(
        '{"packages":{"node_modules/next":{"version":"16.4.0"}}}', encoding="utf-8"
    )
    assert sync_soup_versions(repo, [Change("next", "^16.3.0", "^16.4.0")])
    assert (repo / "docs/SOUP.md").read_bytes() == TABLE.replace("16.3.0", "16.4.0").replace(
        "\n", "\r\n"
    ).encode()


def test_missing_table_file_is_a_no_op(tmp_path: Path) -> None:
    (tmp_path / ".repo-ops.toml").write_text('[soup]\npath = "docs/SOUP.md"\n')
    assert not sync_soup_versions(tmp_path, [Change("next", "^16.3.0", "^16.4.0")])
