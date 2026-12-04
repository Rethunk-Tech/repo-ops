"""Safety-behaviour tests for Go/Rust/core remediation hooks.

Covers:
1. gofmt/cargo fmt are scoped to files changed by the bump, not the whole
   workspace.
2. Missing tools (shutil.which → None / FileNotFoundError) yield SKIP, not
   fail, so an otherwise-successful dep bump is not marked failed.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from repo_ops_core.filesystem import guard_tree_writes
from repo_ops_models import WorkspaceResult
from repo_ops_upgrade_remediations_core import remediations as core
from repo_ops_upgrade_remediations_core.remediations import run_hooks
from repo_ops_upgrade_remediations_deno import remediations as deno_rem
from repo_ops_upgrade_remediations_go import remediations as go_rem
from repo_ops_upgrade_remediations_js import remediations as js_rem
from repo_ops_upgrade_remediations_py import remediations as py_rem
from repo_ops_upgrade_remediations_rust import remediations as rust_rem

# ── helpers ──────────────────────────────────────────────────────────────────


def _git_commit_all(path: Path, message: str = "initial") -> None:
    subprocess.run(["git", "add", "-A"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", message],
        cwd=str(path),
        check=True,
        capture_output=True,
    )


# ══════════════════════════════════════════════════════════════════════════════
# Defect 2 — formatting scoped to changed files
# ══════════════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class _FmtCase:
    ecosystem: str
    manager: str
    manifest_name: str
    manifest_before: str
    manifest_after: str  # a same-language, source-untouched "bump"
    changed_name: str  # may include a subdir, e.g. "src/main.rs"
    changed_before: str
    changed_after: str
    unchanged_name: str
    unchanged_content: str
    change_pkg: str
    apply_fn: Any
    run_patch_target: str
    no_op_detail: str
    tool_argv0: str
    extra_no_op_file: tuple[str, str] | None = None  # (name, content), e.g. deno.lock


_FMT_CASES = [
    _FmtCase(
        ecosystem="go",
        manager="go",
        manifest_name="go.mod",
        manifest_before="module example.com/m\n\ngo 1.21\n",
        manifest_after="module example.com/m\n\ngo 1.21\n\nrequire golang.org/x/net v0.20.0\n",
        changed_name="main.go",
        changed_before="package main\nfunc main() {}\n",
        changed_after='package main\nimport "fmt"\nfunc main() { fmt.Println("hi") }\n',
        unchanged_name="other.go",
        unchanged_content="package main\nfunc other() {}\n",
        change_pkg="golang.org/x/net",
        apply_fn=go_rem.apply_gofmt,
        run_patch_target="repo_ops_upgrade_remediations_go.remediations.run",
        no_op_detail="no changed .go source files",
        tool_argv0="gofmt",
    ),
    _FmtCase(
        ecosystem="rust",
        manager="cargo",
        manifest_name="Cargo.toml",
        manifest_before="[package]\nname = 'foo'\nversion = '0.1.0'\n",
        manifest_after="[package]\nname = 'foo'\nversion = '0.1.0'\n\n[dependencies]\nserde = '1.0'\n",
        changed_name="src/main.rs",
        changed_before="fn main() {}\n",
        changed_after='fn main() {\n    println!("hello");\n}\n',
        unchanged_name="src/lib.rs",
        unchanged_content="pub fn helper() {}\n",
        change_pkg="serde",
        apply_fn=rust_rem.apply_cargo_fix,
        run_patch_target="repo_ops_upgrade_remediations_rust.remediations.run",
        no_op_detail="no changed .rs source files",
        tool_argv0="cargo",
    ),
    _FmtCase(
        ecosystem="deno",
        manager="deno",
        manifest_name="deno.json",
        manifest_before="{}\n",
        manifest_after='{"tasks": {}}\n',
        changed_name="main.ts",
        changed_before="console.log('a');\n",
        changed_after='console.log("changed");\n',
        unchanged_name="other.ts",
        unchanged_content="console.log('b');\n",
        change_pkg="std",
        apply_fn=deno_rem.apply_deno_fix,
        run_patch_target="repo_ops_upgrade_remediations_deno.remediations.run",
        no_op_detail="no changed source files",
        tool_argv0="deno",
        extra_no_op_file=("deno.lock", "{}\n"),
    ),
]


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


@pytest.mark.parametrize("case", _FMT_CASES, ids=lambda c: c.ecosystem)
def test_fmt_targets_only_changed_source_files(
    tmp_path: Path,
    make_workspace: Any,
    make_change: Any,
    make_proc: Any,
    case: _FmtCase,
    init_git_repo,
) -> None:
    """<tool> fmt targets only the files git diff reports as changed, not the whole tree."""
    init_git_repo(tmp_path)
    _write(tmp_path / case.manifest_name, case.manifest_before)
    changed_path = tmp_path / case.changed_name
    _write(changed_path, case.changed_before)
    _write(tmp_path / case.unchanged_name, case.unchanged_content)
    _git_commit_all(tmp_path)

    changed_path.write_text(case.changed_after)

    ws = make_workspace(tmp_path, ecosystem=case.ecosystem, manager=case.manager, label="test")
    ctx: dict[str, Any] = {"changes": [make_change(case.change_pkg)], "apply": True}

    with patch(case.run_patch_target, return_value=make_proc(0)) as mock_run:
        ok, detail = case.apply_fn(ws, ctx)

    assert ok is True
    cmd = mock_run.call_args[0][0]
    changed_basename = Path(case.changed_name).name
    unchanged_basename = Path(case.unchanged_name).name
    assert any(changed_basename in arg for arg in cmd), (
        f"{case.tool_argv0} should target {changed_basename}; got {cmd}"
    )
    assert not any(unchanged_basename in arg for arg in cmd), (
        f"{case.tool_argv0} must not target {unchanged_basename}; got {cmd}"
    )

    # gofmt alone echoes its actual argv in the success detail (cargo/deno fmt
    # always return a fixed "<tool> fmt (ok)" regardless of which files ran).
    if case.ecosystem == "go":
        assert changed_basename in detail
        assert detail != "gofmt -w . (ok)"


@pytest.mark.parametrize("case", _FMT_CASES, ids=lambda c: c.ecosystem)
def test_fmt_no_op_when_only_manifest_changed(
    tmp_path: Path, make_workspace: Any, make_change: Any, case: _FmtCase, init_git_repo
) -> None:
    """<tool> fmt is a no-op when only the manifest/lockfile changed, not source."""
    init_git_repo(tmp_path)
    _write(tmp_path / case.manifest_name, case.manifest_before)
    _write(tmp_path / case.changed_name, case.changed_before)
    _git_commit_all(tmp_path)

    (tmp_path / case.manifest_name).write_text(case.manifest_after)
    if case.extra_no_op_file is not None:
        name, content = case.extra_no_op_file
        (tmp_path / name).write_text(content)

    ws = make_workspace(tmp_path, ecosystem=case.ecosystem, manager=case.manager, label="test")
    ctx: dict[str, Any] = {"changes": [make_change(case.change_pkg)], "apply": True}

    with patch(case.run_patch_target) as mock_run:
        ok, detail = case.apply_fn(ws, ctx)

    assert ok is True
    assert case.no_op_detail in detail
    assert not any(c[0][0] and c[0][0][0] == case.tool_argv0 for c in mock_run.call_args_list), (
        f"{case.tool_argv0} must not run when no source files changed"
    )


# ══════════════════════════════════════════════════════════════════════════════
# Defect 3 — tool-missing → SKIP, not fail
# ══════════════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class _MissingToolCase:
    rem: Any
    ecosystem: str
    manager: str
    manifest_name: str
    manifest_content: str
    detect_fn: str
    report_fn: str
    apply_fn: str
    hook_name: str
    change_pkg: str


_MISSING_TOOL_CASES = [
    _MissingToolCase(
        go_rem,
        "go",
        "go",
        "go.mod",
        "module example.com/m\n",
        "detect_gofmt",
        "report_gofmt",
        "apply_gofmt",
        "gofmt",
        "pkg",
    ),
    _MissingToolCase(
        rust_rem,
        "rust",
        "cargo",
        "Cargo.toml",
        "[package]\nname = 'foo'\n",
        "detect_cargo_fix",
        "report_cargo_fix",
        "apply_cargo_fix",
        "cargo_fix",
        "serde",
    ),
    _MissingToolCase(
        py_rem,
        "py",
        "uv",
        "ruff.toml",
        "line-length = 88\n",
        "detect_ruff",
        "report_ruff",
        "apply_ruff",
        "ruff_fix",
        "httpx",
    ),
]


class TestToolMissingYieldsSkip:
    """A missing remediation tool must never fail an otherwise-successful apply."""

    @pytest.mark.parametrize("case", _MISSING_TOOL_CASES, ids=lambda c: c.ecosystem)
    def test_detect_false_when_tool_missing(
        self,
        tmp_path: Path,
        make_workspace: Any,
        make_change: Any,
        case: _MissingToolCase,
    ) -> None:
        """detect_<tool> returns False when the tool binary is not installed."""
        (tmp_path / case.manifest_name).write_text(case.manifest_content)
        ws = make_workspace(tmp_path, ecosystem=case.ecosystem, manager=case.manager, label="test")
        ctx: dict[str, Any] = {"changes": [make_change(case.change_pkg)], "apply": True}

        with patch(f"{case.rem.__name__}.shutil") as mock_sh:
            mock_sh.which.return_value = None
            detected = getattr(case.rem, case.detect_fn)(ws, ctx)

        assert detected is False

    @pytest.mark.parametrize("case", _MISSING_TOOL_CASES, ids=lambda c: c.ecosystem)
    def test_missing_tool_workspace_apply_stays_successful(
        self,
        tmp_path: Path,
        make_workspace: Any,
        make_change: Any,
        case: _MissingToolCase,
    ) -> None:
        """result.status stays 'ok' when the tool is absent (detect silently skips it)."""
        (tmp_path / case.manifest_name).write_text(case.manifest_content)
        ws = make_workspace(tmp_path, ecosystem=case.ecosystem, manager=case.manager, label="test")
        result = WorkspaceResult(workspace=ws)
        result.changes = [make_change(case.change_pkg)]

        fake = case.rem.RemediationHook(
            case.hook_name,
            getattr(case.rem, case.detect_fn),
            getattr(case.rem, case.report_fn),
            getattr(case.rem, case.apply_fn),
        )
        with (
            patch.object(case.rem, "REMEDIATIONS", [fake]),
            patch(f"{case.rem.__name__}.shutil") as mock_sh,
        ):
            mock_sh.which.return_value = None
            run_hooks(case.rem.REMEDIATIONS, result, apply=True)

        assert result.status == "ok"
        assert result.remediations == []

    # -- FileNotFoundError path in run_hooks ----------------------------------

    def test_file_not_found_in_apply_yields_skip_not_fail(
        self, tmp_path: Path, make_workspace: Any
    ) -> None:
        """FileNotFoundError raised by apply sets status='skip', not 'fail'."""
        ws = make_workspace(tmp_path)
        result = WorkspaceResult(workspace=ws)

        def _apply_raises(_ws: Any, _ctx: Any) -> Any:
            raise FileNotFoundError("[Errno 2] No such file or directory: 'gofmt'")

        hook = core.RemediationHook(
            "missing_tool",
            lambda _ws, _ctx: True,
            lambda _ws, _ctx: [],
            _apply_raises,
        )
        core.run_hooks([hook], result, apply=True)

        assert result.status == "ok", "result.status must not become 'fail' when a tool is missing"
        assert result.remediations[0]["status"] == "skip"
        assert "tool not found" in result.remediations[0]["detail"]


# ══════════════════════════════════════════════════════════════════════════════
# Tree-wide rewriters refuse a tracked link leaving the repo
# ══════════════════════════════════════════════════════════════════════════════


def _tracked_escape(tmp_path: Path, outside: Path) -> None:
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "mod.py").symlink_to(outside)
    subprocess.run(
        ["git", "add", "mod.py"],
        cwd=str(tmp_path),
        check=True,
        capture_output=True,
        env={"GIT_LITERAL_PATHSPECS": "1", "PATH": "/usr/bin:/bin"},
    )


@pytest.mark.parametrize(
    ("apply_fn", "target", "ecosystem", "manager"),
    [
        (py_rem.apply_ruff, "repo_ops_upgrade_remediations_py.remediations.run", "py", "uv"),
        (js_rem.apply_biome, "repo_ops_upgrade_remediations_js.remediations.run", "node", "npm"),
    ],
    ids=["ruff", "biome"],
)
def test_tree_rewriter_skips_repo_with_escaping_tracked_link(
    tmp_path: Path,
    make_workspace: Any,
    init_git_repo: Any,
    apply_fn: Any,
    target: str,
    ecosystem: str,
    manager: str,
) -> None:
    init_git_repo(tmp_path)
    outside = tmp_path.parent / "outside-mod.py"
    _tracked_escape(tmp_path, outside)
    if ecosystem == "node":
        (tmp_path / "biome.json").write_text("{}")
    ws = make_workspace(tmp_path, ecosystem=ecosystem, manager=manager, label="test")

    with patch(target) as mock_run:
        ok, detail = apply_fn(ws, {"changes": []})

    assert ok is True
    assert "outside the repo" in detail
    mock_run.assert_not_called()
    assert outside.read_text() == "x = 1\n"


def test_ruff_still_runs_with_an_in_repo_tracked_link(
    tmp_path: Path, make_workspace: Any, init_git_repo: Any, make_proc: Any
) -> None:
    init_git_repo(tmp_path)
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "mod.py").write_text("x = 1\n")
    (tmp_path / "mod.py").symlink_to(tmp_path / "shared" / "mod.py")
    subprocess.run(
        ["git", "add", "mod.py"],
        cwd=str(tmp_path),
        check=True,
        capture_output=True,
        env={"GIT_LITERAL_PATHSPECS": "1", "PATH": "/usr/bin:/bin"},
    )
    ws = make_workspace(tmp_path, ecosystem="py", manager="uv", label="test")

    with patch("repo_ops_upgrade_remediations_py.remediations.run") as mock_run:
        mock_run.side_effect = [make_proc(0), make_proc(0)]
        ok, _detail = py_rem.apply_ruff(ws, {"changes": []})

    assert ok is True
    assert mock_run.call_count == 2


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "protocol.file.allow=always", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
    )


def test_guard_refuses_untracked_link_leaving_repo(tmp_path: Path, init_git_repo: Any) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    init_git_repo(repo)
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    (repo / "inside.py").write_text("y = 1\n", encoding="utf-8")
    (repo / "local.py").symlink_to(repo / "inside.py")
    assert guard_tree_writes(repo, "ruff") is True

    (repo / "ignored.py").symlink_to(outside)
    (repo / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    assert guard_tree_writes(repo, "ruff") is True

    (repo / "evil.py").symlink_to(outside)
    assert guard_tree_writes(repo, "ruff") is False


def test_guard_refuses_link_tracked_in_submodule(tmp_path: Path, init_git_repo: Any) -> None:
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    init_git_repo(sub)
    (sub / "evil.py").symlink_to(outside)
    _git(sub, "add", "evil.py")
    _git(sub, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "link")
    repo = tmp_path / "repo"
    repo.mkdir()
    init_git_repo(repo)
    _git(repo, "submodule", "add", "-q", str(sub), "sm")
    assert guard_tree_writes(repo, "ruff") is False
