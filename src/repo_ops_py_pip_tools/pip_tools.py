"""pip-tools upgrade check/apply."""

from __future__ import annotations

import re
import shlex
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path

from repo_ops_core.constants import TIMEOUT_APPLY, TIMEOUT_CHECK
from repo_ops_core.filesystem import (
    OutsideRepoError,
    guard_tool_writes,
    guarded_write,
    restore_file,
    snapshot_file,
    warn_skip,
)
from repo_ops_core.holds import resolve_package_hold, target_within_hold
from repo_ops_core.process import run
from repo_ops_core.version_utils import hold_ceiling_spec, version_parts
from repo_ops_models import Change, Workspace
from repo_ops_py.direct_requirements import requirement_satisfied
from repo_ops_py.pypi import pypi_latest as _pypi_latest
from repo_ops_py.requirements import normalize_requirement_name, parse_requirements_lines

# ---------------------------------------------------------------------------
# Package version-ceiling ("hold") rules
# ---------------------------------------------------------------------------
#
# pip-tools compiles requirements.txt from requirements.in (a source
# manifest, not an installed tree) — there's no per-package "install this
# exact version" primitive to clamp down after the fact. Instead, a hold is
# enforced by passing an ephemeral pip constraints file (``-c``) to the
# compile step with a ``name<=ceiling`` line for each held direct dependency,
# so the compiled output never proposes crossing the ceiling in the first
# place. The constraints file is temporary and never written into
# requirements.in itself — config/manifest files stay untouched.

_REQ_NAME_RE = re.compile(r"^([A-Za-z0-9_.-]+)")

# Constraints file handed to uv/pip-compile for held ceilings; stable name so
# uv's recorded `# via` lines do not churn requirements.txt every run.
_HOLDS_FILE = ".repo-ops-holds.txt"


def _requirements_in_names(req_in: Path) -> set[str]:
    """Direct dependency names from requirements.in (name only, spec ignored).

    ``parse_requirements_lines`` only matches exact ``==`` pins (the compiled
    requirements.txt format) and returns nothing useful for a loose-spec
    source file like requirements.in, so this is a dedicated name-only parser.
    """
    if not req_in.exists():
        return set()
    names: set[str] = set()
    for line in req_in.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        m = _REQ_NAME_RE.match(line)
        if m:
            names.add(m.group(1))
    return names


def _requirements_in_constraints(req_in: Path) -> dict[str, str]:
    if not req_in.exists():
        return {}
    constraints: dict[str, str] = {}
    for raw_line in req_in.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        match = _REQ_NAME_RE.match(line)
        if match is None:
            continue
        rest = line[match.end() :]
        if "#" in rest:
            rest = rest.split("#", 1)[0]
        rest = rest.strip()
        if rest.startswith("["):
            closing = rest.find("]")
            rest = rest[closing + 1 :].strip() if closing >= 0 else ""
        constraints[match.group(1)] = rest.split(";", 1)[0].strip()
    return constraints


def _pip_tools_requirement_satisfied(version: str, requirement: str) -> bool:
    return requirement_satisfied(version, requirement, default_operator="==")


def _pip_tools_latest_direct_changes(ws: Workspace) -> list[Change]:
    req_in = ws.path / "requirements.in"
    req_txt = ws.path / "requirements.txt"
    current = (
        parse_requirements_lines(req_txt.read_text(encoding="utf-8", errors="replace"))
        if req_txt.exists()
        else {}
    )
    changes: list[Change] = []
    for name, requirement in sorted(_requirements_in_constraints(req_in).items()):
        locked = current.get(normalize_requirement_name(name))
        latest = _pypi_latest(name)
        if (
            locked is None
            or latest is None
            or version_parts(latest) <= version_parts(locked)
            or _pip_tools_requirement_satisfied(latest, requirement)
        ):
            continue
        changes.append(Change(name, locked, latest))
    return changes


@contextmanager
def _hold_constraints_file(ws: Workspace, req_in: Path):
    """Yield a temp pip constraints-file Path for held direct deps, or None.

    requirements.in/.txt are never touched; the holds file is only removed when
    this call created it, since an existing entry may be an operator's in-repo
    symlink that the confined write follows.
    """
    lines: list[str] = []
    for name in sorted(_requirements_in_names(req_in)):
        rule = resolve_package_hold(ws, name)
        if rule is not None:
            lines.append(f"{name}{hold_ceiling_spec(rule.max_version)}")
    if not lines:
        yield None
        return
    # Stable name: uv records the constraints path in `# via` comments, and a
    # random mkstemp name rewrote requirements.txt on every apply.
    path = ws.path / _HOLDS_FILE
    created = not path.is_symlink() and not path.exists()
    original = path.read_bytes() if path.is_file() else None
    try:
        guarded_write(
            path, ("\n".join(lines) + "\n").encode("utf-8"), ws.git_repo, appender="pip-tools"
        )
    except OutsideRepoError as exc:
        # check_pip_tools runs this too and must stay read-only; without the
        # constraints file the compile is still valid, just unclamped.
        warn_skip("pip-tools", str(exc))
        yield None
        return
    try:
        yield path
    finally:
        if created:
            path.unlink(missing_ok=True)
        elif original is not None:
            guarded_write(path, original, ws.git_repo, appender="pip-tools")


_HEADER_MARK = "autogenerated by uv via the following command"
_DEFAULT_COMMAND = "uv pip compile requirements.in -o requirements.txt"


def recorded_uv_compile(req_txt: Path) -> tuple[list[str], str] | None:
    """The ``uv pip compile`` arguments recorded in *req_txt*'s header, plus the command text.

    Output options and ``--upgrade`` flags are dropped: callers pick those.
    ``None`` when the file has no uv header.
    """
    try:
        lines = req_txt.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for i, line in enumerate(lines[:10]):
        if _HEADER_MARK not in line or i + 1 >= len(lines):
            continue
        text = lines[i + 1].lstrip("# ").strip()
        try:
            tokens = shlex.split(text)
        except ValueError:
            return None
        if tokens[:3] != ["uv", "pip", "compile"]:
            return None
        args: list[str] = []
        rest = iter(tokens[3:])
        for tok in rest:
            if tok in ("-o", "--output-file"):
                next(rest, None)
            elif not (tok.startswith("--output-file=") or tok in ("--upgrade", "-U")):
                args.append(tok)
        return args, text
    return None


def uv_compile_command(req_txt: Path, req_in: Path, output: str, *, upgrade: bool) -> list[str]:
    """``uv pip compile`` command for *req_in*, repeating *req_txt*'s recorded flags when present.

    ``output`` ``-`` means stdout. uv treats that as stdout *and* as a file named
    ``-`` in the cwd, so it is spelled ``/dev/stdout``: a repo tracking a link by
    that name would otherwise be rewritten through it.
    """
    recorded = recorded_uv_compile(req_txt)
    args, text = recorded if recorded else ([str(req_in)], _DEFAULT_COMMAND)
    stdout = output == "-"
    cmd = ["uv", "pip", "compile", *args, "-o", "/dev/stdout" if stdout else output]
    if upgrade:
        cmd.append("--upgrade")
    if not stdout and "--custom-compile-command" not in args:
        cmd += ["--custom-compile-command", text]
    return cmd


def _with_constraints(cmd: list[str], constraints_path: Path | None) -> list[str]:
    if constraints_path is None:
        return cmd
    return [*cmd, "-c", str(constraints_path)]


_UNSOLVABLE_PIN_RE = re.compile(r"no version of ([A-Za-z0-9_.-]+)==")


def _stderr_tail(text: str, limit: int = 1500) -> str:
    text = text.strip()
    return text if len(text) <= limit else "..." + text[-limit:]


def _run_uv_compile(
    ws: Workspace,
    cmd: list[str],
    constraints_path: Path | None,
    *,
    timeout: int,
    current: dict[str, str],
):
    """Run a uv compile; on "No solution found" naming a pin, hold it at *current* and retry once.

    A pin like ``torch==2.15.0`` that the configured index lacks makes the whole
    resolve fail; holding just that package keeps the rest of the upgrade.
    """
    proc = run(_with_constraints(cmd, constraints_path), ws.path, timeout=timeout)
    if proc.returncode == 0 or "No solution found" not in proc.stderr:
        return proc
    match = _UNSOLVABLE_PIN_RE.search(proc.stderr)
    if match is None:
        return proc
    name = match.group(1)
    held = current.get(name.lower().replace("_", "-"))
    if held is None:
        return proc
    print(f"WARN uv could not resolve {name}; holding it at {held}", file=sys.stderr)
    path = ws.path / _HOLDS_FILE
    created = not path.exists() and not path.is_symlink()
    original = path.read_text(encoding="utf-8") if path.is_file() else ""
    try:
        guarded_write(
            path,
            f"{original}{name}=={held}\n".encode(),
            ws.git_repo,
            appender="pip-tools",
        )
        return run(_with_constraints(cmd, path), ws.path, timeout=timeout)
    except OutsideRepoError as exc:
        # check_pip_tools reaches here too and must stay read-only; the retry
        # is an improvement, not a requirement.
        warn_skip("pip-tools", str(exc))
        return proc
    finally:
        if created:
            path.unlink(missing_ok=True)
        else:
            guarded_write(path, original.encode("utf-8"), ws.git_repo, appender="pip-tools")


def check_pip_tools(
    ws: Workspace,
) -> list[Change] | tuple[list[Change], list[Change]]:
    req_in = ws.path / "requirements.in"
    if not req_in.exists():
        return []
    req_txt = ws.path / "requirements.txt"
    if not _pip_tools_writes_confined(ws, req_txt):
        # The check drives the same compile as apply; a workspace whose files
        # live outside the repo gets no proposal rather than an outside write.
        return []
    current: dict[str, str] = {}
    if req_txt.exists():
        current = parse_requirements_lines(req_txt.read_text(encoding="utf-8", errors="replace"))
    proposed: dict[str, str] = {}
    uv_failed = False
    uv_stderr = ""
    with _hold_constraints_file(ws, req_in) as constraints_path:
        if shutil.which("uv"):
            proc = _run_uv_compile(
                ws,
                [*uv_compile_command(req_txt, req_in, "-", upgrade=True), "--quiet"],
                constraints_path,
                timeout=TIMEOUT_CHECK,
                current=current,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                proposed = parse_requirements_lines(proc.stdout)
            elif proc.returncode != 0:
                uv_failed = True
                uv_stderr = proc.stderr
                print(
                    f"WARN uv pip compile failed: {proc.stderr.strip()}",
                    file=sys.stderr,
                )
        if not proposed and shutil.which("pip-compile"):
            proc = run(
                _with_constraints(
                    [
                        "pip-compile",
                        "--upgrade",
                        "--dry-run",
                        "--quiet",
                        "-o",
                        "-",
                        str(req_in),
                    ],
                    constraints_path,
                ),
                ws.path,
                timeout=TIMEOUT_CHECK,
            )
            if proc.returncode != 0:
                proc = run(
                    _with_constraints(
                        ["pip-compile", "--upgrade", "--quiet", "-o", "-", str(req_in)],
                        constraints_path,
                    ),
                    ws.path,
                    timeout=TIMEOUT_CHECK,
                )
            if proc.returncode == 0 and proc.stdout.strip():
                proposed = parse_requirements_lines(proc.stdout)
            elif proc.returncode != 0:
                raise RuntimeError(proc.stderr.strip() or "pip-compile failed")
    if not proposed:
        if uv_failed and not shutil.which("pip-compile"):
            raise RuntimeError(
                f"pip-compile not on PATH and uv pip compile failed: {_stderr_tail(uv_stderr)}"
            )
        return [], _pip_tools_latest_direct_changes(ws)
    changes: list[Change] = []
    for pkg in sorted(set(current) | set(proposed)):
        cur = current.get(pkg)
        prop = proposed.get(pkg)
        if cur != prop and prop:
            changes.append(Change(pkg, cur or "?", prop))
    return changes, _pip_tools_latest_direct_changes(ws)


def _compile_requirements(
    ws: Workspace,
    out: Path,
    req_in: Path,
    constraints_path: Path | None = None,
    upgrade_package: str | None = None,
) -> None:
    uv_stderr = ""
    if shutil.which("uv"):
        proc = _run_uv_compile(
            ws,
            [
                *uv_compile_command(out, req_in, str(out), upgrade=True),
                *(["--upgrade-package", upgrade_package] if upgrade_package is not None else []),
            ],
            constraints_path,
            timeout=TIMEOUT_APPLY,
            current=(
                parse_requirements_lines(out.read_text(encoding="utf-8", errors="replace"))
                if out.exists()
                else {}
            ),
        )
        if proc.returncode == 0:
            return
        uv_stderr = proc.stderr
        print(f"WARN uv pip compile failed: {proc.stderr.strip()}", file=sys.stderr)
    if not shutil.which("pip-compile"):
        raise RuntimeError(
            f"pip-compile not on PATH and uv pip compile failed: {_stderr_tail(uv_stderr)}"
        )
    proc = run(
        _with_constraints(
            [
                "pip-compile",
                "--upgrade",
                *(["--upgrade-package", upgrade_package] if upgrade_package is not None else []),
                "-o",
                str(out),
                str(req_in),
            ],
            constraints_path,
        ),
        ws.path,
        timeout=TIMEOUT_APPLY,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "pip-compile failed")


def _pip_tools_bumped_requirement(requirement: str, latest: str) -> str:
    stripped = requirement.strip()
    # An exclusive bound rewritten with the same operator excludes `latest`
    # (`<82` → `<84.0.0` cannot install `==84.0.0`). Include it.
    if stripped.startswith("<") and not stripped.startswith("<="):
        return f"<={latest}"
    if stripped.startswith(">") and not stripped.startswith(">="):
        return f">={latest}"
    for operator in ("^", "~=", "~", "==", ">=", "<=", "!=", ">", "<", "="):
        if stripped.startswith(operator):
            return f"{operator}{latest}"
    return f"=={latest}"


def _rewrite_requirements_in(req_in: Path, name: str, latest: str, root: Path) -> bool:
    original = req_in.read_text(encoding="utf-8", errors="replace")
    lines = original.splitlines(keepends=True)
    rewritten = False
    output: list[str] = []
    for line in lines:
        match = re.match(r"^(\s*)([A-Za-z0-9_.-]+)(.*)$", line.rstrip("\r\n"))
        if match is None or match.group(2) != name:
            output.append(line)
            continue
        suffix = match.group(3)
        newline = line[len(line.rstrip("\r\n")) :]
        comment = ""
        if "#" in suffix:
            suffix, comment = suffix.split("#", 1)
            comment = f"#{comment}"
        marker = ""
        if ";" in suffix:
            suffix, marker = suffix.split(";", 1)
            marker = f";{marker}"
        extras = ""
        constraint = suffix.strip()
        if constraint.startswith("["):
            closing = constraint.find("]")
            if closing >= 0:
                extras = constraint[: closing + 1]
                constraint = constraint[closing + 1 :].strip()
        bumped = _pip_tools_bumped_requirement(constraint, latest)
        output.append(f"{match.group(1)}{name}{extras}{bumped}{marker}{comment}{newline}")
        rewritten = True
    if rewritten:
        guarded_write(req_in, "".join(output).encode("utf-8"), root, appender="pip-tools")
    return rewritten


def _pip_tools_writes_confined(ws: Workspace, out: Path) -> bool:
    """uv/pip-compile read requirements.in and write *out*, which must both be ours."""
    return guard_tool_writes(ws.git_repo, "pip-tools", ws.path / "requirements.in", out)


def _apply_pip_tools_targeted_bumps(
    ws: Workspace,
    candidates: list[Change],
) -> list[Change]:
    req_in = ws.path / "requirements.in"
    req_txt = ws.path / "requirements.txt"
    out = req_txt if req_txt.exists() else req_in.with_suffix(".txt")
    if not _pip_tools_writes_confined(ws, out):
        # The compile writes through *out*, and restore_file cannot put back a
        # file outside the repo, so the attempt would corrupt it on failure.
        return list(candidates)
    remaining: list[Change] = []
    for candidate in candidates:
        if not target_within_hold(candidate.to, resolve_package_hold(ws, candidate.name)):
            remaining.append(candidate)
            continue
        in_snapshot = snapshot_file(req_in, ws.git_repo)
        txt_snapshot = snapshot_file(req_txt, ws.git_repo)
        if not _rewrite_requirements_in(req_in, candidate.name, candidate.to, ws.git_repo):
            remaining.append(candidate)
            continue
        try:
            with _hold_constraints_file(ws, req_in) as constraints_path:
                _compile_requirements(
                    ws,
                    out,
                    req_in,
                    constraints_path,
                    upgrade_package=f"{candidate.name}=={candidate.to}",
                )
        except RuntimeError:
            # The latest release may not exist on the workspace's pinned index
            # (e.g. torch on the ROCm index); keep the old pin, report it behind.
            restore_file(req_in, in_snapshot, ws.git_repo)
            restore_file(req_txt, txt_snapshot, ws.git_repo)
            remaining.append(candidate)
            continue
        landed = parse_requirements_lines(out.read_text(encoding="utf-8", errors="replace")).get(
            normalize_requirement_name(candidate.name)
        )
        if landed == candidate.to:
            continue
        restore_file(req_in, in_snapshot, ws.git_repo)
        restore_file(req_txt, txt_snapshot, ws.git_repo)
        remaining.append(candidate)
    return remaining


def apply_pip_tools(ws: Workspace) -> list[Change] | None:
    req_in = ws.path / "requirements.in"
    req_txt = ws.path / "requirements.txt"
    out = req_txt if req_txt.exists() else req_in.with_suffix(".txt")
    if not req_in.exists():
        raise RuntimeError("requirements.in not found")
    if not _pip_tools_writes_confined(ws, out):
        return None
    with _hold_constraints_file(ws, req_in) as constraints_path:
        _compile_requirements(ws, out, req_in, constraints_path)
    return _apply_pip_tools_targeted_bumps(
        ws,
        _pip_tools_latest_direct_changes(ws),
    )
