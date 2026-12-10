"""Tests for the Go gofmt remediation hook."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from repo_ops_models import WorkspaceResult
from repo_ops_upgrade_remediations_core.remediations import run_hooks
from repo_ops_upgrade_remediations_go import remediations as go_rem


def _result(tmp_path: Path, make_workspace, ecosystem: str = "go") -> WorkspaceResult:
    return WorkspaceResult(
        workspace=make_workspace(tmp_path, ecosystem=ecosystem, manager="go", label="test")
    )


# ── detect_gofmt ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "ecosystem,write_go_mod,has_change,apply,expected",
    [
        ("node", False, True, True, False),
        ("rust", True, True, True, False),
        ("py", False, True, True, False),
        ("go", False, True, True, False),
        ("go", True, True, True, True),
        # No changes AND apply=True → don't trigger (nothing changed to reformat).
        ("go", True, False, True, False),
        # Plan mode with no changes: nothing to reformat, so nothing to report.
        ("go", True, False, False, False),
    ],
    ids=[
        "wrong-ecosystem-node",
        "wrong-ecosystem-rust-with-go-mod",
        "wrong-ecosystem-py",
        "go-no-go-mod",
        "go-with-go-mod-and-changes",
        "no-changes-apply-mode",
        "plan-mode-no-changes",
    ],
)
def test_detect_gofmt(
    tmp_path: Path,
    make_workspace,
    make_change,
    ecosystem: str,
    write_go_mod: bool,
    has_change: bool,
    apply: bool,
    expected: bool,
) -> None:
    if write_go_mod:
        (tmp_path / "go.mod").write_text("module example.com/m\n")
    ws = make_workspace(tmp_path, ecosystem=ecosystem, manager="go", label="test")
    changes = [make_change("golang.org/x/net")] if has_change else []
    ctx: dict[str, Any] = {"changes": changes, "apply": apply}
    assert go_rem.REMEDIATIONS[0].detect(ws, ctx) is expected


# ── report_gofmt ─────────────────────────────────────────────────────────────


def test_report_gofmt_returns_useful_message(tmp_path: Path, make_workspace) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="test")
    ctx: dict[str, Any] = {"changes": [], "apply": False}
    lines = go_rem.REMEDIATIONS[0].report(ws, ctx)
    assert len(lines) == 1
    assert "gofmt" in lines[0]
    assert "REMEDIATE" in lines[0]


# ── apply_gofmt ──────────────────────────────────────────────────────────────


def test_apply_gofmt_success(tmp_path: Path, make_workspace, make_proc) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="test")
    ctx: dict[str, Any] = {"changes": [], "apply": True}
    ok_proc = make_proc(0)

    with patch("repo_ops_upgrade_remediations_go.remediations.run") as mock_run:
        mock_run.return_value = ok_proc
        ok, detail = go_rem.REMEDIATIONS[0].apply(ws, ctx)

    assert ok is True
    assert "(ok)" in detail
    cmd = mock_run.call_args[0][0]
    assert cmd == ["gofmt", "-w", "."]


def test_apply_gofmt_failure_captures_stderr(tmp_path: Path, make_workspace, make_proc) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="test")
    ctx: dict[str, Any] = {}
    fail_proc = make_proc(1, stderr="cannot find package")

    with patch("repo_ops_upgrade_remediations_go.remediations.run") as mock_run:
        mock_run.return_value = fail_proc
        ok, detail = go_rem.REMEDIATIONS[0].apply(ws, ctx)

    assert ok is False
    assert "gofmt" in detail
    assert "cannot find package" in detail


# ── run_remediations integration ─────────────────────────────────────────────


def test_run_remediations_plan_mode(tmp_path: Path, make_workspace, make_change) -> None:
    (tmp_path / "go.mod").write_text("module example.com/m\n")
    result = _result(tmp_path, make_workspace=make_workspace)
    result.changes = [make_change("golang.org/x/net")]

    fake = go_rem.RemediationHook(
        "gofmt",
        go_rem.REMEDIATIONS[0].detect,
        go_rem.REMEDIATIONS[0].report,
        go_rem.REMEDIATIONS[0].apply,
    )
    with patch.object(go_rem, "REMEDIATIONS", [fake]):
        run_hooks(go_rem.REMEDIATIONS, result, apply=False)

    assert len(result.remediations) == 1
    assert result.remediations[0]["status"] == "pending"
    assert "REMEDIATE gofmt" in result.remediations[0]["detail"]


def test_run_remediations_apply_mode(
    tmp_path: Path, make_workspace, make_change, make_proc
) -> None:
    (tmp_path / "go.mod").write_text("module example.com/m\n")
    result = _result(tmp_path, make_workspace=make_workspace)
    result.changes = [make_change("golang.org/x/net")]

    ok_proc = make_proc(0)
    fake = go_rem.RemediationHook(
        "gofmt",
        go_rem.REMEDIATIONS[0].detect,
        go_rem.REMEDIATIONS[0].report,
        go_rem.REMEDIATIONS[0].apply,
    )
    with (
        patch.object(go_rem, "REMEDIATIONS", [fake]),
        patch("repo_ops_upgrade_remediations_go.remediations.run") as mock_run,
    ):
        mock_run.return_value = ok_proc
        run_hooks(go_rem.REMEDIATIONS, result, apply=True)

    assert result.remediations[0]["status"] == "applied"
    assert result.status == "ok"
