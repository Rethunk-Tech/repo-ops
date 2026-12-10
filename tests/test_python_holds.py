"""Python ecosystem wiring for package version-ceiling ("hold") rules.

Covers uv (repo_ops_py.uv_lock) and pip-tools —
none of these managers has a per-package targeted install, so (except
pip-tools, which prevents the crossing via an ephemeral pip constraints
file passed to compile) each apply's clamp-down is the only enforcement
mechanism, not a safety net.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from repo_ops_core import holds as core_holds
from repo_ops_core.holds import HoldRule
from repo_ops_models import Workspace


def _held_rule(package: str, **overrides) -> HoldRule:
    defaults = {"package": package, "max_version": "6"}
    defaults.update(overrides)
    return HoldRule(**defaults)


# ---------------------------------------------------------------------------
# uv (repo_ops_py.uv_lock)
# ---------------------------------------------------------------------------


def _uv_ws(tmp_path: Path) -> Workspace:
    return Workspace(path=tmp_path, ecosystem="py", manager="uv", git_repo=tmp_path, label="demo")


def test_check_uv_lock_filters_held_package_past_ceiling(tmp_path: Path, make_proc) -> None:
    from repo_ops_py import uv_lock

    stdout = "Resolved 10 packages\nwould upgrade typescript-stub 6.5 -> 7.0\n"
    with (
        patch.object(
            core_holds,
            "_global_holds_cached",
            return_value=(_held_rule("typescript-stub"),),
        ),
        patch.object(core_holds, "_repo_holds_cached", return_value=()),
        patch.object(uv_lock, "run", return_value=make_proc(stdout=stdout)),
    ):
        changes = uv_lock.check_uv_lock(_uv_ws(tmp_path))
    assert changes == ([], [])


def test_apply_uv_lock_clamps_package_above_ceiling(tmp_path: Path, make_proc) -> None:
    from repo_ops_py import uv_lock

    lock_path = tmp_path / "uv.lock"
    versions = {"typescript-stub": "7.2.0"}

    def _write_lock():
        lock_path.write_text(
            "\n".join(f'[[package]]\nname = "{n}"\nversion = "{v}"\n' for n, v in versions.items()),
            encoding="utf-8",
        )

    _write_lock()
    clamp_commands: list[list[str]] = []

    def fake_run(cmd, cwd, timeout=None, env=None):
        if cmd[:3] == ["uv", "lock", "--upgrade-package"]:
            clamp_commands.append(cmd)
            versions["typescript-stub"] = "6.9.0"
            _write_lock()
            return make_proc()
        return make_proc()

    with (
        patch.object(
            core_holds,
            "_global_holds_cached",
            return_value=(_held_rule("typescript-stub"),),
        ),
        patch.object(core_holds, "_repo_holds_cached", return_value=()),
        patch.object(uv_lock, "run", side_effect=fake_run),
    ):
        uv_lock.apply_uv_lock(_uv_ws(tmp_path))

    assert clamp_commands == [
        ["uv", "lock", "--upgrade-package", "typescript-stub<=6.999999.999999"]
    ]
    assert "typescript-stub@7" not in lock_path.read_text(encoding="utf-8")


def test_apply_uv_lock_raises_when_clamp_fails(tmp_path: Path, make_proc) -> None:
    from repo_ops_py import uv_lock

    lock_path = tmp_path / "uv.lock"
    lock_path.write_text(
        '[[package]]\nname = "typescript-stub"\nversion = "7.2.0"\n', encoding="utf-8"
    )

    with (
        patch.object(
            core_holds,
            "_global_holds_cached",
            return_value=(_held_rule("typescript-stub"),),
        ),
        patch.object(core_holds, "_repo_holds_cached", return_value=()),
        patch.object(uv_lock, "run", return_value=make_proc()),  # lock never changes
        pytest.raises(RuntimeError, match="hold"),
    ):
        uv_lock.apply_uv_lock(_uv_ws(tmp_path))


def test_apply_uv_lock_raises_when_corrective_install_command_fails(
    tmp_path: Path,
    make_proc,
) -> None:
    """Distinct failure mode from 'landed but still over ceiling': the
    corrective lock command itself errors out (e.g. resolver conflict)."""
    from repo_ops_py import uv_lock

    (tmp_path / "uv.lock").write_text(
        '[[package]]\nname = "typescript-stub"\nversion = "7.2.0"\n', encoding="utf-8"
    )

    def fake_run(cmd, cwd, timeout=None, env=None):
        if cmd[:3] == ["uv", "lock", "--upgrade-package"]:
            return make_proc(returncode=1, stderr="resolver conflict")
        return make_proc()

    with (
        patch.object(
            core_holds,
            "_global_holds_cached",
            return_value=(_held_rule("typescript-stub"),),
        ),
        patch.object(core_holds, "_repo_holds_cached", return_value=()),
        patch.object(uv_lock, "run", side_effect=fake_run),
        pytest.raises(RuntimeError, match=r"hold.*resolver conflict"),
    ):
        uv_lock.apply_uv_lock(_uv_ws(tmp_path))


# ---------------------------------------------------------------------------
# pdm
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# pipenv
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# poetry
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# pdm / poetry — identical clamp-down shape (TOML lock, `<mgr> add`, `pyproject.toml`
# manifest); pdm / pipenv / poetry — identical raise-on-clamp-failure shape.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# pip-tools (constraints-file prevention, not a post-hoc clamp)
# ---------------------------------------------------------------------------


def _pip_tools_ws(tmp_path: Path) -> Workspace:
    return Workspace(
        path=tmp_path,
        ecosystem="py",
        manager="pip-tools",
        git_repo=tmp_path,
        label="demo",
    )


def test_apply_pip_tools_passes_hold_constraints_file(tmp_path: Path, make_proc) -> None:
    from repo_ops_py_pip_tools import pip_tools

    (tmp_path / "requirements.in").write_text("typescript-stub\nother-pkg\n", encoding="utf-8")
    captured_cmds: list[list[str]] = []

    def fake_run(cmd, cwd, timeout=None):
        captured_cmds.append(cmd)
        return make_proc(returncode=0)

    with (
        patch.object(
            core_holds,
            "_global_holds_cached",
            return_value=(_held_rule("typescript-stub"),),
        ),
        patch.object(core_holds, "_repo_holds_cached", return_value=()),
        patch("repo_ops_py_pip_tools.pip_tools.shutil.which", return_value="/usr/bin/uv"),
        patch.object(pip_tools, "run", side_effect=fake_run),
    ):
        pip_tools.apply_pip_tools(_pip_tools_ws(tmp_path))

    assert captured_cmds, "expected at least one compile invocation"
    compile_cmd = captured_cmds[0]
    assert "-c" in compile_cmd
    constraints_path = Path(compile_cmd[compile_cmd.index("-c") + 1])
    # The constraints file must be cleaned up after apply returns.
    assert not constraints_path.exists()


def test_pip_tools_constraints_file_contains_only_held_direct_deps(
    tmp_path: Path,
) -> None:
    from repo_ops_py_pip_tools import pip_tools

    (tmp_path / "requirements.in").write_text("typescript-stub\nother-pkg\n", encoding="utf-8")
    ws = _pip_tools_ws(tmp_path)
    with (
        patch.object(
            core_holds,
            "_global_holds_cached",
            return_value=(_held_rule("typescript-stub"),),
        ),
        patch.object(core_holds, "_repo_holds_cached", return_value=()),
    ):
        with pip_tools._hold_constraints_file(ws, tmp_path / "requirements.in") as constraints_path:
            assert constraints_path is not None
            content = constraints_path.read_text(encoding="utf-8")
            assert "typescript-stub<=6.999999.999999" in content
            assert "other-pkg" not in content
        assert not constraints_path.exists()


@pytest.mark.parametrize("returncode", [0, 1])
def test_apply_uv_lock_restores_manifest_the_clamp_rewrote(
    tmp_path: Path, make_proc, returncode: int
) -> None:
    from repo_ops_py import uv_lock

    lock_path = tmp_path / "uv.lock"
    manifest = tmp_path / "pyproject.toml"
    original = b'[project]\nname = "demo"\n'
    manifest.write_bytes(original)
    lock_path.write_text(
        '[[package]]\nname = "typescript-stub"\nversion = "7.2.0"\n', encoding="utf-8"
    )

    def fake_run(cmd, cwd, timeout=None, env=None):
        if cmd[:3] == ["uv", "lock", "--upgrade-package"]:
            manifest.write_bytes(b"rewritten by the tool\n")
            lock_path.write_text(
                '[[package]]\nname = "typescript-stub"\nversion = "6.9.0"\n', encoding="utf-8"
            )
            return make_proc(returncode=returncode)
        return make_proc()

    with (
        patch.object(
            core_holds, "_global_holds_cached", return_value=(_held_rule("typescript-stub"),)
        ),
        patch.object(core_holds, "_repo_holds_cached", return_value=()),
        patch.object(uv_lock, "run", side_effect=fake_run),
    ):
        if returncode:
            with pytest.raises(RuntimeError, match="hold"):
                uv_lock.apply_uv_lock(_uv_ws(tmp_path))
        else:
            uv_lock.apply_uv_lock(_uv_ws(tmp_path))
    assert manifest.read_bytes() == original
