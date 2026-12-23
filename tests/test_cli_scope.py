"""repo-ops re-runs its sweeps in their own memory-capped scope."""

from __future__ import annotations

from unittest.mock import patch

from repo_ops import cli
from repo_ops_core.process import _no_expand_flag


def _argv(
    args: list[str], *, cgroup: str = "0::/user.slice/app.slice/session.scope\n"
) -> list[str] | None:
    with (
        patch.object(cli.Path, "read_text", return_value=cgroup),
        patch.dict(cli.os.environ, {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"}),
    ):
        return cli._scope_argv(args)


def test_apply_reruns_in_a_capped_scope() -> None:
    argv = _argv(["apply", "/some/repo"])
    assert argv is not None
    assert argv[:4] == ["systemd-run", "--user", "--scope", "--quiet"]
    assert "MemoryMax=24G" in argv
    # One process over the cap must not take the run, and its rollback, with it.
    assert ("OOMPolicy=continue" in argv) == bool(_no_expand_flag())
    assert argv[-4:] == ["-m", "repo_ops.cli", "apply", "/some/repo"]


def test_already_scoped_runs_in_place() -> None:
    assert _argv(["apply"], cgroup="0::/user.slice/app.slice/repo-ops-42.scope\n") is None


def test_light_commands_run_in_place() -> None:
    assert _argv(["report"]) is None
    assert _argv(["--version"]) is None
    assert _argv([]) is None


def test_gates_reruns_in_a_capped_scope() -> None:
    argv = _argv(["gates"])
    assert argv is not None
    assert argv[-3:] == ["-m", "repo_ops.cli", "gates"]


def test_no_systemd_run_or_dbus_runs_in_place() -> None:
    with (
        patch.object(cli.Path, "read_text", return_value="0::/user.slice/s.scope\n"),
        patch.dict(cli.os.environ, {"DBUS_SESSION_BUS_ADDRESS": " "}),
    ):
        assert cli._scope_argv(["apply"]) is None


def test_console_entry_reexecs_scoped_and_propagates_its_exit_code() -> None:
    with (
        patch.object(cli, "_scope_argv", return_value=["scoped", "cmd"]),
        patch.object(cli.subprocess, "run") as run,
    ):
        run.return_value.returncode = 7
        assert cli.main() == 7
    run.assert_called_once_with(["scoped", "cmd"], check=False)


def test_missing_systemd_run_falls_back_to_unscoped() -> None:
    with (
        patch.object(cli, "_scope_argv", return_value=["/nonexistent/repo-ops-systemd-run"]),
        patch.object(cli.sys, "argv", ["repo-ops", "--version"]),
    ):
        try:
            cli.main()
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("version must exit")
