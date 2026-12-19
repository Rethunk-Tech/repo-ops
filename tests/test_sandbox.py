"""Sandbox coverage for repo command execution."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from repo_ops_core import config, process
from repo_ops_core.process import _memory_scope, _runtime_dir_mount, _tool_cache_dirs, run


def test_run_home_writes_are_throwaway(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "seen").write_text("x")
    monkeypatch.setenv("HOME", str(home))
    repo = tmp_path / "repo"
    repo.mkdir()
    proc = run(
        ["sh", "-c", 'echo ok > "$HOME/outside" && mkdir "$HOME/d" && cat "$HOME/seen"'], cwd=repo
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "x"
    assert not (home / "outside").exists()
    assert not (home / "d").exists()


def test_run_hides_credential_stores_but_keeps_gitconfig(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_ed25519").write_text("key")
    (home / ".config" / "repo-ops").mkdir(parents=True)
    (home / ".config" / "repo-ops" / "api-secret.txt").write_text("s")
    (home / ".npmrc").write_text("//registry/:_authToken=t")
    (home / ".gitconfig").write_text("[user]\n\tname = x\n")
    monkeypatch.setenv("HOME", str(home))
    repo = tmp_path / "repo"
    repo.mkdir()
    script = (
        'cat "$HOME/.ssh/id_ed25519" "$HOME/.npmrc" "$HOME/.config/repo-ops/api-secret.txt"'
        ' 2>&1; ls "$HOME/.ssh" | wc -l; cat "$HOME/.gitconfig"'
    )
    default = run(["sh", "-c", script], cwd=repo)
    assert default.stdout.startswith("key")
    proc = run(["sh", "-c", script], cwd=repo, scrub_auth=True)
    assert proc.returncode == 0, proc.stderr
    assert "key" not in proc.stdout
    assert "_authToken" not in proc.stdout
    assert proc.stdout.endswith("0\n[user]\n\tname = x\n")


def test_secret_masks_cover_every_listed_store(tmp_path: Path) -> None:
    for rel in process._SECRET_DIRS:
        (tmp_path / rel).mkdir(parents=True, exist_ok=True)
    files = [f for f in process._SECRET_FILES if "*" not in f]
    for rel in files:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("s")
    flags = process._secret_masks(str(tmp_path), [])
    for rel in process._SECRET_DIRS:
        assert str((tmp_path / rel).resolve()) in flags, rel
    for rel in files:
        assert str((tmp_path / rel).resolve()) in flags, rel


def test_run_without_network_has_only_loopback(tmp_path: Path) -> None:
    ifaces = "awk -F: 'NR>2{gsub(/ /,\"\",$1);print $1}' /proc/net/dev"
    online = run(["sh", "-c", ifaces], cwd=tmp_path)
    offline = run(["sh", "-c", ifaces], cwd=tmp_path, network=False)
    assert offline.returncode == 0, offline.stderr
    assert offline.stdout.split() == ["lo"]
    assert online.stdout.split() != ["lo"] or not Path("/sys/class/net/eth0").exists()


@pytest.mark.parametrize("dev", ["/dev/net/tun", "/dev/kvm"])
def test_run_exposes_host_devices(tmp_path: Path, dev: str) -> None:
    if not (Path(dev).is_char_device() and os.access(dev, os.W_OK)):
        pytest.skip(f"host has no writable {dev}")
    proc = run(["test", "-c", dev, "-a", "-w", dev], cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr


def test_run_in_workspace_member_writes_checkout_root(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    member = repo / "packages" / "api"
    member.mkdir(parents=True)
    proc = run(["sh", "-c", "echo lock > ../../bun.lock"], cwd=member)
    assert proc.returncode == 0, proc.stderr
    assert (repo / "bun.lock").read_text() == "lock\n"


@pytest.mark.skipif(shutil.which("ssh") is None, reason="needs ssh")
def test_run_lets_ssh_read_its_config_and_a_tests_own_options(tmp_path: Path, monkeypatch) -> None:
    # A GIT_SSH_COMMAND would override a test's own core.sshCommand, so none is set.
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    proc = run(
        ["sh", "-c", 'ssh -G localhost >/dev/null && printf %s "$GIT_SSH_COMMAND"'], cwd=tmp_path
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""


def test_run_allows_nested_bwrap(tmp_path: Path) -> None:
    proc = run(
        ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--unshare-user", "true"], cwd=tmp_path
    )
    assert proc.returncode == 0, proc.stderr


def test_run_nested_tmp_overlay_on_home(tmp_path: Path, monkeypatch) -> None:
    """apply already overlays $HOME; inner run() must not nest --tmp-overlay."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = tmp_path / "repo"
    repo.mkdir()
    inner = (
        "from pathlib import Path\n"
        "from repo_ops_core.process import run\n"
        "r = run(['true'], Path('.'))\n"
        "print(r.stderr, end='')\n"
        "raise SystemExit(r.returncode)"
    )
    proc = run([sys.executable, "-c", inner], repo)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_run_runtime_dir_is_writable_and_private(tmp_path: Path, monkeypatch, request) -> None:
    # Outside /tmp: the sandbox binds the checkout root writable over anything beneath it.
    runtime = Path(tempfile.mkdtemp(dir="/var/tmp"))
    request.addfinalizer(lambda: shutil.rmtree(runtime, ignore_errors=True))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    proc = run(
        ["sh", "-c", 'mkdir "$XDG_RUNTIME_DIR/bus-x" && ls "$XDG_RUNTIME_DIR"'], cwd=tmp_path
    )
    assert proc.returncode == 0, proc.stderr
    assert not (runtime / "bus-x").exists()


def test_tool_cache_dirs_cover_gate_isolate_caches(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))  # no gate: the env-var fallback is what runs
    for var in ("GOLANGCI_LINT_CACHE", "PNPM_CONFIG_STORE_DIR", "RUSTUP_HOME", "DOTNET_CLI_HOME"):
        monkeypatch.setenv(var, str(tmp_path / var))
    dirs = _tool_cache_dirs()
    for want in (
        tmp_path / "GOLANGCI_LINT_CACHE",
        tmp_path / "PNPM_CONFIG_STORE_DIR",
        tmp_path / "RUSTUP_HOME",
        tmp_path / "DOTNET_CLI_HOME" / ".dotnet",
    ):
        assert str(want.resolve()) in dirs


def test_tool_cache_dirs_bind_gates_custom_state_dir(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    state = tmp_path / "custom-state"
    _fake_gate_limits(tmp_path, monkeypatch, {"scope": "none", "state_dir": str(state)})
    assert str(state.resolve()) in _tool_cache_dirs(tmp_path)


def test_tool_cache_dirs_cover_sumdb_playwright_ccache_nuget(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("NUGET_PACKAGES", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    monkeypatch.delenv("CCACHE_DIR", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    gopath = tmp_path / "gopath"
    monkeypatch.setenv("GOPATH", str(gopath))
    dirs = _tool_cache_dirs()
    for want in (
        gopath / "pkg" / "sumdb",
        tmp_path / ".cache" / "ms-playwright",
        tmp_path / ".cache" / "ccache",
        tmp_path / ".nuget" / "packages",
    ):
        assert str(want.resolve()) in dirs


def test_runtime_dir_sweeps_dead_pid_dirs(monkeypatch, request) -> None:
    runtime = Path(tempfile.mkdtemp(dir="/var/tmp"))
    request.addfinalizer(lambda: shutil.rmtree(runtime, ignore_errors=True))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    stale, live = runtime / "repo-ops-4194999", runtime / f"repo-ops-{os.getppid()}"
    stale.mkdir()
    live.mkdir()
    mount = _runtime_dir_mount()
    assert not stale.exists()
    assert live.exists()
    shutil.rmtree(mount[1])


def test_runtime_dir_leaves_the_user_systemd_socket_out(monkeypatch, request) -> None:
    runtime = Path(tempfile.mkdtemp(dir="/var/tmp"))
    request.addfinalizer(lambda: shutil.rmtree(runtime, ignore_errors=True))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    (runtime / "systemd").mkdir()
    sock = socket.socket(socket.AF_UNIX)
    request.addfinalizer(sock.close)
    sock.bind(str(runtime / "systemd" / "private"))
    mount = _runtime_dir_mount()
    assert mount[0] == "--bind"
    assert len(mount) == 3
    shutil.rmtree(mount[1])


def _fake_gate_limits(tmp_path: Path, monkeypatch, limits: dict) -> None:
    """A ``gate`` on PATH that answers ``--json limits`` with *limits*."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir(exist_ok=True)
    gate = bin_dir / "gate"
    gate.write_text(f"#!/bin/sh\ncat <<'EOF'\n{json.dumps(limits)}\nEOF\n")
    gate.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    process._gate_limits.cache_clear()


def test_memory_scope_wraps_from_outside_and_falls_back_uncapped(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    runtime = Path(tempfile.mkdtemp(dir="/var/tmp"))
    (runtime / "systemd").mkdir()
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(runtime / "systemd" / "private"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    _fake_gate_limits(
        tmp_path, monkeypatch, {"scope": "create", "memory_max": "3G", "tasks_max": "500"}
    )
    with_bus = _memory_scope(tmp_path)
    sock.close()
    shutil.rmtree(runtime)
    assert with_bus[:4] == ["systemd-run", "--user", "--scope", "--quiet"]
    assert "MemoryMax=3G" in with_bus
    assert "TasksMax=500" in with_bus
    monkeypatch.setattr(process, "_scope_warned", False)
    assert _memory_scope(tmp_path) == []
    assert _memory_scope(tmp_path) == []
    assert capsys.readouterr().err.count("without a memory cap") == 1


def test_tool_cache_dirs_bind_the_pnpm_store_parent(tmp_path: Path, monkeypatch) -> None:
    store = tmp_path / "fs" / ".pnpm-store" / "v11"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    pnpm = bindir / "pnpm"
    pnpm.write_text(f"#!/bin/sh\necho {store}\n")
    pnpm.chmod(0o755)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    assert str(store.parent) not in _tool_cache_dirs(repo)
    (repo / "pnpm-lock.yaml").write_text("")
    process._pnpm_store.cache_clear()
    assert str(store.parent.resolve()) in _tool_cache_dirs(repo)


def test_run_hands_pnpm_the_host_store(tmp_path: Path, monkeypatch) -> None:
    store = tmp_path / "fs" / ".pnpm-store" / "v11"
    store.mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    pnpm = bindir / "pnpm"
    pnpm.write_text(f"#!/bin/sh\necho {store}\n")
    pnpm.chmod(0o755)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pnpm-lock.yaml").write_text("")
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    monkeypatch.delenv("PNPM_CONFIG_STORE_DIR", raising=False)
    proc = run(["sh", "-c", 'printf %s "$PNPM_CONFIG_STORE_DIR"'], cwd=repo)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == str(store.parent)


def test_scrubbed_gitconfig_drops_commit_signing_but_keeps_identity() -> None:
    text = (
        "[user]\n\tname = A\n\tsigningkey = /home/a/.ssh/k.pub\n"
        "[commit]\n\tgpgsign = true\n[tag]\n\tgpgsign = true\n[gpg]\n\tformat = ssh\n"
    )
    out = process._scrub_credentials("gitconfig", text)
    assert "signingkey" not in out
    assert "gpgsign" not in out
    assert "name = A" in out


def test_scrubbed_gitconfig_drops_ssh_rewrite_but_keeps_other_rewrites() -> None:
    text = (
        '[url "git@github.com:"]\n\tinsteadof = https://github.com/\n'
        '[url "https://mirror/"]\n\tinsteadof = https://x/\n[user]\n\tname = A\n'
    )
    out = process._scrub_credentials("gitconfig", text)
    assert "git@github.com" not in out
    assert "https://mirror/" in out
    assert "name = A" in out


@pytest.mark.parametrize(("network", "want"), [(False, "true"), (True, "")])
def test_offline_run_trusts_the_lockfile_an_online_install_wrote(
    tmp_path: Path, network: bool, want: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As when repo-ops gates itself: the parent offline sandbox already set it.
    monkeypatch.setenv("PNPM_CONFIG_TRUST_LOCKFILE", "true")
    proc = run(
        ["sh", "-c", 'printf %s "$PNPM_CONFIG_TRUST_LOCKFILE"'], cwd=tmp_path, network=network
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == want


def test_scrubbed_run_drops_secret_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_x")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/run/agent")
    script = 'printf "%s|%s" "${GITHUB_TOKEN-}" "${SSH_AUTH_SOCK-}"'
    assert run(["sh", "-c", script], cwd=tmp_path).stdout == "ghp_x|/run/agent"
    assert run(["sh", "-c", script], cwd=tmp_path, scrub_auth=True).stdout == "|"


def test_memory_scope_leaves_dollar_arguments_literal(tmp_path: Path) -> None:
    proc = run(["printf", "%s", "a-${HOME}-b"], cwd=tmp_path)
    assert proc.stdout == "a-${HOME}-b"


def test_isolated_config_is_removed_at_exit(tmp_path: Path, monkeypatch) -> None:
    hooks: list[tuple] = []
    monkeypatch.setattr(process.atexit, "register", lambda *a, **k: hooks.append((a, k)))
    monkeypatch.setattr(process, "_ISOLATED_ENV", {})
    monkeypatch.setattr(process, "_SCRUBBED_ENV", {})
    monkeypatch.setattr(process, "_AUTH_COPIES", [])
    monkeypatch.setattr(process, "_SCRUBBED_OVER", [])
    scratch = tmp_path / "env"
    process.isolate_user_config(scratch)
    (((func, *args), _),) = hooks
    func(*args, ignore_errors=True)
    assert not scratch.exists()


def test_scrubbed_run_cannot_read_this_runs_auth_copy_or_write_usr(
    tmp_path: Path, monkeypatch
) -> None:
    npmrc = tmp_path / "npmrc-src"
    npmrc.write_text("//registry/:_authToken=secret\n")
    monkeypatch.setenv("NPM_CONFIG_USERCONFIG", str(npmrc))
    for name in ("_ISOLATED_ENV", "_SCRUBBED_ENV", "_AUTH_COPIES", "_SCRUBBED_OVER"):
        monkeypatch.setattr(process, name, type(getattr(process, name))())
    home = Path(tempfile.mkdtemp(dir="/var/tmp"))
    monkeypatch.setenv("HOME", str(home))
    process.isolate_user_config(home / "env")
    repo = tmp_path / "repo"
    repo.mkdir()
    copy = home / "env" / "npmrc"
    assert "secret" in copy.read_text()
    proc = run(["sh", "-c", f'cat "{copy}"; touch /usr/x 2>&1'], cwd=repo, scrub_auth=True)
    shutil.rmtree(home)
    assert "secret" not in proc.stdout
    assert "Read-only file system" in proc.stdout


def test_memory_scope_is_empty_for_memory_zero_even_with_a_user_manager(
    tmp_path: Path, monkeypatch
) -> None:
    runtime = Path(tempfile.mkdtemp(dir="/var/tmp"))
    (runtime / "systemd").mkdir()
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(runtime / "systemd" / "private"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    _fake_gate_limits(tmp_path, monkeypatch, {"scope": "create", "memory_max": 0})
    zero = _memory_scope(tmp_path)
    # An enclosing cap that is already lower: gate says inherit, so no sibling scope opens.
    _fake_gate_limits(tmp_path, monkeypatch, {"scope": "inherit", "memory_max": "40G"})
    inherited = _memory_scope(tmp_path)
    sock.close()
    shutil.rmtree(runtime)
    assert zero == [] == inherited


@pytest.mark.parametrize(
    ("name", "line", "keep"),
    [
        ("go.env", "GOAUTH=netrc\n", "GOFLAGS=-mod=mod\n"),
        ("pip.conf", "index-url = https://user:pass@host/simple/\n", "timeout = 5\n"),
        ("gitconfig", "[credential]\n\thelper = store\n", "[user]\n\tname = A\n"),
        (
            "gitconfig",
            "\textraheader = Authorization: basic QUJD\n",
            "\tsslverify = true\n",
        ),
        (
            "gitconfig",
            '[url "https://u:tok@github.com/"]\n\tinsteadOf = https://github.com/\n',
            "[user]\n\tname = A\n",
        ),
        ("npmrc", "registry=https://user:pw@host/\n", "fund=false\n"),
    ],
)
def test_scrub_drops_credential_lines_and_keeps_neighbours(name: str, line: str, keep: str) -> None:
    out = process._scrub_credentials(name, line + keep)
    assert out == keep


def test_tmp_parent_dirs_creates_each_parent_under_tmp_once() -> None:
    flags = process._tmp_parent_dirs(["/tmp/a/b/c", "/tmp/a/d", "/var/x", "/tmp"])
    assert flags == ["--dir", "/tmp/a", "--dir", "/tmp/a/b"]


def test_global_config_path_ignores_relative_xdg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", "rel")
    assert config.global_config_path() == tmp_path / ".config" / "repo-ops" / "config.toml"


def test_systemd_run_version_is_asked_once_per_process() -> None:

    with patch.object(process.subprocess, "run") as fake:
        fake.return_value.stdout = "systemd 257 (257.1)\n"
        assert process._no_expand_flag() == ["--expand-environment=no"]
        assert process._no_expand_flag() == ["--expand-environment=no"]
    assert fake.call_count == 1


def test_scrubbed_run_sees_the_scrubbed_copy_at_the_real_gitconfig(
    tmp_path: Path, monkeypatch
) -> None:
    for name in ("_ISOLATED_ENV", "_SCRUBBED_ENV", "_AUTH_COPIES", "_SCRUBBED_OVER"):
        monkeypatch.setattr(process, name, type(getattr(process, name))())
    home = Path(tempfile.mkdtemp(dir="/var/tmp"))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    real = home / ".gitconfig"
    real.write_text("[user]\n\tname = t\n[credential]\n\thelper = store --file=/x\n")
    process.isolate_user_config(home / "env")
    repo = tmp_path / "repo"
    repo.mkdir()
    proc = run(["sh", "-c", f'grep -c helper "{real}"; cat "{real}"'], cwd=repo, scrub_auth=True)
    shutil.rmtree(home)
    assert proc.stdout.splitlines()[0] == "0"
    assert "name = t" in proc.stdout


def _spawned(monkeypatch, tmp_path: Path, cmd: list[str], scope: list[str] | None = None, **kwargs):
    """The argv and env ``run`` hands to subprocess.run, with sandbox and scope stubbed."""
    seen: dict = {}

    def fake(argv, **kw):
        seen.update(argv=argv, env=kw["env"])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(process.subprocess, "run", fake)
    monkeypatch.setattr(process, "_sandboxed_argv", lambda c, *a, **k: ["bwrap", "--", *c])
    monkeypatch.setattr(process, "_memory_scope", lambda root: scope or [])
    run(cmd, cwd=tmp_path, **kwargs)
    return seen


def test_git_commands_take_pathspecs_literally(monkeypatch, tmp_path: Path) -> None:
    seen = _spawned(monkeypatch, tmp_path, ["git", "status"])
    assert seen["env"]["GIT_LITERAL_PATHSPECS"] == "1"


def test_uv_commands_discover_the_repos_own_uv_toml(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(process, "_ISOLATED_ENV", {"UV_CONFIG_FILE": "/operator/uv.toml"})
    seen = _spawned(monkeypatch, tmp_path, ["uv", "sync"])
    assert "UV_CONFIG_FILE" not in seen["env"]


def test_memory_scope_gets_the_real_runtime_dir_and_the_command_its_own(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/real")
    seen = _spawned(
        monkeypatch,
        tmp_path,
        ["true"],
        env={"XDG_RUNTIME_DIR": "/private"},
        scope=["systemd-run", "--scope"],
    )
    assert seen["env"]["XDG_RUNTIME_DIR"] == "/run/user/real"
    assert seen["argv"][3:6] == ["--setenv", "XDG_RUNTIME_DIR", "/private"]


def test_scrubbed_run_reads_nuget_config_without_its_credentials(
    tmp_path: Path, monkeypatch
) -> None:
    for name in ("_ISOLATED_ENV", "_SCRUBBED_ENV", "_AUTH_COPIES", "_SCRUBBED_OVER"):
        monkeypatch.setattr(process, name, type(getattr(process, name))())
    home = Path(tempfile.mkdtemp(dir="/var/tmp"))
    monkeypatch.setenv("HOME", str(home))
    real = home / ".nuget" / "NuGet" / "NuGet.Config"
    real.parent.mkdir(parents=True)
    real.write_text(
        '<configuration><packageSources><add key="f" value="https://f/v3/index.json" />'
        '</packageSources><packageSourceCredentials><f><add key="ClearTextPassword" '
        'value="hunter2" /></f></packageSourceCredentials></configuration>'
    )
    process.isolate_user_config(home / "env")
    repo = tmp_path / "repo"
    repo.mkdir()
    proc = run(["cat", str(real)], cwd=repo, scrub_auth=True)
    shutil.rmtree(home)
    assert proc.returncode == 0, proc.stderr
    assert "https://f/v3/index.json" in proc.stdout
    assert "hunter2" not in proc.stdout


def test_run_disables_session_bus_and_reaps_background_daemons(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent")
    # The orphan holds stdout open: without a pid namespace run() would wait out its 300 s sleep.
    proc = run(
        ["sh", "-c", 'echo "$DBUS_SESSION_BUS_ADDRESS"; sleep 300 &'], cwd=tmp_path, timeout=60
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "disabled:\n"


def test_writable_binds_only_the_named_dir_beside_the_home_overlay(
    monkeypatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    (home / ".bun").mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(process.shutil, "which", lambda _: "/usr/bin/bwrap")
    monkeypatch.setenv("HOME", str(home))
    argv = process._sandboxed_argv(["bun", "upgrade"], repo, writable=(str(home / ".bun"),))
    pairs = [tuple(argv[i : i + 3]) for i in range(len(argv) - 2)]
    assert ("--bind", str(home / ".bun"), str(home / ".bun")) in pairs
    assert ("--bind", str(home), str(home)) not in pairs
    assert argv.index(str(home / ".bun")) > argv.index(str(home))
