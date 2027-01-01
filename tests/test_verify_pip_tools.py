"""verify_workspace must dispatch to pip-tools branch (not silently return None)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from repo_ops_core.holds import clear_hold_caches
from repo_ops_py_pip_tools.pip_tools import apply_pip_tools
from repo_ops_upgrade.verify import verify_workspace


@pytest.mark.parametrize(
    ("pinned", "gate_called"),
    [
        # requirements.txt pins an older version than the compiled output: drift, no hand-over.
        ("2.28.0", False),
        # In sync hands over to gate: its verdict, not a silent pass, is the result.
        ("2.31.0", True),
    ],
)
def test_pip_tools_verify_drift_vs_in_sync(
    tmp_path: Path, make_workspace, make_proc, pinned: str, gate_called: bool
) -> None:
    (tmp_path / "requirements.in").write_text("requests\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text(f"requests=={pinned}\n", encoding="utf-8")

    with (
        patch("repo_ops_upgrade.verify.shutil.which", return_value="/usr/bin/uv"),
        patch("repo_ops_upgrade.verify.run", return_value=make_proc(0, "requests==2.31.0\n")),
        patch("repo_ops_upgrade.verify._gate_verify", return_value="gate: tests failed") as gate,
    ):
        result = verify_workspace(
            make_workspace(tmp_path, ecosystem="python", manager="pip-tools", label="demo"),
        )

    assert result is not None, "expected an error, got None (silent pass)"
    if gate_called:
        assert result == "gate: tests failed"
        gate.assert_called_once()
    else:
        assert "requests" in result
        gate.assert_not_called()


def test_pip_tools_verify_treats_dot_and_dash_names_as_one_package(
    tmp_path: Path, make_workspace, make_proc
) -> None:
    """``zope.interface`` and ``zope-interface`` are the same distribution (PEP 503), not drift."""
    (tmp_path / "requirements.in").write_text("zope.interface\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("zope.interface==7.2\n", encoding="utf-8")

    with (
        patch("repo_ops_upgrade.verify.shutil.which", return_value="/usr/bin/uv"),
        patch("repo_ops_upgrade.verify.run", return_value=make_proc(0, "zope-interface==7.2\n")),
        patch("repo_ops_upgrade.verify._gate_verify", return_value=None),
    ):
        result = verify_workspace(
            make_workspace(tmp_path, ecosystem="python", manager="pip-tools", label="demo"),
        )

    assert result is None, f"expected None (same package), got: {result!r}"


def test_pip_tools_verify_compile_failure_returns_error(
    tmp_path: Path, make_workspace, make_proc
) -> None:
    """verify_workspace must return the compile error string when uv pip compile fails."""
    req_in = tmp_path / "requirements.in"
    req_in.write_text("requests\n", encoding="utf-8")

    with (
        patch("repo_ops_upgrade.verify.shutil.which", return_value="/usr/bin/uv"),
        patch(
            "repo_ops_upgrade.verify.run",
            return_value=make_proc(1, "", "error: could not compile"),
        ),
    ):
        result = verify_workspace(
            make_workspace(tmp_path, ecosystem="python", manager="pip-tools", label="demo"),
        )

    assert result is not None, "expected an error on compile failure, got None"
    assert "compile" in result or "error" in result.lower()


def test_pip_tools_verify_errors_when_compiler_missing(tmp_path: Path, make_workspace) -> None:
    """Neither uv nor pip-compile on PATH is a verify failure, not a silent pass."""
    (tmp_path / "requirements.in").write_text("requests\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("requests==2.31.0\n", encoding="utf-8")

    with patch("repo_ops_upgrade.verify.shutil.which", return_value=None):
        result = verify_workspace(
            make_workspace(tmp_path, ecosystem="python", manager="pip-tools", label="demo"),
        )

    assert result is not None
    assert "uv not on PATH" in result


def test_pip_tools_verify_no_req_in_skips_silently(tmp_path: Path, make_workspace) -> None:
    """verify_workspace must return None when requirements.in is absent (no-op gracefully)."""
    result = verify_workspace(
        make_workspace(tmp_path, ecosystem="python", manager="pip-tools", label="demo"),
    )
    assert result is None


def test_pip_tools_verify_pip_compile_fallback(tmp_path: Path, make_workspace, make_proc) -> None:
    """Without uv, pip-compile failure is reported and a missing requirements.txt fails."""
    (tmp_path / "requirements.in").write_text("requests\n", encoding="utf-8")
    ws = make_workspace(tmp_path, ecosystem="python", manager="pip-tools", label="demo")

    def which(name: str) -> str | None:
        return "/usr/bin/pip-compile" if name == "pip-compile" else None

    with (
        patch("repo_ops_upgrade.verify.shutil.which", side_effect=which),
        patch("repo_ops_upgrade.verify.run", return_value=make_proc(1, "", "boom")),
    ):
        assert verify_workspace(ws) == "boom"

    with (
        patch("repo_ops_upgrade.verify.shutil.which", side_effect=which),
        patch("repo_ops_upgrade.verify.run", return_value=make_proc(0, "requests==2.31.0\n")),
    ):
        assert verify_workspace(ws) == "requirements.txt missing after apply"


def test_pip_tools_verify_honors_hold_after_apply(tmp_path: Path, make_workspace) -> None:
    """A hold that capped apply's compile must also cap verify's compile."""
    (tmp_path / "requirements.in").write_text("idna\n", encoding="utf-8")
    (tmp_path / ".repo-ops.toml").write_text(
        '[[hold]]\npackage = "idna"\nmax_version = "3.6"\n', encoding="utf-8"
    )
    clear_hold_caches()
    ws = make_workspace(tmp_path, ecosystem="py", manager="pip-tools", label="demo")
    apply_pip_tools(ws)
    compiled = (tmp_path / "requirements.txt").read_text(encoding="utf-8")
    assert "idna==3.6" in compiled

    with patch("repo_ops_upgrade.verify._gate_verify", return_value=None):
        assert verify_workspace(ws) is None

        (tmp_path / ".repo-ops.toml").unlink()
        clear_hold_caches()
        drifted = verify_workspace(ws)
    assert drifted is not None
    assert "idna" in drifted
