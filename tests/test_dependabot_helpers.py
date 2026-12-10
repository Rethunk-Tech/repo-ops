"""Coverage for repo_ops_dependabot.dependabot URL parsing, gh-absent branches,
and the lockfile text-search scan."""

from __future__ import annotations

import json
import subprocess
import textwrap
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from repo_ops_dependabot import dependabot


def test_owner_repo_ssh_https_and_trailing_slash() -> None:
    assert dependabot._owner_repo("git@github.com:owner/repo.git") == "owner/repo"
    assert dependabot._owner_repo("https://github.com/owner/repo") == "owner/repo"
    assert dependabot._owner_repo("https://github.com/owner/repo/") == "owner/repo"
    assert dependabot._owner_repo("https://gitlab.com/owner/repo") is None


def test_gh_absent_short_circuits_all_gh_helpers() -> None:
    with patch.object(dependabot.shutil, "which", return_value=None):
        prs, err = dependabot._gh_list_dependabot_prs("owner/repo")
        assert prs == []
        assert err == "gh not on PATH"

        body, body_err = dependabot._gh_pr_body("owner/repo", 42)
        assert body == ""
        assert body_err == "gh not on PATH"

        close_err = dependabot._gh_close_pr("owner/repo", 42, "closing")
        assert close_err == "gh not on PATH"


def test_lockfile_versions_scans_package_lock_json(tmp_path: Path) -> None:
    """_lockfile_versions walks the tree and parses a real package-lock.json
    (v1-style 'dependencies' map) into a name@version set."""
    lock = {
        "name": "demo",
        "lockfileVersion": 1,
        "dependencies": {
            "foo": {"version": "1.2.3"},
            "bar": {"version": "4.5.6"},
        },
    }
    (tmp_path / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")

    versions = dependabot._lockfile_versions(str(tmp_path))
    assert "foo@1.2.3" in versions
    assert "bar@4.5.6" in versions


def test_lockfile_scan_parses_each_lockfile_once(tmp_path: Path) -> None:
    (tmp_path / "package-lock.json").write_text(
        json.dumps({"lockfileVersion": 1, "dependencies": {"foo": {"version": "1.2.3"}}}),
        encoding="utf-8",
    )
    real = dependabot.versions_npm_lock
    calls: list[Path] = []

    def counting(path: Path):
        calls.append(path)
        return real(path)

    with patch.object(dependabot, "versions_npm_lock", counting):
        resolved, versions = dependabot._lockfile_scan(str(tmp_path))
    assert len(calls) == 1
    assert resolved == {"foo": "1.2.3"}
    assert "foo@1.2.3" in versions


def test_lockfile_resolved_maps_parser_output(tmp_path: Path) -> None:
    """_lockfile_resolved returns {name: version} from lockfile parsers."""
    npm_lock = {
        "name": "demo",
        "lockfileVersion": 1,
        "dependencies": {
            "lodash": {"version": "4.17.21"},
        },
    }
    (tmp_path / "package-lock.json").write_text(json.dumps(npm_lock), encoding="utf-8")
    (tmp_path / "yarn.lock").write_text(
        textwrap.dedent("""\
            foo@1.0.0:
              version "2.0.0"
        """),
        encoding="utf-8",
    )

    resolved = dependabot._lockfile_resolved(str(tmp_path))

    assert resolved["lodash"] == "4.17.21"
    assert resolved["foo"] == "2.0.0"


def test_lockfile_skip_dirs_apply_only_below_the_repo(tmp_path: Path) -> None:
    """A repo checked out under a SKIP_DIRS name still has its lockfiles read."""
    repo = tmp_path / "build" / "repo"
    (repo / "node_modules" / "dep").mkdir(parents=True)
    lock = '[[package]]\nname = "{}"\nversion = "1.0.0"\n'
    (repo / "uv.lock").write_text(lock.format("kept"), encoding="utf-8")
    (repo / "node_modules" / "dep" / "uv.lock").write_text(lock.format("skipped"), encoding="utf-8")

    assert dependabot._lockfile_resolved(str(repo)) == {"kept": "1.0.0"}


def test_lockfile_resolved_parses_uv_lock(tmp_path: Path) -> None:
    """uv.lock [[package]] entries feed the high-confidence path."""
    (tmp_path / "uv.lock").write_text(
        textwrap.dedent("""\
            version = 1
            requires-python = ">=3.12"

            [[package]]
            name = "fastapi"
            version = "0.139.2"

            [[package]]
            name = "typing-extensions"
            version = "4.12.2"
        """),
        encoding="utf-8",
    )

    resolved = dependabot._lockfile_resolved(str(tmp_path))

    assert resolved["fastapi"] == "0.139.2"
    assert resolved["typing-extensions"] == "4.12.2"


def test_resolve_package_version_uv_lock_high_confidence(tmp_path: Path) -> None:
    """A Python package resolved from uv.lock is high-confidence (auto-close eligible)."""
    (tmp_path / "uv.lock").write_text(
        textwrap.dedent("""\
            version = 1

            [[package]]
            name = "ruff"
            version = "0.15.22"

            [[package]]
            name = "typing-extensions"
            version = "4.12.2"
        """),
        encoding="utf-8",
    )

    resolved = dependabot._lockfile_resolved(str(tmp_path))

    ver, high_conf = dependabot._resolve_package_version("ruff", resolved, set(), {})
    assert ver == "0.15.22"
    assert high_conf is True

    # PEP 503 normalization: PR titles may use underscores where uv.lock
    # stores hyphens.
    ver, high_conf = dependabot._resolve_package_version("typing_extensions", resolved, set(), {})
    assert ver == "4.12.2"
    assert high_conf is True


def test_lockfile_resolved_parses_poetry_lock(tmp_path: Path) -> None:
    """poetry.lock uses the poetry parser for both high-confidence scans."""
    poetry_lock = tmp_path / "poetry.lock"
    poetry_lock.write_text(
        textwrap.dedent("""\
            [[package]]
            name = "poetry-core"
            version = "2.1.3"
        """),
        encoding="utf-8",
    )

    with (
        patch.object(
            dependabot,
            "versions_poetry_lock",
            wraps=dependabot.versions_poetry_lock,
        ) as poetry_parser,
        patch.object(dependabot, "versions_uv_lock") as uv_parser,
    ):
        resolved = dependabot._lockfile_resolved(str(tmp_path))
        versions = dependabot._lockfile_versions(str(tmp_path))

    assert resolved["poetry-core"] == "2.1.3"
    assert versions == {"poetry-core@2.1.3"}
    assert poetry_parser.call_count == 2
    poetry_parser.assert_any_call(poetry_lock)
    uv_parser.assert_not_called()
    ver, high_conf = dependabot._resolve_package_version("poetry_core", resolved, set(), {})
    assert ver == "2.1.3"
    assert high_conf is True


def test_lockfile_resolved_parses_pdm_lock(tmp_path: Path) -> None:
    """pdm.lock [[package]] entries feed the high-confidence path."""
    (tmp_path / "pdm.lock").write_text(
        textwrap.dedent("""\
            [[package]]
            name = "pdm-backend"
            version = "2.4.3"
        """),
        encoding="utf-8",
    )

    resolved = dependabot._lockfile_resolved(str(tmp_path))

    assert resolved["pdm-backend"] == "2.4.3"
    ver, high_conf = dependabot._resolve_package_version("pdm_backend", resolved, set(), {})
    assert ver == "2.4.3"
    assert high_conf is True


def test_lockfile_resolved_parses_pipfile_lock(tmp_path: Path) -> None:
    """Pipfile.lock default and develop entries feed the high-confidence path."""
    lock = {
        "default": {"requests": {"version": "==2.32.4"}},
        "develop": {"pytest": {"version": "==8.4.1"}},
    }
    (tmp_path / "Pipfile.lock").write_text(json.dumps(lock), encoding="utf-8")

    resolved = dependabot._lockfile_resolved(str(tmp_path))

    assert resolved["requests"] == "2.32.4"
    assert resolved["pytest"] == "8.4.1"
    ver, high_conf = dependabot._resolve_package_version("requests", resolved, set(), {})
    assert ver == "2.32.4"
    assert high_conf is True


def test_module_path_fallback_is_go_only_and_prefix_bound() -> None:
    f = dependabot._module_path_version
    assert f("@types/node", {"@acme/node": "30.0.0"}) is None
    assert f("github.com/foo/bar", {"github.com/other/bar": "1.5.0"}) is None
    assert f("github.com/foo/bar/v2", {"foo/bar/v2": "2.1.0"}) == "2.1.0"
    assert f("github.com/foo/bar/sub", {"bar/sub": "1.0.0"}) == "1.0.0"
    assert f("bar/sub", {"github.com/foo/bar/sub": "1.0.0"}) is None


def _proc(returncode: int = 0, stdout: str = "", stderr: str = "") -> MagicMock:
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


def test_gh_reports_timeout_and_unlaunchable_binary() -> None:
    with patch.object(dependabot.shutil, "which", return_value="/usr/bin/gh"):
        with patch(
            "repo_ops_core.gh.subprocess.run", side_effect=subprocess.TimeoutExpired("gh", 1)
        ):
            assert dependabot._gh(["x"]) == (None, f"gh timed out after {dependabot._GH_TIMEOUT}s")
        with patch("repo_ops_core.gh.subprocess.run", side_effect=FileNotFoundError("gone")):
            assert dependabot._gh(["x"]) == (None, "gh failed to start: gone")


@pytest.mark.parametrize(
    ("proc", "list_err", "body_err", "close_err"),
    [
        (_proc(1, stderr="denied"), "denied", "denied", "denied"),
        (_proc(0, stdout="[1"), "gh output parse error", "gh pr view parse error", ""),
        (_proc(0, stdout='{"a": 1}'), "unexpected gh output (not a list)", "", ""),
    ],
)
def test_gh_helpers_report_failed_and_malformed_responses(
    proc: MagicMock, list_err: str, body_err: str, close_err: str
) -> None:
    with patch.object(dependabot, "_gh", return_value=(proc, "")):
        assert dependabot._gh_list_dependabot_prs("o/r")[1].startswith(list_err)
        assert dependabot._gh_pr_body("o/r", 1)[1].startswith(body_err)
        assert dependabot._gh_close_pr("o/r", 1, "c").startswith(close_err)


def test_gh_list_dependabot_prs_passes_explicit_limit() -> None:
    proc = MagicMock(returncode=0, stdout="[]")
    with patch.object(dependabot, "_gh", return_value=(proc, "")) as gh:
        assert dependabot._gh_list_dependabot_prs("o/r") == ([], "")
    args = gh.call_args.args[0]
    assert args[args.index("--limit") + 1] == "1000"
