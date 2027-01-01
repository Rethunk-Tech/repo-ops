"""NuGet (.NET) upgrade check/apply.

Versions are read from the project files rather than ``dotnet list package
--outdated``: that command ignores feeds a project adds through
``RestoreAdditionalProjectSources`` and never sees ``global.json``
``msbuild-sdks`` pins. Each bump is restored on its own and reverted when
restore fails, so a version a feed cannot serve never lands.
"""

from __future__ import annotations

import gzip
import json
import re
import subprocess
import urllib.error
import xml.etree.ElementTree as ET
from functools import cache
from pathlib import Path

from repo_ops_core.constants import SKIP_DIRS, TIMEOUT_APPLY, TIMEOUT_CHECK
from repo_ops_core.filesystem import (
    guard_tool_writes,
    guarded_write,
    is_under_root,
    read_json_file,
    read_text_exact,
    restore_file,
    snapshot_file,
)
from repo_ops_core.holds import resolve_package_hold, target_within_hold
from repo_ops_core.http import open_url
from repo_ops_core.process import run
from repo_ops_core.version_utils import is_prerelease, semver_precedence
from repo_ops_core.walk import iter_scanned_dirs
from repo_ops_models import Change, Workspace

NUGET_ORG = "https://api.nuget.org/v3/index.json"
PROJECT_SUFFIXES = (".csproj", ".fsproj", ".vbproj", ".props", ".targets")
SOLUTION_SUFFIXES = (".sln", ".slnx")
_LOCKFILE = "packages.lock.json"
_SKIP = SKIP_DIRS | {"bin", "obj", "artifacts"}
_DOTNET_ENV = {"DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1"}

_REF_TAG_RE = re.compile(
    r"<(?:PackageReference|PackageVersion|GlobalPackageReference)\b[^>]*>", re.S
)
_ATTR_RE = r"""\b{name}\s*=\s*(["'])(.*?)\1"""
_SOURCES_RE = re.compile(
    r"<(RestoreAdditionalProjectSources|RestoreSources)\b[^>]*>(.*?)</\1>", re.S
)
# A literal NuGet version; ranges, wildcards and $(Property) references are left to their owner.
_LITERAL_VERSION_RE = re.compile(r"^\d+(?:\.\d+){1,3}(?:-[0-9A-Za-z.-]+)?$")


def _attr(tag: str, name: str) -> re.Match[str] | None:
    return re.search(_ATTR_RE.format(name=name), tag)


def find_nuget_files(mdir: Path) -> list[Path]:
    """Every file a NuGet apply may rewrite: project files, ``global.json`` and lock files."""
    return sorted(
        here / name
        for here, names in iter_scanned_dirs(mdir, skip=_SKIP, prune_nested_repos=True)
        for name in names
        if name.endswith(PROJECT_SUFFIXES) or name in (_LOCKFILE, "global.json")
    )


def is_nuget_root(names: set[str]) -> bool:
    return any(n.endswith(SOLUTION_SUFFIXES + PROJECT_SUFFIXES[:3]) for n in names)


def _project_files(mdir: Path) -> list[Path]:
    return [p for p in find_nuget_files(mdir) if p.name.endswith(PROJECT_SUFFIXES)]


def _references(text: str) -> list[tuple[str, str]]:
    """(package id, literal version) pairs a project file pins."""
    refs: list[tuple[str, str]] = []
    for tag in _REF_TAG_RE.findall(text):
        include = _attr(tag, "Include")
        version = _attr(tag, "Version")
        if include and version and _LITERAL_VERSION_RE.match(version.group(2)):
            refs.append((include.group(2), version.group(2)))
    return refs


def _sdk_pins(global_json: Path) -> dict[str, str]:
    document = read_json_file(global_json)
    sdks = document.get("msbuild-sdks") if document else None
    if not isinstance(sdks, dict):
        return {}
    return {
        name: version
        for name, version in sdks.items()
        if isinstance(version, str) and _LITERAL_VERSION_RE.match(version)
    }


# Name the .NET SDK pin reports and holds under; a hold named ``dotnet`` caps it.
SDK_NAME = "dotnet sdk"

_SDK_INDEX = "https://dotnetcli.blob.core.windows.net/dotnet/release-metadata/releases-index.json"
_SDK_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


def sdk_pin(global_json: Path) -> tuple[str, str | None] | None:
    """``(version, rollForward)`` from *global_json*'s ``sdk`` block, if it pins a literal SDK."""
    document = read_json_file(global_json)
    sdk = document.get("sdk") if document else None
    if not isinstance(sdk, dict):
        return None
    version = sdk.get("version")
    if not isinstance(version, str) or not _SDK_VERSION_RE.match(version):
        return None
    roll = sdk.get("rollForward")
    return version, roll if isinstance(roll, str) else None


def sdk_versions(channel: str | None = None) -> tuple[str, ...]:
    """SDK versions the Microsoft releases index lists, for one ``major.minor`` channel or all."""
    try:
        return _sdk_versions_complete(channel)
    except _IncompleteSdkIndex as exc:
        return exc.versions


class _IncompleteSdkIndex(Exception):
    def __init__(self, versions: tuple[str, ...]) -> None:
        self.versions = versions


@cache
def _sdk_index() -> object:
    return _get_json(_SDK_INDEX)


@cache
def _sdk_versions_complete(channel: str | None) -> tuple[str, ...]:
    try:
        index = _sdk_index()
    except (OSError, ValueError) as exc:
        # Offline is not a nuget failure: the package pins still resolve.
        raise _IncompleteSdkIndex(()) from exc
    channels = index.get("releases-index") if isinstance(index, dict) else None
    found: list[str] = []
    incomplete = False
    for entry in channels if isinstance(channels, list) else []:
        if not isinstance(entry, dict) or channel not in (None, entry.get("channel-version")):
            continue
        url = entry.get("releases.json")
        if not isinstance(url, str):
            continue
        try:
            document = _get_json(url)
        except (OSError, ValueError):
            # One unreachable channel must not hide the others' SDKs.
            incomplete = True
            continue
        releases = document.get("releases") if isinstance(document, dict) else None
        for release in releases if isinstance(releases, list) else []:
            if not isinstance(release, dict):
                continue
            # "sdk" is the release's newest band; older bands' patches only appear in "sdks".
            for sdk in [release.get("sdk"), *(release.get("sdks") or [])]:
                version = sdk.get("version") if isinstance(sdk, dict) else None
                if isinstance(version, str) and _SDK_VERSION_RE.match(version):
                    found.append(version)
    versions = tuple(dict.fromkeys(found))
    if incomplete:
        raise _IncompleteSdkIndex(versions)
    return versions


def _clear_sdk_caches() -> None:
    _sdk_versions_complete.cache_clear()
    _sdk_index.cache_clear()


sdk_versions.cache_clear = _clear_sdk_caches  # type: ignore[attr-defined]  # gives the function functools.cache's reset


def _sdk_band(version: str) -> tuple[int, int, int]:
    """The (major, minor, feature band) a patch belongs to: ``10.0.200`` is band ``200``."""
    major, minor, patch = (int(p) for p in version.split("."))
    return major, minor, patch // 100 * 100


def _sdk_target(current: str) -> str | None:
    """Newest SDK in *current*'s feature band and major, or None when already newest."""
    band = _sdk_band(current)
    candidates = [v for v in sdk_versions(f"{band[0]}.{band[1]}") if _sdk_band(v) == band]
    best = max(candidates, key=nuget_version_key, default=None)
    if best is None or nuget_version_key(best) <= nuget_version_key(current):
        return None
    return best


@cache
def installed_sdks() -> tuple[str, ...]:
    """SDK versions this machine's ``dotnet`` lists; empty when it has none or no ``dotnet``."""
    try:
        proc = run(["dotnet", "--list-sdks"], Path.home(), timeout=TIMEOUT_CHECK)
    except (OSError, subprocess.TimeoutExpired):
        return ()
    if proc.returncode != 0:
        return ()
    return tuple(
        v for line in proc.stdout.splitlines() if _SDK_VERSION_RE.match(v := line.split(" ", 1)[0])
    )


def _installable(current: str, target: str) -> str | None:
    """*target* when this machine can restore it, else the newest installed patch above *current*.

    A pin above every installed SDK cannot restore or verify here; with no SDK
    listed at all the index alone decides.
    """
    installed = installed_sdks()
    if not installed or target in installed:
        return target
    band = _sdk_band(current)
    low, high = nuget_version_key(current), nuget_version_key(target)
    usable = [v for v in installed if _sdk_band(v) == band and low < nuget_version_key(v) <= high]
    return max(usable, key=nuget_version_key, default=None)


def _sdk_candidates(
    ws: Workspace, files: list[Path]
) -> tuple[list[Change], list[Change], list[tuple[Path, str, str]]]:
    """(SDK bumps a hold allows, SDK bumps a hold blocks, rewrites) for the workspace's global.json."""
    allowed: list[Change] = []
    held: list[Change] = []
    rewrites: list[tuple[Path, str, str]] = []
    seen: set[str] = set()
    for path in files:
        if path.name != "global.json":
            continue
        pin = sdk_pin(path)
        if pin is None:
            continue
        current, roll = pin
        # ``rollForward`` can hold the SDK below the band's newest, so a band
        # that opts out of patching (or stays on the latest patch it has) is
        # left where its own policy put it.
        if roll is not None and roll.lower() == "disable":
            continue
        target = _sdk_target(current)
        if target is None:
            continue
        change = Change(SDK_NAME, current, target)
        if not target_within_hold(target, resolve_package_hold(ws, "dotnet")):
            if target not in seen:
                held.append(change)
                seen.add(target)
            continue
        usable = _installable(current, target)
        if usable is None:
            continue
        target = usable
        change = Change(SDK_NAME, current, target)
        rewrites.append((path, current, target))
        if target not in seen:
            allowed.append(change)
            seen.add(target)
    return allowed, held, rewrites


def _rewrite_sdk(path: Path, old: str, new: str, root: Path) -> bool:
    text = read_text_exact(path)
    updated = re.sub(
        r'("version"\s*:\s*")' + re.escape(old) + '(")',
        lambda m: f"{m.group(1)}{new}{m.group(2)}",
        text,
        count=1,
    )
    if updated == text:
        return False
    guarded_write(path, updated.encode("utf-8"), root, appender="nuget")
    return True


def _pins(files: list[Path]) -> list[tuple[str, str]]:
    pins: set[tuple[str, str]] = set()
    for path in files:
        if path.name.endswith(PROJECT_SUFFIXES):
            pins.update(_references(path.read_text(encoding="utf-8", errors="replace")))
        elif path.name == "global.json":
            pins.update(_sdk_pins(path).items())
    return sorted(pins, key=lambda p: (p[0].lower(), p[1]))


def _config_sources(paths: list[Path]) -> dict[str, str]:
    """Feeds the NuGet.config files (farthest first) leave enabled, keyed by source name.

    ``<clear />`` drops everything inherited, nuget.org's default included, and
    ``disabledPackageSources`` entries with value ``true`` are skipped.
    """
    sources = {"nuget.org": NUGET_ORG}
    disabled: set[str] = set()
    for path in paths:
        try:
            root = ET.fromstring(path.read_text(encoding="utf-8-sig", errors="replace"))  # noqa: S314 - stdlib expat expands no external entities
        except ET.ParseError:
            continue
        for section in root:
            if section.tag == "packageSources":
                for node in section:
                    if node.tag == "clear":
                        sources.clear()
                    elif node.tag == "add":
                        sources[node.get("key", "")] = node.get("value", "")
            elif section.tag == "disabledPackageSources":
                for node in section:
                    if node.tag == "clear":
                        disabled.clear()
                    elif node.tag == "add":
                        key = node.get("key", "")
                        if node.get("value", "").lower() == "true":
                            disabled.add(key)
                        else:
                            disabled.discard(key)
    return {k: v for k, v in sources.items() if k not in disabled and v.startswith("http")}


def _feeds(ws: Workspace, files: list[Path]) -> tuple[str, ...]:
    """The enabled NuGet.config feeds up to the repo root, plus http(s) feeds the projects add."""
    configs: list[Path] = []
    current = ws.path.resolve()
    ceiling = ws.git_repo.resolve()
    while True:
        configs.extend(
            entry
            for entry in current.iterdir()
            if entry.is_file() and entry.name.lower() == "nuget.config"
        )
        if current in (ceiling, current.parent):
            break
        current = current.parent
    feeds = list(_config_sources(configs[::-1]).values())
    for path in files:
        if not path.name.endswith(PROJECT_SUFFIXES):
            continue
        for _, body in _SOURCES_RE.findall(path.read_text(encoding="utf-8", errors="replace")):
            feeds.extend(s.strip() for s in body.split(";") if s.strip().startswith("http"))
    return tuple(dict.fromkeys(feeds))


def _get_json(url: str) -> object:
    with open_url(url, timeout=TIMEOUT_CHECK, headers={"User-Agent": "repo-ops"}) as response:
        body = response.read()
        if response.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        return json.loads(body.decode("utf-8"))


# The SemVer 2 registration first: nuget.org's unversioned one omits versions like 1.0.0-alpha.1.
_REGISTRATION_TYPES = (
    "RegistrationsBaseUrl/3.6.0",
    "RegistrationsBaseUrl/Versioned",
    "RegistrationsBaseUrl",
)


@cache
def _resources(feed: str) -> dict[str, str]:
    document = _get_json(feed)
    resources = document.get("resources") if isinstance(document, dict) else None
    out: dict[str, str] = {}
    for resource in resources if isinstance(resources, list) else []:
        if isinstance(resource, dict) and isinstance(resource.get("@id"), str):
            out.setdefault(str(resource.get("@type", "")), resource["@id"].rstrip("/"))
    return out


def _lookup(feed: str, package: str, url: str) -> object | None:
    try:
        return _get_json(url)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise RuntimeError(f"NuGet lookup of {package} on {feed} failed: HTTP {exc.code}") from exc
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"NuGet lookup of {package} on {feed} failed: {exc}") from exc


def _registration_versions(feed: str, package: str, base: str) -> tuple[str, ...] | None:
    """Listed versions from the registration, or None when the feed's registration is unusable."""
    index = _lookup(feed, package, f"{base}/{package.lower()}/index.json")
    if index is None:
        return ()
    pages = index.get("items") if isinstance(index, dict) else None
    if not isinstance(pages, list):
        return None
    versions: list[str] = []
    for page in pages:
        if not isinstance(page, dict):
            return None
        leaves = page.get("items")
        if leaves is None and isinstance(page.get("@id"), str):
            fetched = _lookup(feed, package, page["@id"])
            leaves = fetched.get("items") if isinstance(fetched, dict) else None
        if not isinstance(leaves, list):
            return None
        for leaf in leaves:
            entry = leaf.get("catalogEntry") if isinstance(leaf, dict) else None
            if (
                isinstance(entry, dict)
                and isinstance(entry.get("version"), str)
                and entry.get("listed", True) is not False
            ):
                versions.append(entry["version"])
    return tuple(versions)


@cache
def _feed_versions(feed: str, package: str) -> tuple[str, ...]:
    """Versions *feed* lists for *package*: an unlisted release is withdrawn, never a target."""
    resources = _resources(feed)
    registration = next((resources[t] for t in _REGISTRATION_TYPES if t in resources), None)
    if registration is not None:
        listed = _registration_versions(feed, package, registration)
        if listed is not None:
            return listed
    base = resources.get("PackageBaseAddress/3.0.0")
    if base is None:
        raise RuntimeError(f"NuGet feed {feed} has no registration or PackageBaseAddress resource")
    document = _lookup(feed, package, f"{base}/{package.lower()}/index.json")
    versions = document.get("versions") if isinstance(document, dict) else None
    return tuple(v for v in versions or () if isinstance(v, str))


def nuget_version_key(
    version: str,
) -> tuple[tuple[int, ...], bool, tuple[tuple[int, int, str], ...]]:
    """NuGet precedence: SemVer order with case-insensitive prerelease identifiers."""
    return semver_precedence(version, casefold_prerelease=True)


def _latest(package: str, current: str, feeds: tuple[str, ...]) -> str | None:
    # A prerelease is only a target for a pin that already is one.
    opted_in = is_prerelease(current)
    versions = {
        v
        for feed in feeds
        for v in _feed_versions(feed, package)
        if opted_in or not is_prerelease(v)
    }
    return max(versions, key=nuget_version_key, default=None)


def _plan(
    ws: Workspace, files: list[Path]
) -> tuple[list[Change], list[Change], list[tuple[Path, str, str]]]:
    """(bumps a hold allows, bumps a hold blocks, global.json SDK rewrites) for every outdated pin."""
    allowed: list[Change] = []
    held: list[Change] = []
    feeds = _feeds(ws, files)
    for package, current in _pins(files):
        latest = _latest(package, current, feeds)
        if latest is None or nuget_version_key(latest) <= nuget_version_key(current):
            continue
        change = Change(package, current, latest)
        rule = resolve_package_hold(ws, package)
        if target_within_hold(latest, rule):
            allowed.append(change)
            continue
        within = [
            v
            for feed in feeds
            for v in _feed_versions(feed, package)
            if (is_prerelease(current) or not is_prerelease(v)) and target_within_hold(v, rule)
        ]
        best = max(within, key=nuget_version_key, default=None)
        if best is not None and nuget_version_key(best) > nuget_version_key(current):
            allowed.append(Change(package, current, best))
        held.append(change)
    sdk_allowed, sdk_held, rewrites = _sdk_candidates(ws, files)
    return allowed + sdk_allowed, held + sdk_held, rewrites


def _rewrite(path: Path, package: str, old: str, new: str, root: Path) -> bool:
    text = read_text_exact(path)
    if path.name == "global.json":
        updated = re.sub(
            rf'("{re.escape(package)}"\s*:\s*")' + re.escape(old) + '(")',
            lambda m: f"{m.group(1)}{new}{m.group(2)}",
            text,
        )
    else:

        def bump(match: re.Match[str]) -> str:
            tag = match.group(0)
            include = _attr(tag, "Include")
            version = _attr(tag, "Version")
            if not (include and version) or include.group(2).lower() != package.lower():
                return tag
            if version.group(2) != old:
                return tag
            return tag[: version.start(2)] + new + tag[version.end(2) :]

        updated = _REF_TAG_RE.sub(bump, text)
    if updated == text:
        return False
    guarded_write(path, updated.encode("utf-8"), root, appender="nuget")
    return True


_SLN_PROJECT_RE = re.compile(r'^Project\("[^"]+"\)\s*=\s*"[^"]*",\s*"([^"]+)"', re.M)
_SLNX_PROJECT_RE = re.compile(r"""<Project\b[^>]*\bPath\s*=\s*["']([^"']+)["']""", re.I)
_PROJECT_FILE_SUFFIXES = PROJECT_SUFFIXES[:3]


def _solution_projects(solution: Path) -> set[Path]:
    """Project files a solution lists, resolved against the solution's directory."""
    text = solution.read_text(encoding="utf-8", errors="replace")
    raw_paths = (
        _SLNX_PROJECT_RE.findall(text)
        if solution.suffix == ".slnx"
        else _SLN_PROJECT_RE.findall(text)
    )
    listed: set[Path] = set()
    for raw in raw_paths:
        candidate = (solution.parent / raw.replace("\\", "/")).resolve()
        if candidate.suffix.lower() in _PROJECT_FILE_SUFFIXES:
            listed.add(candidate)
    return listed


def _restore_targets(mdir: Path) -> list[Path]:
    """The root's solutions, plus every project those solutions do not list."""
    solutions = sorted(
        p for p in mdir.iterdir() if p.is_file() and p.name.endswith(SOLUTION_SUFFIXES)
    )
    projects = [
        p for p in find_nuget_files(mdir) if p.name.endswith(_PROJECT_FILE_SUFFIXES)
    ]
    if not solutions:
        return projects
    listed: set[Path] = set()
    for solution in solutions:
        listed |= _solution_projects(solution)
    extra = [p for p in projects if p.resolve() not in listed]
    return [*solutions, *extra]


def _restore(ws: Workspace) -> str | None:
    for target in _restore_targets(ws.path):
        rel = target.relative_to(ws.path)
        proc = run(
            ["dotnet", "restore", str(rel), "--force-evaluate"],
            ws.path,
            timeout=TIMEOUT_APPLY,
            env=_DOTNET_ENV,
        )
        if proc.returncode != 0:
            return (proc.stdout + proc.stderr).strip() or f"dotnet restore {rel} failed"
    return None


def check_nuget(ws: Workspace) -> tuple[list[Change], list[Change]]:
    allowed, held, _ = _plan(ws, find_nuget_files(ws.path))
    return allowed, held


def apply_nuget(ws: Workspace) -> list[Change]:
    """Batch-restore the bumps; isolate failures per pin and return those plus held ones."""
    files = find_nuget_files(ws.path)
    allowed, held, sdk_rewrites = _plan(ws, files)
    if not guard_tool_writes(ws.git_repo, "nuget", *files):
        return [*allowed, *held]
    remaining = list(held)
    for path, old, new in sdk_rewrites:
        # No restore: the SDK is chosen by the installer that reads global.json,
        # not by the package restore this workspace validates.
        _rewrite_sdk(path, old, new, ws.git_repo)
    candidates = [change for change in allowed if change.name != SDK_NAME]
    snapshots = {path: snapshot_file(path, ws.git_repo) for path in files}
    touched: list[Path] = []
    for path in files:
        if path.name == _LOCKFILE or not is_under_root(ws.git_repo, path):
            continue
        path_touched = False
        for change in candidates:
            changed = _rewrite(path, change.name, change.from_ver, change.to, ws.git_repo)
            path_touched = changed or path_touched
        if path_touched:
            touched.append(path)
    if touched and _restore(ws) is None:
        return remaining
    for path, snapshot in snapshots.items():
        restore_file(path, snapshot, ws.git_repo)
    for change in candidates:
        snapshots = {path: snapshot_file(path, ws.git_repo) for path in files}
        touched = [
            path
            for path in files
            if path.name != _LOCKFILE
            and is_under_root(ws.git_repo, path)
            and _rewrite(path, change.name, change.from_ver, change.to, ws.git_repo)
        ]
        if touched and _restore(ws) is None:
            continue
        for path, snapshot in snapshots.items():
            restore_file(path, snapshot, ws.git_repo)
        remaining.append(change)
    return remaining


def nuget_snapshot_changes(before: dict[Path, bytes], after: dict[Path, bytes]) -> list[Change]:
    """Per-package changes between two snapshots of :func:`find_nuget_files`."""

    def pins(snapshot: dict[Path, bytes]) -> dict[str, str]:
        out: dict[str, str] = {}
        for path, data in snapshot.items():
            text = data.decode("utf-8", errors="replace")
            if path.name.endswith(PROJECT_SUFFIXES):
                out.update(_references(text))
            elif path.name == "global.json":
                try:
                    document = json.loads(text)
                except ValueError:
                    document = None
                sdks = document.get("msbuild-sdks") if isinstance(document, dict) else None
                out.update({k: v for k, v in (sdks or {}).items() if isinstance(v, str)})
                sdk = document.get("sdk") if isinstance(document, dict) else None
                version = sdk.get("version") if isinstance(sdk, dict) else None
                if isinstance(version, str) and _SDK_VERSION_RE.match(version):
                    out[SDK_NAME] = version
        return out

    b, a = pins(before), pins(after)
    return [
        Change(name, b.get(name, "?"), ver) for name, ver in sorted(a.items()) if b.get(name) != ver
    ]
