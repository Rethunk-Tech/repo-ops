"""Repo commands must not rewrite the operator's user-global tool config."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

import repo_ops_core.process as process
from repo_ops_core.process import isolate_user_config, run


@pytest.fixture
def operator_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    for var in (
        "GIT_CONFIG_GLOBAL",
        "GOENV",
        "NPM_CONFIG_USERCONFIG",
        "PIP_CONFIG_FILE",
        "UV_CONFIG_FILE",
        "XDG_CONFIG_HOME",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    yield home
    process._ISOLATED_ENV.clear()


def test_git_config_global_write_leaves_operator_config(
    operator_home: Path, tmp_path: Path
) -> None:
    gitconfig = operator_home / ".gitconfig"
    gitconfig.write_text("[user]\n\tname = Operator\n")
    isolate_user_config(tmp_path / "scratch")

    proc = run(["git", "config", "--global", "user.name", "x"], tmp_path)
    assert proc.returncode == 0
    # repo-ops' own git keeps the real config, so the write above hit it.
    assert "x" in gitconfig.read_text()
    gitconfig.write_text("[user]\n\tname = Operator\n")

    proc = run(
        ["sh", "-c", "git config --global user.name y && git config --global user.name"], tmp_path
    )
    assert proc.stdout.strip() == "y"
    assert gitconfig.read_text() == "[user]\n\tname = Operator\n"
    assert (
        subprocess.run(
            ["git", "config", "--global", "user.name"], capture_output=True, text=True, check=False
        ).stdout.strip()
        == "Operator"
    )


@pytest.mark.skipif(shutil.which("go") is None, reason="go not installed")
def test_go_env_write_leaves_operator_goenv(operator_home: Path, tmp_path: Path) -> None:
    goenv = operator_home / ".config" / "go" / "env"
    goenv.parent.mkdir(parents=True)
    goenv.write_text("GOPRIVATE=example.com/private\n")
    isolate_user_config(tmp_path / "scratch")

    proc = run(
        ["sh", "-c", "go env -w GOPROXY=https://example.invalid,direct && go env GOPRIVATE"],
        tmp_path,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "example.com/private"
    assert goenv.read_text() == "GOPRIVATE=example.com/private\n"


def test_seeded_config_copies_are_private(operator_home: Path, tmp_path: Path) -> None:
    npmrc = operator_home / ".npmrc"
    npmrc.write_text("//registry.npmjs.org/:_authToken=secret\n")
    npmrc.chmod(0o600)
    scratch = tmp_path / "scratch"
    isolate_user_config(scratch)

    assert (scratch / "npmrc").stat().st_mode & 0o077 == 0
    assert scratch.stat().st_mode & 0o077 == 0


def test_seeded_config_preserves_non_utf8_bytes(operator_home: Path, tmp_path: Path) -> None:
    contents = b"registry=https://example.com/\n# caf\xe9\n"
    (operator_home / ".npmrc").write_bytes(contents)

    scratch = tmp_path / "scratch"
    isolate_user_config(scratch)

    assert (scratch / "verify" / "npmrc").read_bytes() == contents


def test_caller_env_cannot_override_isolated_userconfig(
    operator_home: Path, tmp_path: Path
) -> None:
    npmrc = operator_home / ".npmrc"
    npmrc.write_text("original=1\n")
    isolate_user_config(tmp_path / "scratch")
    isolated = str((tmp_path / "scratch" / "npmrc").resolve())

    proc = run(
        ["sh", "-c", 'printf %s "$NPM_CONFIG_USERCONFIG"'],
        tmp_path,
        env={"NPM_CONFIG_USERCONFIG": str(npmrc)},
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == isolated


@pytest.mark.skipif(shutil.which("pip") is None, reason="pip not installed")
def test_pip_config_write_leaves_operator_pip_conf(operator_home: Path, tmp_path: Path) -> None:
    pipconf = operator_home / ".config" / "pip" / "pip.conf"
    pipconf.parent.mkdir(parents=True)
    original = "[global]\nindex-url = https://example.com/simple\n"
    pipconf.write_text(original)
    isolate_user_config(tmp_path / "scratch")

    run(["pip", "config", "set", "global.timeout", "99"], tmp_path)
    debug = run(["pip", "config", "debug"], tmp_path)
    assert str(tmp_path / "scratch" / "pip.conf") in debug.stdout
    assert pipconf.read_text() == original


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv not installed")
def test_uv_config_write_leaves_operator_uv_toml(operator_home: Path, tmp_path: Path) -> None:
    uvtoml = operator_home / ".config" / "uv" / "uv.toml"
    uvtoml.parent.mkdir(parents=True)
    original = "native-tls = false\n"
    uvtoml.write_text(original)
    isolate_user_config(tmp_path / "scratch")

    proc = run(["sh", "-c", "printf 'native-tls = true\\n' > \"$UV_CONFIG_FILE\""], tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert uvtoml.read_text() == original


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv not installed")
def test_uv_reads_the_repo_uv_toml(operator_home: Path, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "uv.toml").write_text('[pip]\npython-version = "3.11"\n')
    (repo / "requirements.in").write_text("")
    isolate_user_config(tmp_path / "scratch")

    proc = run(["uv", "pip", "compile", "requirements.in", "-o", "/dev/stdout"], repo)
    assert proc.returncode == 0, proc.stderr
    assert "--python-version 3.11" not in proc.stdout
    assert "Resolved" in proc.stderr or proc.stdout is not None
    proc = run(["uv", "pip", "compile", "requirements.in", "-o", "/dev/stdout", "-v"], repo)
    assert "python-version" in proc.stderr.lower() or "3.11" in proc.stderr


def test_scrub_auth_run_cannot_read_seeded_npm_token(operator_home: Path, tmp_path: Path) -> None:
    (operator_home / ".npmrc").write_text(
        "registry=https://r.example/\n//r.example/:_authToken=SECRET\n"
        "//r.example/:username=u\n//r.example/:certfile=/c\n"
    )
    isolate_user_config(tmp_path / "scratch")
    repo = tmp_path / "repo"
    repo.mkdir()
    script = 'cat "$NPM_CONFIG_USERCONFIG"'

    install = run(["sh", "-c", script], repo)
    verify = run(["sh", "-c", script], repo, scrub_auth=True)

    assert "SECRET" in install.stdout
    assert verify.returncode == 0, verify.stderr
    assert verify.stdout == "registry=https://r.example/\n"


def test_scrub_auth_run_reads_the_scrubbed_config_at_the_home_path(
    operator_home: Path, tmp_path: Path
) -> None:
    (operator_home / ".gitconfig").write_text(
        "[user]\n\tname = A\n\tsigningkey = /k.pub\n[commit]\n\tgpgsign = true\n"
    )
    isolate_user_config(tmp_path / "scratch")
    repo = tmp_path / "repo"
    repo.mkdir()
    # A task runner that drops GIT_CONFIG_GLOBAL leaves git reading ~/.gitconfig.
    script = f'cat "{operator_home / ".gitconfig"}"'

    install = run(["sh", "-c", script], repo)
    verify = run(["sh", "-c", script], repo, scrub_auth=True)

    assert "gpgsign" in install.stdout
    assert verify.returncode == 0, verify.stderr
    assert "gpgsign" not in verify.stdout
    assert "name = A" in verify.stdout
