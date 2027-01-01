"""Per-ecosystem verify gates.

- Every ecosystem delegates to the gates the project declares, through ``gate``.
- Without ``gate``, or where it detects nothing, verify fails rather than
  guessing a script or command.
- Lockfile steps (immutable install, ``uv sync --locked``, ``go mod verify``)
  run first and short-circuit.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any
from unittest.mock import patch

import pytest

from repo_ops_upgrade.verify import verify_node, verify_workspace

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_GATE_RUN_TEST = ["gate", "--ndjson", "--timeout", "0", "--force", "--fuzz"]
_GATE_RECORD = ["gate", "--json", "record"]
_GATE_LIST_CMD = ["gate", "--json", "--fuzz"]
_FRESH = json.dumps({"fresh": True, "reason": None})


def _ok(stdout: str = "", stderr: str = "") -> CompletedProcess[str]:
    return CompletedProcess([], 0, stdout=stdout, stderr=stderr)


def _fail(stdout: str = "", stderr: str = "err") -> CompletedProcess[str]:
    return CompletedProcess([], 1, stdout=stdout, stderr=stderr)


def _no_gate(name: str) -> str | None:
    """A ``shutil.which`` double: every binary resolves except ``gate``."""
    return None if name == "gate" else f"/usr/bin/{name}"


def _gate_json(*names: str, display: str = "cmd") -> str:
    """``gate --json`` output declaring *names*."""
    return json.dumps({"root": "/demo", "gates": [{"name": n, "display": display} for n in names]})


_GATE_LIST = _gate_json("build", "typecheck", "lint", "workflows", "test")


def _gate_aware_run(calls: list[list[str]], listing: str = _GATE_LIST):
    """A ``run`` double that answers ``gate --json`` with *listing*."""

    def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
        calls.append(cmd)
        if cmd == _GATE_RECORD:
            return _ok(stdout=_FRESH)
        return _ok(stdout=listing if cmd[:2] == ["gate", "--json"] else "")

    return fake_run


def _gate_failing_run(stderr: str, listing: str = _GATE_LIST):
    """A ``run`` double whose ``gate run`` fails with *stderr*."""

    def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
        if cmd[:2] == ["gate", "--json"]:
            return _ok(stdout=_FRESH if cmd == _GATE_RECORD else listing)
        if cmd[0] == "gate":
            return _fail(stderr=stderr)
        return _ok()

    return fake_run


# ---------------------------------------------------------------------------
# Go
# ---------------------------------------------------------------------------


class TestGoVerifyGates:
    def test_declared_gates_run_after_mod_verify(
        self, tmp_path: Path, make_workspace, fake_run: Any, gate_on_path: None
    ) -> None:
        ws = make_workspace(tmp_path, manager="go", ecosystem="go", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            result = verify_workspace(ws)

        assert result is None
        assert fake_run.calls == [
            ["go", "mod", "verify"],
            ["go", "mod", "download"],
            _GATE_LIST_CMD,
            _GATE_RUN_TEST,
            _GATE_RECORD,
        ]

    def test_gate_runs_are_scrubbed(
        self, tmp_path: Path, make_workspace, fake_run: Any, gate_on_path: None
    ) -> None:
        ws = make_workspace(tmp_path, manager="go", ecosystem="go", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            assert verify_workspace(ws) is None
        gate_kw = [
            k for c, k in zip(fake_run.calls, fake_run.kwargs, strict=True) if c[0] == "gate"
        ]
        assert len(gate_kw) == 3
        assert all(k["scrub_auth"] is True for k in gate_kw)

    def test_go_mod_verify_failure_short_circuits(
        self, tmp_path: Path, make_workspace, gate_on_path: None
    ) -> None:
        """gate must NOT run if go mod verify fails."""
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
            calls.append(cmd)
            if cmd[0:3] == ["go", "mod", "verify"]:
                return _fail(stderr="checksum mismatch")
            return _ok()

        ws = make_workspace(tmp_path, manager="go", ecosystem="go", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            result = verify_workspace(ws)

        assert result is not None
        assert "checksum" in result
        assert not any(c[0] == "gate" for c in calls)

    def test_gate_failure_returns_error(
        self, tmp_path: Path, make_workspace, gate_on_path: None
    ) -> None:
        ws = make_workspace(tmp_path, manager="go", ecosystem="go", label="demo")
        with patch(
            "repo_ops_upgrade.verify.run", side_effect=_gate_failing_run("undefined: foo.Bar")
        ):
            result = verify_workspace(ws)

        assert result is not None
        assert "undefined" in result

    def test_missing_gate_is_an_error_not_a_go_build(
        self, tmp_path: Path, make_workspace, fake_run: Any, gate_missing: None
    ) -> None:
        ws = make_workspace(tmp_path, manager="go", ecosystem="go", label="demo")
        with (
            patch("repo_ops_upgrade.verify.run", side_effect=fake_run),
        ):
            result = verify_workspace(ws)

        assert result is not None
        assert "gate not on PATH" in result
        assert fake_run.calls == [["go", "mod", "verify"]]

    def test_gate_detecting_nothing_is_an_error_not_a_go_build(
        self, tmp_path: Path, make_workspace, gate_on_path: None
    ) -> None:
        calls: list[list[str]] = []
        ws = make_workspace(tmp_path, manager="go", ecosystem="go", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=_gate_aware_run(calls, _gate_json())):
            result = verify_workspace(ws)

        assert result is not None
        assert "gate detects no gate" in result
        assert not any(c[:2] in (["go", "build"], ["go", "test"]) for c in calls)

    def test_gate_listing_failure_reports_its_stderr(
        self, tmp_path: Path, make_workspace, gate_on_path: None
    ) -> None:
        ws = make_workspace(tmp_path, manager="go", ecosystem="go", label="demo")

        def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
            if cmd[:2] == ["gate", "--json"]:
                return CompletedProcess(cmd, 129, stdout="", stderr="toml: bad value\n")
            return _ok()

        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            result = verify_workspace(ws)

        assert result is not None
        assert result.endswith(": toml: bad value")


class TestRustVerifyGates:
    def test_declared_gates_run(
        self, tmp_path: Path, make_workspace, fake_run: Any, gate_on_path: None
    ) -> None:
        ws = make_workspace(tmp_path, manager="rust", ecosystem="go", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            result = verify_workspace(ws)

        assert result is None
        assert fake_run.calls == [
            ["cargo", "fetch", "--locked"],
            _GATE_LIST_CMD,
            _GATE_RUN_TEST,
            _GATE_RECORD,
        ]

    def test_missing_gate_is_an_error_not_a_cargo_run(
        self, tmp_path: Path, make_workspace, fake_run: Any, gate_missing: None
    ) -> None:
        ws = make_workspace(tmp_path, manager="rust", ecosystem="go", label="demo")
        with (
            patch("repo_ops_upgrade.verify.run", side_effect=fake_run),
        ):
            result = verify_workspace(ws)

        assert result is not None
        assert "gate not on PATH" in result
        assert fake_run.calls == []


# ---------------------------------------------------------------------------
# Python managers: lockfile step, then gate
# ---------------------------------------------------------------------------

_PYPROJECT_CHECK_SCRIPT = '[project]\nname = "demo"\n[project.scripts]\ncheck = "mypy ."\n'


class TestUvLockThenGate:
    def _write_pyproject(self, path: Path, content: str) -> None:
        (path / "pyproject.toml").write_text(content, encoding="utf-8")

    def test_declared_gate_replaces_tool_ruff_only_gate(
        self, tmp_path: Path, make_workspace, fake_run: Any, gate_on_path: None
    ) -> None:
        self._write_pyproject(
            tmp_path,
            '[project]\nname = "demo"\n[project.scripts]\ncheck = "ruff check ."\n'
            "[tool.ruff]\nline-length = 100\n",
        )

        ws = make_workspace(tmp_path, manager="uv", ecosystem="python", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            result = verify_workspace(ws)

        assert result is None
        assert fake_run.calls == [
            ["uv", "sync", "--locked"],
            _GATE_LIST_CMD,
            _GATE_RUN_TEST,
            _GATE_RECORD,
        ]

    def test_ruff_in_dev_deps_is_not_run_without_gate(
        self, tmp_path: Path, make_workspace, fake_run: Any, gate_missing: None
    ) -> None:
        self._write_pyproject(tmp_path, '[tool.uv]\ndev-dependencies = ["ruff>=0.4"]\n')

        ws = make_workspace(tmp_path, manager="uv", ecosystem="python", label="demo")
        with (
            patch("repo_ops_upgrade.verify.run", side_effect=fake_run),
        ):
            result = verify_workspace(ws)

        assert result is not None
        assert "gate not on PATH" in result
        assert fake_run.calls == [["uv", "sync", "--locked"]]

    def test_gate_runs_when_pyproject_declares_nothing(
        self, tmp_path: Path, make_workspace, fake_run: Any, gate_on_path: None
    ) -> None:
        self._write_pyproject(tmp_path, '[project]\nname = "myapp"\n')

        ws = make_workspace(tmp_path, manager="uv", ecosystem="python", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            result = verify_workspace(ws)

        assert result is None
        assert _GATE_RUN_TEST in fake_run.calls

    def test_gate_failure_returns_error(
        self, tmp_path: Path, make_workspace, gate_on_path: None
    ) -> None:
        self._write_pyproject(tmp_path, '[tool.uv]\ndev-dependencies = ["ruff>=0.4"]\n')

        ws = make_workspace(tmp_path, manager="uv", ecosystem="python", label="demo")
        with patch(
            "repo_ops_upgrade.verify.run",
            side_effect=_gate_failing_run("Found 3 errors.", _PYTHON_GATE_LIST),
        ):
            result = verify_workspace(ws)

        assert result is not None
        assert "Found 3 errors." in result

    def test_uv_sync_failure_short_circuits_gate(
        self, tmp_path: Path, make_workspace, gate_on_path: None
    ) -> None:
        self._write_pyproject(tmp_path, "[tool.ruff]\n")
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
            calls.append(cmd)
            return (
                _fail(stderr="lock file mismatch") if cmd == ["uv", "sync", "--locked"] else _ok()
            )

        ws = make_workspace(tmp_path, manager="uv", ecosystem="python", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            verify_workspace(ws)

        assert calls == [["uv", "sync", "--locked"]]


_PYTHON_LOCK_CASES = [
    ("uv", ["uv", "sync", "--locked"]),
]


class TestPythonManagerGates:
    @pytest.mark.parametrize(("manager", "lock_cmd"), _PYTHON_LOCK_CASES)
    def test_lock_gate_then_declared_gates(
        self,
        tmp_path: Path,
        manager: str,
        lock_cmd: list[str],
        make_workspace,
        fake_run: Any,
        gate_on_path: None,
    ) -> None:
        (tmp_path / "pyproject.toml").write_text(_PYPROJECT_CHECK_SCRIPT, encoding="utf-8")

        ws = make_workspace(tmp_path, manager=manager, ecosystem="python", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            result = verify_workspace(ws)

        assert result is None
        assert fake_run.calls == [lock_cmd, _GATE_LIST_CMD, _GATE_RUN_TEST, _GATE_RECORD]

    @pytest.mark.parametrize(("manager", "lock_cmd"), _PYTHON_LOCK_CASES)
    def test_lock_gate_failure_blocks_gate(
        self,
        tmp_path: Path,
        manager: str,
        lock_cmd: list[str],
        make_workspace,
        gate_on_path: None,
    ) -> None:
        (tmp_path / "pyproject.toml").write_text(_PYPROJECT_CHECK_SCRIPT, encoding="utf-8")
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
            calls.append(cmd)
            return _fail(stderr="lock gate failed") if cmd == lock_cmd else _ok()

        ws = make_workspace(tmp_path, manager=manager, ecosystem="python", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            result = verify_workspace(ws)

        assert result is not None
        assert "failed" in result
        assert calls == [lock_cmd]

    @pytest.mark.parametrize(
        ("manager", "binary"),
        [("uv", "uv")],
    )
    def test_missing_manager_binary_fails_closed(
        self,
        tmp_path: Path,
        manager: str,
        binary: str,
        make_workspace,
    ) -> None:
        (tmp_path / "pyproject.toml").write_text(_PYPROJECT_CHECK_SCRIPT, encoding="utf-8")
        ws = make_workspace(tmp_path, manager=manager, ecosystem="python", label="demo")
        with (
            patch("repo_ops_upgrade.verify.shutil.which", return_value=None),
            patch("repo_ops_upgrade.verify.run") as run_mock,
        ):
            result = verify_workspace(ws)

        assert result == f"{binary} not on PATH"
        run_mock.assert_not_called()

    @pytest.mark.parametrize(("manager", "lock_cmd"), _PYTHON_LOCK_CASES)
    def test_gate_failure_blocks(
        self,
        tmp_path: Path,
        manager: str,
        lock_cmd: list[str],
        make_workspace,
        gate_on_path: None,
    ) -> None:
        (tmp_path / "pyproject.toml").write_text(_PYPROJECT_CHECK_SCRIPT, encoding="utf-8")

        ws = make_workspace(tmp_path, manager=manager, ecosystem="python", label="demo")
        with patch(
            "repo_ops_upgrade.verify.run", side_effect=_gate_failing_run("fast gate failed")
        ):
            result = verify_workspace(ws)

        assert result is not None
        assert "fast gate failed" in result

    @pytest.mark.parametrize(("manager", "lock_cmd"), _PYTHON_LOCK_CASES)
    def test_missing_gate_is_an_error_after_the_lock_gate(
        self,
        tmp_path: Path,
        manager: str,
        lock_cmd: list[str],
        make_workspace,
        fake_run: Any,
        gate_missing: None,
    ) -> None:
        (tmp_path / "pyproject.toml").write_text(_PYPROJECT_CHECK_SCRIPT, encoding="utf-8")

        ws = make_workspace(tmp_path, manager=manager, ecosystem="python", label="demo")
        with (
            patch("repo_ops_upgrade.verify.run", side_effect=fake_run),
        ):
            result = verify_workspace(ws)

        assert result is not None
        assert "gate not on PATH" in result
        assert fake_run.calls == [lock_cmd]


# ---------------------------------------------------------------------------
# Node: no gate, no guess
# ---------------------------------------------------------------------------


class TestNodeVerifyWithoutGate:
    def _write_pkg(self, path: Path, scripts: dict[str, str]) -> None:
        (path / "package.json").write_text(json.dumps({"scripts": scripts}), encoding="utf-8")

    @pytest.mark.parametrize(
        "scripts",
        [
            pytest.param({"build": "echo build"}, id="build_only"),
            pytest.param({"ci": "echo ci", "build": "echo build", "lint": "echo lint"}, id="ci"),
            pytest.param({"ci:pushgate": "echo pushgate"}, id="ci_pushgate"),
            pytest.param({"lint": "echo lint"}, id="lint_only"),
        ],
    )
    def test_package_scripts_are_not_run_when_gate_is_absent(
        self,
        tmp_path: Path,
        make_workspace,
        fake_run: Any,
        scripts: dict[str, str],
        gate_missing: None,
    ) -> None:
        self._write_pkg(tmp_path, scripts)

        ws = make_workspace(tmp_path, manager="npm", ecosystem="node", label="demo")
        with (
            patch("repo_ops_upgrade.verify.run", side_effect=fake_run),
        ):
            result = verify_node(ws)

        assert result is not None
        assert "gate not on PATH" in result
        assert fake_run.calls == [["npm", "ci", "--ignore-scripts"]]

    def test_biome_lint_is_not_run_when_gate_is_absent(
        self, tmp_path: Path, make_workspace, fake_run: Any, gate_missing: None
    ) -> None:
        self._write_pkg(tmp_path, {"lint": "biome check ."})
        (tmp_path / "biome.json").write_text("{}", encoding="utf-8")

        ws = make_workspace(tmp_path, manager="npm", ecosystem="node", label="demo")
        with (
            patch("repo_ops_upgrade.verify.run", side_effect=fake_run),
        ):
            result = verify_node(ws)

        assert result is not None
        assert fake_run.calls == [["npm", "ci", "--ignore-scripts"]]


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# gate CLI delegation
# ---------------------------------------------------------------------------


class TestGateDelegation:
    def _write_pkg(self, path: Path) -> None:
        (path / "package.json").write_text(
            json.dumps({"scripts": {"build": "vite build", "test": "bun test"}}),
            encoding="utf-8",
        )

    def test_declared_gates_run_not_a_package_script(
        self, tmp_path: Path, make_workspace, gate_on_path: None
    ) -> None:
        """Every gate the project declares must run, not a script guessed from package.json."""
        self._write_pkg(tmp_path)
        calls: list[list[str]] = []

        ws = make_workspace(tmp_path, manager="bun", ecosystem="node", label="demo")
        with (
            patch("repo_ops_upgrade.verify.run", side_effect=_gate_aware_run(calls)),
        ):
            result = verify_node(ws)

        assert result is None
        assert calls[-2] == _GATE_RUN_TEST
        assert ["bun", "run", "build"] not in calls

    def test_failure_is_attributed_from_this_runs_ndjson(
        self, tmp_path: Path, make_workspace, gate_on_path: None
    ) -> None:
        """The FAIL line leads, the failed gate's own summary and log follow, an allowed gate is not blamed."""
        self._write_pkg(tmp_path)
        err = (
            "gate: install: bun install --frozen-lockfile (in /x)\n"
            "gate: FAIL exit 1  bun run soup  2s\n"
            "--- last 1 line(s) ---\nstale SOUP row\n"
        )
        lines = [
            {"name": "lint", "status": "fail", "allowed": True, "log": "/var/tmp/gate/lint.log"},
            {"name": "build", "status": "cancelled", "log": "/var/tmp/gate/build.log"},
            {
                "name": "soup",
                "status": "fail",
                "log": "/var/tmp/gate/soup.log",
                "summary": "web:gen: Error: config is invalid",
            },
        ]
        out = "".join(json.dumps(line) + "\n" for line in lines)

        def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
            if cmd[:2] == ["gate", "--json"]:
                return _ok(stdout=_FRESH if cmd == _GATE_RECORD else _GATE_LIST)
            if cmd[0] == "gate":
                return _fail(stdout=out, stderr=err)
            return _ok()

        ws = make_workspace(tmp_path, manager="bun", ecosystem="node", label="demo")
        with (
            patch("repo_ops_upgrade.verify.run", side_effect=fake_run),
        ):
            result = verify_node(ws)

        assert result is not None
        assert result.startswith("gate: FAIL exit 1  bun run soup")
        assert "gate: install:" not in result
        assert "/var/tmp/gate/soup.log" in result
        assert "web:gen: Error: config is invalid" in result
        assert "lint.log" not in result and "build.log" not in result

    def test_gate_failure_is_the_verify_error(
        self, tmp_path: Path, make_workspace, gate_on_path: None
    ) -> None:
        """A failing gate run must surface gate's own output as the verify failure."""
        self._write_pkg(tmp_path)

        def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
            if cmd[:2] == ["gate", "--json"]:
                return _ok(stdout=_FRESH if cmd == _GATE_RECORD else _GATE_LIST)
            if cmd[0] == "gate":
                return _fail(stderr="typecheck failed: 3 errors")
            return _ok()

        ws = make_workspace(tmp_path, manager="bun", ecosystem="node", label="demo")
        with (
            patch("repo_ops_upgrade.verify.run", side_effect=fake_run),
        ):
            result = verify_node(ws)

        assert result == "typecheck failed: 3 errors"

    def test_absent_gate_is_a_verify_error(self, tmp_path: Path, make_workspace) -> None:
        """Without the gate CLI, verify fails after the install step instead of guessing a script."""
        self._write_pkg(tmp_path)
        calls: list[list[str]] = []

        ws = make_workspace(tmp_path, manager="bun", ecosystem="node", label="demo")
        with (
            patch("repo_ops_upgrade.verify.shutil.which", return_value=None),
            patch("repo_ops_upgrade.verify.run", side_effect=_gate_aware_run(calls)),
        ):
            result = verify_node(ws)

        assert result is not None
        assert "gate not on PATH" in result
        assert calls == [["bun", "install", "--frozen-lockfile", "--ignore-scripts"]]

    def test_gate_detecting_nothing_is_a_verify_error(
        self, tmp_path: Path, make_workspace, gate_on_path: None
    ) -> None:
        self._write_pkg(tmp_path)
        calls: list[list[str]] = []

        ws = make_workspace(tmp_path, manager="bun", ecosystem="node", label="demo")
        with (
            patch("repo_ops_upgrade.verify.run", side_effect=_gate_aware_run(calls, _gate_json())),
        ):
            result = verify_node(ws)

        assert result is not None
        assert "gate detects no gate" in result
        assert ["bun", "run", "build"] not in calls

    def test_multiline_gate_script_adds_no_phantom_gate(
        self, tmp_path: Path, make_workspace, gate_on_path: None
    ) -> None:
        """An indented line inside an inline gate script is not a gate name."""
        self._write_pkg(tmp_path)
        calls: list[list[str]] = []
        listing = _gate_json("build", "sqlfluff", display="full=x\n  git ls-files -- sql")

        ws = make_workspace(tmp_path, manager="bun", ecosystem="node", label="demo")
        with (
            patch("repo_ops_upgrade.verify.run", side_effect=_gate_aware_run(calls, listing)),
        ):
            result = verify_node(ws)

        assert result is None
        assert calls[-2] == _GATE_RUN_TEST


_PYTHON_GATE_LIST = _gate_json("typecheck", "lint", "workflows", "test", "vuln")


class TestPythonGateDelegation:
    """The Python managers delegate to declared gates on the same terms as Node/Go/Rust."""

    def _write_pyproject(self, path: Path) -> None:
        (path / "pyproject.toml").write_text(
            '[project]\nname = "demo"\n[project.scripts]\ncheck = "mypy ."\n',
            encoding="utf-8",
        )

    def test_declared_gates_run_not_an_inferred_command(
        self, tmp_path: Path, make_workspace
    ) -> None:
        """Every declared gate must run, not one command inferred from the pyproject."""
        self._write_pyproject(tmp_path)
        calls: list[list[str]] = []

        ws = make_workspace(tmp_path, manager="uv", ecosystem="python", label="demo")
        with (
            patch("repo_ops_upgrade.verify.shutil.which", return_value="/usr/bin/tool"),
            patch(
                "repo_ops_upgrade.verify.run",
                side_effect=_gate_aware_run(calls, _PYTHON_GATE_LIST),
            ),
        ):
            result = verify_workspace(ws)

        assert result is None
        # The lockfile gate is not something gate checks, so it still leads.
        assert calls[0] == ["uv", "sync", "--locked"]
        gate_runs = [c for c in calls if c[:1] == ["gate"] and "run" in c]
        assert gate_runs == [
            [*_GATE_RUN_TEST, "run", "typecheck", "lint", "workflows", "test"],
            [*_GATE_RUN_TEST, "run", "vuln"],
        ]
        assert ["uv", "run", "check"] not in calls

    def test_gate_failure_is_the_verify_error(self, tmp_path: Path, make_workspace) -> None:
        """A failing gate run must surface gate's own output as the verify failure."""
        self._write_pyproject(tmp_path)

        def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
            if cmd[:2] == ["gate", "--json"]:
                return _ok(stdout=_PYTHON_GATE_LIST)
            if cmd[0] == "gate":
                return _fail(stderr="lint failed: 2 errors")
            return _ok()

        ws = make_workspace(tmp_path, manager="uv", ecosystem="python", label="demo")
        with (
            patch("repo_ops_upgrade.verify.shutil.which", return_value="/usr/bin/tool"),
            patch("repo_ops_upgrade.verify.run", side_effect=fake_run),
        ):
            result = verify_workspace(ws)

        assert result == "lint failed: 2 errors"

    def test_absent_gate_is_a_verify_error(
        self, tmp_path: Path, make_workspace, gate_missing: None
    ) -> None:
        """Without the gate CLI, verify fails after the lock step instead of guessing a command."""
        self._write_pyproject(tmp_path)
        calls: list[list[str]] = []

        ws = make_workspace(tmp_path, manager="uv", ecosystem="python", label="demo")
        with (
            patch(
                "repo_ops_upgrade.verify.run",
                side_effect=_gate_aware_run(calls, _PYTHON_GATE_LIST),
            ),
        ):
            result = verify_workspace(ws)

        assert result is not None
        assert "gate not on PATH" in result
        assert calls == [["uv", "sync", "--locked"]]


class TestVerifyDesktopIsolation:
    def test_verify_subprocess_env_drops_session_bus_and_display(
        self, tmp_path: Path, make_workspace, monkeypatch: pytest.MonkeyPatch, gate_on_path: None
    ) -> None:
        """Verify must not inherit the desktop session (notifications, editor, bus)."""
        monkeypatch.setenv("DISPLAY", ":0")
        monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
        monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
        monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
        captured: list[dict[str, str] | None] = []

        def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
            captured.append(kw.get("env"))
            if cmd == _GATE_RECORD:
                return _ok(stdout=_FRESH)
            return _ok(stdout=_GATE_LIST if cmd[:2] == ["gate", "--json"] else "")

        ws = make_workspace(tmp_path, manager="rust", ecosystem="go", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            result = verify_workspace(ws)

        assert result is None
        assert captured
        for env in captured:
            assert env is not None
            assert "DISPLAY" not in env
            assert "WAYLAND_DISPLAY" not in env
            assert "DBUS_SESSION_BUS_ADDRESS" not in env
            assert env["XDG_RUNTIME_DIR"] != "/run/user/1000"
        assert not any((tmp_path / "xdg-cache" / "repo-ops" / "runtime").iterdir())


class TestGateVerdictCompleteness:
    """Verify succeeds only when gate's own record of the runs is a fresh complete pass."""

    @staticmethod
    def _run(listing: dict[str, Any], record: dict[str, Any], runs: list[list[str]]):
        def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
            if cmd == _GATE_RECORD:
                return CompletedProcess(
                    cmd, 0 if record.get("fresh") else 1, json.dumps(record), ""
                )
            if cmd[:2] == ["gate", "--json"]:
                return _ok(stdout=json.dumps(listing))
            runs.append(cmd)
            return _ok()

        return fake_run

    @pytest.mark.parametrize(
        ("gates", "record", "want"),
        [
            (["test"], {"fresh": True, "reason": None}, None),
            (
                ["test"],
                {"fresh": False, "reason": "partial", "holes": ["vuln: govulncheck"]},
                "govulncheck",
            ),
            (["test"], {"fresh": False, "reason": "stale"}, "no fresh passing run"),
            # A split run (offline, then online) is judged by the record too.
            (["test", "vuln"], {"fresh": False, "reason": "partial", "holes": ["vuln"]}, "partial"),
        ],
    )
    def test_record_decides_the_verdict(
        self, tmp_path: Path, make_workspace, gate_on_path: None, gates, record, want
    ) -> None:
        ws = make_workspace(tmp_path, manager="go", ecosystem="go", label="demo")
        runs: list[list[str]] = []
        listing = {"gates": [{"name": n} for n in gates]}
        with patch("repo_ops_upgrade.verify.run", side_effect=self._run(listing, record, runs)):
            result = verify_workspace(ws)
        if want is None:
            assert result is None
        else:
            assert result is not None and want in result

    def test_unreadable_record_fails_verify(
        self, tmp_path: Path, make_workspace, gate_on_path: None
    ) -> None:
        ws = make_workspace(tmp_path, manager="go", ecosystem="go", label="demo")

        def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
            if cmd[:2] == ["gate", "--json"] and cmd != _GATE_RECORD:
                return _ok(stdout=_GATE_LIST)
            return _ok(stdout="not json")

        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            result = verify_workspace(ws)
        assert result is not None and "no readable record" in result


def test_verify_env_links_no_systemd_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    from repo_ops_upgrade.verify import _verify_env

    real = Path(tempfile.mkdtemp(dir="/var/tmp"))
    sock = socket.socket(socket.AF_UNIX)
    try:
        (real / "systemd").mkdir()
        sock.bind(str(real / "systemd" / "private"))
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(real))
        env = _verify_env(None, str(tmp_path))
        assert env["XDG_RUNTIME_DIR"] == str(tmp_path)
        assert not (tmp_path / "systemd").exists()
        assert not (tmp_path / "bus").exists()
    finally:
        sock.close()
        shutil.rmtree(real, ignore_errors=True)


def test_gate_runs_offline_unless_the_profile_opts_in(
    tmp_path: Path, make_workspace, gate_on_path: None
) -> None:
    ws = make_workspace(tmp_path, manager="nuget", ecosystem="dotnet", label="demo")
    seen: list[bool] = []

    def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
        seen.append(kw["network"])
        return _ok(stdout=_FRESH if cmd == _GATE_RECORD else _GATE_LIST)

    for toml, want in (("", False), ("[verify]\nnetwork = true\n", True)):
        (tmp_path / ".repo-ops.toml").write_text(toml)
        seen.clear()
        with (
            patch("repo_ops_upgrade.verify.run", side_effect=fake_run),
        ):
            verify_workspace(ws)
        assert seen
        assert set(seen) == {want}


def test_vuln_scan_is_the_only_gate_pass_with_network(
    tmp_path: Path, make_workspace, gate_on_path: None
) -> None:
    ws = make_workspace(tmp_path, manager="rust", ecosystem="rust", label="demo")
    runs: list[tuple[list[str], bool]] = []

    def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
        if "run" in cmd:
            runs.append((cmd[cmd.index("run") + 1 :], kw["network"]))
        return _ok(stdout=_FRESH if cmd == _GATE_RECORD else _gate_json("lint", "test", "vuln"))

    with (
        patch("repo_ops_upgrade.verify.run", side_effect=fake_run),
    ):
        assert verify_workspace(ws) is None

    assert runs == [(["lint", "test"], False), (["vuln"], True)]


def test_a_gate_that_needs_the_vuln_scan_runs_in_its_online_pass(
    tmp_path: Path, make_workspace, gate_on_path: None
) -> None:
    """gate runs a gate's ``needs`` too, so a gate needing ``vuln`` would run the scan offline."""
    ws = make_workspace(tmp_path, manager="rust", ecosystem="rust", label="demo")
    runs: list[tuple[list[str], bool]] = []
    listing = json.dumps(
        {
            "gates": [
                {"name": "lint"},
                {"name": "vuln"},
                {"name": "mid", "needs": ["vuln"]},
                {"name": "site", "needs": ["lint", "mid"]},
            ]
        }
    )

    def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
        if "run" in cmd:
            runs.append((cmd[cmd.index("run") + 1 :], kw["network"]))
        return _ok(stdout=_FRESH if cmd == _GATE_RECORD else listing)

    with (
        patch("repo_ops_upgrade.verify.run", side_effect=fake_run),
    ):
        assert verify_workspace(ws) is None

    assert runs == [(["lint"], False), (["vuln", "mid", "site"], True)]


def test_a_plain_docker_build_gate_runs_in_the_online_pass(
    tmp_path: Path, make_workspace, gate_on_path: None
) -> None:
    """The docker client fetches the registry token itself; a compound command stays offline."""
    ws = make_workspace(tmp_path, manager="go", ecosystem="go", label="demo")
    runs: list[tuple[list[str], bool]] = []
    listing = json.dumps(
        {
            "gates": [
                {"name": "test", "argv": ["sh", "-c", "go test ./..."]},
                {"name": "docker", "argv": ["sh", "-c", "docker build --tag demo:smoke ."]},
                {"name": "chained", "argv": ["sh", "-c", "docker build . && ./smoke.sh"]},
            ]
        }
    )

    def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
        if "run" in cmd:
            runs.append((cmd[cmd.index("run") + 1 :], kw["network"]))
        return _ok(stdout=_FRESH if cmd == _GATE_RECORD else listing)

    with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
        assert verify_workspace(ws) is None

    assert runs == [(["test", "chained"], False), (["docker"], True)]


def test_online_gates_join_the_vuln_scan_in_the_online_pass(
    tmp_path: Path, make_workspace, gate_on_path: None
) -> None:
    ws = make_workspace(tmp_path, manager="rust", ecosystem="rust", label="demo")
    (tmp_path / ".repo-ops.toml").write_text('[verify]\nonline_gates = ["publish:jsr", "ghost"]\n')
    runs: list[tuple[list[str], bool]] = []
    listing = json.dumps(
        {
            "gates": [
                {"name": "lint"},
                {"name": "publish:jsr"},
                {"name": "vuln"},
                {"name": "docs", "needs": ["publish:jsr"]},
            ]
        }
    )

    def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
        if "run" in cmd:
            runs.append((cmd[cmd.index("run") + 1 :], kw["network"]))
        return _ok(stdout=_FRESH if cmd == _GATE_RECORD else listing)

    with (
        patch("repo_ops_upgrade.verify.run", side_effect=fake_run),
        patch("repo_ops_upgrade.verify.logger") as log,
    ):
        assert verify_workspace(ws) is None

    assert runs == [(["lint"], False), (["publish:jsr", "vuln", "docs"], True)]
    log.warning.assert_called_once()


def test_verify_env_reaches_every_gate_call(
    tmp_path: Path, make_workspace, gate_on_path: None
) -> None:
    ws = make_workspace(tmp_path, manager="rust", ecosystem="rust", label="demo")
    (tmp_path / ".repo-ops.toml").write_text('[verify]\nenv = { FULL_GATE = "1" }\n')
    seen: list[str | None] = []
    listing = json.dumps({"gates": [{"name": "lint"}]})

    def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
        if cmd[0] == "gate":
            seen.append(kw["env"].get("FULL_GATE"))
        return _ok(stdout=_FRESH if cmd == _GATE_RECORD else listing)

    with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
        assert verify_workspace(ws) is None

    assert seen == ["1", "1", "1"]


def test_nested_vuln_gate_runs_in_the_online_pass(
    tmp_path: Path, make_workspace, gate_on_path: None
) -> None:
    ws = make_workspace(tmp_path, manager="rust", ecosystem="rust", label="demo")
    runs: list[tuple[list[str], bool]] = []
    listing = json.dumps({"gates": [{"name": "interop"}, {"name": "interop-vuln"}]})

    def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
        if "run" in cmd:
            runs.append((cmd[cmd.index("run") + 1 :], kw["network"]))
        return _ok(stdout=_FRESH if cmd == _GATE_RECORD else listing)

    with (
        patch("repo_ops_upgrade.verify.run", side_effect=fake_run),
    ):
        assert verify_workspace(ws) is None

    assert runs == [(["interop"], False), (["interop-vuln"], True)]


def test_nuget_restore_prefetch_precedes_offline_gates(
    tmp_path: Path, make_workspace, gate_on_path: None
) -> None:
    ws = make_workspace(tmp_path, manager="nuget", ecosystem="dotnet", label="demo")
    (tmp_path / "App.sln").write_text(
        'Project("{FAE04EC0-301F-11D3-BF4B-00C04F79EFBC}") = "App", "src/App.csproj", '
        '"{11111111-1111-1111-1111-111111111111}"\nEndProject\n'
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "App.csproj").write_text("<Project/>")
    calls: list[list[str]] = []
    envs: list[dict[str, str] | None] = []

    def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
        calls.append(cmd)
        envs.append(kw.get("env"))
        return _ok(stdout=_FRESH if cmd == _GATE_RECORD else _GATE_LIST)

    with (
        patch("repo_ops_upgrade.verify.run", side_effect=fake_run),
    ):
        assert verify_workspace(ws) is None

    assert calls[0] == ["dotnet", "restore", str(tmp_path / "App.sln")]
    assert calls[1][:2] == ["gate", "--json"]
    # The restore is the audited one; the offline gates then skip the advisory query.
    assert envs[0].get("NuGetAudit") != "false"
    offline = envs[calls.index(next(c for c in calls if "--force" in c))]
    assert offline is not None and offline["NuGetAudit"] == "false"


def test_floating_nuget_versions_run_the_gates_online_with_audit_on(
    tmp_path: Path, make_workspace, gate_on_path: None
) -> None:
    ws = make_workspace(tmp_path, manager="nuget", ecosystem="dotnet", label="demo")
    (tmp_path / "App.csproj").write_text(
        '<Project><ItemGroup><PackageReference Include="X" Version="5.4.*" /></ItemGroup></Project>'
    )
    seen: list[tuple[dict[str, str] | None, bool]] = []

    def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
        if "--force" in cmd:
            seen.append((kw.get("env"), kw["network"]))
        return _ok(stdout=_FRESH if cmd == _GATE_RECORD else _GATE_LIST)

    with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
        assert verify_workspace(ws) is None

    assert seen
    for env, network in seen:
        assert network is True
        assert (env or {}).get("NuGetAudit") != "false"


def test_trust_flag_only_for_adopted_repos(tmp_path: Path, monkeypatch) -> None:
    from repo_ops_gates import record

    monkeypatch.setattr(record, "origin_slug", lambda _r: "lethalcompanymodding/lobbyguard")
    monkeypatch.setattr(record, "adopted_repos", lambda: {"lethalcompanymodding/lobbyguard"})
    assert record.trust_flags(tmp_path) == ["--trust"]
    assert "--trust" in record.push_gate_flags(tmp_path)
    monkeypatch.setattr(record, "adopted_repos", lambda: set())
    assert record.trust_flags(tmp_path) == []


def test_nuget_restore_without_a_solution_restores_each_project(tmp_path: Path) -> None:
    from repo_ops_upgrade.verify import _nuget_restores

    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "A.csproj").write_text("<Project/>")
    assert _nuget_restores(tmp_path) == [["dotnet", "restore", str(tmp_path / "a" / "A.csproj")]]


def test_timed_run_sweeps_stale_empty_runtime_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_run: Any
) -> None:
    import os
    import time

    from repo_ops_upgrade import verify

    base = tmp_path / "repo-ops" / "runtime"
    old, young, full = base / "old", base / "young", base / "full"
    for d in (old, young, full):
        d.mkdir(parents=True)
    (full / "f").write_text("x")
    past = time.time() - 2 * 24 * 3600
    for d in (old, full):
        os.utime(d, (past, past))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(verify, "_runtime_swept", False)
    with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
        verify._timed_run(["true"], tmp_path, timeout=5, source="t")
    assert not old.exists()
    assert young.exists()
    assert full.exists()


def test_nuget_restores_without_solution_skips_vendored_dirs(tmp_path: Path) -> None:
    from repo_ops_upgrade.verify import _nuget_restores

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.csproj").write_text("")
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "b.csproj").write_text("")

    assert _nuget_restores(tmp_path) == [["dotnet", "restore", str(tmp_path / "src" / "a.csproj")]]


@pytest.mark.parametrize(
    ("manager", "ecosystem", "want"),
    [
        # no precheck install: gate installs on the first pass only
        ("rust", "rust", [False, True]),
        # the locked uv sync is the install: gate installs on no pass
        ("uv", "python", [True, True]),
        ("npm", "node", [True, True]),
    ],
)
def test_the_frozen_install_runs_once_across_gate_passes(
    tmp_path: Path, make_workspace, manager: str, ecosystem: str, want: list[bool]
) -> None:
    ws = make_workspace(tmp_path, manager=manager, ecosystem=ecosystem, label="demo")
    skipped: list[bool] = []
    syncs: list[list[str]] = []

    def fake_run(cmd: list[str], cwd: Path, **kw: Any) -> CompletedProcess[str]:
        if cmd[:2] in (["uv", "sync"], ["npm", "ci"]):
            syncs.append(cmd)
        if "run" in cmd:
            skipped.append((kw.get("env") or {}).get("GATE_NO_INSTALL") == "1")
        return _ok(stdout=_FRESH if cmd == _GATE_RECORD else _gate_json("lint", "vuln"))

    with (
        patch("repo_ops_upgrade.verify.shutil.which", return_value="/usr/bin/x"),
        patch("repo_ops_upgrade.verify.run", side_effect=fake_run),
    ):
        assert verify_workspace(ws) is None

    assert skipped == want
    assert len(syncs) == (manager in ("uv", "npm"))
