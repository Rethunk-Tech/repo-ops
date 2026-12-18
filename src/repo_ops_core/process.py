"""Subprocess helpers shared by repo-ops commands."""

from __future__ import annotations

import atexit
import functools
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path

from repo_ops_core.filesystem import xdg_base
from repo_ops_core.git import git_repo_for

VERBOSE = False


def once_cached[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """``functools.cache`` that holds a lock while the first call runs.

    Plain ``functools.cache`` lets every pool worker that arrives before the first
    call returns repeat it; for a spawn or a download that is the cost being cached.
    """
    cached = functools.cache(fn)
    lock = threading.RLock()

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        with lock:
            return cached(*args, **kwargs)

    wrapper.cache_clear = cached.cache_clear  # type: ignore[attr-defined]
    return wrapper


LOG_LEVEL_NAMES = frozenset({"debug", "info", "warning", "error"})


def set_verbose(enabled: bool) -> None:
    global VERBOSE
    VERBOSE = enabled


def configure_logging(level: str | None) -> None:
    """Configure the stdlib root logger for the given *level* string.

    Accepted values: ``'debug'``, ``'info'``, ``'warning'``, ``'error'``
    (case-insensitive).  Passing ``None`` is a no-op so callers can
    unconditionally forward ``args.log_level`` even when the argument
    was not parsed.

    Uses ``logging.basicConfig(force=True)`` (Python ≥ 3.8) so the call
    is idempotent and safe to invoke after any third-party logging setup.
    When *level* is ``'debug'``, also sets the process-level VERBOSE flag
    so subprocess commands are echoed to stderr (same as ``--verbose``).
    """
    if level is None:
        return
    normalized = level.lower()
    if normalized not in LOG_LEVEL_NAMES:
        return
    numeric = getattr(logging, normalized.upper(), None)
    if not isinstance(numeric, int):
        return
    logging.basicConfig(
        level=numeric,
        format="%(levelname)s %(name)s %(message)s",
        force=True,
    )
    if normalized == "debug":
        set_verbose(True)


# Config-write targets redirected for repo commands; package caches stay shared.
_ISOLATED_ENV: dict[str, str] = {}
# The same env with credential-free copies, for runs that execute freshly updated dependency code.
_SCRUBBED_ENV: dict[str, str] = {}
# The full copies, hidden from those runs: the scratch dir sits under $HOME, so the overlay shows it.
_AUTH_COPIES: list[str] = []
# (operator file, scrubbed copy): bound over the operator's own path too, since a task runner
# such as turbo drops GIT_CONFIG_GLOBAL and friends and tools then read the home default.
_SCRUBBED_OVER: list[tuple[str, str]] = []

_NPMRC_AUTH = re.compile(r"(^|:)(_authToken|_auth|_password|username|certfile|keyfile)$", re.I)
_URL_CREDENTIAL = re.compile(r"://(?!git@)[^/\s@]+@")
_GOAUTH = re.compile(r"^\s*GOAUTH\s*=")
# Signing keys live under the masked ~/.ssh, so a commit the run makes would fail to sign.
_GIT_SIGNING = re.compile(r"^\s*(signingkey|gpgsign)\s*=", re.I)
# An https->ssh rewrite sends every fetch through the masked ~/.ssh, which has no known_hosts.
_GIT_EXTRAHEADER = re.compile(r"^\s*extraheader\s*=", re.I)
_GIT_SSH_REWRITE = re.compile(r'^\s*\[url\s+"(git@|ssh://)', re.I)


_NUGET_SECRET_BLOCK = re.compile(
    r"<(packageSourceCredentials|apikeys|tokenCredentials)\b.*?</\1\s*>", re.S | re.I
)


def _scrub_credentials(name: str, text: str) -> str:
    """*text* of the seeded config *name* without the lines that carry credentials."""
    if name == "NuGet.Config":
        # dotnet must still parse the file: its feeds stay, its credential blocks go.
        return _NUGET_SECRET_BLOCK.sub("", text)
    out: list[str] = []
    in_credential = False
    for line in text.splitlines(keepends=True):
        if name == "gitconfig" and line.lstrip().startswith("["):
            in_credential = (
                line.lstrip().lower().startswith("[credential")
                or _GIT_SSH_REWRITE.match(line) is not None
                or _URL_CREDENTIAL.search(line) is not None
            )
        if in_credential:
            continue
        if name == "gitconfig" and (_GIT_SIGNING.match(line) or _GIT_EXTRAHEADER.match(line)):
            continue
        if name == "npmrc":
            bad = (
                _NPMRC_AUTH.search(line.split("=", 1)[0].strip()) is not None and "=" in line
            ) or _URL_CREDENTIAL.search(line) is not None
        elif name == "go.env":
            bad = _GOAUTH.match(line) is not None
        else:
            bad = _URL_CREDENTIAL.search(line) is not None
        if not bad:
            out.append(line)
    return "".join(out)


def isolate_user_config(scratch: Path) -> None:
    """Point user-global tool config writes of repo commands at *scratch*.

    A repo's own build or verify command must not rewrite the operator's
    ``go env -w``, ``npm config``, ``pip config``, ``uv`` user config,
    ``git config --global`` or ``cargo install`` targets. Seeded copies keep
    the operator's settings in effect. ``git``
    invocations made by repo-ops itself are exempt in :func:`run`, because
    signing and credentials come from the real config.
    """
    # The seeded copies carry the operator's registry tokens and credential helpers.
    scratch.mkdir(parents=True, exist_ok=True)
    scratch.chmod(0o700)
    atexit.register(shutil.rmtree, scratch, ignore_errors=True)
    env = {"CARGO_INSTALL_ROOT": str(scratch / "cargo")}
    home = Path.home()
    xdg = xdg_base("XDG_CONFIG_HOME", ".config")
    sources = {
        "GIT_CONFIG_GLOBAL": (
            Path(os.environ.get("GIT_CONFIG_GLOBAL") or home / ".gitconfig"),
            "gitconfig",
        ),
        "NPM_CONFIG_USERCONFIG": (
            Path(os.environ.get("NPM_CONFIG_USERCONFIG") or home / ".npmrc"),
            "npmrc",
        ),
        "PIP_CONFIG_FILE": (
            Path(os.environ.get("PIP_CONFIG_FILE") or xdg / "pip" / "pip.conf"),
            "pip.conf",
        ),
        "UV_CONFIG_FILE": (
            Path(os.environ.get("UV_CONFIG_FILE") or xdg / "uv" / "uv.toml"),
            "uv.toml",
        ),
    }
    if shutil.which("go"):
        goenv = subprocess.run(
            ["go", "env", "GOENV"], capture_output=True, text=True, timeout=30, check=False
        ).stdout.strip()
        if goenv:
            sources["GOENV"] = (Path(goenv), "go.env")
    for var, (src, name) in sources.items():
        dest = scratch / name
        dest.unlink(missing_ok=True)
        dest.touch(mode=0o600)
        if src.is_file():
            shutil.copyfile(src, dest)
        env[var] = str(dest)
    scrubbed = dict(env)
    verify_dir = scratch / "verify"
    verify_dir.mkdir(mode=0o700, exist_ok=True)
    for var, (_, name) in sources.items():
        dest = verify_dir / name
        dest.unlink(missing_ok=True)
        dest.touch(mode=0o600)
        dest.write_text(
            _scrub_credentials(
                name,
                Path(env[var]).read_text(encoding="utf-8", errors="surrogateescape"),
            ),
            encoding="utf-8",
            errors="surrogateescape",
        )
        scrubbed[var] = str(dest)
    nuget = home / ".nuget" / "NuGet" / "NuGet.Config"
    if nuget.is_file():
        dest = verify_dir / "NuGet.Config"
        dest.touch(mode=0o600)
        dest.write_text(_scrub_credentials("NuGet.Config", nuget.read_text(encoding="utf-8-sig")))
        scrubbed_nuget = [(str(nuget), str(dest))]
    else:
        scrubbed_nuget = []
    _ISOLATED_ENV.clear()
    _ISOLATED_ENV.update(env)
    _SCRUBBED_ENV.clear()
    _SCRUBBED_ENV.update(scrubbed)
    _AUTH_COPIES[:] = [env[var] for var in sources]
    _SCRUBBED_OVER[:] = [
        *((str(src), scrubbed[var]) for var, (src, _) in sources.items()),
        *scrubbed_nuget,
    ]


_ENV_CACHE_VARS = (
    "BUN_INSTALL_CACHE_DIR",
    "CARGO_HOME",
    "DOTNET_CLI_HOME",
    "GOCACHE",
    "GOLANGCI_LINT_CACHE",
    "GOMODCACHE",
    "GOPATH",
    "PLAYWRIGHT_BROWSERS_PATH",
    "PNPM_CONFIG_STORE_DIR",
    "RUSTUP_HOME",
    "UV_CACHE_DIR",
    "npm_config_cache",
)


@once_cached
def _gate_isolate_env() -> dict[str, str]:
    """The toolchain caches gate's --isolate keeps visible (`gate isolate-env`); without gate, the cache env vars already set."""
    data: object = {}
    if shutil.which("gate"):
        try:
            proc = subprocess.run(
                ["gate", "isolate-env"], capture_output=True, text=True, timeout=30, check=False
            )
            data = json.loads(proc.stdout) if proc.returncode == 0 else {}
        except (OSError, subprocess.SubprocessError, ValueError):
            data = {}
    caches = (
        {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}
        if isinstance(data, dict)
        else {}
    )
    if caches:
        return caches
    print(
        "repo-ops: `gate isolate-env` gave no caches (gate missing or too old); using cache env vars",
        file=sys.stderr,
    )
    home = Path(os.environ.get("HOME") or Path.home())
    fallback = {v: os.environ[v] for v in _ENV_CACHE_VARS if os.environ.get(v)}
    fallback.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(home / ".cache" / "ms-playwright"))
    fallback.setdefault("UV_CACHE_DIR", str(xdg_base("XDG_CACHE_HOME", ".cache") / "uv"))
    return fallback


@functools.cache
def _pnpm_store(cwd: Path | None) -> Path | None:
    """The store `pnpm store path` names on the host for a pnpm repo at *cwd*, else None.

    pnpm keeps the store at the root of the project's filesystem when that is not $HOME's. Inside
    the sandbox the checkout is its own mount, so pnpm would pick `node_modules/.pnpm-store` instead.
    """
    if cwd is None or not (cwd / "pnpm-lock.yaml").exists() or not shutil.which("pnpm"):
        return None
    try:
        proc = subprocess.run(
            ["pnpm", "store", "path"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            cwd=cwd,
        )
    except OSError:
        return None
    store = Path(proc.stdout.strip() or "/") if proc.returncode == 0 else None
    return store if store is not None and store.is_absolute() and store.parent != store else None


def _tool_cache_dirs(cwd: Path | None = None) -> list[str]:
    """Host paths that builds need to write: gate's isolate caches (sumdb, cargo and dotnet narrowed), uv tools, ccache, gate's own dirs and, for a pnpm repo at *cwd*, its store."""
    found: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        path = raw.strip()
        if not path or path == "undefined" or path in seen:
            return
        p = Path(path)
        try:
            p.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
        resolved = str(p.resolve())
        if resolved in seen:
            return
        seen.add(resolved)
        found.append(resolved)

    gate_caches = _gate_isolate_env()
    for var, value in gate_caches.items():
        if var == "GOPATH":
            # The checksum DB cache that `go get` and `go mod tidy` write; the rest of GOPATH stays read-only.
            add(str(Path(value.split(os.pathsep)[0]) / "pkg" / "sumdb"))
        elif var == "CARGO_HOME":
            # Registry, git checkouts and cargo-deny's advisory DBs only: ~/.cargo/bin stays read-only.
            for sub in ("registry", "git", "advisory-dbs"):
                add(str(Path(value) / sub))
        elif var == "DOTNET_CLI_HOME":
            # gate's value is a HOME; the CLI keeps its global tools in .dotnet beneath it.
            add(str(Path(value) / ".dotnet"))
        else:
            add(value)
    if shutil.which("gate"):
        # gate's child TMPDIR and logs default to /var/tmp; results and locks live in its XDG dirs.
        home = Path(os.environ.get("HOME") or Path.home())
        add(os.environ.get("GATE_TMPDIR") or "/var/tmp")
        if os.environ.get("TMPDIR"):
            add(str(Path(os.environ["TMPDIR"]) / "gate"))
        # gate's resolved state dir: a custom GATE_STATE_DIR is the dir itself, the default an XDG base.
        xdg_state = xdg_base("XDG_STATE_HOME", ".local/state")
        reported = _gate_limits(cwd or Path.cwd()).get("state_dir")
        if isinstance(reported, str) and os.path.isabs(reported) and Path(reported) != xdg_state:
            add(reported)
        add(str(xdg_state / "gate"))
        add(str(xdg_base("XDG_CACHE_HOME", ".cache") / "gate"))
    if shutil.which("uv"):
        # uvx stages its temp files in the tool dir.
        add(os.environ.get("UV_TOOL_DIR") or _uv_tool_dir())
    store = _pnpm_store(cwd)
    if store is not None:
        # node_modules records the store; bind the `.pnpm-store` parent so version subdirs work.
        add(str(store.parent if store.parent.name == ".pnpm-store" else store))
    home = Path(os.environ.get("HOME") or Path.home())
    # The $HOME overlay is throwaway: an online restore must leave its packages for the offline build.
    add(os.environ.get("NUGET_PACKAGES") or str(home / ".nuget" / "packages"))
    # The cgo compiler cache is not one of gate's isolate caches.
    add(os.environ.get("CCACHE_DIR") or str(home / ".cache" / "ccache"))
    return found


def _sweep_stale_runtime_dirs(root: Path) -> None:
    """Remove ``repo-ops-<pid>`` dirs left by runs that no longer exist."""
    for d in root.glob("repo-ops-*"):
        pid = d.name.removeprefix("repo-ops-")
        if pid.isdigit() and not Path("/proc", pid).exists():
            shutil.rmtree(d, ignore_errors=True)


def _runtime_dir_mount() -> list[str]:
    """Bind a per-run subdir over ``$XDG_RUNTIME_DIR`` so `go test -race` sockets work without exposing the real one."""
    raw = os.environ.get("XDG_RUNTIME_DIR")
    if not raw or not Path(raw).is_dir():
        return []
    sub = Path(raw) / f"repo-ops-{os.getpid()}"
    if not sub.is_dir():
        _sweep_stale_runtime_dirs(Path(raw))
        try:
            sub.mkdir(mode=0o700, exist_ok=True)
        except OSError:
            return []
        atexit.register(shutil.rmtree, sub, ignore_errors=True)
    # The user manager's socket stays out: through it, code inside could `systemd-run --user` out of the sandbox.
    return ["--bind", str(sub), raw]


def _host_tmp_reads(cwd: str, path_env: str) -> list[str]:
    """Host ``/tmp`` paths the command still reads under the tmpfs: PATH tools, and the tree above *cwd*."""
    tmp = Path("/tmp")  # noqa: S108
    reads = [
        p for p in path_env.split(os.pathsep) if p and tmp in Path(p).parents and Path(p).is_dir()
    ]
    # The interpreter and this package (a checkout under /tmp, e.g. a land worktree) must survive for nested runs.
    for path in (Path(cwd), Path(sys.prefix), Path(__file__).resolve()):
        if tmp in path.parents:
            reads.append(str(tmp / path.relative_to(tmp).parts[0]))
    return list(dict.fromkeys(reads))


def _checkout_root(cwd: Path) -> Path:
    """The checkout holding *cwd*: an install in a workspace member writes the root lockfile."""
    return git_repo_for(cwd) or cwd


def _unescape_mount(raw: str) -> str:
    return (
        raw.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def _on_overlay(path: str) -> bool:
    """True when *path* already sits on overlayfs (nested ``--tmp-overlay`` then fails)."""
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    best = -1
    found = False
    try:
        lines = Path("/proc/self/mounts").read_text().splitlines()
    except OSError:
        return False
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        mountpoint = Path(_unescape_mount(parts[1]))
        if resolved != mountpoint and mountpoint not in resolved.parents:
            continue
        n = len(mountpoint.parts)
        if n > best:
            best = n
            found = parts[2] == "overlay"
    return found


def _throwaway_mount(path: str) -> list[str]:
    if _on_overlay(path):
        return ["--bind", path, path]
    return ["--overlay-src", path, "--tmp-overlay", path]


def _sandboxed_argv(
    cmd: list[str],
    cwd: Path,
    path_env: str = "",
    *,
    network: bool = True,
    scrub_auth: bool = False,
) -> list[str]:
    """Wrap *cmd* in bubblewrap: repo writable, ``/`` read-only, ``$HOME`` a throwaway overlay.

    Tool caches are writable binds. ``/tmp`` is a tmpfs. Network is shared unless *network* is false,
    which leaves only a loopback in a fresh namespace. *scrub_auth* hides the seeded
    credentials: the command sees only the credential-free config copies.
    """
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        msg = (
            "bwrap not found; install bubblewrap to run repo verify and builds "
            "(refusing to run unsandboxed)"
        )
        raise FileNotFoundError(msg)
    home = os.environ.get("HOME") or str(Path.home())
    cwd_s = str(_checkout_root(cwd.resolve()))
    caches = _tool_cache_dirs(Path(cwd_s))
    isolated = list(
        dict.fromkeys(
            str(Path(p).parent)
            for p in (_SCRUBBED_ENV if scrub_auth else _ISOLATED_ENV).values()
            if Path(p).exists()
        )
    )
    argv = [
        bwrap,
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        # pasta (nested network namespaces) opens the tap device; a fresh /dev lacks it.
        "--dev-bind-try",
        "/dev/net/tun",
        "/dev/net/tun",
        # A microVM test (firecracker, cloud-hypervisor) opens KVM read-write.
        "--dev-bind-try",
        "/dev/kvm",
        "/dev/kvm",
        # A fresh procfs lets a test's own bwrap write its uid map; the host /proc is read-only.
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",  # noqa: S108
        # The user namespace shows root-owned includes as nobody's and ssh refuses them, even for
        # an ssh a test runs with its own -i/-o and no -F.
        "--tmpfs",
        "/etc/ssh/ssh_config.d",
        "--die-with-parent",
        # Everything the command forks dies with it, so no daemon outlives its systemd scope.
        "--unshare-pid",
        # The host bus socket is not bound: "disabled:" stops libdbus/GDBus autolaunching a private
        # dbus-daemon (and gnome-keyring) that nothing would reap.
        "--setenv",
        "DBUS_SESSION_BUS_ADDRESS",
        "disabled:",
    ]
    if not network:
        argv.append("--unshare-net")
    # tmpfs hides host /tmp; recreate dest parents so later binds succeed.
    tmp_reads = _host_tmp_reads(cwd_s, path_env)
    argv.extend(_tmp_parent_dirs([home, cwd_s, *tmp_reads, *caches, *isolated]))
    # Overlay, not a bind, for host /tmp reads: files show through, writes still land in the tmpfs.
    # A nested run (apply wrapping gate wrapping run) cannot overlay an overlay: bind instead.
    mounts = [(p, _throwaway_mount(p)) for p in tmp_reads]
    # Throwaway overlay: tests may write under $HOME; the writes vanish with the run.
    mounts.append((home, _throwaway_mount(home)))
    mounts += [(p, ["--bind", p, p]) for p in [*caches, cwd_s, *isolated]]
    runtime = _runtime_dir_mount()
    if runtime:
        mounts.append((runtime[2], runtime))
    # Parents first, so the more specific mount wins wherever one path holds another.
    for _, flags in sorted(mounts, key=lambda m: len(Path(m[0]).parts)):
        argv.extend(flags)
    # Last, so a mask wins over the home overlay and anything bound beneath it.
    if scrub_auth:
        argv.extend(_secret_masks(home, [p for p, _ in mounts]))
        for path in _AUTH_COPIES:
            if Path(path).is_file() and Path("/tmp") not in Path(path).parents:  # noqa: S108
                argv.extend(["--ro-bind", "/dev/null", path])
        for real, copy in _SCRUBBED_OVER:
            if Path(real).is_file() and Path(copy).is_file():
                argv.extend(["--ro-bind", copy, real])
    argv.append("--")
    argv.extend(cmd)
    return argv


GATE_MEMORY_DEFAULT = "24G"
_scope_warned = False


@functools.cache
def _gate_limits(root: Path) -> dict[str, object]:
    """``gate --json limits`` for *root* (cap, enclosing ceilings, scope, state dir), or {} when gate cannot say."""
    try:
        proc = subprocess.run(
            ["gate", "-C", str(root), "--json", "limits"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        doc = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


@once_cached
def _uv_tool_dir() -> str:
    """``uv tool dir`` (fixed for the process), or '' when uv cannot say."""
    try:
        proc = subprocess.run(
            ["uv", "tool", "dir"], capture_output=True, text=True, timeout=30, check=False
        )
    except OSError:
        return ""
    return proc.stdout if proc.returncode == 0 else ""


@once_cached
def _no_expand_flag() -> list[str]:
    """``--expand-environment=no`` where systemd-run has it (254+), so ``${VAR}`` in an argument stays literal."""
    try:
        out = subprocess.run(
            ["systemd-run", "--version"], capture_output=True, text=True, timeout=10, check=False
        ).stdout
        version = int(out.split()[1])
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        return []
    return ["--expand-environment=no"] if version >= 254 else []


def scope_prefix(cap: str, *, tasks: str = "", extra: list[str] | None = None) -> list[str]:
    """The ``systemd-run`` argv prefix that opens a user scope capped at *cap* (swap off)."""
    return [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        *_no_expand_flag(),
        *(extra or []),
        "-p",
        f"MemoryMax={cap}",
        "-p",
        "MemorySwapMax=0",
        *(["-p", f"TasksMax={tasks}"] if tasks.isdigit() else []),
        "--",
    ]


def _memory_scope(root: Path) -> list[str]:
    """``systemd-run`` prefix that starts the sandbox in its own capped scope, from outside it.

    Empty (uncapped, one warning) when the user manager is unreachable, as inside a nested sandbox;
    never a reason to bind the manager's socket in.
    """
    global _scope_warned
    limits = _gate_limits(root)
    # gate decides whether a scope opens: an enclosing cap that is already lower stays the one in force.
    if limits and limits.get("scope") != "create":
        return []
    cap = str(limits.get("memory_max", GATE_MEMORY_DEFAULT))
    if cap == "0":
        return []
    raw = os.environ.get("XDG_RUNTIME_DIR")
    if shutil.which("systemd-run") and raw and (Path(raw) / "systemd" / "private").is_socket():
        return scope_prefix(cap, tasks=str(limits.get("tasks_max") or ""))
    if not _scope_warned:
        _scope_warned = True
        print(
            "repo-ops: systemd-run --user unavailable; running sandboxed commands without a memory cap",
            file=sys.stderr,
        )
    return []


# Credential stores under $HOME, relative to it: directories are emptied, files read as /dev/null.
_SECRET_DIRS = (
    ".ssh",
    ".gnupg",
    ".config/gh",
    ".config/glab-cli",
    ".aws",
    ".azure",
    ".config/gcloud",
    ".kube",
    ".docker",
    ".local/share/keyrings",
    ".password-store",
    ".mozilla",
    ".config/google-chrome",
    ".config/chromium",
    ".config/BraveSoftware",
    ".var/app",
    ".config/bosun",
    ".config/claude",
    ".claude",
    ".cursor",
    ".cache/huggingface",
    ".config/vivaldi",
    ".config/microsoft-edge",
    ".config/stripe",
    ".config/doctl",
    ".supabase",
    ".expo",
    ".gemini",
    ".config/configstore",
    ".config/Cursor",
    ".config/nomad-hud",
    ".local/state/bosun",
)
_SECRET_FILES = (
    ".netrc",
    ".git-credentials",
    ".npmrc",
    ".pypirc",
    ".cargo/credentials.toml",
    ".cargo/credentials",
    ".config/git/credentials",
    ".yarnrc.yml",
    ".yarnrc",
    ".config/pnpm/auth.ini",
    ".config/repo-ops/*secret*",
    ".bash_history",
    ".gradle/gradle.properties",
)


def _secret_masks(home: str, bound: list[str]) -> list[str]:
    """Flags hiding the host's credential stores that exist, to mount after the home overlay.

    A store that holds or sits under a path the run binds (the checkout, a cache) is left alone.
    """
    base = Path(home)
    flags: list[str] = []
    for rel in _SECRET_DIRS:
        path = base / rel
        if path.is_dir():
            target = str(path.resolve())
            if not any(b == target or b.startswith(target + os.sep) for b in bound):
                flags += ["--tmpfs", target]
    for pattern in _SECRET_FILES:
        for path in sorted(base.glob(pattern)):
            if path.is_file():
                flags += ["--ro-bind", "/dev/null", str(path.resolve())]
    return flags


def _tmp_parent_dirs(paths: list[str]) -> list[str]:
    flags: list[str] = []
    seen: set[str] = set()
    tmp = Path("/tmp")  # noqa: S108
    for raw in paths:
        path = Path(raw)
        if tmp not in path.parents:
            continue
        for parent in reversed(path.parents):
            if parent in {tmp, Path("/")}:
                continue
            if tmp not in parent.parents:
                continue
            key = str(parent)
            if key in seen:
                continue
            seen.add(key)
            flags.extend(["--dir", key])
    return flags


_SECRET_ENV = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|CREDENTIAL|^(SSH_AUTH_SOCK|XAUTHORITY)$", re.I
)


def run(
    cmd: list[str],
    cwd: Path | str,
    timeout: float = 300,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
    network: bool = True,
    scrub_auth: bool = False,
) -> subprocess.CompletedProcess[str]:
    cwd_path = Path(cwd)
    if not cwd_path.is_dir():
        msg = f"cwd is not a directory: {cwd_path}"
        raise FileNotFoundError(msg)
    if VERBOSE:
        print(f"  $ {' '.join(cmd)}", file=sys.stderr, flush=True)
    merged = os.environ.copy()
    if env:
        merged.update(env)
    if scrub_auth:
        merged = {k: v for k, v in merged.items() if not _SECRET_ENV.search(k)}
    if cmd[:1] == ["git"]:
        merged["GIT_LITERAL_PATHSPECS"] = "1"
        argv = cmd
    else:
        # Isolation wins over a verify/apply env that names the operator's files.
        merged.update(_SCRUBBED_ENV if scrub_auth else _ISOLATED_ENV)
        if cmd[:1] == ["uv"]:
            # UV_CONFIG_FILE switches off discovery of the repo's own uv.toml
            # (index, torch-backend); uv never writes config, so nothing to isolate.
            merged.pop("UV_CONFIG_FILE", None)
        store = _pnpm_store(_checkout_root(cwd_path.resolve()))
        if store is not None and not merged.get("PNPM_CONFIG_STORE_DIR"):
            # pnpm appends its version dir (v11) to the configured store dir.
            root = store.parent if re.fullmatch(r"v\d+", store.name) else store
            merged["PNPM_CONFIG_STORE_DIR"] = str(root)
        if not network:
            # pnpm 12 re-checks a lockfile it has not verified against supply-chain policies by
            # fetching registry metadata; the online install that wrote the lockfile already did.
            merged.setdefault("PNPM_CONFIG_TRUST_LOCKFILE", "true")
        else:
            # An online run is the one that verifies; trust inherited from an offline parent must not skip that.
            merged.pop("PNPM_CONFIG_TRUST_LOCKFILE", None)
        sandboxed = _sandboxed_argv(
            cmd, cwd_path, merged.get("PATH", ""), network=network, scrub_auth=scrub_auth
        )
        scope = _memory_scope(_checkout_root(cwd_path.resolve()))
        real_runtime = os.environ.get("XDG_RUNTIME_DIR")
        if scope and real_runtime and merged.get("XDG_RUNTIME_DIR") != real_runtime:
            # systemd-run needs the real runtime dir to find the user manager; the command gets its own.
            sandboxed[1:1] = ["--setenv", "XDG_RUNTIME_DIR", merged.get("XDG_RUNTIME_DIR", "")]
            merged["XDG_RUNTIME_DIR"] = real_runtime
        argv = [*scope, *sandboxed]
    proc = subprocess.run(
        argv,
        cwd=str(cwd_path),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=merged,
        input=stdin,
    )
    return proc


def failure_text(
    proc: subprocess.CompletedProcess[str], label: str, *, tail_lines: int = 12
) -> str:
    """Failure message for a non-zero *proc*: stderr, else stdout, else *label*.

    Some tools (Corepack, bun) print errors on stdout; when the output tail has lines
    the message lacks, they are appended so the useful lines survive a one-line stderr.
    """
    msg = proc.stderr.strip() or proc.stdout.strip() or label
    combined = f"{proc.stderr or ''}\n{proc.stdout or ''}"
    lines = [ln for ln in combined.splitlines() if ln.strip()]
    tail = "\n".join(lines[-tail_lines:]).strip()
    if tail and tail not in msg:
        msg = f"{msg}\n{tail}"
    return msg
