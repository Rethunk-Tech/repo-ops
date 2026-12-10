"""Tests for the repo-ops dependabot subcommand.

All subprocess and git calls are mocked — no network traffic, no real gh/git.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from repo_ops_dependabot.dependabot import (
    DependabotPR,
    RepoResult,
    _check_superseded,
    _is_security_title,
    _lockfile_resolved,
    _lockfile_versions,
    _manifest_versions,
    _parse_bump,
    _parse_group_body,
    _strip_v,
    _version_gte,
    build_dependabot_parser,
    main,
    scan_repos,
)
from repo_ops_lockfiles.parsers import split_name_version

# ---------------------------------------------------------------------------
# Version helpers
# ---------------------------------------------------------------------------


def test_strip_v_removes_leading_v() -> None:
    assert _strip_v("v1.2.3") == "1.2.3"
    assert _strip_v("1.2.3") == "1.2.3"
    assert _strip_v("V2.0.0") == "V2.0.0"  # only lowercase v


def test_version_gte_basic() -> None:
    assert _version_gte("2.0.0", "1.9.0") is True
    assert _version_gte("1.9.0", "2.0.0") is False
    assert _version_gte("2.0.0", "2.0.0") is True


def test_version_gte_handles_v_prefix() -> None:
    assert _version_gte("v2.1.0", "v2.0.0") is True


def test_version_gte_orders_a_prerelease_below_its_release() -> None:
    assert _version_gte("2.0.0-beta1", "2.0.0") is False
    assert _version_gte("2.0.0rc1", "2.0.0") is False
    assert _version_gte("2.0.0", "2.0.0-beta1") is True


# ---------------------------------------------------------------------------
# Title parsing — single-package patterns
# ---------------------------------------------------------------------------


_PARSE_BUMP_CASES = [
    ("Bump lodash from 4.17.11 to 4.17.21", "lodash", "4.17.21"),
    ("Bumps lodash from 4.17.11 to 4.17.21", "lodash", "4.17.21"),
    ("bump lodash from 4.17.11 to 4.17.21", "lodash", "4.17.21"),
    ("Bump lodash from 4.17.11 to 4.17.21 in /packages/app", "lodash", "4.17.21"),
    ("chore(deps): bump lodash from 4.17.11 to 4.17.21", "lodash", "4.17.21"),
    ("build(deps-dev): bump typescript from 4.9.5 to 5.0.0", "typescript", "5.0.0"),
    ("Bump golang.org/x/net from 0.14.0 to 0.17.0", "golang.org/x/net", "0.17.0"),
    ("Bump foo and bar from 1.0 to 2.0", "foo", "2.0"),
    ("[Security] Bump lodash from 4.17.11 to 4.17.21", "lodash", "4.17.21"),
    (
        "chore(deps)(deps): bump node from 22-slim to 25-slim in /frontend",
        "node",
        "25-slim",
    ),
    ("chore(deps): Bump Mono.Cecil to 0.11.6", "Mono.Cecil", "0.11.6"),
]


@pytest.mark.parametrize(
    "title,expected_package,expected_to",
    _PARSE_BUMP_CASES,
    ids=[
        "standard-title",
        "bumps-variant",
        "lowercase",
        "in-subpath",
        "conventional-chore-deps",
        "conventional-build-deps-dev",
        "go-module",
        "multi-package-takes-first",
        "security-prefix",
        "doubled-conventional-scope",
        "no-from-version",
    ],
)
def test_parse_bump(title, expected_package, expected_to) -> None:
    bump = _parse_bump(title)
    assert bump is not None
    assert bump.package == expected_package
    assert bump.to_ver == expected_to


def test_parse_bump_group_title_returns_none() -> None:
    """Grouped PR title must not be parsed as a single-package bump."""
    assert _parse_bump("Bump the production-dependencies group with 3 updates") is None


def test_parse_bump_unparseable_returns_none() -> None:
    assert _parse_bump("chore: update lockfile") is None
    assert _parse_bump("") is None


# ---------------------------------------------------------------------------
# Security flag
# ---------------------------------------------------------------------------


def test_is_security_title_detects_bracket_prefix() -> None:
    assert _is_security_title("[Security] Bump lodash from 4.17.11 to 4.17.21") is True


def test_is_security_title_false_for_normal() -> None:
    assert _is_security_title("Bump lodash from 4.17.11 to 4.17.21") is False


# ---------------------------------------------------------------------------
# Grouped PR body parsing
# ---------------------------------------------------------------------------

_SAMPLE_GROUP_BODY_3COL = """\
## Bumped dependencies

| Package | From | To |
| ------- | ---- | -- |
| lodash  | 4.17.11 | 4.17.21 |
| express | 4.18.0  | 4.19.0  |
"""


_SAMPLE_GROUP_BODY_NO_TABLE = """\
This is a regular PR with no update table.
Just some prose.
"""


def test_parse_group_body_three_column() -> None:
    rows = _parse_group_body(_SAMPLE_GROUP_BODY_3COL)
    assert rows is not None
    assert len(rows) == 2
    pkgs = {r.package for r in rows}
    assert "lodash" in pkgs
    assert "express" in pkgs
    lodash = next(r for r in rows if r.package == "lodash")
    assert lodash.from_ver == "4.17.11"
    assert lodash.to_ver == "4.17.21"


def test_parse_group_body_no_table_returns_none() -> None:
    result = _parse_group_body(_SAMPLE_GROUP_BODY_NO_TABLE)
    assert result is None


def test_parse_group_body_empty_string_returns_none() -> None:
    assert _parse_group_body("") is None


# ---------------------------------------------------------------------------
# split_name_ver helper
# ---------------------------------------------------------------------------


def test_split_name_ver_regular() -> None:
    assert split_name_version("lodash@4.17.21") == ("lodash", "4.17.21")


def test_split_name_ver_scoped() -> None:
    name, ver = split_name_version("@babel/core@7.22.0")
    assert name == "@babel/core"
    assert ver == "7.22.0"


def test_split_name_ver_no_at() -> None:
    name, ver = split_name_version("lodash")
    assert name == "lodash"
    assert ver == ""


# ---------------------------------------------------------------------------
# Owner/repo extraction
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Supersession check (with lockfile_resolved)
# ---------------------------------------------------------------------------


def _make_pr(title: str) -> DependabotPR:
    pr = DependabotPR(
        number=1,
        title=title,
        head_ref="",
        repo_path="/repo",
        repo_label_str="repo",
    )
    pr.bump = _parse_bump(title)
    return pr


def test_check_superseded_high_confidence_from_resolved() -> None:
    pr = _make_pr("Bump lodash from 4.17.11 to 4.17.21")
    superseded, current = _check_superseded(
        pr,
        lockfile_versions=set(),
        manifest_versions={},
        lockfile_resolved={"lodash": "4.17.21"},
    )
    assert superseded is True
    assert current == "4.17.21"
    assert pr.low_confidence is False


@pytest.mark.parametrize("locked", ["2.0.0-rc.1", "2.0.0rc1"])
def test_a_lock_on_the_targets_prerelease_keeps_the_pr_open(locked: str) -> None:
    pr = _make_pr(f"Bump foo from {locked} to 2.0.0")
    superseded, current = _check_superseded(
        pr, lockfile_versions=set(), manifest_versions={}, lockfile_resolved={"foo": locked}
    )
    assert superseded is False
    assert current == locked


def test_check_superseded_low_confidence_from_text_search() -> None:
    pr = _make_pr("Bump lodash from 4.17.11 to 4.17.21")
    superseded, current = _check_superseded(
        pr,
        lockfile_versions={"lodash@4.17.21"},
        manifest_versions={},
        lockfile_resolved={},  # empty → falls back to text search
    )
    assert superseded is True
    assert current == "4.17.21"
    assert pr.low_confidence is True  # text-search fallback


def test_check_superseded_found_in_lockfile() -> None:
    pr = _make_pr("Bump lodash from 4.17.11 to 4.17.21")
    lockfile_versions = {"lodash@4.17.21", "express@4.18.0"}
    superseded, current = _check_superseded(pr, lockfile_versions, {})
    assert superseded is True
    assert current == "4.17.21"


def test_check_superseded_older_version_in_lockfile() -> None:
    pr = _make_pr("Bump lodash from 4.17.11 to 4.17.21")
    lockfile_versions = {"lodash@4.17.15"}  # < 4.17.21
    superseded, current = _check_superseded(pr, lockfile_versions, {})
    assert superseded is False
    assert current == "4.17.15"


def test_check_superseded_not_in_any_lockfile() -> None:
    pr = _make_pr("Bump lodash from 4.17.11 to 4.17.21")
    superseded, current = _check_superseded(pr, set(), {})
    assert superseded is None
    assert current is None


def test_check_superseded_found_in_manifest() -> None:
    pr = _make_pr("Bump golang.org/x/net from 0.14.0 to 0.17.0")
    manifest = {"golang.org/x/net": "0.17.0"}
    superseded, current = _check_superseded(pr, set(), manifest)
    assert superseded is True
    assert current == "0.17.0"


def test_check_superseded_short_name_does_not_match_unrelated_package() -> None:
    """``bar`` in a lockfile must not answer for ``github.com/foo/bar``.

    A high-confidence match here makes ``--close`` close a live PR.
    """
    pr = _make_pr("Bump github.com/foo/bar from 1.0.0 to 1.1.0")

    superseded, current = _check_superseded(
        pr,
        lockfile_versions=set(),
        manifest_versions={},
        lockfile_resolved={"bar": "9.0.0"},
    )

    assert superseded is None
    assert current is None


def test_check_superseded_module_path_tail_still_matches_a_module_path() -> None:
    """The fallback stays for module-path keys that only differ by a prefix."""
    pr = _make_pr("Bump golang.org/x/text from 0.13.0 to 0.14.0")

    superseded, current = _check_superseded(
        pr,
        lockfile_versions=set(),
        manifest_versions={"x/text": "0.14.0"},
    )

    assert superseded is True
    assert current == "0.14.0"


def test_check_superseded_unparseable_pr_returns_none() -> None:
    pr = DependabotPR(
        number=2,
        title="chore: update lockfile",
        head_ref="",
        repo_path="/repo",
        repo_label_str="repo",
    )
    # bump is None — cannot determine supersession
    superseded, _current = _check_superseded(pr, {"foo@1.0"}, {})
    assert superseded is None


# ---------------------------------------------------------------------------
# Grouped PR close safety
# ---------------------------------------------------------------------------


def test_grouped_pr_not_closed_when_row_low_confidence(tmp_path: Path) -> None:
    """Grouped PRs with any low-confidence row must not be auto-closed."""
    fake_repo = str(tmp_path)

    group_pr_data = [
        {
            "number": 77,
            "title": "Bump the production-dependencies group with 2 updates",
            "headRefName": "dependabot/npm/group-1",
        }
    ]

    group_body = """\
| Package | From | To |
| ------- | ---- | -- |
| lodash  | 4.17.11 | 4.17.21 |
| express | 4.18.0  | 4.19.0  |
"""

    mock_git = MagicMock(returncode=0, stdout="origin/main\n")

    with (
        patch(
            "repo_ops_dependabot.dependabot.discover_repos",
            return_value={"c": fake_repo},
        ),
        patch(
            "repo_ops_dependabot.dependabot._github_remote",
            return_value="https://github.com/owner/repo",
        ),
        patch(
            "repo_ops_dependabot.dependabot._gh_list_dependabot_prs",
            return_value=(group_pr_data, ""),
        ),
        patch(
            "repo_ops_dependabot.dependabot._gh_pr_body",
            return_value=(group_body, ""),
        ),
        # lockfile_resolved is empty → falls back to text search (low confidence)
        patch(
            "repo_ops_dependabot.dependabot._lockfile_resolved",
            return_value={},
        ),
        patch(
            "repo_ops_dependabot.dependabot._lockfile_versions",
            return_value={"lodash@4.17.21", "express@4.19.0"},
        ),
        patch("repo_ops_dependabot.dependabot._manifest_versions", return_value={}),
        patch("repo_ops_dependabot.dependabot.run_git", return_value=mock_git),
        patch("repo_ops_dependabot.dependabot._gh_close_pr", return_value="") as mock_close,
    ):
        main(["--close", fake_repo])
        # Low-confidence rows → grouped PR must NOT be closed
        mock_close.assert_not_called()


def test_unparseable_grouped_pr_never_closed(tmp_path: Path) -> None:
    """Grouped PR where body fetch fails must never be closed."""
    fake_repo = str(tmp_path)

    group_pr_data = [
        {
            "number": 88,
            "title": "Bump the security group with 2 updates",
            "headRefName": "dependabot/npm/security-group",
        }
    ]

    mock_git = MagicMock(returncode=0, stdout="origin/main\n")

    with (
        patch(
            "repo_ops_dependabot.dependabot.discover_repos",
            return_value={"c": fake_repo},
        ),
        patch(
            "repo_ops_dependabot.dependabot._github_remote",
            return_value="https://github.com/owner/repo",
        ),
        patch(
            "repo_ops_dependabot.dependabot._gh_list_dependabot_prs",
            return_value=(group_pr_data, ""),
        ),
        patch(
            "repo_ops_dependabot.dependabot._gh_pr_body",
            return_value=("", "gh error: not found"),
        ),
        patch("repo_ops_dependabot.dependabot._lockfile_resolved", return_value={}),
        patch("repo_ops_dependabot.dependabot._lockfile_versions", return_value=set()),
        patch("repo_ops_dependabot.dependabot._manifest_versions", return_value={}),
        patch("repo_ops_dependabot.dependabot.run_git", return_value=mock_git),
        patch("repo_ops_dependabot.dependabot._gh_close_pr", return_value="") as mock_close,
    ):
        main(["--close", fake_repo])
        mock_close.assert_not_called()


# ---------------------------------------------------------------------------
# Manifest version extraction
# ---------------------------------------------------------------------------


def test_manifest_versions_go_mod(tmp_path: Path) -> None:
    go_mod = tmp_path / "go.mod"
    go_mod.write_text(
        "module example.com/app\n\ngo 1.21\n\nrequire (\n\tgolang.org/x/net v0.17.0\n)\n",
        encoding="utf-8",
    )
    versions = _manifest_versions(str(tmp_path))
    assert versions.get("golang.org/x/net") == "0.17.0"


def test_manifest_versions_ignores_vendored_go_mod(tmp_path: Path) -> None:
    """A vendored dependency's go.mod requirements are not this repo's versions."""
    (tmp_path / "go.mod").write_text("module example.com/app\n", encoding="utf-8")
    vendor = tmp_path / "vendor" / "example.com" / "lib"
    vendor.mkdir(parents=True)
    (vendor / "go.mod").write_text(
        "module example.com/lib\n\nrequire (\n\tgolang.org/x/text v9.9.9\n)\n",
        encoding="utf-8",
    )

    versions = _manifest_versions(str(tmp_path))

    assert "golang.org/x/text" not in versions


def test_manifest_versions_cargo_lock(tmp_path: Path) -> None:
    cargo_lock = tmp_path / "Cargo.lock"
    cargo_lock.write_text(
        '[[package]]\nname = "serde"\nversion = "1.0.197"\n',
        encoding="utf-8",
    )
    versions = _manifest_versions(str(tmp_path))
    assert versions.get("serde") == "1.0.197"


def test_manifest_versions_reads_dockerfile_image_pins(tmp_path: Path) -> None:
    """Container PRs are only resolvable if FROM pins reach the version map."""
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "Dockerfile").write_text(
        "FROM oven/bun:1.4.2-alpine AS deps\n"
        "FROM node:26.9.0-slim AS builder\n"
        "FROM node:26.9.0-slim AS runner\n"
    )
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "Dockerfile").write_text("FROM node:18-slim\n")

    versions = _manifest_versions(str(tmp_path))

    assert versions["oven/bun"] == "1.4.2-alpine"
    # Vendored trees are pruned rather than read.
    assert versions["node"] == "26.9.0-slim"


def test_manifest_versions_keeps_highest_pin_across_stages(tmp_path: Path) -> None:
    """A stale early stage must not mask a current one."""
    (tmp_path / "Dockerfile").write_text("FROM node:22-slim AS old\nFROM node:26.9.0-slim AS new\n")

    assert _manifest_versions(str(tmp_path))["node"] == "26.9.0-slim"


def test_manifest_versions_reads_actions_pins(tmp_path: Path) -> None:
    """Actions PRs name the full uses: path; a SHA pin's version is its comment."""
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    sha = "99dfb9093ab089d28f76d8036322a7c062259e76"
    (wf / "ci.yml").write_text(
        "jobs:\n  a:\n    steps:\n"
        f"      - uses: Rethunk-Tech/gh-actions/setup-go@{sha} # v1.13\n"
        "      - uses: actions/checkout@v4\n"
        f"      - uses: actions/cache@{sha}\n"
    )
    (wf / "old.yml").write_text(f"      - uses: Rethunk-Tech/gh-actions/setup-go@{sha} # v1.12\n")

    versions = _manifest_versions(str(tmp_path))

    assert versions["Rethunk-Tech/gh-actions/setup-go"] == "1.13"
    assert versions["actions/checkout"] == "4"
    # An uncommented SHA carries no comparable version.
    assert "actions/cache" not in versions

    title = (
        "chore(deps): bump Rethunk-Tech/gh-actions/setup-go from 1.12 to 1.13 in the actions group"
    )
    pr = DependabotPR(
        number=3, title=title, head_ref="", repo_path="", repo_label_str="", bump=_parse_bump(title)
    )
    assert _check_superseded(pr, set(), versions) == (True, "1.13")


def test_manifest_versions_empty_repo(tmp_path: Path) -> None:
    versions = _manifest_versions(str(tmp_path))
    assert versions == {}


# ---------------------------------------------------------------------------
# CLI smoke tests
# ---------------------------------------------------------------------------


def test_dependabot_help_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["--help"])
    assert exc_info.value.code == 0
    out = capsys.readouterr().out
    assert "--close" in out
    assert "uv.lock" in out
    assert "poetry.lock" in out
    assert "pdm.lock" in out
    assert "Pipfile.lock" in out


def test_dependabot_dry_run_no_close_calls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without --close, gh pr close is never called."""
    with (
        patch("repo_ops_dependabot.dependabot.discover_repos", return_value={}),
        patch("repo_ops_dependabot.dependabot._gh_close_pr") as mock_close,
    ):
        main([str(tmp_path)])
        mock_close.assert_not_called()


def test_dependabot_parser_close_flag() -> None:
    parser = build_dependabot_parser()
    args = parser.parse_args(["--close"])
    assert args.close is True
    args_no_close = parser.parse_args([])
    assert args_no_close.close is False


def test_dependabot_exclude_unions_cli_and_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli_excluded = str(tmp_path / "cli-excluded")
    config_excluded = str(tmp_path / "config-excluded")
    kept = str(tmp_path / "kept")
    discovered = {
        "cli": cli_excluded,
        "config": config_excluded,
        "kept": kept,
    }
    for repo in discovered.values():
        Path(repo).mkdir()
    (Path(config_excluded) / ".repo-ops.toml").write_text('exclude = ["*"]\n', encoding="utf-8")
    (tmp_path / ".repo-ops.toml").write_text('exclude = ["*"]\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    with (
        patch(
            "repo_ops_dependabot.dependabot.discover_repos",
            return_value=discovered,
        ),
        patch(
            "repo_ops_dependabot.dependabot.load_global_config",
            return_value={},
        ),
        patch(
            "repo_ops_dependabot.dependabot._github_remote",
            return_value="https://github.com/owner/repo",
        ) as mock_remote,
        patch(
            "repo_ops_dependabot.dependabot._gh_list_dependabot_prs",
            return_value=([], ""),
        ),
        patch("repo_ops_dependabot.dependabot.run_git"),
    ):
        assert main(["--exclude", "cli-excluded", str(tmp_path)]) == 0

    scanned_paths = {call.args[0] for call in mock_remote.call_args_list}
    assert scanned_paths == {kept}
    assert "excluded: 2 repo(s)" in capsys.readouterr().out


def test_dependabot_exclude_filters_repositories_from_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    keep = tmp_path / "keep"
    drop = tmp_path / "drop"
    keep.mkdir()
    drop.mkdir()
    seen: list[str] = []

    (drop / ".repo-ops.toml").write_text('exclude = ["*"]\n', encoding="utf-8")
    monkeypatch.chdir(keep)
    monkeypatch.setattr(
        "repo_ops_dependabot.dependabot.discover_repos",
        lambda *args, **kwargs: {
            "keep-common": str(keep),
            "drop-common": str(drop),
        },
    )
    monkeypatch.setattr(
        "repo_ops_dependabot.dependabot.load_global_config",
        lambda: {},
    )
    monkeypatch.setattr(
        "repo_ops_dependabot.dependabot._github_remote",
        lambda repo: seen.append(repo) or "https://github.com/owner/repo",
    )
    monkeypatch.setattr(
        "repo_ops_dependabot.dependabot._gh_list_dependabot_prs",
        lambda *args, **kwargs: ([], ""),
    )
    monkeypatch.setattr(
        "repo_ops_dependabot.dependabot.run_git",
        lambda *args, **kwargs: MagicMock(returncode=0, stdout=""),
    )

    assert main([str(tmp_path)]) == 0
    assert seen == [str(keep)]
    assert "excluded: 1 repo(s)" in capsys.readouterr().out


def test_dependabot_close_calls_gh_pr_close(tmp_path: Path) -> None:
    """With --close and a superseded high-confidence PR, gh pr close is invoked."""
    fake_repo = str(tmp_path)

    mock_pr_data = [
        {
            "number": 42,
            "title": "Bump lodash from 4.17.11 to 4.17.21",
            "headRefName": "dependabot/npm/lodash-4.17.21",
        }
    ]

    def mock_discover(roots: list, **kwargs: object) -> dict:
        return {"common": fake_repo}

    mock_git_result = MagicMock(returncode=0, stdout="origin/main\n")
    with (
        patch("repo_ops_dependabot.dependabot.discover_repos", side_effect=mock_discover),
        patch(
            "repo_ops_dependabot.dependabot._github_remote",
            return_value="https://github.com/owner/repo",
        ),
        patch(
            "repo_ops_dependabot.dependabot._gh_list_dependabot_prs",
            return_value=(mock_pr_data, ""),
        ),
        # High-confidence via lockfile_resolved
        patch(
            "repo_ops_dependabot.dependabot._lockfile_resolved",
            return_value={"lodash": "4.17.21"},
        ),
        patch(
            "repo_ops_dependabot.dependabot._lockfile_versions",
            return_value=set(),
        ),
        patch("repo_ops_dependabot.dependabot._manifest_versions", return_value={}),
        patch("repo_ops_dependabot.dependabot.run_git", return_value=mock_git_result),
        patch("repo_ops_dependabot.dependabot._close_blocker", return_value=""),
        patch("repo_ops_dependabot.dependabot._gh_close_pr", return_value="") as mock_close,
    ):
        main(["--close", fake_repo])
        mock_close.assert_called_once()
        call_args = mock_close.call_args
        assert call_args[0][1] == 42  # pr_number


def test_deno_lock_resolves_npm_and_jsr_high_confidence(tmp_path: Path) -> None:
    """Deno lockfile entries support high-confidence Dependabot supersession."""
    fake_repo = str(tmp_path)
    (tmp_path / "deno.lock").write_text(
        json.dumps(
            {
                "version": "4",
                "specifiers": {
                    "npm:chalk@5.3.0": "5.3.0",
                    "jsr:@scope/pkg@1.2.3": "1.2.3",
                },
                "npm": {"chalk@5.3.0": {}},
                "jsr": {"@scope/pkg@1.2.3": {}},
            }
        ),
        encoding="utf-8",
    )
    mock_pr_data = [
        {
            "number": 61,
            "title": "Bump chalk from 5.2.0 to 5.3.0",
            "headRefName": "dependabot/deno/chalk-5.3.0",
        },
        {
            "number": 62,
            "title": "Bump @scope/pkg from 1.0.0 to 1.2.3",
            "headRefName": "dependabot/deno/pkg-1.2.3",
        },
    ]
    mock_git_result = MagicMock(returncode=0, stdout="origin/main\n")

    resolved = _lockfile_resolved(fake_repo)
    assert resolved["chalk"] == "5.3.0"
    assert resolved["@scope/pkg"] == "1.2.3"
    assert resolved["scope/pkg"] == "1.2.3"

    with (
        patch(
            "repo_ops_dependabot.dependabot._github_remote",
            return_value="https://github.com/owner/repo",
        ),
        patch(
            "repo_ops_dependabot.dependabot._gh_list_dependabot_prs",
            return_value=(mock_pr_data, ""),
        ),
        patch("repo_ops_dependabot.dependabot.run_git", return_value=mock_git_result),
        patch("repo_ops_dependabot.dependabot._close_blocker", return_value=""),
        patch("repo_ops_dependabot.dependabot._gh_close_pr", return_value="") as mock_close,
    ):
        results = scan_repos([fake_repo], do_close=True, repo_paths=[fake_repo])

    prs = results[0].prs
    assert all(pr.superseded is True for pr in prs)
    assert all(pr.low_confidence is False for pr in prs)
    assert {pr.current_ver for pr in prs} == {"5.3.0", "1.2.3"}
    assert mock_close.call_count == 2


def test_dependabot_close_comment_when_default_branch_unresolved(
    tmp_path: Path,
) -> None:
    """When origin/HEAD can't be resolved, the close comment must not claim 'main'."""
    fake_repo = str(tmp_path)

    mock_pr_data = [
        {
            "number": 42,
            "title": "Bump lodash from 4.17.11 to 4.17.21",
            "headRefName": "dependabot/npm/lodash-4.17.21",
        }
    ]

    # symbolic-ref resolution fails (e.g. detached / no origin/HEAD ref)
    mock_git_result = MagicMock(returncode=1, stdout="")
    with (
        patch(
            "repo_ops_dependabot.dependabot.discover_repos",
            return_value={"c": fake_repo},
        ),
        patch(
            "repo_ops_dependabot.dependabot._github_remote",
            return_value="https://github.com/owner/repo",
        ),
        patch(
            "repo_ops_dependabot.dependabot._gh_list_dependabot_prs",
            return_value=(mock_pr_data, ""),
        ),
        patch(
            "repo_ops_dependabot.dependabot._lockfile_resolved",
            return_value={"lodash": "4.17.21"},
        ),
        patch(
            "repo_ops_dependabot.dependabot._lockfile_versions",
            return_value=set(),
        ),
        patch("repo_ops_dependabot.dependabot._manifest_versions", return_value={}),
        patch("repo_ops_dependabot.dependabot.run_git", return_value=mock_git_result),
        patch("repo_ops_dependabot.dependabot._close_blocker", return_value=""),
        patch("repo_ops_dependabot.dependabot._gh_close_pr", return_value="") as mock_close,
    ):
        main(["--close", fake_repo])
        mock_close.assert_called_once()
        comment = mock_close.call_args[0][2]
        assert "main" not in comment
        assert "could not resolve default branch" in comment


def test_dependabot_low_confidence_never_closed(tmp_path: Path) -> None:
    """Low-confidence text-search match must not trigger close even with --close."""
    fake_repo = str(tmp_path)

    mock_pr_data = [
        {
            "number": 55,
            "title": "Bump lodash from 4.17.11 to 4.17.21",
            "headRefName": "dependabot/npm/lodash-4.17.21",
        }
    ]

    mock_git_result = MagicMock(returncode=0, stdout="origin/main\n")
    with (
        patch(
            "repo_ops_dependabot.dependabot.discover_repos",
            return_value={"c": fake_repo},
        ),
        patch(
            "repo_ops_dependabot.dependabot._github_remote",
            return_value="https://github.com/owner/repo",
        ),
        patch(
            "repo_ops_dependabot.dependabot._gh_list_dependabot_prs",
            return_value=(mock_pr_data, ""),
        ),
        # No lockfile_resolved → text-search fallback (low confidence)
        patch(
            "repo_ops_dependabot.dependabot._lockfile_resolved",
            return_value={},
        ),
        patch(
            "repo_ops_dependabot.dependabot._lockfile_versions",
            return_value={"lodash@4.17.21"},
        ),
        patch("repo_ops_dependabot.dependabot._manifest_versions", return_value={}),
        patch("repo_ops_dependabot.dependabot.run_git", return_value=mock_git_result),
        patch("repo_ops_dependabot.dependabot._close_blocker", return_value=""),
        patch("repo_ops_dependabot.dependabot._gh_close_pr", return_value="") as mock_close,
    ):
        main(["--close", fake_repo])
        mock_close.assert_not_called()


def test_dependabot_skips_non_github_repos(tmp_path: Path) -> None:
    """Repos without a github.com remote are silently skipped."""
    with (
        patch(
            "repo_ops_dependabot.dependabot.discover_repos",
            return_value={"common": str(tmp_path)},
        ),
        patch("repo_ops_dependabot.dependabot._github_remote", return_value=None),
        patch("repo_ops_dependabot.dependabot._gh_list_dependabot_prs") as mock_list,
    ):
        main([str(tmp_path)])
        mock_list.assert_not_called()


def test_dependabot_main_returns_1_when_gh_unavailable(tmp_path: Path) -> None:
    """main() must return 1 (not 0) on an unexpected error, e.g. gh missing."""
    fake_repo = str(tmp_path)

    with (
        patch(
            "repo_ops_dependabot.dependabot.discover_repos",
            return_value={"c": fake_repo},
        ),
        patch(
            "repo_ops_dependabot.dependabot._github_remote",
            return_value="https://github.com/owner/repo",
        ),
        patch(
            "repo_ops_dependabot.dependabot.shutil.which",
            side_effect=FileNotFoundError("gh"),
        ),
    ):
        rc = main([fake_repo])
    assert rc == 1


def test_dependabot_security_pr_is_flagged(tmp_path: Path) -> None:
    """[Security] PRs have is_security=True in the result."""
    fake_repo = str(tmp_path)

    mock_pr_data = [
        {
            "number": 99,
            "title": "[Security] Bump lodash from 4.17.11 to 4.17.21",
            "headRefName": "dependabot/npm/lodash-4.17.21",
        }
    ]

    mock_git = MagicMock(returncode=0, stdout="origin/main\n")
    with (
        patch(
            "repo_ops_dependabot.dependabot.discover_repos",
            return_value={"c": fake_repo},
        ),
        patch(
            "repo_ops_dependabot.dependabot._github_remote",
            return_value="https://github.com/owner/repo",
        ),
        patch(
            "repo_ops_dependabot.dependabot._gh_list_dependabot_prs",
            return_value=(mock_pr_data, ""),
        ),
        patch("repo_ops_dependabot.dependabot._lockfile_resolved", return_value={}),
        patch("repo_ops_dependabot.dependabot._lockfile_versions", return_value=set()),
        patch("repo_ops_dependabot.dependabot._manifest_versions", return_value={}),
        patch("repo_ops_dependabot.dependabot.run_git", return_value=mock_git),
    ):
        from repo_ops_dependabot.dependabot import scan_repos

        results = scan_repos([fake_repo])
        assert results
        prs = results[0].prs
        assert len(prs) == 1
        assert prs[0].is_security is True


def test_single_update_group_body_is_parsed_from_its_sentence() -> None:
    body = (
        "Updated UnityEngine.Modules from 6000.5.11 to 6000.6.2.\n\n"
        "[![Dependabot compatibility score](https://example.invalid/badge)](https://example.invalid)\n\n"
        "Dependabot will resolve any conflicts with this PR as long as you don't alter it yourself.\n"
    )
    rows = _parse_group_body(body)
    assert rows is not None
    assert [(r.package, r.from_ver, r.to_ver) for r in rows] == [
        ("UnityEngine.Modules", "6000.5.11", "6000.6.2")
    ]


def test_multi_directory_group_title_and_updates_sentences() -> None:
    from repo_ops_dependabot.dependabot import _GROUP_RE

    assert _GROUP_RE.match("chore(deps): bump the all group across 2 directories with 2 updates")
    rows = _parse_group_body(
        "Updates `python` from 3.14.10-slim to 3.15.0-slim\n\n"
        "Updates `ggml-org/whisper.cpp` from `a7ec221` to `0751e15`\n"
    )
    assert rows is not None
    assert [(r.package, r.from_ver, r.to_ver) for r in rows] == [
        ("python", "3.14.10-slim", "3.15.0-slim"),
        ("ggml-org/whisper.cpp", "a7ec221", "0751e15"),
    ]


def test_nested_old_copy_keeps_pr_open(tmp_path: Path) -> None:
    """A newer hoisted copy elsewhere must not hide the copy the PR bumps."""
    (tmp_path / "package-lock.json").write_text(
        json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {
                    "": {},
                    "node_modules/semver": {"version": "6.3.0"},
                    "node_modules/other/node_modules/semver": {"version": "7.6.0"},
                },
            }
        ),
        encoding="utf-8",
    )
    pr = _make_pr("Bump semver from 6.3.0 to 6.3.1")
    superseded, current = _check_superseded(
        pr,
        _lockfile_versions(str(tmp_path)),
        _manifest_versions(str(tmp_path)),
        _lockfile_resolved(str(tmp_path)),
    )
    assert superseded is False
    assert current == "6.3.0"


def test_cargo_duplicate_old_copy_keeps_pr_open(tmp_path: Path) -> None:
    (tmp_path / "Cargo.lock").write_text(
        '[[package]]\nname = "rustls"\nversion = "0.21.0"\n\n'
        '[[package]]\nname = "rustls"\nversion = "0.23.10"\n',
        encoding="utf-8",
    )
    pr = _make_pr("Bump rustls from 0.21.0 to 0.21.12")
    superseded, _current = _check_superseded(
        pr,
        _lockfile_versions(str(tmp_path)),
        _manifest_versions(str(tmp_path)),
        _lockfile_resolved(str(tmp_path)),
    )
    assert superseded is False


def test_newer_line_bump_closes_despite_older_major_copy(tmp_path: Path) -> None:
    (tmp_path / "Cargo.lock").write_text(
        '[[package]]\nname = "rustls"\nversion = "0.21.0"\n\n'
        '[[package]]\nname = "rustls"\nversion = "0.23.10"\n',
        encoding="utf-8",
    )
    pr = _make_pr("Bump rustls from 0.23.0 to 0.23.5")
    superseded, current = _check_superseded(
        pr,
        _lockfile_versions(str(tmp_path)),
        _manifest_versions(str(tmp_path)),
        _lockfile_resolved(str(tmp_path)),
    )
    assert superseded is True
    assert current == "0.23.10"


def test_go_major_suffix_does_not_match_another_module(tmp_path: Path) -> None:
    """``/v5`` is not a module name: pgx/v5 must not answer for chi/v5."""
    (tmp_path / "go.mod").write_text(
        "module example.com/app\n\ngo 1.23\n\n"
        "require github.com/go-chi/chi/v5 v5.0.0\n\n"
        "require (\n\tgithub.com/jackc/pgx/v5 v5.7.0\n)\n\n"
        "exclude (\n\tgithub.com/jackc/pgx/v5 v5.9.0\n)\n",
        encoding="utf-8",
    )
    versions = _manifest_versions(str(tmp_path))
    assert versions["github.com/go-chi/chi/v5"] == "5.0.0"
    assert versions["github.com/jackc/pgx/v5"] == "5.7.0"
    pr = _make_pr("Bump github.com/go-chi/chi/v5 from 5.0.0 to 5.1.0")
    assert _check_superseded(pr, set(), {"github.com/jackc/pgx/v5": "5.7.0"}) == (None, None)


def _git(cwd: Path, *args: str) -> None:
    import subprocess

    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _lock(version: str) -> str:
    return json.dumps(
        {"lockfileVersion": 3, "packages": {"": {}, "node_modules/lodash": {"version": version}}}
    )


@pytest.mark.parametrize("state", ["unpushed", "dirty"])
def test_close_skipped_when_checkout_is_not_the_remote_branch(tmp_path: Path, state: str) -> None:
    """A bump only in the local checkout has not superseded anything on GitHub."""
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(repo))
    (repo / "package-lock.json").write_text(_lock("4.17.11"), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "push", "-q", "origin", "HEAD:main")
    _git(repo, "remote", "set-head", "origin", "main")
    (repo / "package-lock.json").write_text(_lock("4.17.21"), encoding="utf-8")
    if state == "unpushed":
        _git(repo, "commit", "-qam", "bump")
    prs = [{"number": 7, "title": "Bump lodash from 4.17.11 to 4.17.21", "headRefName": "x"}]
    with (
        patch(
            "repo_ops_dependabot.dependabot._github_remote",
            return_value="https://github.com/owner/repo",
        ),
        patch("repo_ops_dependabot.dependabot._gh_list_dependabot_prs", return_value=(prs, "")),
        patch("repo_ops_dependabot.dependabot._gh_close_pr", return_value="") as mock_close,
    ):
        results = scan_repos([str(repo)], do_close=True, repo_paths=[str(repo)])

    assert results[0].prs[0].superseded is True
    mock_close.assert_not_called()
    assert "not closed" in results[0].prs[0].close_error


def test_multi_package_title_needs_every_package_superseded() -> None:
    pr = _make_pr("Bump foo and bar from 1.0.0 to 2.0.0")
    superseded, _current = _check_superseded(
        pr, set(), {}, lockfile_resolved={"foo": "2.0.0", "bar": "1.0.0"}
    )
    assert superseded is False


def _synced_repo(tmp_path: Path, branch: str = "main") -> Path:
    """A clone whose HEAD equals origin/<branch> (origin/HEAD set), lodash 4.17.21 locked."""
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    _git(tmp_path, "init", "-q", "--bare", "-b", branch, str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(repo))
    (repo / "package-lock.json").write_text(_lock("4.17.21"), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "push", "-q", "origin", f"HEAD:{branch}")
    _git(repo, "remote", "set-head", "origin", branch)
    return repo


_LODASH_PR = {"number": 7, "title": "Bump lodash from 4.17.11 to 4.17.21", "headRefName": "x"}


def _scan(repo: Path, prs: list[dict], *, close: bool = True, body: tuple[str, str] = ("", "")):
    with (
        patch(
            "repo_ops_dependabot.dependabot._github_remote",
            return_value="https://github.com/owner/repo",
        ),
        patch("repo_ops_dependabot.dependabot._gh_list_dependabot_prs", return_value=(prs, "")),
        patch("repo_ops_dependabot.dependabot._gh_pr_body", return_value=body),
        patch("repo_ops_dependabot.dependabot._gh_close_pr", return_value="") as mock_close,
    ):
        results = scan_repos([str(repo)], do_close=close, repo_paths=[str(repo)])
    return results[0], mock_close


def test_close_proceeds_on_a_clean_in_sync_checkout(tmp_path: Path) -> None:
    rr, mock_close = _scan(_synced_repo(tmp_path), [_LODASH_PR])

    mock_close.assert_called_once()
    assert rr.prs[0].close_error == ""


def test_close_refused_when_git_status_fails(tmp_path: Path) -> None:
    from repo_ops_core.git import run_git as real_run_git

    def run_git(repo, *args, **kw):
        if args[:1] == ("status",):
            return MagicMock(returncode=128, stdout="")
        return real_run_git(repo, *args, **kw)

    with patch("repo_ops_dependabot.dependabot.run_git", side_effect=run_git):
        rr, mock_close = _scan(_synced_repo(tmp_path), [_LODASH_PR])

    mock_close.assert_not_called()
    assert "uncommitted changes" in rr.prs[0].close_error


@pytest.mark.parametrize("branch", ["main", "rel/origin/x"])
def test_pr_into_a_non_default_base_is_never_closed(tmp_path: Path, branch: str) -> None:
    """The default branch is read whole, so 'origin/' inside its name survives."""
    pr = {**_LODASH_PR, "baseRefName": "release/1.x"}
    rr, mock_close = _scan(_synced_repo(tmp_path, branch), [pr])

    mock_close.assert_not_called()
    assert rr.prs[0].is_unparseable
    assert rr.prs[0].unparseable_reason == f"targets release/1.x, not {branch}"


def test_fetched_group_body_without_updates_is_never_closed(tmp_path: Path) -> None:
    pr = {"number": 9, "title": "Bump the dev group with 2 updates", "headRefName": "g"}
    rr, mock_close = _scan(_synced_repo(tmp_path), [pr], body=("Just prose.", ""))

    mock_close.assert_not_called()
    assert rr.prs[0].is_unparseable
    assert "could not parse" in rr.prs[0].unparseable_reason


def test_manifest_versions_ignores_vendored_cargo_lock(tmp_path: Path) -> None:
    (tmp_path / "Cargo.lock").write_text(
        '[[package]]\nname = "serde"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    vendored = tmp_path / "node_modules" / "n"
    vendored.mkdir(parents=True)
    (vendored / "Cargo.lock").write_text(
        '[[package]]\nname = "serde"\nversion = "9.9.9"\n', encoding="utf-8"
    )

    assert _manifest_versions(str(tmp_path))["serde"] == "1.0.0"


def test_parse_group_body_two_cell_arrow_rows() -> None:
    rows = _parse_group_body(
        "| Package | Update |\n| --- | --- |\n| lodash | `4.17.11` → `4.17.21` |\n"
    )

    assert rows is not None
    assert [(r.package, r.from_ver, r.to_ver) for r in rows] == [("lodash", "4.17.11", "4.17.21")]


@pytest.mark.parametrize(
    ("gh_error", "close_error", "rc"),
    [("gh not on PATH", "", 1), ("", "boom", 1), ("", "not closed: dirty", 0), ("", "", 0)],
)
def test_exit_code_and_report_for_gh_failures(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    gh_error: str,
    close_error: str,
    rc: int,
) -> None:
    pr = DependabotPR(7, "Bump x from 1 to 2", "h", str(tmp_path), "lbl", superseded=True)
    pr.close_error = close_error
    rr = RepoResult(label="lbl", path=str(tmp_path), remote="o/r", prs=[pr], gh_error=gh_error)
    with (
        patch("repo_ops_dependabot.dependabot.discover_repos", return_value={"c": str(tmp_path)}),
        patch("repo_ops_dependabot.dependabot.scan_repos", return_value=[rr]),
    ):
        assert main(["--close", str(tmp_path)]) == rc

    out = capsys.readouterr().out
    if gh_error:
        assert f"gh error: {gh_error}" in out
    elif close_error == "boom":
        assert "close FAILED: boom" in out
