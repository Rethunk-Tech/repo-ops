"""Tests for per-repo verify profiles and .repo-ops.toml sidecar.

Covers:
- .repo-ops.toml read (flat keys)
- verify.script honored (config override of gate delegation)
- verify.skip short-circuits verify gate entirely
- verify.timeout passed to run()
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any
from unittest.mock import patch

import pytest

from repo_ops_core.config import ConfigError, load_repo_config
from repo_ops_upgrade.verify import verify_node, verify_workspace

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ok(stdout: str = "", stderr: str = "") -> CompletedProcess[str]:
    return CompletedProcess([], 0, stdout=stdout, stderr=stderr)


def _fail(stdout: str = "", stderr: str = "err") -> CompletedProcess[str]:
    return CompletedProcess([], 1, stdout=stdout, stderr=stderr)


def _write_pkg(path: Path, scripts: dict[str, str] | None = None) -> None:
    content = {"scripts": scripts or {"ci": "echo ci"}}
    (path / "package.json").write_text(json.dumps(content), encoding="utf-8")


# ---------------------------------------------------------------------------
# .repo-ops.toml sidecar read
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib required")
class TestDotRepoOpsToml:
    def test_reads_flat_keys(self, tmp_path: Path) -> None:
        (tmp_path / ".repo-ops.toml").write_text('exclude = ["vendor"]\n', encoding="utf-8")
        cfg = load_repo_config(tmp_path)
        assert cfg.get("exclude") == ["vendor"]

    def test_missing_file_returns_empty(self, tmp_path: Path) -> None:
        assert load_repo_config(tmp_path) == {}

    def test_reads_verify_subtable(self, tmp_path: Path) -> None:
        (tmp_path / ".repo-ops.toml").write_text(
            "[verify]\nscript = 'build'\ntimeout = 60\nskip = false\n",
            encoding="utf-8",
        )
        cfg = load_repo_config(tmp_path)
        verify = cfg.get("verify", {})
        assert verify.get("script") == "build"
        assert verify.get("timeout") == 60
        assert verify.get("skip") is False

    def test_invalid_toml_raises(self, tmp_path: Path) -> None:
        (tmp_path / ".repo-ops.toml").write_text("not valid toml ][[\n", encoding="utf-8")
        with pytest.raises(ConfigError):
            load_repo_config(tmp_path)


# ---------------------------------------------------------------------------
# pyproject wins over .repo-ops.toml (per-key merge)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# verify.script honored
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib required")
class TestVerifyScriptFromConfig:
    def test_config_script_used_instead_of_gate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_workspace, fake_run: Any
    ) -> None:
        """verify.script in config overrides gate delegation."""
        _write_pkg(tmp_path, {"ci": "echo ci", "build:prod": "echo build"})
        (tmp_path / ".repo-ops.toml").write_text(
            '[verify]\nscript = "build:prod"\n', encoding="utf-8"
        )

        ws = make_workspace(tmp_path, manager="npm", ecosystem="node", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            result = verify_node(ws)

        assert result is None
        assert any("build:prod" in c for c in fake_run.calls), (
            f"expected build:prod in {fake_run.calls}"
        )
        # The script is the only thing gate runs: no listing, no whole-project run.
        gate_calls = [c for c in fake_run.calls if c[0] == "gate"]
        assert gate_calls == [
            ["gate", "--ndjson", "--timeout", "0", "--", "npm", "run", "build:prod"]
        ]

    def test_config_script_failure_keeps_its_exit_status_and_gate_summary(
        self, tmp_path: Path, make_workspace
    ) -> None:
        _write_pkg(tmp_path, {"probe": "false"})
        (tmp_path / ".repo-ops.toml").write_text('[verify]\nscript = "probe"\n', encoding="utf-8")
        ws = make_workspace(tmp_path, manager="npm", ecosystem="node", label="demo")
        line = json.dumps(
            {"name": "probe", "status": "fail", "log": "/var/tmp/gate/p.log", "summary": "boom"}
        )

        def run(cmd: list[str], *a: Any, **k: Any) -> Any:
            code = 3 if cmd[0] == "gate" else 0
            return CompletedProcess(cmd, code, stdout=line + "\n", stderr="")

        with patch("repo_ops_upgrade.verify.run", side_effect=run):
            result = verify_node(ws)

        assert result is not None
        assert "exited 3" in result and "boom" in result and "/var/tmp/gate/p.log" in result

    def test_config_script_runs_scrubbed_and_offline(
        self, tmp_path: Path, make_workspace, fake_run: Any
    ) -> None:
        _write_pkg(tmp_path, {"probe": "echo"})
        (tmp_path / ".repo-ops.toml").write_text('[verify]\nscript = "probe"\n', encoding="utf-8")
        ws = make_workspace(tmp_path, manager="npm", ecosystem="node", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            assert verify_node(ws) is None
        (kw,) = [k for c, k in zip(fake_run.calls, fake_run.kwargs, strict=True) if "probe" in c]
        assert kw["scrub_auth"] is True
        assert kw["network"] is False

    def test_config_script_empty_string_skips_script_step(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_workspace, fake_run: Any
    ) -> None:
        """verify.script = '' in config skips the script step (immutable install still runs)."""
        _write_pkg(tmp_path, {"ci": "echo ci"})
        (tmp_path / ".repo-ops.toml").write_text('[verify]\nscript = ""\n', encoding="utf-8")

        ws = make_workspace(tmp_path, manager="npm", ecosystem="node", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            result = verify_node(ws)

        assert result is None
        # npm ci (immutable) still ran
        assert any("npm" in c and "ci" in c for c in fake_run.calls)
        # No package.json script was invoked
        assert not any("echo" in str(c) for c in fake_run.calls)

    def test_config_script_failure_propagates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_workspace
    ) -> None:
        _write_pkg(tmp_path, {"gate": "echo gate"})
        (tmp_path / ".repo-ops.toml").write_text('[verify]\nscript = "gate"\n', encoding="utf-8")

        def fake_run(
            cmd: list[str],
            cwd: Path,
            timeout: int | None = None,
            env: dict[str, str] | None = None,
            network: bool = True,
            scrub_auth: bool = False,
        ) -> CompletedProcess[str]:
            if "gate" in cmd:
                return _fail(stderr="gate failed")
            return _ok()

        ws = make_workspace(tmp_path, manager="npm", ecosystem="node", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            result = verify_node(ws)

        assert result is not None
        assert "gate" in result or "failed" in result


# ---------------------------------------------------------------------------
# verify.skip short-circuits verify_workspace
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib required")
class TestVerifySkip:
    def test_skip_true_returns_none(self, tmp_path: Path, make_workspace) -> None:
        (tmp_path / ".repo-ops.toml").write_text("[verify]\nskip = true\n", encoding="utf-8")
        called: list[bool] = []

        def fake_run(
            cmd: list[str],
            cwd: Path,
            timeout: int | None = None,
            env: dict[str, str] | None = None,
            network: bool = True,
            scrub_auth: bool = False,
        ) -> CompletedProcess[str]:
            called.append(True)
            return _ok()

        ws = make_workspace(tmp_path, manager="go", ecosystem="go", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            result = verify_workspace(ws)

        # skip=true is not a verify failure: returns None so orchestration
        # does not mark the workspace failed or trigger a revert.
        assert result is None
        assert not called, "run() must not be called when skip=true"

    def test_skip_false_runs_normally(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        make_workspace,
        fake_run: Any,
        gate_on_path: None,
    ) -> None:
        (tmp_path / ".repo-ops.toml").write_text("[verify]\nskip = false\n", encoding="utf-8")
        _write_pkg(tmp_path, {"ci": "echo ci"})

        ws = make_workspace(tmp_path, manager="npm", ecosystem="node", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            result = verify_workspace(ws)

        assert result is None
        assert fake_run.calls, "expected at least one run() call"

    def test_skip_absent_runs_normally(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        make_workspace,
        fake_run: Any,
        gate_on_path: None,
    ) -> None:
        _write_pkg(tmp_path, {"ci": "echo ci"})
        ws = make_workspace(tmp_path, manager="npm", ecosystem="node", label="demo")

        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            result = verify_workspace(ws)

        assert result is None
        assert fake_run.calls

    def test_workspace_sidecar_skips_only_that_workspace(
        self, tmp_path: Path, make_workspace, fake_run: Any, gate_on_path: None
    ) -> None:
        broken = tmp_path / "fixtures" / "broken"
        clean = tmp_path / "fixtures" / "clean"
        broken.mkdir(parents=True)
        clean.mkdir(parents=True)
        (broken / ".repo-ops.toml").write_text("[verify]\nskip = true\n", encoding="utf-8")
        calls: list[Path] = []

        def run_in(cmd: list[str], cwd: Path, **kwargs: Any) -> CompletedProcess[str]:
            calls.append(cwd)
            return fake_run(cmd)

        with patch("repo_ops_upgrade.verify.run", side_effect=run_in):
            for path in (broken, clean):
                ws = make_workspace(path, git_repo=tmp_path, manager="go", ecosystem="go")
                assert verify_workspace(ws) is None

        assert broken not in calls
        assert clean in calls


# ---------------------------------------------------------------------------
# verify.timeout passed to run()
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib required")
class TestVerifyTimeout:
    def test_config_timeout_passed_to_run(
        self, tmp_path: Path, make_workspace, fake_run: Any, gate_on_path: None
    ) -> None:
        (tmp_path / ".repo-ops.toml").write_text("[verify]\ntimeout = 42\n", encoding="utf-8")
        captured: list[dict] = []

        def run_timed(
            cmd: list[str], cwd: Path, timeout: int | None = None, **kwargs: Any
        ) -> CompletedProcess[str]:
            captured.append({"cmd": cmd, "timeout": timeout})
            return fake_run(cmd)

        ws = make_workspace(tmp_path, manager="go", ecosystem="go", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=run_timed):
            verify_workspace(ws)

        gate_call = next((c for c in captured if c["cmd"][:1] == ["gate"]), None)
        assert gate_call is not None
        assert gate_call["timeout"] == 42

    def test_node_config_timeout_used(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_workspace
    ) -> None:
        (tmp_path / ".repo-ops.toml").write_text(
            '[verify]\ntimeout = 77\nscript = "build"\n', encoding="utf-8"
        )
        _write_pkg(tmp_path, {"build": "echo build"})
        captured: list[dict] = []

        def fake_run(
            cmd: list[str],
            cwd: Path,
            timeout: int | None = None,
            env: dict[str, str] | None = None,
            network: bool = True,
            scrub_auth: bool = False,
        ) -> CompletedProcess[str]:
            captured.append({"cmd": cmd, "timeout": timeout})
            return _ok()

        ws = make_workspace(tmp_path, manager="npm", ecosystem="node", label="demo")
        with patch("repo_ops_upgrade.verify.run", side_effect=fake_run):
            verify_node(ws)

        # All calls (npm ci + script) must use the configured timeout.
        assert all(c["timeout"] == 77 for c in captured), (
            f"expected all timeouts=77, got {captured}"
        )


def test_verify_timeout_names_repo_ops_toml_source(
    tmp_path: Path, make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hung gate names [verify] timeout and how to raise it, not only the seconds."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "gate"
    fake.write_text(
        '#!/bin/sh\nif [ "$1" = "isolate-env" ]; then echo "{}"; exit 0; fi\n'
        'if [ "$1" = "--json" ]; then echo \'{"gates":[{"name":"hang"}]}\'; exit 0; fi\n'
        'case "$*" in *limits) echo "{}"; exit 0;; esac\n'
        "exec sleep 30\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    (tmp_path / ".repo-ops.toml").write_text("[verify]\ntimeout = 1\n", encoding="utf-8")
    ws = make_workspace(tmp_path, manager="nuget", ecosystem="dotnet", label="demo")
    err = verify_workspace(ws)
    assert err is not None
    assert "timed out after 1s" in err
    assert "[verify] timeout in .repo-ops.toml" in err
    assert "increase [verify] timeout in .repo-ops.toml" in err


def test_timeout_failure_names_the_source_and_how_to_raise_it() -> None:
    from repo_ops_upgrade.verify import _timeout_failure

    assert _timeout_failure(1, "default") == (
        "timed out after 1s (default; set [verify] timeout in .repo-ops.toml)"
    )
    assert _timeout_failure(1, ".gate.toml") == (
        "timed out after 1s (.gate.toml; increase timeout in .gate.toml)"
    )


def test_failed_verify_script_names_its_command_and_exit_code(
    tmp_path: Path, make_workspace
) -> None:
    import subprocess

    _write_pkg(tmp_path, {"fail": "exit 1"})
    (tmp_path / ".repo-ops.toml").write_text('[verify]\nscript = "fail"\n', encoding="utf-8")
    ws = make_workspace(tmp_path, manager="npm", ecosystem="node", label="demo")

    def failing(cmd, cwd, timeout=None, env=None, network=True, scrub_auth=False):
        if cmd[-1] != "fail":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="> demo@1.0.0 fail\n", stderr="boom\n")

    with patch("repo_ops_upgrade.verify.run", side_effect=failing):
        result = verify_node(ws)

    assert result is not None
    assert result.splitlines()[0].endswith(
        "fail exited 1 (ran offline; set network = true under [verify] if it needs the network)"
    )
    assert "boom" in result
