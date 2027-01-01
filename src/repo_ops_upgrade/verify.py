"""Post-apply verification gates per ecosystem.

Per-repo verify profiles
------------------------
The ``[verify]`` table in ``.repo-ops.toml`` (or the global config) supports
five knobs:

``verify.script`` (str)
    Overrides gate delegation with a specific package.json script name.  Empty
    string skips the script step.  Real-world use: Heroku repos that need
    ``yarn install --immutable && yarn build:production`` as their gate can
    declare ``script = "build:production"`` instead of relying on gate.

``verify.skip`` (bool)
    Skip the verify gate entirely for this repo. Returns ``None`` (same as
    a successful gate) after logging ``verify skipped (config)``.

``verify.timeout`` (int, seconds)
    Per-repo override for the verify timeout.

``verify.network`` (bool)
    Give the declared gates network access. Default false: the gates run with
    no network, after a fetch step (``go mod download``, ``cargo fetch``) that
    has it, so freshly updated dependency code cannot reach out. Set it for
    a repo whose tests genuinely need the network.

``verify.online_gates`` (list of str)
    Gate names that run in the online pass, beside ``vuln`` and a gate that is
    one plain ``docker build``, with every gate
    that needs one of them. For a repo whose gate (``jsr publish --dry-run``)
    asks a registry. A name gate does not list is ignored with a warning.
    Moot under ``network = true``, which runs everything online.

Precedence: workspace config > repo config > global config > default.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

from repo_ops_core.config import (
    ConfigError,
    load_global_config,
    load_repo_config,
)
from repo_ops_core.constants import GO_MODULE_MODE_ENV, TIMEOUT_VERIFY
from repo_ops_core.filesystem import cache_dir
from repo_ops_core.process import run
from repo_ops_core.walk import iter_scanned_dirs
from repo_ops_gates.record import ndjson_failures, push_gate_flags, trust_flags
from repo_ops_js.workspaces import pm_ignore_scripts_env, pm_run_prefix, with_ignore_scripts
from repo_ops_lockfiles.constants import NODE_MANAGERS
from repo_ops_models import OwnedEdit, Workspace
from repo_ops_py.requirements import parse_requirements_lines
from repo_ops_py_pip_tools.pip_tools import (
    _hold_constraints_file,
    _with_constraints,
    uv_compile_command,
)
from repo_ops_upgrade.constants import YARN_PEER_WARN

logger = logging.getLogger(__name__)


def _gate_failure_detail(proc: Any, failed: list[dict[str, Any]]) -> str:
    """Failure text for a failed ``gate --ndjson`` run.

    *failed* are this run's own failed NDJSON entries, so an older record or an
    allowed gate is never blamed. Each carries gate's bounded ``summary`` and its
    full ``log`` path. stdout is the NDJSON stream, so the text is stderr from the
    first ``gate: FAIL`` line (before it are progress lines naming steps that
    passed); a failure before any gate ran has only stderr.
    """
    lines = proc.stderr.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith("gate: FAIL")), None)
    detail = "\n".join(ln for ln in lines[start or 0 :] if not ln.startswith("gate: install:"))
    detail = detail.strip()
    for entry in failed:
        name = entry.get("name") or entry.get("display") or "gate"
        if isinstance(entry.get("log"), str) and entry["log"]:
            detail += f"\ngate: full log  {entry['log']}"
        if isinstance(entry.get("summary"), str) and entry["summary"].strip():
            detail += f"\n--- {name}: failure summary ---\n{entry['summary'].strip()}"
    return detail.strip() or "gate run failed"


def _timeout_failure(timeout: int, source: str) -> str:
    """Name where the verify timeout came from and how to raise it."""
    if source == "[verify] timeout in .repo-ops.toml":
        how = "increase [verify] timeout in .repo-ops.toml"
    elif source == ".gate.toml":
        how = "increase timeout in .gate.toml"
    else:
        # Verify passes --timeout 0 to gate, so a hang dies at this process
        # limit, not a per-gate timeout in .gate.toml.
        how = "set [verify] timeout in .repo-ops.toml"
    return f"timed out after {timeout}s ({source}; {how})"


def _verify_env(env: dict[str, str] | None, runtime_dir: str) -> dict[str, str]:
    """Env for a verify subprocess: no session bus or display, private runtime dir."""
    merged = dict(os.environ)
    # Whether gate installs is this verify's call (`installed`, a later pass), never an outer gate's.
    merged.pop("GATE_NO_INSTALL", None)
    if env is not None:
        merged.update(env)
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS"):
        merged.pop(key, None)
    merged["XDG_RUNTIME_DIR"] = runtime_dir
    return merged


_RUNTIME_STALE_S = 24 * 3600
_runtime_swept = False


def _sweep_stale_runtime_dirs(base: Path) -> None:
    """Once per process, rmdir the empty runtime dirs a killed run left more than a day ago."""
    global _runtime_swept
    if _runtime_swept:
        return
    _runtime_swept = True
    cutoff = time.time() - _RUNTIME_STALE_S
    for entry in base.iterdir():
        try:
            if entry.stat().st_mtime < cutoff:
                entry.rmdir()
        except OSError:
            continue


def _timed_run(
    cmd: list[str],
    cwd: Path,
    *,
    timeout: int,
    source: str,
    env: dict[str, str] | None = None,
    network: bool = True,
    scrub_auth: bool = False,
) -> subprocess.CompletedProcess[str]:
    # Not under /tmp: gate may give each step a private /tmp, where a host path would not exist.
    base = cache_dir() / "runtime"
    base.mkdir(parents=True, exist_ok=True)
    _sweep_stale_runtime_dirs(base)
    with tempfile.TemporaryDirectory(dir=base) as runtime_dir:
        try:
            return run(
                cmd,
                cwd,
                timeout=timeout,
                env=_verify_env(env, runtime_dir),
                network=network,
                scrub_auth=scrub_auth,
            )
        except subprocess.TimeoutExpired as exc:
            n = int(exc.timeout) if exc.timeout is not None else timeout
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr=_timeout_failure(n, source)
            )


_SCAN_GATE = "vuln"


def _is_scan_gate(name: str) -> bool:
    """``vuln``, or a nested project's ``<dir>-vuln``: both fetch an advisory database."""
    return name == _SCAN_GATE or name.endswith(f"-{_SCAN_GATE}")


# One plain ``docker build``: no shell operator, substitution or redirect that could run something else.
_IMAGE_BUILD = re.compile(r"docker\s+(buildx\s+)?build(\s[^;&|`$<>\n]*)?")


def _is_image_build_gate(gate: dict[str, Any]) -> bool:
    """A gate that is a single ``docker build``: the docker client fetches the registry token itself.

    The build already runs in the daemon, outside the sandbox and with the host's network, so the
    online pass adds nothing it could not reach.
    """
    argv = gate.get("argv")
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        return False
    command = argv[2] if len(argv) == 3 and argv[:2] == ["sh", "-c"] else " ".join(argv)
    return _IMAGE_BUILD.fullmatch(command.strip()) is not None


def _needing(names: list[str], needs: dict[str, list[str]], targets: set[str]) -> list[str]:
    """*targets* and every gate that needs one, directly or through another gate."""
    found = set(targets)
    grew = True
    while grew:
        grew = False
        for n in names:
            if n not in found and found.intersection(needs.get(n, ())):
                found.add(n)
                grew = True
    return [n for n in names if n in found]


_PREFETCH = {"go": ["go", "mod", "download"], "rust": ["cargo", "fetch", "--locked"]}
_DOTNET_PROJECTS = ("*.csproj", "*.fsproj", "*.vbproj")


def _nuget_restores(root: Path) -> list[list[str]]:
    """``dotnet restore`` commands: the root's solution, else each project under it."""
    sols = sorted([*root.glob("*.sln"), *root.glob("*.slnx")])
    targets = sols or sorted(
        d / f
        for d, files in iter_scanned_dirs(root)
        for f in files
        if any(fnmatch(f, pat) for pat in _DOTNET_PROJECTS)
    )
    return [["dotnet", "restore", str(t)] for t in targets]


# The offline restore cannot query advisories (NU1900 is an error under warnings-as-errors);
# the online prefetch restore keeps NuGetAudit on, so the audit stays a real online check.
# It also changes the restore's dgspec, so a project with floating versions
# (``5.4.*``) cannot use it: its real restore must query the feed, so its gates run online.
_NUGET_OFFLINE_ENV = {"NuGetAudit": "false"}
_FLOATING_VERSION = re.compile(r"""Version\s*=\s*["'][^"']*\*""")


def _has_floating_nuget_versions(root: Path) -> bool:
    for d, files in iter_scanned_dirs(root):
        for f in files:
            if fnmatch(f, "*.props") or any(fnmatch(f, pat) for pat in _DOTNET_PROJECTS):
                try:
                    if _FLOATING_VERSION.search((d / f).read_text(errors="replace")):
                        return True
                except OSError:
                    continue
    return False


def _prefetch_commands(ws: Workspace) -> list[list[str]]:
    if ws.manager == "nuget":
        return _nuget_restores(ws.path)
    fetch = _PREFETCH.get(ws.manager)
    return [fetch] if fetch else []


def _gate_verify(
    ws: Workspace, *, timeout: int, source: str = "default", installed: bool = False
) -> str | None:
    """Verify *ws* by running the gates the project itself declares.

    ``gate --json`` executes nothing and exits 0 even when it detects nothing,
    so it is both the availability probe and the gate set. Every detected gate
    runs, tests included: a partial gate reporting green is the failure mode
    verify exists to catch. A missing ``gate`` CLI, or a project it detects
    nothing in, is a verify failure, not a cue to guess a command.

    gate's frozen install runs once per verify: on the first pass, or never when
    the caller already ran it (*installed*); later passes set ``GATE_NO_INSTALL``.
    """
    if not shutil.which("gate"):
        return f"gate not on PATH; verify of {ws.path} needs the gate CLI"
    # JSON, not the --list text: a multi-line inline gate script prints lines
    # indented like gate names, and scraping them ran ``gate run git``.
    profile = _load_verify_profile(ws)
    net = profile.get("network") is True
    # A gate's ``requires`` can read these; without them its skip leaves the record partial.
    gate_env: dict[str, str] = profile.get("env") or {}
    if not net:
        # The gates below run offline: what they build and test with must already be local.
        for fetch in _prefetch_commands(ws):
            proc = _timed_run(
                fetch,
                ws.path,
                timeout=timeout,
                source=source,
                env=GO_MODULE_MODE_ENV if ws.manager == "go" else None,
            )
            if proc.returncode != 0:
                return (proc.stderr or proc.stdout).strip() or f"{' '.join(fetch)} failed"
    listing = _timed_run(
        ["gate", "--json", *push_gate_flags(ws.path)],
        ws.path,
        timeout=timeout,
        source=source,
        env=gate_env or None,
        network=net,
        scrub_auth=True,
    )
    if listing.returncode != 0 and "timed out after" in listing.stderr:
        return listing.stderr.strip()
    try:
        doc = json.loads(listing.stdout)
        # Opt-in e2e gates are listed but skipped by a default gate run; running
        # them by name here is what made verify outlast its timeout.
        gates = [g for g in doc.get("gates") or [] if not g.get("skipped")]
        names = [g["name"] for g in gates]
        needs = {g["name"]: list(g.get("needs") or []) for g in gates}
        builds = {g["name"] for g in gates if _is_image_build_gate(g)}
    except (ValueError, AttributeError, TypeError, KeyError):
        names, needs, builds = [], {}, set()
    if listing.returncode != 0 or not names:
        detail = (
            f": {listing.stderr.strip()}"
            if listing.returncode != 0 and listing.stderr.strip()
            else ""
        )
        return f"gate detects no gate for {ws.path}{detail}"
    # gate's own per-gate timeout would race this process's; 0 disables it and
    # leaves the caller's verify timeout the single authority.
    extra = profile.get("online_gates") or []
    unknown = [n for n in extra if n not in names]
    if unknown and not net:
        logger.warning("verify.online_gates names no gate in %s: %s", ws.path, ", ".join(unknown))
    online_set = {n for n in names if _is_scan_gate(n)} | builds | set(extra).intersection(names)
    bare = net or not online_set
    if bare:
        # A bare run, not ``run NAME...``, so the record gate writes is a full one.
        passes: list[tuple[list[str], bool]] = [([], net)]
    else:
        # Two passes: everything offline, then the gates that need a registry: the vulnerability
        # scan (its advisory database; gate's ``vuln``, as the listing carries no kind or role)
        # a plain ``docker build`` and ``online_gates``. A gate that needs one makes gate run it too, so it joins the online pass.
        scan = _needing(names, needs, online_set)
        offline = [n for n in names if n not in scan]
        passes = [(n, online) for n, online in ((offline, False), (scan, True)) if n]
    floating = ws.manager == "nuget" and _has_floating_nuget_versions(ws.path)
    for index, (pass_names, online) in enumerate(passes):
        online = online or floating
        pass_env = {**gate_env}
        if ws.manager == "nuget" and not online:
            pass_env.update(_NUGET_OFFLINE_ENV)
        if installed or index > 0:
            pass_env = {**pass_env, "GATE_NO_INSTALL": "1"}
        proc = _timed_run(
            [
                "gate",
                "--ndjson",
                "--timeout",
                "0",
                "--force",
                *push_gate_flags(ws.path),
                *(["run", *pass_names] if pass_names else []),
            ],
            ws.path,
            timeout=timeout,
            source=source,
            env=pass_env or None,
            network=online,
            scrub_auth=True,
        )
        if proc.returncode != 0:
            if "timed out after" in proc.stderr:
                return proc.stderr.strip()
            return _gate_failure_detail(proc, ndjson_failures(proc.stdout))
    # Every pass exiting 0 is not the whole gate: a role skipped for a missing tool
    # leaves the merged record partial, so the verdict is gate's, read from the record.
    record = _timed_run(
        ["gate", *trust_flags(ws.path), "--json", "record"],
        ws.path,
        timeout=timeout,
        source=source,
        env=gate_env or None,
        network=net,
        scrub_auth=True,
    )
    try:
        view = json.loads(record.stdout)
        fresh, reason = view.get("fresh") is True, view.get("reason")
    except (ValueError, AttributeError):
        return f"gate gave no readable record for {ws.path}"
    if fresh:
        return None
    if reason == "partial":
        return (
            f"gate recorded a partial run for {ws.path}: not every gate ran "
            "(`gate record` names the skipped ones; [verify.env] can satisfy a `requires`)"
        ) + (f": {view['holes']}" if isinstance(view.get("holes"), list) else "")
    return f"gate recorded no fresh passing run for {ws.path}: {reason}"


def _load_verify_profile(ws: Workspace) -> dict[str, Any]:
    """Return the merged ``[verify]`` sub-table for *ws*.

    Layers, lowest first: global config, the repo root's config, then the
    workspace directory's own config when it sits below the repo root. The last
    layer lets one workspace opt out (a self-test fixture that is broken on
    purpose) without skipping verify for its siblings.
    Keys: ``script`` (str), ``skip`` (bool), ``timeout`` (int seconds), ``network`` (bool),
    ``online_gates`` (list of str), ``env`` (table of str, set on the gate runs).
    """
    layers = [
        (Path("global config"), load_global_config()),
        (ws.git_repo / ".repo-ops.toml", load_repo_config(ws.git_repo)),
    ]
    if ws.path != ws.git_repo:
        layers.append((ws.path / ".repo-ops.toml", load_repo_config(ws.path)))
    profile: dict[str, Any] = {}
    for where, cfg in layers:
        table = cfg.get("verify", {})
        if not isinstance(table, dict):
            raise ConfigError(where, "verify must be a table ([verify])")
        for key, kind in (("script", str), ("skip", bool), ("timeout", int), ("network", bool)):
            value = table.get(key)
            if value is not None and (
                not isinstance(value, kind) or (kind is int and isinstance(value, bool))
            ):
                raise ConfigError(where, f"verify.{key} must be {kind.__name__}, got {value!r}")
        gates = table.get("online_gates")
        if gates is not None and not (
            isinstance(gates, list) and all(isinstance(g, str) for g in gates)
        ):
            raise ConfigError(where, f"verify.online_gates must be a list of str, got {gates!r}")
        env = table.get("env")
        if env is not None and not (
            isinstance(env, dict) and all(isinstance(x, str) for x in env.values())
        ):
            raise ConfigError(where, f"verify.env must be a table of str, got {env!r}")
        profile.update(table)
    return profile


def _resolve_verify_timeout_with_profile(profile: dict[str, Any]) -> tuple[int, str]:
    """Resolve the verify timeout and a label for where that value came from."""
    cfg_timeout = profile.get("timeout")
    if isinstance(cfg_timeout, int) and cfg_timeout > 0:
        return cfg_timeout, "[verify] timeout in .repo-ops.toml"
    return TIMEOUT_VERIFY, "default"


def verify_node(ws: Workspace) -> str | None:
    """Run immutable install then the configured verify script for a Node workspace.

    Script resolution order (first match wins):

    1. ``verify.script`` in per-repo / global config (empty → skip script step)
    2. The gates the project declares, run through the ``gate`` CLI

    Step 2 fails verify when ``gate`` is absent or detects nothing; no script is guessed.
    """
    profile = _load_verify_profile(ws)
    mgr = ws.manager
    timeout, source = _resolve_verify_timeout_with_profile(profile)

    lock_cmds = {
        "yarn": ["yarn", "install", "--immutable"],
        "npm": ["npm", "ci"],
        "bun": ["bun", "install", "--frozen-lockfile"],
        "pnpm": ["pnpm", "install", "--frozen-lockfile"],
    }
    lock = lock_cmds.get(mgr)
    if lock:
        lock = with_ignore_scripts(lock)
        proc = _timed_run(
            lock,
            ws.path,
            timeout=timeout,
            source=source,
            env=pm_ignore_scripts_env(lock) or None,
        )
        combined = proc.stdout + proc.stderr
        if proc.returncode != 0 or (mgr == "yarn" and YARN_PEER_WARN.search(combined)):
            return combined.strip() or f"{mgr} immutable install failed"

    cfg_script = profile.get("script")
    if cfg_script is None:
        # The immutable install above is the install; gate need not repeat it.
        return _gate_verify(ws, timeout=timeout, source=source, installed=bool(lock))
    script_name = str(cfg_script).strip()
    # Explicit empty string in config → skip script step.
    if not script_name:
        return None

    cmd = [*pm_run_prefix(mgr), script_name]
    network = profile.get("network") is True
    proc = _timed_run(
        ["gate", "--ndjson", "--timeout", "0", "--", *cmd],
        ws.path,
        timeout=timeout,
        source=source,
        network=network,
        scrub_auth=True,
    )
    if proc.returncode != 0:
        offline = (
            ""
            if network
            else " (ran offline; set network = true under [verify] if it needs the network)"
        )
        detail = _gate_failure_detail(proc, ndjson_failures(proc.stdout))
        return f"{' '.join(cmd)} exited {proc.returncode}{offline}\n{detail}".strip()
    return None


_PRECHECKS = {
    "uv": ["uv", "sync", "--locked"],
}


def _precheck_argv(ws: Workspace) -> list[str] | None:
    return _PRECHECKS.get(ws.manager)


def verify_workspace(
    ws: Workspace,
    *,
    owned_edits: dict[str, OwnedEdit] | None = None,
) -> str | None:
    """Run the appropriate verify gate for *ws*.

    Respects per-repo ``[verify]`` config keys:
    - ``skip = true`` → returns ``None`` immediately (gate treated as passed)
      after logging ``verify skipped (config)``.
    - ``timeout`` → used as the verify timeout.
    - ``script`` → forwarded to the Node path via :func:`verify_node`.

    Returns ``None`` on success (or intentional skip); a non-empty string is
    the verify failure detail.

    *owned_edits* is the apply's own diff. Container verify digest-checks
    only image refs on rewritten Dockerfile/compose lines in that diff.
    """
    profile = _load_verify_profile(ws)

    if profile.get("skip"):
        logger.info("verify skipped (config) for %s", ws.path)
        return None

    mgr = ws.manager
    timeout, source = _resolve_verify_timeout_with_profile(profile)
    if mgr in NODE_MANAGERS:
        return verify_node(ws)
    if mgr == "go":
        proc = _timed_run(
            ["go", "mod", "verify"],
            ws.path,
            timeout=timeout,
            source=source,
            env=GO_MODULE_MODE_ENV,
        )
        if proc.returncode != 0:
            return proc.stderr.strip() or "go mod verify failed"
        return _gate_verify(ws, timeout=timeout, source=source)
    if mgr in ("rust", "nuget"):
        return _gate_verify(ws, timeout=timeout, source=source)
    precheck = _precheck_argv(ws)
    if precheck is not None:
        if not shutil.which(precheck[0]):
            return f"{precheck[0]} not on PATH"
        # gate does not check that a lockfile is frozen-installable, so this
        # runs whether or not the declared gates take over below.
        proc = _timed_run(precheck, ws.path, timeout=timeout, source=source)
        if proc.returncode != 0:
            return (proc.stderr or proc.stdout).strip() or f"{' '.join(precheck)} failed"
        # The locked sync above is the install; gate need not repeat it.
        return _gate_verify(ws, timeout=timeout, source=source, installed=True)
    if mgr == "pip-tools":
        return _verify_pip_tools(ws, timeout=timeout, source=source)
    if mgr == "container":
        from repo_ops_container.container import verify_container

        return verify_container(owned_edits or {}, ws.git_repo)
    return None


def _verify_pip_tools(ws: Workspace, *, timeout: int, source: str = "default") -> str | None:
    """Verify pip-tools workspace by recompiling requirements.in and checking for drift."""
    req_in = ws.path / "requirements.in"
    req_txt = ws.path / "requirements.txt"
    if not req_in.exists():
        return None
    with _hold_constraints_file(ws, req_in) as constraints_path:
        if shutil.which("uv"):
            proc = _timed_run(
                _with_constraints(
                    [*uv_compile_command(req_txt, req_in, "-", upgrade=False), "--quiet"],
                    constraints_path,
                ),
                ws.path,
                timeout=timeout,
                source=source,
            )
            if proc.returncode != 0:
                return proc.stderr.strip() or "uv pip compile failed"
            compiled = proc.stdout
        elif shutil.which("pip-compile"):
            proc = _timed_run(
                _with_constraints(
                    ["pip-compile", "--quiet", "-o", "-", str(req_in)],
                    constraints_path,
                ),
                ws.path,
                timeout=timeout,
                source=source,
            )
            if proc.returncode != 0:
                return proc.stderr.strip() or "pip-compile failed"
            compiled = proc.stdout
        else:
            return "uv not on PATH"
    if not req_txt.exists():
        return "requirements.txt missing after apply"
    current = parse_requirements_lines(req_txt.read_text(encoding="utf-8", errors="replace"))
    proposed = parse_requirements_lines(compiled)
    drift = {pkg for pkg in set(current) | set(proposed) if current.get(pkg) != proposed.get(pkg)}
    if proposed and drift:
        return f"requirements.txt is out of sync: {', '.join(sorted(drift))}"
    # In sync is not verified: the project's own declared gates still run.
    return _gate_verify(ws, timeout=timeout, source=source)
