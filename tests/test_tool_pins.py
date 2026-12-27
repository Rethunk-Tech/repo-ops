"""Owned-org tool pins in workflow run text: go install tag/SHA and release download + sha256."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any
from unittest.mock import patch

import pytest

from repo_ops_upgrade import tool_pins
from repo_ops_upgrade.actions import scan_actions

_NEW_SHA = "c" * 40
_OLD_SHA = "a" * 40
_OLD_SUM = "1" * 64
_NEW_SUM = "2" * 64
_G = "github.com/Rethunk-Tech/rethunk-gate-cli"

_WORKFLOW = f"""on: push
jobs:
  ci:
    runs-on: ubuntu-latest
    steps:
      - run: GOTOOLCHAIN=auto go install {_G}/cmd/gate@v0.11.0
      - run: go install {_G}/cmd/gate@{_OLD_SHA} # v0.11.0
      - run: go install github.com/other/tool/cmd/x@v1.0.0
      - run: |
          curl -fsSL -o "$RUNNER_TEMP/gate" https://{_G}/releases/download/v0.10.1/gate-linux-amd64
          echo "{_OLD_SUM}  $RUNNER_TEMP/gate" | sha256sum -c -
"""


def _gh(args: list[str], **kwargs: Any) -> CompletedProcess[str]:
    if "graphql" in args:
        out = json.dumps(
            {
                "data": {
                    "repository": {
                        "latestRelease": {
                            "tagName": "v0.12.0",
                            "tagCommit": {"oid": _NEW_SHA},
                        }
                    }
                }
            }
        )
    else:
        out = f"{_NEW_SUM}  gate-linux-amd64\n"
    return CompletedProcess(args, 0, stdout=out, stderr="")


@pytest.fixture(autouse=True)
def _fresh_releases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    tool_pins.RELEASES.clear()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    yield
    tool_pins.RELEASES.clear()


def test_bumps_all_three_shapes_and_leaves_foreign_repos(
    tmp_path: Path, write_workflow: Any
) -> None:
    wf = write_workflow(tmp_path, _WORKFLOW)
    with patch("repo_ops_upgrade.tool_pins.run_gh", side_effect=_gh):
        bumps, _ = scan_actions(tmp_path, apply=True)

    assert len([b for b in bumps if (b.detail or "").startswith("tool pin")]) == 3
    text = wf.read_text(encoding="utf-8")
    assert f"{_G}/cmd/gate@v0.12.0\n" in text
    assert f"gate@{_NEW_SHA} # v0.12.0" in text
    assert "releases/download/v0.12.0/gate-linux-amd64" in text
    assert f'echo "{_NEW_SUM}  $RUNNER_TEMP/gate"' in text
    assert "other/tool/cmd/x@v1.0.0" in text


def test_a_lagging_latest_never_lowers_a_pin(tmp_path: Path, write_workflow: Any) -> None:
    newer = _WORKFLOW.replace("v0.11.0", "v0.13.0").replace("v0.10.1", "v0.13.0")
    wf = write_workflow(tmp_path, newer)
    with patch("repo_ops_upgrade.tool_pins.run_gh", side_effect=_gh):
        bumps, _ = scan_actions(tmp_path, apply=True)
    assert [b for b in bumps if (b.detail or "").startswith("tool pin")] == []
    assert wf.read_text(encoding="utf-8") == newer


def test_plan_reports_without_writing(tmp_path: Path, write_workflow: Any) -> None:
    wf = write_workflow(tmp_path, _WORKFLOW)
    with patch("repo_ops_upgrade.tool_pins.run_gh", side_effect=_gh):
        bumps, _ = scan_actions(tmp_path, apply=False)

    assert bumps
    assert wf.read_text(encoding="utf-8") == _WORKFLOW


def test_variable_tag_download_is_not_a_pin(tmp_path: Path, write_workflow: Any) -> None:
    write_workflow(
        tmp_path,
        f"""on: push
jobs:
  ci:
    runs-on: ubuntu-latest
    steps:
      - run: curl -fsSL https://{_G}/releases/download/v${{GATE_VERSION}}/gate-linux-amd64
""",
    )
    with patch("repo_ops_upgrade.tool_pins.run_gh", side_effect=_gh):
        bumps, _ = scan_actions(tmp_path, apply=False)
    assert [b for b in bumps if (b.detail or "").startswith("tool pin")] == []


def test_latest_release_uses_graphql_and_persists_successful_lookup() -> None:
    calls: list[list[str]] = []

    def lookup(args: list[str], **kwargs: Any) -> CompletedProcess[str]:
        calls.append(args)
        return _gh(args, **kwargs)

    with patch("repo_ops_upgrade.tool_pins.run_gh", side_effect=lookup):
        release = tool_pins.latest_release("Rethunk-Tech/rethunk-gate-cli", {})
    assert release == tool_pins.Release("v0.12.0", _NEW_SHA, {"gate-linux-amd64": _NEW_SUM})
    assert len(calls) == 2
    assert "graphql" in calls[0]
    assert "commits" not in " ".join(calls[0])

    tool_pins.RELEASES.clear()
    with patch("repo_ops_upgrade.tool_pins.run_gh", side_effect=AssertionError("cache miss")):
        cached = tool_pins.latest_release("Rethunk-Tech/rethunk-gate-cli", {})
    assert cached == release


def test_timeout_does_not_cache_missing_release() -> None:
    with patch("repo_ops_upgrade.tool_pins.run_gh", return_value=None) as lookup:
        assert tool_pins.latest_release("Rethunk-Tech/rethunk-gate-cli", {}) is None
        assert tool_pins.latest_release("Rethunk-Tech/rethunk-gate-cli", {}) is None
    assert lookup.call_count == 2


def test_scan_reads_workflow_once_for_skim_yaml_and_tool_pins(
    tmp_path: Path, write_workflow: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    wf = write_workflow(tmp_path, _WORKFLOW)
    original = Path.read_text
    reads = 0

    def counted_read(path: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal reads
        if path == wf:
            reads += 1
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted_read)
    monkeypatch.setattr("repo_ops_upgrade.actions.shutil.which", lambda _: None)
    scan_actions(tmp_path, apply=False)
    assert reads == 1
