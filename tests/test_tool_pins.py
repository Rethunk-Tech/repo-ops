"""Owned-org tool pins in workflow run text: go install tag/SHA and release download + sha256."""

from __future__ import annotations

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


def _gh(args: list[str], **_: Any) -> CompletedProcess[str]:
    out = {
        "api repos/Rethunk-Tech/rethunk-gate-cli/releases/latest": "v0.12.0",
        "api repos/Rethunk-Tech/rethunk-gate-cli/commits/v0.12.0": _NEW_SHA,
        "release download v0.12.0": f"{_NEW_SUM}  gate-linux-amd64\n",
    }
    key = next(k for k in out if " ".join(args).startswith(k))
    return CompletedProcess(args, 0, stdout=out[key], stderr="")


@pytest.fixture(autouse=True)
def _fresh_releases() -> Iterator[None]:
    tool_pins.RELEASES.clear()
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
