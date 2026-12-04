"""Tests for Python-ecosystem remediation hooks (ruff_fix)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

from repo_ops_models import WorkspaceResult
from repo_ops_upgrade_remediations_core.remediations import run_hooks
from repo_ops_upgrade_remediations_py import remediations as py_rem


def _result(tmp_path: Path, make_workspace, ecosystem: str = "py") -> WorkspaceResult:
    return WorkspaceResult(
        workspace=make_workspace(tmp_path, ecosystem=ecosystem, manager="uv", label="test")
    )


# ── detect_ruff ─────────────────────────────────────────────────────────────


def test_detect_ruff_false_for_node_ecosystem(tmp_path: Path, make_workspace, make_change) -> None:
    ws = make_workspace(tmp_path, ecosystem="node", manager="uv", label="test")
    ctx: dict[str, Any] = {"changes": [make_change("react")], "apply": True}
    assert py_rem.detect_ruff(ws, ctx) is False


def test_detect_ruff_false_for_go_ecosystem(tmp_path: Path, make_workspace, make_change) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="uv", label="test")
    ctx: dict[str, Any] = {"changes": [make_change("golang.org/x/net")], "apply": True}
    assert py_rem.detect_ruff(ws, ctx) is False


def test_detect_ruff_false_python_no_ruff_config(
    tmp_path: Path, make_workspace, make_change
) -> None:
    # python workspace but no ruff.toml / [tool.ruff]
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'foo'\n")
    ws = make_workspace(tmp_path, ecosystem="py", manager="uv", label="test")
    ctx: dict[str, Any] = {"changes": [make_change("httpx")], "apply": True}
    assert py_rem.detect_ruff(ws, ctx) is False


def test_detect_ruff_true_via_ruff_toml(tmp_path: Path, make_workspace, make_change) -> None:
    (tmp_path / "ruff.toml").write_text("line-length = 88\n")
    ws = make_workspace(tmp_path, ecosystem="py", manager="uv", label="test")
    ctx: dict[str, Any] = {"changes": [make_change("httpx")], "apply": True}
    with patch.object(py_rem.shutil, "which", return_value="/usr/bin/ruff"):
        assert py_rem.detect_ruff(ws, ctx) is True


def test_detect_ruff_true_via_dot_ruff_toml(tmp_path: Path, make_workspace, make_change) -> None:
    (tmp_path / ".ruff.toml").write_text("line-length = 88\n")
    ws = make_workspace(tmp_path, ecosystem="py", manager="uv", label="test")
    ctx: dict[str, Any] = {"changes": [make_change("httpx")], "apply": True}
    with patch.object(py_rem.shutil, "which", return_value="/usr/bin/ruff"):
        assert py_rem.detect_ruff(ws, ctx) is True


def test_detect_ruff_true_via_pyproject_tool_ruff(
    tmp_path: Path, make_workspace, make_change
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname = 'foo'\n\n[tool.ruff]\nline-length = 88\n"
    )
    ws = make_workspace(tmp_path, ecosystem="py", manager="uv", label="test")
    ctx: dict[str, Any] = {"changes": [make_change("httpx")], "apply": True}
    with patch.object(py_rem.shutil, "which", return_value="/usr/bin/ruff"):
        assert py_rem.detect_ruff(ws, ctx) is True


def test_detect_ruff_false_when_no_changes(tmp_path: Path, make_workspace) -> None:
    """No changes AND apply=True → don't trigger (nothing changed to reformat)."""
    (tmp_path / "ruff.toml").write_text("line-length = 88\n")
    ws = make_workspace(tmp_path, ecosystem="py", manager="uv", label="test")
    ctx: dict[str, Any] = {"changes": [], "apply": True}
    with patch.object(py_rem.shutil, "which", return_value="/usr/bin/ruff"):
        assert py_rem.detect_ruff(ws, ctx) is False


def test_detect_ruff_false_plan_mode_no_changes(tmp_path: Path, make_workspace) -> None:
    """Plan mode with empty changes has nothing to reformat, so it reports nothing."""
    (tmp_path / "ruff.toml").write_text("line-length = 88\n")
    ws = make_workspace(tmp_path, ecosystem="py", manager="uv", label="test")
    ctx: dict[str, Any] = {"changes": [], "apply": False}
    with patch.object(py_rem.shutil, "which", return_value="/usr/bin/ruff"):
        assert py_rem.detect_ruff(ws, ctx) is False


def test_detect_ruff_false_when_ruff_absent(tmp_path: Path, make_workspace, make_change) -> None:
    """Gracefully skip detection when the ruff binary is not installed."""
    (tmp_path / "ruff.toml").write_text("line-length = 88\n")
    ws = make_workspace(tmp_path, ecosystem="py", manager="uv", label="test")
    ctx: dict[str, Any] = {"changes": [make_change("httpx")], "apply": True}
    with patch.object(py_rem.shutil, "which", return_value=None):
        assert py_rem.detect_ruff(ws, ctx) is False


# ── report_ruff ──────────────────────────────────────────────────────────────


def test_report_ruff_returns_useful_message(tmp_path: Path, make_workspace) -> None:
    ws = make_workspace(tmp_path, ecosystem="py", manager="uv", label="test")
    ctx: dict[str, Any] = {"changes": [], "apply": False}
    lines = py_rem.report_ruff(ws, ctx)
    assert len(lines) == 1
    assert "ruff" in lines[0]
    assert "REMEDIATE" in lines[0]


# ── apply_ruff ───────────────────────────────────────────────────────────────


def test_apply_ruff_success(tmp_path: Path, make_workspace, make_proc) -> None:
    ws = make_workspace(tmp_path, ecosystem="py", manager="uv", label="test")
    ctx: dict[str, Any] = {"changes": [], "apply": True}
    fix_ok = make_proc(0, stdout="All checks passed")
    fmt_ok = make_proc(0, stdout="reformatted 0 files")

    with patch("repo_ops_upgrade_remediations_py.remediations.run") as mock_run:
        mock_run.side_effect = [fix_ok, fmt_ok]
        ok, detail = py_rem.apply_ruff(ws, ctx)

    assert ok is True
    assert "(ok)" in detail
    assert mock_run.call_count == 2
    # First call: ruff check --fix
    first_cmd = mock_run.call_args_list[0][0][0]
    assert "check" in first_cmd and "--fix" in first_cmd
    # Second call: ruff format
    second_cmd = mock_run.call_args_list[1][0][0]
    assert "format" in second_cmd


def test_apply_ruff_check_fails(tmp_path: Path, make_workspace, make_proc) -> None:
    ws = make_workspace(tmp_path, ecosystem="py", manager="uv", label="test")
    ctx: dict[str, Any] = {}
    fix_fail = make_proc(1, stderr="E501 line too long")
    fmt_ok = make_proc(0)

    with patch("repo_ops_upgrade_remediations_py.remediations.run") as mock_run:
        mock_run.side_effect = [fix_fail, fmt_ok]
        ok, detail = py_rem.apply_ruff(ws, ctx)

    assert ok is False
    assert "check --fix" in detail
    assert "E501" in detail


def test_apply_ruff_format_fails(tmp_path: Path, make_workspace, make_proc) -> None:
    ws = make_workspace(tmp_path, ecosystem="py", manager="uv", label="test")
    ctx: dict[str, Any] = {}
    fix_ok = make_proc(0)
    fmt_fail = make_proc(1, stderr="format error")

    with patch("repo_ops_upgrade_remediations_py.remediations.run") as mock_run:
        mock_run.side_effect = [fix_ok, fmt_fail]
        ok, detail = py_rem.apply_ruff(ws, ctx)

    assert ok is False
    assert "format" in detail


def test_apply_ruff_both_fail_detail_covers_both(tmp_path: Path, make_workspace, make_proc) -> None:
    ws = make_workspace(tmp_path, ecosystem="py", manager="uv", label="test")
    ctx: dict[str, Any] = {}
    fix_fail = make_proc(1, stderr="lint error")
    fmt_fail = make_proc(1, stderr="format error")

    with patch("repo_ops_upgrade_remediations_py.remediations.run") as mock_run:
        mock_run.side_effect = [fix_fail, fmt_fail]
        ok, detail = py_rem.apply_ruff(ws, ctx)

    assert ok is False
    assert "check --fix" in detail
    assert "format" in detail


# ── run_remediations integration (via run_hooks) ─────────────────────────────


def test_run_remediations_plan_mode(tmp_path: Path, make_workspace, make_change) -> None:
    (tmp_path / "ruff.toml").write_text("line-length = 88\n")
    result = _result(tmp_path, make_workspace=make_workspace)
    result.changes = [make_change("httpx")]

    fake = py_rem.RemediationHook(
        "ruff_fix",
        py_rem.detect_ruff,
        py_rem.report_ruff,
        py_rem.apply_ruff,
    )
    with (
        patch.object(py_rem, "REMEDIATIONS", [fake]),
        patch.object(py_rem.shutil, "which", return_value="/usr/bin/ruff"),
    ):
        run_hooks(py_rem.REMEDIATIONS, result, apply=False)

    assert len(result.remediations) == 1
    assert result.remediations[0]["status"] == "pending"
    assert "REMEDIATE ruff" in result.remediations[0]["detail"]


def test_ruff_files_lists_py_rewritten_after_apply(
    tmp_path: Path, make_workspace, make_change, make_proc, init_git_repo
) -> None:
    """ruff_fix must declare rewritten .py so a root workspace commit stages them."""
    init_git_repo(tmp_path, commit=True, filename="app.py", content="x=1\n")
    (tmp_path / "ruff.toml").write_text("line-length = 88\n")
    result = _result(tmp_path, make_workspace=make_workspace)
    result.changes = [make_change("httpx")]

    def _ruff_run(cmd, cwd, timeout=120, **_):
        (tmp_path / "app.py").write_text("x = 1\n")
        return make_proc(0)

    with (
        patch.object(py_rem.shutil, "which", return_value="/usr/bin/ruff"),
        patch("repo_ops_upgrade_remediations_py.remediations.run", side_effect=_ruff_run),
    ):
        run_hooks(py_rem.REMEDIATIONS, result, apply=True)

    assert result.remediations[0]["status"] == "applied"
    assert "app.py" in result.remediations[0].get("files", [])


def test_run_remediations_apply_mode(
    tmp_path: Path, make_workspace, make_change, make_proc
) -> None:
    (tmp_path / "ruff.toml").write_text("line-length = 88\n")
    result = _result(tmp_path, make_workspace=make_workspace)
    result.changes = [make_change("httpx")]

    fix_ok = make_proc(0)
    fmt_ok = make_proc(0)

    fake = py_rem.RemediationHook(
        "ruff_fix",
        py_rem.detect_ruff,
        py_rem.report_ruff,
        py_rem.apply_ruff,
    )
    with (
        patch.object(py_rem, "REMEDIATIONS", [fake]),
        patch.object(py_rem.shutil, "which", return_value="/usr/bin/ruff"),
        patch("repo_ops_upgrade_remediations_py.remediations.run") as mock_run,
    ):
        mock_run.side_effect = [fix_ok, fmt_ok]
        run_hooks(py_rem.REMEDIATIONS, result, apply=True)

    assert result.remediations[0]["status"] == "applied"
    assert result.status == "ok"


def test_apply_ruff_runs_the_ruff_the_project_locks(
    tmp_path: Path, make_workspace, make_proc
) -> None:
    (tmp_path / "ruff.toml").write_text("line-length = 88\n")
    (tmp_path / "uv.lock").write_text('[[package]]\nname = "ruff"\nversion = "0.17.6"\n')
    ws = make_workspace(tmp_path, ecosystem="py", manager="uv", label="proj")

    with (
        patch.object(py_rem.shutil, "which", return_value="/usr/bin/x"),
        patch("repo_ops_upgrade_remediations_py.remediations.run", return_value=make_proc(0)) as r,
    ):
        assert py_rem.apply_ruff(ws, {})[0] is True

    assert [c.args[0] for c in r.call_args_list] == [
        ["uv", "tool", "run", "ruff@0.17.6", "check", "--fix", "."],
        ["uv", "tool", "run", "ruff@0.17.6", "format", "."],
    ]


def test_apply_ruff_prefers_the_project_venv_ruff(
    tmp_path: Path, make_workspace, make_proc
) -> None:
    (tmp_path / "ruff.toml").write_text("line-length = 88\n")
    venv_ruff = tmp_path / ".venv" / "bin" / "ruff"
    venv_ruff.parent.mkdir(parents=True)
    venv_ruff.write_text("")
    ws = make_workspace(tmp_path, ecosystem="py", manager="uv", label="proj")

    with patch("repo_ops_upgrade_remediations_py.remediations.run", return_value=make_proc(0)) as r:
        py_rem.apply_ruff(ws, {})

    assert r.call_args_list[0].args[0][0] == str(venv_ruff)
