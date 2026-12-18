"""Tests for the actionlint content-hash result cache."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from repo_ops_upgrade.actions import (
    _LINT_CACHE_MAX_AGE_S,
    _actionlint_cache_path,
    _classify_actionlint_severity,
    _gate_policy_findings,
    _lint_cache_key,
    _load_lint_cache,
    _run_actionlint,
    _save_lint_cache,
    reset_run_caches,
    scan_actions,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SIMPLE_WF = """\
name: CI
on: push
jobs:
  ci:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
"""


def _wf(tmp_path: Path, content: str = _SIMPLE_WF) -> Path:
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    p = wf_dir / "ci.yml"
    p.write_text(content, encoding="utf-8")
    return p


def _actionlint_pass(*_args: object, **_kwargs: object) -> MagicMock:
    return MagicMock(returncode=0, stdout="", stderr="")


def _actionlint_fail(*_args: object, **_kwargs: object) -> MagicMock:
    return MagicMock(returncode=1, stdout="", stderr="lint error text")


# ---------------------------------------------------------------------------
# _actionlint_cache_path
# ---------------------------------------------------------------------------


def test_cache_path_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Default path uses ~/.cache/repo-ops/actionlint-cache.json."""
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    p = _actionlint_cache_path()
    assert p == tmp_path / ".cache" / "repo-ops" / "actionlint-cache.json"


def test_cache_path_xdg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """XDG_CACHE_HOME overrides the default base."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    p = _actionlint_cache_path()
    assert p == tmp_path / "xdg" / "repo-ops" / "actionlint-cache.json"


# ---------------------------------------------------------------------------
# _load_lint_cache / _save_lint_cache
# ---------------------------------------------------------------------------


def test_load_missing_returns_empty(tmp_path: Path) -> None:
    assert _load_lint_cache(tmp_path / "nonexistent.json") == {}


def test_load_corrupt_returns_empty(tmp_path: Path) -> None:
    bad = tmp_path / "corrupt.json"
    bad.write_text("not json{{}", encoding="utf-8")
    assert _load_lint_cache(bad) == {}


def test_load_non_dict_returns_empty(tmp_path: Path) -> None:
    p = tmp_path / "list.json"
    p.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    assert _load_lint_cache(p) == {}


def test_save_and_reload(tmp_path: Path) -> None:
    path = tmp_path / "repo-ops" / "actionlint-cache.json"
    cache = {"abc123": {"result": "error text", "ts": time.time()}}
    _save_lint_cache(path, cache)
    loaded = _load_lint_cache(path)
    assert loaded == cache


def test_save_prunes_old_entries(tmp_path: Path) -> None:
    path = tmp_path / "cache.json"
    old_ts = time.time() - _LINT_CACHE_MAX_AGE_S - 1
    fresh_ts = time.time()
    cache: dict[str, dict] = {
        "old_key": {"result": None, "ts": old_ts},
        "fresh_key": {"result": "err", "ts": fresh_ts},
    }
    _save_lint_cache(path, cache)
    loaded = _load_lint_cache(path)
    assert "old_key" not in loaded
    assert "fresh_key" in loaded


# ---------------------------------------------------------------------------
# _lint_cache_key
# ---------------------------------------------------------------------------


def test_cache_key_changes_on_content(tmp_path: Path) -> None:
    k1 = _lint_cache_key(b"content-a", "v1.0")
    k2 = _lint_cache_key(b"content-b", "v1.0")
    assert k1 != k2


def test_cache_key_changes_on_version(tmp_path: Path) -> None:
    k1 = _lint_cache_key(b"same", "v1.0")
    k2 = _lint_cache_key(b"same", "v2.0")
    assert k1 != k2


def test_cache_key_stable(tmp_path: Path) -> None:
    k1 = _lint_cache_key(b"data", "v1.0")
    k2 = _lint_cache_key(b"data", "v1.0")
    assert k1 == k2


# ---------------------------------------------------------------------------
# _run_actionlint: cache hit avoids subprocess
# ---------------------------------------------------------------------------


def test_cache_hit_skips_subprocess(tmp_path: Path) -> None:
    """A warm cache entry must be returned without invoking the subprocess."""
    wf = _wf(tmp_path)
    wf_bytes = wf.read_bytes()
    version = "1.0.0"
    key = _lint_cache_key(wf_bytes, version)
    lint_cache: dict = {key: {"result": "cached error", "ts": time.time()}}

    subprocess_called = []

    def fake_run(*_args: object, **_kwargs: object) -> MagicMock:  # pragma: no cover
        subprocess_called.append(True)
        return _actionlint_pass()

    with (
        patch("repo_ops_upgrade.actions.shutil.which", return_value="/usr/bin/actionlint"),
        patch("repo_ops_upgrade.actions.run", side_effect=fake_run),
        patch("repo_ops_upgrade.actions._get_actionlint_version", return_value=version),
    ):
        result = _run_actionlint(wf, tmp_path, lint_cache=lint_cache)

    # Old cache entries without a "severity" key default to "error".
    assert result == ("cached error", "error")
    assert not subprocess_called, "subprocess must not be called on cache hit"


def test_cache_miss_runs_subprocess_and_stores(tmp_path: Path) -> None:
    """A cold cache must run the subprocess and populate the cache dict."""
    wf = _wf(tmp_path)
    version = "1.0.0"
    lint_cache: dict = {}

    with (
        patch("repo_ops_upgrade.actions.shutil.which", return_value="/usr/bin/actionlint"),
        patch("repo_ops_upgrade.actions.run", side_effect=_actionlint_fail),
        patch("repo_ops_upgrade.actions._get_actionlint_version", return_value=version),
    ):
        result = _run_actionlint(wf, tmp_path, lint_cache=lint_cache)

    assert result == ("lint error text", "error")
    # Cache must now contain an entry for this file.
    assert len(lint_cache) == 1
    entry = next(iter(lint_cache.values()))
    assert entry["result"] == "lint error text"
    assert "severity" not in entry


def test_cache_pass_stored_as_none(tmp_path: Path) -> None:
    """A passing lint result is stored as None in the cache."""
    wf = _wf(tmp_path)
    version = "1.0.0"
    lint_cache: dict = {}

    with (
        patch("repo_ops_upgrade.actions.shutil.which", return_value="/usr/bin/actionlint"),
        patch("repo_ops_upgrade.actions.run", side_effect=_actionlint_pass),
        patch("repo_ops_upgrade.actions._get_actionlint_version", return_value=version),
    ):
        result = _run_actionlint(wf, tmp_path, lint_cache=lint_cache)

    assert result is None
    entry = next(iter(lint_cache.values()))
    assert entry["result"] is None


# ---------------------------------------------------------------------------
# Content change causes cache miss
# ---------------------------------------------------------------------------


def test_content_change_is_cache_miss(tmp_path: Path) -> None:
    """Changing the workflow file content must produce a different cache key."""
    wf = _wf(tmp_path, "name: A\njobs: {}\n")
    version = "1.0.0"
    lint_cache: dict = {}

    with (
        patch("repo_ops_upgrade.actions.shutil.which", return_value="/usr/bin/actionlint"),
        patch("repo_ops_upgrade.actions.run", side_effect=_actionlint_pass),
        patch("repo_ops_upgrade.actions._get_actionlint_version", return_value=version),
    ):
        _run_actionlint(wf, tmp_path, lint_cache=lint_cache)

    first_key = next(iter(lint_cache))

    # Mutate the file content.
    wf.write_text("name: B\njobs: {}\n", encoding="utf-8")

    call_count = [0]

    def fake_run_counter(*_: object, **__: object) -> MagicMock:
        call_count[0] += 1
        return _actionlint_pass()

    with (
        patch("repo_ops_upgrade.actions.shutil.which", return_value="/usr/bin/actionlint"),
        patch("repo_ops_upgrade.actions.run", side_effect=fake_run_counter),
        patch("repo_ops_upgrade.actions._get_actionlint_version", return_value=version),
    ):
        _run_actionlint(wf, tmp_path, lint_cache=lint_cache)

    assert call_count[0] == 1, "subprocess must run again after content change"
    assert len(lint_cache) == 2
    second_key = next(k for k in lint_cache if k != first_key)
    assert first_key != second_key


# ---------------------------------------------------------------------------
# scan_actions integration: cache is persisted after a run
# ---------------------------------------------------------------------------


def test_scan_actions_saves_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """scan_actions must write the lint cache file after processing workflows."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "ci.yml").write_text(_SIMPLE_WF, encoding="utf-8")

    def fake_run(cmd: list[str], *a: object, **kw: object) -> MagicMock:
        if cmd and cmd[0] == "actionlint":
            return _actionlint_pass()
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch(
            "repo_ops_upgrade.actions.shutil.which",
            side_effect=lambda n: f"/usr/bin/{n}",
        ),
        patch("repo_ops_upgrade.actions.run", side_effect=fake_run),
        patch("repo_ops_upgrade.actions.action_tag_info", return_value=None),
        patch("repo_ops_upgrade.actions._get_actionlint_version", return_value="1.0"),
    ):
        scan_actions(tmp_path, apply=False)

    cache_file = tmp_path / "cache" / "repo-ops" / "actionlint-cache.json"
    assert cache_file.exists(), "cache file must be written after scan_actions"
    data = json.loads(cache_file.read_text(encoding="utf-8"))
    assert len(data) == 1
    entry = next(iter(data.values()))
    assert entry["result"] is None  # lint passed


def test_scan_actions_batches_uncached_workflows(tmp_path: Path) -> None:
    ci = _wf(tmp_path)
    other = ci.with_name("other.yml")
    other.write_text(_SIMPLE_WF.replace("name: CI", "name: Other"), encoding="utf-8")
    commands: list[list[str]] = []
    lint_cache: dict[str, dict] = {}

    def fake_run(cmd: list[str], *_args: object, **_kwargs: object) -> MagicMock:
        commands.append(cmd)
        return _actionlint_pass()

    with (
        patch("repo_ops_upgrade.actions.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"),
        patch("repo_ops_upgrade.actions.run", side_effect=fake_run),
        patch("repo_ops_upgrade.actions._get_actionlint_version", return_value="1.0"),
        patch("repo_ops_upgrade.actions._gate_policy_findings", return_value={}),
        patch("repo_ops_upgrade.actions.action_tag_info", return_value=None),
    ):
        scan_actions(tmp_path, apply=False, lint_cache=lint_cache)

    assert commands == [["actionlint", ".github/workflows/ci.yml", ".github/workflows/other.yml"]]
    assert len(lint_cache) == 2


def test_gate_policy_findings_cached_once_per_repo(tmp_path: Path) -> None:
    reset_run_caches()
    payload = [{"file": ".github/workflows/ci.yml", "action": "example/action"}]
    with (
        patch("repo_ops_upgrade.actions.shutil.which", return_value="/usr/bin/gate"),
        patch(
            "repo_ops_upgrade.actions.run",
            return_value=MagicMock(stdout=json.dumps(payload)),
        ) as run_gate,
    ):
        assert _gate_policy_findings(tmp_path) == {
            ".github/workflows/ci.yml": payload
        }
        assert _gate_policy_findings(tmp_path) == {
            ".github/workflows/ci.yml": payload
        }
    run_gate.assert_called_once()


def test_actionlint_native_findings_are_fatal_shellcheck_warnings_are_not() -> None:
    native = '.github/workflows/ci.yml:1:1: unexpected key "foo"\n'
    warning = (
        ".github/workflows/ci.yml:10:5: shellcheck reported issue in this script: "
        "SC2086:warning: Double quote to prevent globbing\n"
    )
    sc_error = (
        ".github/workflows/ci.yml:10:5: shellcheck reported issue in this script: "
        "SC2086:error: Double quote to prevent globbing\n"
    )
    unparseable = (
        ".github/workflows/ci.yml:10:5: shellcheck reported issue in this script: "
        "something went wrong\n"
    )
    assert _classify_actionlint_severity(native) == "error"
    assert _classify_actionlint_severity(warning) == "warning"
    assert _classify_actionlint_severity(sc_error) == "error"
    assert _classify_actionlint_severity(unparseable) == "error"
    assert _classify_actionlint_severity("") == "error"
    assert _classify_actionlint_severity("actionlint timed out") == "error"


def test_action_too_old_does_not_block_the_bump_that_fixes_it() -> None:
    too_old = (
        '.github/workflows/ci.yml:8:15: the runner of "actions/setup-node@v3" action is too old '
        "to run on GitHub Actions. update the action's version to fix this issue [action]\n"
    )
    assert _classify_actionlint_severity(too_old) == "warning"
    assert (
        _classify_actionlint_severity(
            too_old + '.github/workflows/ci.yml:1:1: unexpected key "foo"\n'
        )
        == "error"
    )


def test_save_keeps_the_newest_4096_of_4097_entries(tmp_path: Path) -> None:
    path = tmp_path / "cache.json"
    now = time.time()
    cache = {f"k{i}": {"result": None, "ts": now - i} for i in range(4097)}
    _save_lint_cache(path, cache)
    loaded = _load_lint_cache(path)
    assert len(loaded) == 4096
    assert "k4096" not in loaded
    assert "k0" in loaded


def test_cached_message_is_reclassified_on_hit(tmp_path: Path) -> None:
    """A stored finding takes the current classifier's severity, not a stored one."""
    wf = _wf(tmp_path)
    too_old = (
        '.github/workflows/ci.yml:8:15: the runner of "actions/checkout@v2" action is too old '
        "to run on GitHub Actions. update the action's version to fix this issue [action]\n"
    )
    key = _lint_cache_key(wf.read_bytes(), "1.0.0")
    lint_cache: dict = {key: {"result": too_old, "severity": "error", "ts": time.time()}}
    with (
        patch("repo_ops_upgrade.actions.shutil.which", return_value="/usr/bin/actionlint"),
        patch("repo_ops_upgrade.actions._get_actionlint_version", return_value="1.0.0"),
    ):
        result = _run_actionlint(wf, tmp_path, lint_cache=lint_cache)
    assert result == (too_old, "warning")


def test_repo_actionlint_config_change_is_cache_miss(tmp_path: Path) -> None:
    """Adding .github/actionlint.yaml must not keep serving the verdict made without it."""
    wf = _wf(tmp_path)
    lint_cache: dict = {}
    with (
        patch("repo_ops_upgrade.actions.shutil.which", return_value="/usr/bin/actionlint"),
        patch("repo_ops_upgrade.actions._get_actionlint_version", return_value="1.0.0"),
    ):
        with patch("repo_ops_upgrade.actions.run", side_effect=_actionlint_fail):
            assert _run_actionlint(wf, tmp_path, lint_cache=lint_cache) is not None
        (tmp_path / ".github" / "actionlint.yaml").write_text("self-hosted-runner:\n  labels: []\n")
        with patch("repo_ops_upgrade.actions.run", side_effect=_actionlint_pass):
            assert _run_actionlint(wf, tmp_path, lint_cache=lint_cache) is None


def test_local_action_change_is_cache_miss(tmp_path: Path) -> None:
    """Editing a local action.yml must not keep serving the verdict made against the old one."""
    wf = _wf(tmp_path)
    wf.write_text(wf.read_text() + "      - uses: ./.github/actions/foo\n")
    action = tmp_path / ".github" / "actions" / "foo"
    action.mkdir(parents=True)
    (action / "action.yml").write_text("name: foo\ninputs:\n  name: {}\n")
    lint_cache: dict = {}
    with (
        patch("repo_ops_upgrade.actions.shutil.which", return_value="/usr/bin/actionlint"),
        patch("repo_ops_upgrade.actions._get_actionlint_version", return_value="1.0.0"),
    ):
        with patch("repo_ops_upgrade.actions.run", side_effect=_actionlint_fail):
            assert _run_actionlint(wf, tmp_path, lint_cache=lint_cache) is not None
        (action / "action.yml").write_text("name: foo\ninputs:\n  title: {}\n")
        with patch("repo_ops_upgrade.actions.run", side_effect=_actionlint_pass):
            assert _run_actionlint(wf, tmp_path, lint_cache=lint_cache) is None


def test_nested_local_action_change_is_cache_miss(tmp_path: Path) -> None:
    """A composite that calls another local action keys on the inner action.yml too."""
    wf = _wf(tmp_path)
    wf.write_text(wf.read_text() + "      - uses: ./.github/actions/outer\n")
    actions = tmp_path / ".github" / "actions"
    (actions / "outer").mkdir(parents=True)
    (actions / "inner").mkdir()
    (actions / "outer" / "action.yml").write_text(
        "name: outer\nruns:\n  using: composite\n  steps:\n    - uses: ./.github/actions/inner\n"
    )
    (actions / "inner" / "action.yml").write_text("name: inner\ninputs:\n  name: {}\n")
    lint_cache: dict = {}
    with (
        patch("repo_ops_upgrade.actions.shutil.which", return_value="/usr/bin/actionlint"),
        patch("repo_ops_upgrade.actions._get_actionlint_version", return_value="1.0.0"),
    ):
        with patch("repo_ops_upgrade.actions.run", side_effect=_actionlint_fail):
            assert _run_actionlint(wf, tmp_path, lint_cache=lint_cache) is not None
        (actions / "inner" / "action.yml").write_text("name: inner\ninputs:\n  title: {}\n")
        with patch("repo_ops_upgrade.actions.run", side_effect=_actionlint_pass):
            assert _run_actionlint(wf, tmp_path, lint_cache=lint_cache) is None


def test_scan_actions_with_shared_cache_leaves_saving_to_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given a cache dict, scan_actions fills it and writes no file (run.py saves once)."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    _wf(tmp_path)
    shared: dict = {}
    with (
        patch("repo_ops_upgrade.actions.shutil.which", side_effect=lambda n: f"/usr/bin/{n}"),
        patch("repo_ops_upgrade.actions.run", side_effect=_actionlint_pass),
        patch("repo_ops_upgrade.actions.action_tag_info", return_value=None),
        patch("repo_ops_upgrade.actions._get_actionlint_version", return_value="1.0"),
    ):
        scan_actions(tmp_path, apply=False, lint_cache=shared)
    assert len(shared) == 1
    assert not (tmp_path / "cache" / "repo-ops" / "actionlint-cache.json").exists()


def test_actionlint_timeout_is_an_error_finding(tmp_path: Path) -> None:
    wf = _wf(tmp_path)
    with (
        patch("repo_ops_upgrade.actions.shutil.which", return_value="/usr/bin/actionlint"),
        patch(
            "repo_ops_upgrade.actions.run",
            side_effect=subprocess.TimeoutExpired("actionlint", 60),
        ),
    ):
        assert _run_actionlint(wf, tmp_path) == ("actionlint timed out", "error")


def test_apply_scan_reports_actionlint_timeout_and_leaves_workflow_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    wf = _wf(tmp_path)
    before = wf.read_bytes()
    with (
        patch("repo_ops_upgrade.actions.shutil.which", side_effect=lambda n: f"/usr/bin/{n}"),
        patch(
            "repo_ops_upgrade.actions.run",
            side_effect=subprocess.TimeoutExpired("actionlint", 60),
        ),
        patch("repo_ops_upgrade.actions._get_actionlint_version", return_value="1.0"),
        patch("repo_ops_upgrade.actions.action_tag_info", return_value=None),
    ):
        bumps, _ = scan_actions(tmp_path, apply=True)
    assert [(b.action, b.status, b.detail) for b in bumps] == [
        ("(actionlint)", "fail", "actionlint timed out")
    ]
    assert wf.read_bytes() == before
