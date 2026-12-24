"""Go module upgrade check/apply."""

from __future__ import annotations

import contextvars
import functools
import http.client
import json
import logging
import re
import subprocess
import sys
import tempfile
import threading
import urllib.error
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from repo_ops_core.constants import (
    GO_MODULE_MODE_ENV,
    TIMEOUT_APPLY,
    TIMEOUT_CHECK,
    TIMEOUT_LIST_UPDATES,
)
from repo_ops_core.filesystem import guard_tool_writes, note_write
from repo_ops_core.holds import (
    HoldRule,
    enforce_holds,
    has_active_holds,
    resolve_package_hold,
    target_within_hold,
)
from repo_ops_core.http import get_json, open_url
from repo_ops_core.parallel import run_bounded_pool
from repo_ops_core.process import run
from repo_ops_core.version_utils import (
    hold_ceiling_spec,
    is_go_pseudo_version,
    is_prerelease,
    semver_precedence,
    semver_tuple,
    version_satisfies_ceiling,
)
from repo_ops_go import localtags
from repo_ops_go.vulndb import safe_go_target
from repo_ops_models import Change, Workspace

# argv chunking, not a cap: 41 of 85 fleet go.mod files have more than 40 requires
# (max 230, so at most 6 `go get` batches).
_GO_GET_BATCH = 40

logger = logging.getLogger(__name__)

# Regex for ``go X.Y`` or ``go X.Y.Z`` directive lines in go.mod / go.work.
_GO_DIRECTIVE_RE = re.compile(r"^go\s+(\d+\.\d+(?:\.\d+)?)[ \t]*(?://.*)?$", re.MULTILINE)

# Map: workspace path → go.work directory (go workspace file, not an OCI registry).
# Populated by discovery (register_go_work_dir); consulted by classify_go_error
# so that remediation hints can name the go.work file location.
_go_work_dirs: dict[Path, Path] = {}


# Set for one apply_go run that serves unpushed local tags from a temp file proxy.
_extra_env: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "go_env", default=None
)
_use_local_tags = False
_local_pins_taken: list[localtags.LocalPin] = []
_taken_lock = threading.Lock()


def set_local_tags(enabled: bool) -> None:
    global _use_local_tags
    _use_local_tags = enabled
    _local_pins_taken.clear()


def local_pins_taken() -> list[localtags.LocalPin]:
    return list(_local_pins_taken)


# go sizes its module-lookup queue by GOMAXPROCS, so the per-worker CPU share (often 4) would also
# cap network waits: a GOPRIVATE module costs an SSH login of about a second.
_LIST_LOOKUPS = "16"


def _go(args: list[str], cwd: Path, timeout: float) -> subprocess.CompletedProcess[str]:
    env = {**GO_MODULE_MODE_ENV, **(_extra_env.get() or {})}
    if "-u" in args:
        env["GOMAXPROCS"] = _LIST_LOOKUPS
    return run(["go", *args], cwd, timeout=timeout, env=env)


def register_go_work_dir(ws_path: Path, go_work_dir: Path) -> None:
    """Record that *ws_path* sits under the go.work file in *go_work_dir*.

    Called by upgrade discovery when a go.work file is found between the
    module directory and the git root.  Used by ``classify_go_error`` to
    include an actionable directory path in the remediation hint.
    """
    _go_work_dirs[ws_path.resolve()] = go_work_dir.resolve()


def go_work_dir_for(ws_path: Path) -> Path | None:
    """The go.work directory registered over *ws_path*, if discovery found one."""
    return _go_work_dirs.get(ws_path.resolve())


def classify_go_error(stderr: str, ws_path: Path | None = None) -> str:
    """Return an error string, prefixed with ``[env] `` for environment errors.

    Environment errors are failures caused by the local setup (go.work version
    mismatch, missing replace target, missing module cache, missing go.sum
    entry, toolchain mismatch) rather than by the upgrade operation itself.
    Callers downstream may key on the ``[env] `` prefix to separate env
    failures from upgrade failures in reports.

    Pattern catalogue
    -----------------
    go.work directive older than member requirement
        ``listed in go.work file requires go >=`` / ``reading go.work``
    Missing replace target (sibling clone absent)
        ``replace ... points outside`` or ``reading ../<x>/go.mod: ... no such file``
    Module not found in any registry
        ``cannot find module``
    Missing go.sum entry
        ``missing go.sum entry``
    Toolchain constraint not met
        ``go: toolchain``
    """
    text = stderr.strip()
    if not text:
        return text

    go_work_dir: Path | None = None
    if ws_path is not None:
        go_work_dir = _go_work_dirs.get(ws_path.resolve())

    go_work_label = str(go_work_dir) if go_work_dir else "the workspace root"

    # go.work go-directive older than a member module's requirement.
    if "listed in go.work file requires go >=" in text or (
        "reading go.work" in text and "requires go" in text
    ):
        return (
            f"[env] go.work go directive older than member requirement"
            f" — run `go work use` in {go_work_label}; {text}"
        )

    # replace directive points at a sibling that does not exist on disk.
    if "replace" in text and "points outside" in text:
        return (
            f"[env] replace directive points outside the module root"
            f" — clone the missing sibling or remove the replace directive; {text}"
        )
    if (
        "reading" in text
        and "go.mod" in text
        and ("no such file" in text or "does not exist" in text)
    ):
        return (
            f"[env] replace target go.mod missing"
            f" — clone the missing sibling or remove the replace directive; {text}"
        )

    # Module not available in any registry (private module, proxy unreachable, …).
    if "cannot find module" in text:
        return (
            f"[env] module not found — check GOPROXY / GONOSUMCHECK or"
            f" that the module path is correct; {text}"
        )

    # go.sum entry required but absent.
    if "missing go.sum entry" in text:
        return (
            f"[env] missing go.sum entry"
            f" — run `go mod tidy` or `go mod download` in {ws_path or 'the module dir'}; {text}"
        )

    # Toolchain version constraint not satisfied.
    if text.startswith("go: toolchain") or "\ngo: toolchain" in text:
        return (
            f"[env] toolchain constraint not met"
            f" — install a newer Go, or export GOTOOLCHAIN=auto; {text}"
        )

    return text


def _valid_go_get_target(target: str) -> bool:
    """Reject module@version strings that could be parsed as go get flags."""
    t = (target or "").strip()
    if not t or t.startswith("-"):
        return False
    path = t.split("@", 1)[0]
    return bool(path) and not path.startswith("-")


def _iter_go_list_modules(stdout: str) -> Iterator[dict]:
    """Yield module dicts from ``go list -m -u -json`` stdout.

    Go prints one JSON object per module. Objects may be compact (JSONL) or
    pretty-printed across multiple lines; decode with a streaming decoder.
    """
    decoder = json.JSONDecoder()
    idx = 0
    text = stdout
    length = len(text)
    while idx < length:
        while idx < length and text[idx].isspace():
            idx += 1
        if idx >= length:
            break
        obj, end = decoder.raw_decode(text, idx)
        yield obj
        idx = end


def _gomod_require_paths(ws: Workspace) -> set[str] | None:
    """Module paths recorded in the workspace go.mod (direct and indirect).

    ``go list -m -u all`` enumerates the full module graph, including modules
    no package of the build actually needs; upgrading those is undone by
    ``go mod tidy``, so reporting them produces ghost upgrades.
    Returns None when go.mod cannot be read (callers then skip filtering).
    """
    requires = _gomod_requires(ws)
    return None if requires is None else set(requires)


def _gomod_document(ws: Workspace, gomod: str | None = None) -> dict | None:
    proc = _go(
        ["mod", "edit", "-json", *([gomod] if gomod else [])], ws.path, timeout=TIMEOUT_CHECK
    )
    if proc.returncode != 0:
        return None
    try:
        doc = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    return doc if isinstance(doc, dict) else None


def _gomod_requirements(document: dict) -> dict[str, str]:
    requires = document.get("Require") or []
    return {
        r["Path"]: str(r.get("Version") or "")
        for r in requires
        if isinstance(r, dict) and isinstance(r.get("Path"), str)
    }


def _gomod_requires(ws: Workspace, gomod: str | None = None) -> dict[str, str] | None:
    """Map each ``require`` path of the workspace's go.mod (or *gomod*) to its recorded version (``""`` if absent)."""
    document = _gomod_document(ws, gomod)
    return None if document is None else _gomod_requirements(document)


def _raise_on_downgrade(before: dict[str, str] | None, after: dict[str, str] | None) -> None:
    """Fail when a require still in go.mod landed below its pre-apply version."""
    if not before or not after:
        return
    lowered = [
        f"{path} {old} -> {new}"
        for path, new in sorted(after.items())
        if (old := before.get(path)) and new and semver_precedence(new) < semver_precedence(old)
    ]
    if lowered:
        raise RuntimeError("go apply downgraded " + ", ".join(lowered))


# ---------------------------------------------------------------------------
# Package version-ceiling ("hold") rules
# ---------------------------------------------------------------------------
#
# Go's own resolver never crosses a major-version boundary on its own (major
# >=2 is encoded in the import path, e.g. ``.../v2``, and none of the three
# upgrade modes ever propose a differently-majored path) — so a hold here
# caps a same-major minor/patch version, not a major bump. Still useful (e.g.
# "stay on 1.5.x for now"), just lower-stakes than the JS ecosystems.


def _resolve_module_hold(ws: Workspace, module_path: str) -> HoldRule | None:
    return resolve_package_hold(ws, module_path)


def _go_ceiling_query(max_version: str) -> str:
    """Build a ``go get`` version-query for a hold ceiling (e.g. ``<=v6.999999.999999``).

    Components the ceiling omits are padded with a very large sentinel so
    they're effectively unconstrained, matching ``version_satisfies_ceiling``'s
    "ceiling is a prefix" semantics (ceiling ``"6"`` allows any 6.x.y, not just
    exactly ``v6.0.0``).

    A pseudo-version ceiling pins that exact version: Go's comparison queries
    consider only tagged versions, so ``<=v0.0.0-<ts>-<rev>`` matches nothing.
    """
    if is_go_pseudo_version(max_version):
        return "v" + max_version.strip().lstrip("vV")
    return "<=v" + hold_ceiling_spec(max_version).removeprefix("<=")


def _resolved_go_module_version(ws: Workspace, module_path: str) -> str | None:
    """Read the currently resolved version of *module_path* via ``go list -m -json``."""
    proc = _go(
        ["list", "-m", "-json", module_path],
        ws.path,
        timeout=TIMEOUT_CHECK,
    )
    if proc.returncode != 0:
        return None
    try:
        doc = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(doc, dict):
        return None
    version = doc.get("Version")
    return str(version) if version else None


def _filter_held_go_changes(ws: Workspace, changes: list[Change]) -> list[Change]:
    """Drop any Change whose module has an active hold rule its target violates."""
    kept: list[Change] = []
    for c in changes:
        rule = _resolve_module_hold(ws, c.name)
        if not target_within_hold(c.to, rule):
            continue
        kept.append(c)
    return kept


def _enforce_version_ceilings(ws: Workspace) -> None:
    """Post-apply clamp-down: correct any direct dependency resolved above its hold ceiling.

    Mirrors the JS ecosystems' ``enforce_holds`` safety net: reads each held
    direct dependency's resolved version via ``go list -m -json``, and if it
    violates the ceiling, runs a targeted ``go get <path>@<=ceiling>`` to
    correct it, followed by ``go mod tidy``. Raises if the correction still
    can't satisfy the ceiling — a hold that silently didn't hold is worse
    than a loud failure. Also catches a hold added *after* the module was
    already installed above the ceiling (``go list -u`` would report it as
    already resolved, so it never appears in ``check_go``'s reported
    changes).
    """
    candidates = _gomod_require_paths(ws)
    if candidates is None and has_active_holds(ws):
        raise RuntimeError("hold: could not read go.mod requirements to verify ceilings (go)")
    if not candidates:
        return
    corrected = enforce_holds(
        sorted(candidates),
        manager="go",
        resolve=lambda name: _resolve_module_hold(ws, name),
        current=lambda name, rule: _resolved_go_module_version(ws, name),
        landed=lambda name: _resolved_go_module_version(ws, name),
        clamp=lambda name, rule: _go(
            ["get", f"{name}@{_go_ceiling_query(rule.max_version)}"],
            ws.path,
            timeout=TIMEOUT_APPLY,
        ),
    )
    if corrected:
        proc = _go(["mod", "tidy"], ws.path, timeout=TIMEOUT_APPLY)
        if proc.returncode != 0:
            _raise_classified(proc.stderr, "go mod tidy failed", ws.path)


# ---------------------------------------------------------------------------
# go directive / toolchain parsing helpers
# ---------------------------------------------------------------------------


def _parse_go_directive(text: str) -> str | None:
    """Return the version string from the first ``go X.Y[.Z]`` directive line.

    Returns ``None`` when no matching line is found.
    """
    m = _GO_DIRECTIVE_RE.search(text)
    return m.group(1) if m else None


def _go_work_use_members(go_work_dir: Path) -> list[Path]:
    """Return module directories listed in the ``use (...)`` block of go.work.

    Handles both single-line ``use ./foo`` and multi-line ``use (...)`` forms.
    Returns paths resolved relative to *go_work_dir*.
    """
    go_work = go_work_dir / "go.work"
    try:
        text = go_work.read_text(encoding="utf-8")
    except OSError:
        return []
    members: list[Path] = []
    in_block = False
    for raw in text.splitlines():
        line = raw.split("//", 1)[0].strip()
        if in_block:
            if line == ")":
                in_block = False
            elif line:
                members.append((go_work_dir / line.strip('"`')).resolve())
        elif line.startswith("use"):
            rest = line[3:].strip()
            if rest == "(":
                in_block = True
            elif rest and line[3:4] in (" ", "\t"):
                members.append((go_work_dir / rest.strip('"`')).resolve())
    return members


def _plan_go_work_directive_changes(go_work_dir: Path) -> list[Change]:
    """Return a list of Changes needed to bring go.work's ``go`` directive up to date.

    Reads go.work's current ``go`` directive and each member module's go.mod
    ``go`` directive.  When any member requires a newer version than go.work
    currently declares, a single Change is emitted:

        Change("go.work go directive", current_work_ver, required_ver)

    where ``required_ver`` is the highest version found among members.
    Returns ``[]`` when go.work is already current, has no ``go`` directive,
    or when member paths cannot be read.
    """
    go_work = go_work_dir / "go.work"
    try:
        work_text = go_work.read_text(encoding="utf-8")
    except OSError:
        return []
    work_ver = _parse_go_directive(work_text)
    if work_ver is None:
        return []
    work_tuple = semver_tuple(work_ver)

    members = _go_work_use_members(go_work_dir)
    required_tuple = work_tuple
    required_ver = work_ver
    for member_dir in members:
        gomod = member_dir / "go.mod"
        try:
            mod_text = gomod.read_text(encoding="utf-8")
        except OSError:
            continue
        member_ver = _parse_go_directive(mod_text)
        if member_ver is None:
            continue
        member_tuple = semver_tuple(member_ver)
        if member_tuple > required_tuple:
            required_tuple = member_tuple
            required_ver = member_ver

    if required_tuple > work_tuple:
        return [Change("go.work go directive", work_ver, required_ver)]
    return []


def _raise_classified(stderr: str, fallback: str, ws_path: Path) -> None:
    """Raise RuntimeError with a classified (possibly ``[env] ``-prefixed) message."""
    msg = classify_go_error(stderr or fallback, ws_path)
    raise RuntimeError(msg)


def _released_go_versions(ws: Workspace, module_path: str) -> list[str]:
    return list(_released_go_versions_cached(ws.path, module_path))


@functools.cache
def _released_go_versions_cached(ws_path: Path, module_path: str) -> tuple[str, ...]:
    """One ``go list -m -versions`` per module: the hold clamp and the vuln screen both ask."""
    proc = _go(["list", "-m", "-versions", "-json", module_path], ws_path, timeout=TIMEOUT_CHECK)
    if proc.returncode != 0:
        return ()
    try:
        doc = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return ()
    versions = doc.get("Versions") if isinstance(doc, dict) else None
    return tuple(v for v in versions or [] if isinstance(v, str))


def _held_target(ws: Workspace, path: str, current: str, proposed: str) -> str | None:
    """*proposed*, or under a hold the newest release within its ceiling that beats *current*."""
    rule = _resolve_module_hold(ws, path)
    if rule is None or target_within_hold(proposed, rule):
        return proposed
    within = [
        v
        for v in _released_go_versions(ws, path)
        if not is_prerelease(v) and version_satisfies_ceiling(v, rule.max_version)
    ]
    best = max(within, key=semver_precedence, default=None)
    if best is None or semver_precedence(best) <= semver_precedence(current):
        return None
    return best


def _screened_target(ws: Workspace, path: str, current: str, proposed: str) -> str | None:
    """*proposed*, or the newest release below it that the Go vulnerability database clears."""
    target = safe_go_target(path, current, proposed, lambda: _released_go_versions(ws, path))
    if target is not None and _requires_held_module_over_ceiling(ws, path, target):
        return None
    return target


def _requires_held_module_over_ceiling(ws: Workspace, path: str, version: str) -> bool:
    """Whether ``path@version``'s go.mod requires a held module above its ceiling.

    Applying such an upgrade raises the held module, and the post-apply ceiling clamp
    then downgrades the upgrade again, so it is never a real change.
    """
    if not has_active_holds(ws):
        return False
    proc = _go(["list", "-m", "-json", f"{path}@{version}"], ws.path, timeout=TIMEOUT_CHECK)
    if proc.returncode != 0:
        return False
    try:
        gomod = json.loads(proc.stdout).get("GoMod")
    except (json.JSONDecodeError, AttributeError):
        return False
    if not gomod:
        return False
    requires = _gomod_requires(ws, gomod)
    if requires is None:
        return False
    return any(
        not target_within_hold(version, _resolve_module_hold(ws, module))
        for module, version in requires.items()
    )


# Tool-only modfile beside go.mod, for tools whose pins conflict with the module's own.
_TOOLS_MOD = "tools.mod"


def _tools_modfile(ws: Workspace) -> str | None:
    return _TOOLS_MOD if (ws.path / _TOOLS_MOD).is_file() else None


def _go_list_updates(ws: Workspace, modfile: str | None = None) -> Iterator[dict]:
    """``go list -m -u all`` modules; one whose metadata cannot load is logged and skipped.

    Without ``-e`` a single unfetchable release (an upstream tag the module proxy cannot
    serve) fails the listing for every other module in the repo.
    """
    flag = [f"-modfile={modfile}"] if modfile else []
    proc = _go(
        ["list", *flag, "-m", "-u", "-e", "-json", "all"], ws.path, timeout=TIMEOUT_LIST_UPDATES
    )
    if proc.returncode != 0:
        _raise_classified(proc.stderr, "go list failed", ws.path)
    for mod in _iter_go_list_modules(proc.stdout):
        # -e reports a local replace whose target has no go.mod as a normal module, so
        # detect it here: it is a broken checkout, not one skippable release.
        replace = mod.get("Replace") or {}
        gomod = replace.get("GoMod")
        if gomod and not replace.get("Version") and not Path(gomod).is_file():
            _raise_classified(
                f"go: {mod.get('Path')}@{mod.get('Version')} (replaced by {replace.get('Path')}):"
                f" reading {replace.get('Path')}/go.mod: open {gomod}: no such file or directory",
                "go list failed",
                ws.path,
            )
        # A path replace (or go.work member under GOWORK=off) is never fetched, so
        # the version in require is not an upgrade candidate.
        if replace.get("Path") and not replace.get("Version"):
            continue
        err = mod.get("Error")
        if err:
            logger.warning("%s: skipping %s: %s", ws.path, mod.get("Path"), err.get("Err", err))
            continue
        yield mod


def _screened_go_updates(
    ws: Workspace,
    recorded: set[str] | None = None,
    *,
    read_recorded: bool = True,
    modfile: str | None = None,
) -> Iterator[tuple[str, str, str]]:
    """``(path, current, target)`` for each recorded require that has a held, screened update."""
    have_recorded = not read_recorded
    for mod in _go_list_updates(ws, modfile):
        update = mod.get("Update")
        if not update:
            continue
        path = mod.get("Path") or update.get("Path")
        version = update.get("Version")
        if not (path and version):
            continue
        if not have_recorded:
            recorded = _gomod_require_paths(ws)
            have_recorded = True
        if recorded is not None and path not in recorded:
            continue
        current = mod.get("Version") or ""
        held = _held_target(ws, path, current, version)
        screened = _screened_target(ws, path, current, held) if held is not None else None
        if screened is not None:
            yield path, current, screened


def _changes_from_go_list_json(
    ws: Workspace,
    recorded: set[str] | None = None,
    *,
    read_recorded: bool = True,
    modfile: str | None = None,
) -> list[Change]:
    return [
        Change(path, cur or "?", new)
        for path, cur, new in _screened_go_updates(
            ws, recorded, read_recorded=read_recorded, modfile=modfile
        )
    ]


def _tools_mod_changes(ws: Workspace) -> list[Change]:
    modfile = _tools_modfile(ws)
    document = _gomod_document(ws, modfile) if modfile else None
    if document is None:
        return []
    # Only the tools themselves move: tools.mod exists to keep each tool on the dependency versions it was
    # released against, and bumping an indirect require there (actionlint's yaml rc) breaks the tool's build.
    requires = {
        r["Path"]
        for r in document.get("Require") or []
        if isinstance(r, dict) and isinstance(r.get("Path"), str) and not r.get("Indirect")
    }
    return _filter_held_go_changes(
        ws, _changes_from_go_list_json(ws, requires, read_recorded=False, modfile=modfile)
    )


def _explicit_go_get_targets(ws: Workspace) -> list[str]:
    specs = (f"{path}@{new}" for path, _, new in _screened_go_updates(ws))
    return [spec for spec in specs if _valid_go_get_target(spec)]


# Cached content only: most probed majors do not exist, and a miss the proxy has not cached makes it try
# the origin for up to a minute. A major nobody has fetched through the proxy yet is not reported.
_PROXY = "https://proxy.golang.org/cached-only"
_MAJOR_SUFFIX = re.compile(r"^(?P<base>.+?)(?:/v(?P<slash>[2-9]|[1-9]\d+)|\.v(?P<dot>\d+))$")


def _next_major_path(path: str) -> tuple[str, int]:
    """The module path of the next major and its number; v0/v1 paths carry no suffix.

    gopkg.in paths always carry a ``.vN`` suffix, any other path ``/vN`` from v2 on.
    """
    m = _MAJOR_SUFFIX.match(path)
    if path.startswith("gopkg.in/"):
        if m and m["dot"] is not None:
            n = int(m["dot"]) + 1
            return f"{m['base']}.v{n}", n
        return f"{path}.v1", 1
    if m and m["slash"] is not None:
        n = int(m["slash"]) + 1
        return f"{m['base']}/v{n}", n
    return f"{path}/v2", 2


def _escape_proxy_path(path: str) -> str:
    return re.sub(r"[A-Z]", lambda c: "!" + c.group().lower(), path)


_PROBE_WORKERS = 8
_MAX_MAJOR_WALK = 20


class _ProxyUnavailable(Exception):
    pass


def _proxy_latest(path: str) -> str | None:
    url = f"{_PROXY}/{_escape_proxy_path(path)}/@latest"
    try:
        doc = get_json(url, timeout=TIMEOUT_CHECK, allowed_host="proxy.golang.org")
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 410):
            return None
        raise _ProxyUnavailable from exc
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise _ProxyUnavailable from exc
    version = doc.get("Version") if isinstance(doc, dict) else None
    if not isinstance(version, str) or not version:
        raise _ProxyUnavailable
    return version


def _proxy_stable_versions(path: str) -> list[str]:
    url = f"{_PROXY}/{_escape_proxy_path(path)}/@v/list"
    try:
        with open_url(url, timeout=TIMEOUT_CHECK, allowed_host="proxy.golang.org") as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 410):
            return []
        raise _ProxyUnavailable from exc
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise _ProxyUnavailable from exc
    return [v for line in body.splitlines() if (v := line.strip()) and not is_prerelease(v)]


@functools.cache
def _newer_major_latest(path: str) -> tuple[str, int] | None:
    """Highest successive major with a stable version; stops at the first missing proxy path."""
    best: tuple[str, int] | None = None
    current = path
    for _ in range(_MAX_MAJOR_WALK):
        next_path, major = _next_major_path(current)
        latest = _proxy_latest(next_path)
        if latest is None:
            break
        if not is_prerelease(latest):
            best = (latest, major)
        else:
            stables = _proxy_stable_versions(next_path)
            if stables:
                best = (max(stables, key=semver_precedence), major)
        current = next_path
    return best


def _newer_major_rows(
    ws: Workspace, document: dict | None = None, *, read_document: bool = True
) -> list[Change]:
    """Report-only ``behind_latest`` rows: apply never crosses a Go major path."""
    if read_document:
        document = _gomod_document(ws)
    if document is None:
        return []
    direct = [
        r
        for r in document.get("Require") or []
        if isinstance(r, dict) and not r.get("Indirect") and isinstance(r.get("Path"), str)
    ]

    def probe(r: dict) -> tuple[dict, tuple[str, int] | None]:
        try:
            return r, _newer_major_latest(r["Path"])
        except _ProxyUnavailable:
            return r, None

    with ThreadPoolExecutor(max_workers=_PROBE_WORKERS) as pool:
        probed = run_bounded_pool(
            pool,
            direct,
            probe,
            max_in_flight=_PROBE_WORKERS,
        )
    # The pool yields in completion order; go.mod order keeps the report stable.
    found_by_path = {r["Path"]: found for r, found in probed}
    rows: list[Change] = []
    for r in direct:
        found = found_by_path[r["Path"]]
        if found:
            rows.append(
                Change(
                    r["Path"], str(r.get("Version") or "?"), f"newer major v{found[1]} ({found[0]})"
                )
            )
    return rows


def check_go(ws: Workspace) -> tuple[list[Change], list[Change]]:
    """``(changes, behind_latest)``; behind_latest lists direct modules with a newer major."""
    document = _gomod_document(ws)
    requires = _gomod_requirements(document) if document is not None else None
    dep_changes = _filter_held_go_changes(
        ws,
        _changes_from_go_list_json(
            ws,
            set(requires) if requires is not None else None,
            read_recorded=False,
        ),
    )

    dep_changes += _tools_mod_changes(ws)

    # Prepend go.work directive sync changes (textual parse, no subprocess).
    go_work_dir = _go_work_dirs.get(ws.path.resolve())
    work_changes: list[Change] = []
    if go_work_dir is not None:
        work_changes = _plan_go_work_directive_changes(go_work_dir)
    local = [
        Change(p.module, p.current, f"pin behind local tag {p.tag} (unpushed)")
        for p in localtags.local_pins(requires or {})
    ]
    return work_changes + dep_changes, _newer_major_rows(ws, document, read_document=False) + local


def _apply_go_work_directive(ws: Workspace) -> None:
    """Run ``go work use`` in the registered go.work directory for *ws* when needed.

    Called by ``apply_go`` before the dependency upgrade so that any directive
    mismatch that would block ``go list`` is resolved first.  Silently skips
    when no go.work directory is registered for this workspace.
    """
    go_work_dir = _go_work_dirs.get(ws.path.resolve())
    if go_work_dir is None:
        return
    work_changes = _plan_go_work_directive_changes(go_work_dir)
    if not work_changes:
        return
    # go.work may sit above the workspace but never above the repo; go work use
    # rewrites it and go.mod files it lists.
    if not guard_tool_writes(ws.git_repo, "go", go_work_dir / "go.work"):
        return
    proc = run(["go", "work", "use"], go_work_dir, timeout=TIMEOUT_APPLY)
    if proc.returncode != 0:
        _raise_classified(proc.stderr, "go work use failed", ws.path)
    note_write(go_work_dir / "go.work")


def tidy_go_module(ws: Workspace) -> None:
    proc = _go(["mod", "tidy"], ws.path, timeout=TIMEOUT_APPLY)
    if proc.returncode != 0:
        _raise_classified(proc.stderr, "go mod tidy failed", ws.path)


def apply_go(ws: Workspace) -> None:
    if not guard_tool_writes(ws.git_repo, "go", ws.path / "go.mod", ws.path / "go.sum"):
        return
    if _tools_modfile(ws) and not guard_tool_writes(
        ws.git_repo, "go", ws.path / _TOOLS_MOD, ws.path / "tools.sum"
    ):
        return
    if not _use_local_tags:
        _apply_go(ws)
        return
    accepted = []
    for pin in localtags.local_pins(_gomod_requires(ws) or {}):
        why = localtags.refusal(pin)
        if why:
            print(
                f"[local-tags] {ws.label}: not taking {pin.module}@{pin.tag}: {why}",
                file=sys.stderr,
            )
        else:
            accepted.append(pin)
    if not accepted:
        _apply_go(ws)
        return
    # Not the default temp dir: the sandbox puts an empty /tmp over the host's, which hides the proxy.
    with tempfile.TemporaryDirectory(prefix="repo-ops-goproxy-", dir="/var/tmp") as tmp:
        token = _extra_env.set(localtags.build_proxy(accepted, Path(tmp)))
        try:
            _apply_go(ws, [f"{p.module}@{p.tag}" for p in accepted])
        finally:
            _extra_env.reset(token)
    with _taken_lock:
        _local_pins_taken.extend(accepted)


def _apply_tools_mod(ws: Workspace) -> None:
    modfile = _tools_modfile(ws)
    if not modfile:
        return
    flag = f"-modfile={modfile}"
    targets = [f"{c.name}@{c.to}" for c in _tools_mod_changes(ws)]
    targets = [t for t in targets if _valid_go_get_target(t)]
    # No `go mod tidy -modfile`: tidy walks the main module's packages too, so it copies their requires into
    # tools.mod (yaml v4.0.0 into actionlint's graph breaks its build) and rewrites tools.mod even with no update.
    for i in range(0, len(targets), _GO_GET_BATCH):
        proc = _go(["get", flag, "--", *targets[i : i + _GO_GET_BATCH]], ws.path, TIMEOUT_APPLY)
        if proc.returncode != 0:
            _raise_classified(proc.stderr, "go get (tools.mod) failed", ws.path)


def _apply_go(ws: Workspace, local_targets: list[str] | None = None) -> None:
    # 1. Sync go.work directive first (prevents downstream go list failures).
    _apply_go_work_directive(ws)

    if local_targets:
        proc = _go(["get", "--", *local_targets], ws.path, timeout=TIMEOUT_APPLY)
        if proc.returncode != 0:
            _raise_classified(proc.stderr, "go get (local tags) failed", ws.path)
    before = _gomod_requires(ws)
    targets = _explicit_go_get_targets(ws)
    for i in range(0, len(targets), _GO_GET_BATCH):
        batch = targets[i : i + _GO_GET_BATCH]
        proc = _go(["get", "--", *batch], ws.path, timeout=TIMEOUT_APPLY)
        if proc.returncode != 0:
            _raise_classified(proc.stderr, "go get failed", ws.path)
    tidy_go_module(ws)
    _apply_tools_mod(ws)
    _raise_on_downgrade(before, _gomod_requires(ws))
    _enforce_version_ceilings(ws)
