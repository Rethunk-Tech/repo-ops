"""Rust/Cargo upgrade check/apply.

Cargo's normal ``cargo update`` stays within existing ``Cargo.toml``
constraints. The opt-in targeted bump mode updates direct crates.io
requirements one crate at a time with ``cargo update --precise``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote

from repo_ops_core.constants import TIMEOUT_APPLY, TIMEOUT_CHECK
from repo_ops_core.filesystem import (
    guard_tool_writes,
    guarded_write,
    is_under_root,
    read_text_exact,
    read_toml_file,
    restore_file,
    snapshot_file,
)
from repo_ops_core.holds import (
    HoldRule,
    clamp_failed,
    clamp_unmet,
    has_active_holds,
    promote_unheld,
    resolve_package_hold,
    target_within_hold,
)
from repo_ops_core.http import open_url
from repo_ops_core.parallel import run_bounded_pool
from repo_ops_core.process import failure_text, run
from repo_ops_core.requirement import requirement_satisfied
from repo_ops_core.version_utils import (
    ceiling_width,
    is_prerelease,
    semver_tuple,
    version_parts,
    version_satisfies_ceiling,
)
from repo_ops_models import Change, Workspace

_REGISTRY_WORKERS = 8
# Cargo's units (src/util/time_span.rs); its month is the average one.
_AGE_UNITS = {
    "second": 1,
    "minute": 60,
    "hour": 3600,
    "day": 86400,
    "week": 604800,
    "month": 2_629_746,
}
_AGE_KEY = "registry.global-min-publish-age"


def _resolve_crate_hold(ws: Workspace, crate_name: str) -> HoldRule | None:
    return resolve_package_hold(ws, crate_name)


def _sparse_index_path(crate_name: str) -> str:
    """Return the sparse-index path of a crate (cargo registry-index layout)."""
    name = crate_name.lower()
    if len(name) <= 2:
        return f"{len(name)}/{name}"
    if len(name) == 3:
        return f"3/{name[0]}/{name}"
    return f"{name[:2]}/{name[2:4]}/{name}"


def _parse_sparse_index(text: str, crate_name: str) -> dict[str, str | None]:
    """Parse sparse-index line-JSON into non-yanked versions and their publish times."""
    versions: dict[str, str | None] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError as exc:
            raise RuntimeError(f"registry lookup returned invalid data for {crate_name}") from exc
        if not isinstance(entry, dict):
            raise RuntimeError(f"registry lookup returned invalid data for {crate_name}")
        version = entry.get("vers")
        if entry.get("yanked") is not True and isinstance(version, str):
            pubtime = entry.get("pubtime")
            versions[version] = pubtime if isinstance(pubtime, str) else None
    return versions


def _cargo_min_publish_age(path: Path) -> int:
    """Seconds Cargo's ``global-min-publish-age`` holds a release back in *path*; 0 when unset.

    Read with Cargo's precedence: environment, then ``.cargo`` in *path* and each
    parent, then ``CARGO_HOME``.
    """
    value: object = os.environ.get("CARGO_REGISTRY_GLOBAL_MIN_PUBLISH_AGE")
    source = "CARGO_REGISTRY_GLOBAL_MIN_PUBLISH_AGE"
    if value is None:
        resolved = path.resolve()
        home = Path(os.environ.get("CARGO_HOME") or Path.home() / ".cargo")
        for directory in [*(p / ".cargo" for p in (resolved, *resolved.parents)), home]:
            # Cargo prefers the extensionless name when both exist.
            config = directory / "config"
            if not config.is_file():
                config = directory / "config.toml"
            if not config.is_file():
                continue
            document = read_toml_file(config)
            if document is None:
                raise RuntimeError(f"cannot read Cargo config {config}")
            registry = document.get("registry")
            if isinstance(registry, dict) and "global-min-publish-age" in registry:
                value, source = registry["global-min-publish-age"], str(config)
                break
    if value is None or value == "0":
        return 0
    match = (
        re.fullmatch(r"([0-9]+) ?(second|minute|hour|day|week|month)s?", value)
        if isinstance(value, str)
        else None
    )
    if match is None:
        raise RuntimeError(
            f"cannot parse {_AGE_KEY} {value!r} in {source}: expected "
            '"N seconds/minutes/hours/days/weeks/months" or "0"'
        )
    return int(match[1]) * _AGE_UNITS[match[2]]


def _comes_of_age(pubtime: str | None, age: int) -> datetime | None:
    """When a release still too young becomes usable; None once it is (or has no publish time)."""
    if not age or pubtime is None:
        return None
    of_age = datetime.fromisoformat(pubtime) + timedelta(seconds=age)
    return of_age if of_age > datetime.now(UTC) else None


@cache
def _cargo_registry_versions(crate_name: str) -> dict[str, str | None]:
    """Return published, non-yanked versions for a crate, with their publish times."""
    url = f"https://index.crates.io/{quote(_sparse_index_path(crate_name), safe='/')}"
    try:
        with open_url(
            url,
            timeout=TIMEOUT_CHECK,
            headers={"User-Agent": "repo-ops"},
            allowed_host="index.crates.io",
        ) as response:
            text = response.read().decode("utf-8")
    except HTTPError as exc:
        raise RuntimeError(f"registry lookup returned HTTP {exc.code} for {crate_name}") from exc
    except (OSError, UnicodeError, ValueError) as exc:
        raise RuntimeError(f"registry lookup failed for {crate_name}: {exc}") from exc
    versions = _parse_sparse_index(text, crate_name)
    if not versions:
        raise RuntimeError(f"registry lookup returned no versions for {crate_name}")
    return versions


def _prefetch_registry_versions(crate_names: list[str]) -> dict[str, dict[str, str | None]]:
    """Fetch versions concurrently; a failed crate is left out and re-raises on its serial read."""

    def fetch(name: str) -> tuple[str, dict[str, str | None]] | None:
        try:
            return name, _cargo_registry_versions(name)
        except RuntimeError:
            return None

    with ThreadPoolExecutor(max_workers=_REGISTRY_WORKERS) as pool:
        results = run_bounded_pool(pool, crate_names, fetch, max_in_flight=_REGISTRY_WORKERS)
    return dict(r for r in results if r is not None)


def _cargo_precise_version(crate_name: str, max_version: str) -> str:
    """Resolve a hold ceiling to an exact published Cargo version."""
    if ceiling_width(max_version) == 3:
        return max_version.strip().lstrip("vV")

    try:
        candidates = [
            version
            for version in _cargo_registry_versions(crate_name)
            if version_satisfies_ceiling(version, max_version)
        ]
    except RuntimeError as exc:
        raise RuntimeError(
            f"hold: failed to resolve {crate_name} ceiling {max_version!r} "
            "from the Cargo registry; use an exact three-component "
            "max_version for a published release"
        ) from exc
    if candidates:
        return max(candidates, key=semver_tuple)
    raise RuntimeError(
        f"hold: no published {crate_name} version satisfies ceiling "
        f"{max_version!r}; use an exact three-component max_version for a "
        "published release"
    )


def _cargo_resolved_versions(
    ws: Workspace, *, timeout: int | None = None
) -> dict[str, tuple[str, ...]] | None:
    """Return resolved Cargo package versions grouped by crate name.

    None when ``cargo metadata`` fails or returns an unusable document.
    """
    proc = run(
        ["cargo", "metadata", "--format-version", "1"],
        ws.path,
        timeout=TIMEOUT_CHECK if timeout is None else timeout,
        env={**os.environ, "RUSTUP_AUTO_INSTALL": "0"},
    )
    if proc.returncode != 0:
        return None
    try:
        document = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(document, dict):
        return None

    packages = document.get("packages")
    if not isinstance(packages, list):
        return None
    resolved_ids: set[str] | None = None
    resolve = document.get("resolve")
    if isinstance(resolve, dict) and isinstance(resolve.get("nodes"), list):
        resolved_ids = {
            node["id"]
            for node in resolve["nodes"]
            if isinstance(node, dict) and isinstance(node.get("id"), str)
        }

    versions: dict[str, set[str]] = {}
    for package in packages:
        if not isinstance(package, dict):
            continue
        name = package.get("name")
        version = package.get("version")
        package_id = package.get("id")
        if not isinstance(name, str) or not isinstance(version, str):
            continue
        if resolved_ids is not None and package_id not in resolved_ids:
            continue
        versions.setdefault(name, set()).add(version)
    return {name: tuple(sorted(values)) for name, values in versions.items()}


def _filter_held_rust_changes(ws: Workspace, changes: list[Change]) -> list[Change]:
    """Drop Changes whose crate target violates an active hold rule."""
    kept: list[Change] = []
    for change in changes:
        rule = _resolve_crate_hold(ws, change.name)
        if not target_within_hold(change.to, rule):
            continue
        kept.append(change)
    return kept


def _enforce_version_ceilings(ws: Workspace) -> None:
    """Clamp resolved Cargo crates that exceed active hold ceilings."""
    if not has_active_holds(ws):
        return
    timeout = TIMEOUT_APPLY
    resolved = _cargo_resolved_versions(ws, timeout=timeout)
    if resolved is None:
        raise RuntimeError("hold: could not read cargo metadata to verify ceilings (rust)")
    for crate_name, versions in sorted(resolved.items()):
        rule = _resolve_crate_hold(ws, crate_name)
        if rule is None:
            continue
        violating = [
            version
            for version in versions
            if not version_satisfies_ceiling(version, rule.max_version)
        ]
        candidates = [
            version for version in versions if version_satisfies_ceiling(version, rule.max_version)
        ]
        target = (
            max(candidates, key=semver_tuple)
            if candidates
            else _cargo_precise_version(crate_name, rule.max_version)
        )
        if not violating:
            continue
        for resolved_version in violating:
            proc = run(
                [
                    "cargo",
                    "update",
                    "-p",
                    f"{crate_name}@{resolved_version}",
                    "--precise",
                    target,
                ],
                ws.path,
                timeout=TIMEOUT_APPLY,
            )
            if proc.returncode != 0:
                raise clamp_failed(
                    f"{crate_name}@{resolved_version}",
                    rule.max_version,
                    "cargo",
                    proc.stderr.strip(),
                )
        landed = (_cargo_resolved_versions(ws, timeout=timeout) or {}).get(crate_name, ())
        still_invalid = not landed or any(
            not version_satisfies_ceiling(version, rule.max_version) for version in landed
        )
        if still_invalid:
            raise clamp_unmet(
                crate_name, ", ".join(landed) or violating[-1], rule.max_version, "cargo"
            )


def _cargo_requirement_satisfied(version: str, requirement: str) -> bool:
    return requirement_satisfied(version, requirement, default_operator="^")


def _cargo_dependency_tables(document: dict[str, object]) -> list[dict[str, object]]:
    tables: list[dict[str, object]] = []
    for name, value in document.items():
        if not isinstance(value, dict):
            continue
        if name in {"dependencies", "dev-dependencies", "build-dependencies"}:
            tables.append(value)
        tables.extend(_cargo_dependency_tables(value))
    return tables


def cargo_manifests(root: Path) -> list[Path]:
    """Root ``Cargo.toml`` plus every ``workspace.members`` manifest not in ``workspace.exclude``."""
    manifest = root / "Cargo.toml"
    # The root manifest needs the same confinement as the members below: a
    # ``Cargo.toml`` symlinked out of the repo would otherwise be rewritten.
    if not is_under_root(root, manifest):
        return []
    manifests = [manifest]
    workspace = (read_toml_file(manifest) or {}).get("workspace")
    if not isinstance(workspace, dict):
        return manifests

    def expand(key: str) -> set[Path]:
        patterns = workspace.get(key)
        return {
            match.resolve()
            for pattern in (patterns if isinstance(patterns, list) else [])
            if isinstance(pattern, str)
            for match in root.glob(pattern)
        }

    excluded = expand("exclude")
    for directory in sorted(expand("members")):
        member = directory / "Cargo.toml"
        if (
            member.is_file()
            and directory not in excluded
            and member.resolve() != manifest.resolve()
            and is_under_root(root, member)
        ):
            manifests.append(member)
    return manifests


def _cargo_manifest_dependencies(
    manifest: Path,
) -> dict[str, list[tuple[str, str]]]:
    return _cargo_manifest_dependencies_cached(manifest.read_bytes())


@cache
def _cargo_manifest_dependencies_cached(contents: bytes) -> dict[str, list[tuple[str, str]]]:
    document = tomllib.loads(contents.decode("utf-8"))
    dependencies: dict[str, list[tuple[str, str]]] = {}
    for table in _cargo_dependency_tables(document):
        for name, value in table.items():
            requirement: object = value
            if isinstance(value, dict):
                if (
                    value.get("workspace") is True
                    or "path" in value
                    or "git" in value
                    # A private registry's crate is not crates.io's namesake.
                    or "registry" in value
                    or "registry-index" in value
                    or value.get("package") not in (None, name)
                ):
                    continue
                requirement = value.get("version")
            if isinstance(requirement, str):
                dependencies.setdefault(name, []).append((name, requirement))
    return dependencies


@cache
def _cargo_latest_direct_changes_cached(
    workspace_path: str,
    manifest_digest: str,
    age: int,
) -> tuple[Change, ...]:
    """Due changes, plus one with ``held_until`` per newer release still under *age*."""
    dependencies: dict[str, list[tuple[str, str]]] = {}
    for manifest in cargo_manifests(Path(workspace_path)):
        for name, entries in _cargo_manifest_dependencies(manifest).items():
            dependencies.setdefault(name, []).extend(entries)
    prefetched = _prefetch_registry_versions(sorted(dependencies))
    changes: list[Change] = []
    for crate_name, entries in sorted(dependencies.items()):
        # A prerelease is only a target for a requirement that already opts into
        # one: crates.io lists libc 1.0.0-alpha above every stable 0.2.
        opted_in = any(is_prerelease(requirement) for _, requirement in entries)
        releases = prefetched.get(crate_name) or _cargo_registry_versions(crate_name)
        published = [v for v in releases if opted_in or not is_prerelease(v)]
        newest = max(published, key=semver_tuple, default=None)
        due = max(
            (v for v in published if not age or _comes_of_age(releases[v], age) is None),
            key=semver_tuple,
            default=None,
        )
        if due is not None and _cargo_needs_bump(due, entries):
            changes.append(Change(crate_name, entries[0][1], due))
        if newest is None or newest == due or not _cargo_needs_bump(newest, entries):
            continue
        if of_age := _comes_of_age(releases[newest], age):
            changes.append(
                Change(crate_name, entries[0][1], newest, held_until=of_age.date().isoformat())
            )
    return tuple(changes)


def _cargo_needs_bump(version: str, entries: list[tuple[str, str]]) -> bool:
    if all(_cargo_requirement_satisfied(version, requirement) for _, requirement in entries):
        return False
    # Yanked releases can leave the newest published version below the floor.
    return not any(version_parts(version) < version_parts(req) for _, req in entries)


def _split_age_held(changes: list[Change]) -> tuple[list[Change], list[Change]]:
    """``(due, held for their age)``."""
    return (
        [c for c in changes if not c.held_until],
        [c for c in changes if c.held_until],
    )


def _cargo_latest_direct_changes(ws: Workspace) -> list[Change]:
    manifests = cargo_manifests(ws.path)
    if not manifests:
        return []
    digest = hashlib.sha256()
    for manifest in manifests:
        digest.update(str(manifest).encode() + b"\0" + manifest.read_bytes() + b"\0")
    age = _cargo_min_publish_age(ws.path)
    latest = _cargo_latest_direct_changes_cached(
        str(ws.path.resolve()),
        digest.hexdigest(),
        age,
    )
    return [c if c.held_until else _clamp_to_hold(ws, manifests, c, age) for c in latest]


def _clamp_to_hold(ws: Workspace, manifests: list[Path], change: Change, age: int) -> Change:
    """Retarget a change whose latest is over its hold ceiling to the highest release within it.

    Stays on the latest (a report-only held row) when nothing within the
    ceiling is newer than what the manifests already allow.
    """
    rule = _resolve_crate_hold(ws, change.name)
    if target_within_hold(change.to, rule) or rule is None:
        return change
    requirements = [
        req
        for manifest in manifests
        for _, req in _cargo_manifest_dependencies(manifest).get(change.name, [])
    ]
    releases = _cargo_registry_versions(change.name)
    within = max(
        (
            v
            for v in releases
            if not is_prerelease(v)
            and version_satisfies_ceiling(v, rule.max_version)
            and (not age or _comes_of_age(releases[v], age) is None)
        ),
        key=semver_tuple,
        default=None,
    )
    if (
        within is None
        or all(_cargo_requirement_satisfied(within, req) for req in requirements)
        or any(version_parts(within) < version_parts(req) for req in requirements)
    ):
        return change
    return Change(change.name, change.from_ver, within)


def _cargo_dependency_section(header: str) -> bool:
    section = header.strip().strip("[]")
    return (
        section
        in {
            "dependencies",
            "dev-dependencies",
            "build-dependencies",
        }
        or re.search(
            r"(?:^|\.)(?:dependencies|dev-dependencies|build-dependencies)(?:\.|$)",
            section,
        )
        is not None
    )


def _cargo_bumped_requirement(requirement: str, latest: str) -> str:
    stripped = requirement.strip()
    if stripped.startswith("^"):
        return f"^{latest}"
    if stripped.startswith("~"):
        return f"~{latest}"
    if stripped.startswith("="):
        return f"={latest}"
    return latest


def _replace_cargo_requirement(
    manifest: Path,
    crate_name: str,
    old_requirement: str,
    new_requirement: str,
    root: Path,
) -> bool:
    lines = read_text_exact(manifest).splitlines(keepends=True)
    section = ""
    changed = False
    for index, raw in enumerate(lines):
        # Matched without its line ending, which every rewrite puts back.
        line = raw.rstrip("\r\n")
        eol = raw[len(line) :]
        header = re.match(r"^\s*(\[[^\]]+\])\s*$", line)
        if header:
            section = header.group(1)
            continue
        direct_section = _cargo_dependency_section(section)
        table_section = direct_section and re.search(
            rf"(?:^|\.)(?:dependencies|dev-dependencies|build-dependencies)\."
            rf"(?:\"?{re.escape(crate_name)}\"?)$",
            section.strip().strip("[]"),
        )
        if table_section:
            match = re.match(r"^(\s*)version(\s*=\s*)([\"'])(.*?)(\3)(.*)$", line)
            if match and match.group(4) == old_requirement:
                lines[index] = (
                    f"{match.group(1)}version{match.group(2)}{match.group(3)}"
                    f"{new_requirement}{match.group(5)}{match.group(6)}{eol}"
                )
                changed = True
            continue
        if not direct_section:
            continue
        match = re.match(
            r"^(\s*)(\"[^\"]+\"|'[^']+'|[A-Za-z0-9_-]+)(\s*=\s*)(.*)$",
            line,
        )
        if not match:
            continue
        key = match.group(2).strip("\"'")
        if key != crate_name:
            continue
        value = match.group(4)
        if value.startswith(('"', "'")):
            quoted = re.match(r"([\"'])(.*?)(\1)(.*)$", value)
            if quoted and quoted.group(2) == old_requirement:
                lines[index] = (
                    f"{match.group(1)}{match.group(2)}{match.group(3)}"
                    f"{quoted.group(1)}{new_requirement}{quoted.group(3)}{quoted.group(4)}{eol}"
                )
                changed = True
        elif value.lstrip().startswith("{"):
            version = re.search(
                r"(\bversion\s*=\s*)([\"'])(.*?)(\2)",
                value,
            )
            if version and version.group(3) == old_requirement:
                replacement = (
                    f"{version.group(1)}{version.group(2)}{new_requirement}{version.group(4)}"
                )
                lines[index] = (
                    line[: match.start(4)]
                    + value[: version.start()]
                    + replacement
                    + value[version.end() :]
                    + eol
                )
                changed = True
    if changed:
        guarded_write(manifest, "".join(lines).encode("utf-8"), root, appender="rust")
    return changed


@cache
def _cargo_locked_packages(lock: bytes | None) -> frozenset[tuple[str, str]]:
    try:
        packages = tomllib.loads((lock or b"").decode("utf-8")).get("package", [])
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return frozenset()
    return frozenset(
        (package["name"], package["version"])
        for package in packages
        if isinstance(package, dict)
        and isinstance(package.get("name"), str)
        and isinstance(package.get("version"), str)
    )


def _locked_spec(lock: bytes | None, crate_name: str, requirements: list[str]) -> str:
    """``name@version`` for the one locked copy *requirements* resolve to, else ``name``.

    A bare name is ambiguous to ``cargo update -p`` once two majors are locked.
    """
    locked = {version for name, version in _cargo_locked_packages(lock) if name == crate_name}
    matching = [v for v in locked if any(_cargo_requirement_satisfied(v, r) for r in requirements)]
    return f"{crate_name}@{matching[0]}" if len(matching) == 1 else crate_name


def _apply_cargo_targeted_bumps(
    ws: Workspace,
    candidates: list[Change],
) -> tuple[list[Change], bool]:
    manifests = cargo_manifests(ws.path)
    lockfile = ws.path / "Cargo.lock"
    remaining: list[Change] = []
    landed_any = False
    for candidate in candidates:
        rule = _resolve_crate_hold(ws, candidate.name)
        if not target_within_hold(candidate.to, rule):
            remaining.append(candidate)
            continue
        manifest_snapshots = [
            (manifest, snapshot_file(manifest, ws.git_repo)) for manifest in manifests
        ]
        lock_snapshot = snapshot_file(lockfile, ws.git_repo)
        # Every requirement the new version breaks moves together: one left on
        # the old major (dev-dependencies, say) keeps the old major resolved.
        stale_by_manifest = [
            (
                manifest,
                sorted(
                    {
                        req
                        for _, req in _cargo_manifest_dependencies(manifest).get(candidate.name, [])
                        if not _cargo_requirement_satisfied(candidate.to, req)
                    }
                ),
            )
            for manifest in manifests
        ]
        stale = sorted({req for _, reqs in stale_by_manifest for req in reqs})
        rewritten = [
            _replace_cargo_requirement(
                manifest,
                candidate.name,
                req,
                _cargo_bumped_requirement(req, candidate.to),
                ws.git_repo,
            )
            for manifest, reqs in stale_by_manifest
            for req in reqs
        ]
        if not any(rewritten):
            remaining.append(candidate)
            continue
        spec = _locked_spec(lock_snapshot, candidate.name, stale)
        proc = run(
            ["cargo", "update", "-p", spec, "--precise", candidate.to],
            ws.path,
            timeout=TIMEOUT_APPLY,
        )
        if proc.returncode != 0:
            # --precise moves every locked copy of the crate, so it fails when a
            # dependency still needs the old major; a plain -p re-resolve adds the
            # new major beside it instead.
            proc = run(["cargo", "update", "-p", spec], ws.path, timeout=TIMEOUT_APPLY)
        lock_advanced = snapshot_file(lockfile, ws.git_repo) != lock_snapshot
        if proc.returncode == 0 and lock_advanced:
            landed_any = True
            continue
        for manifest, snapshot in manifest_snapshots:
            restore_file(manifest, snapshot, ws.git_repo)
        restore_file(lockfile, lock_snapshot, ws.git_repo)
        remaining.append(candidate)
    return remaining, landed_any


def check_rust(
    ws: Workspace,
) -> list[Change] | tuple[list[Change], list[Change]]:
    proc = run(["cargo", "update", "--dry-run"], ws.path, timeout=TIMEOUT_CHECK)
    if proc.returncode != 0:
        raise RuntimeError(failure_text(proc, "cargo update --dry-run failed"))
    changes: list[Change] = []
    for line in (proc.stdout + proc.stderr).splitlines():
        m = re.search(r"Updating\s+(\S+)\s+v([0-9A-Za-z.+-]+)\s+->\s+v([0-9A-Za-z.+-]+)", line)
        if m:
            changes.append(Change(m.group(1), m.group(2), m.group(3)))
    in_range = _filter_held_rust_changes(ws, changes)
    due, young = _split_age_held(_cargo_latest_direct_changes(ws))
    changes, behind = promote_unheld(ws, in_range, due)
    return changes, [*behind, *young]


def _lowered_crates(
    ws: Workspace, before: bytes | None, after: bytes | None
) -> list[tuple[str, str, str]]:
    """``(name, old, new)`` for each crate locked below a compatible *before* version its hold allows."""
    old, new = _cargo_locked_packages(before), _cargo_locked_packages(after)
    return [
        (name, was, now)
        for name, now in sorted(new - old)
        for gone, was in sorted(old - new)
        if gone == name
        and _cargo_requirement_satisfied(was, now)
        and target_within_hold(was, _resolve_crate_hold(ws, name))
    ]


def _restore_lowered_crates(ws: Workspace, before: bytes | None) -> None:
    """Put back each crate ``cargo update`` resolved below its committed version.

    A repo's ``global-min-publish-age`` hides a release that is too young, even one already locked.
    """
    lockfile = ws.path / "Cargo.lock"
    lowered = _lowered_crates(ws, before, snapshot_file(lockfile, ws.git_repo))
    if not lowered:
        return
    for name, was, now in lowered:
        run(
            ["cargo", "update", "-p", f"{name}@{now}", "--precise", was],
            ws.path,
            timeout=TIMEOUT_APPLY,
            # The age limit refuses even --precise; the repo had already taken this version.
            env={"CARGO_RESOLVER_INCOMPATIBLE_PUBLISH_AGE": "allow"},
        )
    after = snapshot_file(lockfile, ws.git_repo)
    if _cargo_locked_packages(after) == _cargo_locked_packages(before):
        # Nothing moved: drop what cargo rewired between versions the lock already had.
        restore_file(lockfile, before, ws.git_repo)
        return
    lowered = _lowered_crates(ws, before, after)
    if lowered:
        raise RuntimeError(
            "cargo update downgraded " + ", ".join(f"{n} {was} -> {now}" for n, was, now in lowered)
        )


def apply_rust(ws: Workspace) -> list[Change] | None:
    lockfile = ws.path / "Cargo.lock"
    if not guard_tool_writes(
        ws.git_repo,
        "rust",
        lockfile,
        ws.path / "Cargo.toml",
        *cargo_manifests(ws.path),
    ):
        return None
    # A registry lookup that fails must do so before cargo update rewrites the
    # lockfile; the result is cached for the targeted bumps below.
    _cargo_latest_direct_changes(ws)
    before = snapshot_file(lockfile, ws.git_repo)
    proc = run(["cargo", "update"], ws.path, timeout=TIMEOUT_APPLY)
    if proc.returncode != 0:
        raise RuntimeError(failure_text(proc, "cargo update failed"))
    _enforce_version_ceilings(ws)
    due, young = _split_age_held(_cargo_latest_direct_changes(ws))
    remaining, targeted_bump_landed = _apply_cargo_targeted_bumps(ws, due)
    # A major bump pulls in a new dependency graph whose transitives a second
    # apply would still refresh; do it now, then re-clamp held crates.
    if targeted_bump_landed:
        proc = run(["cargo", "update"], ws.path, timeout=TIMEOUT_APPLY)
        if proc.returncode != 0:
            raise RuntimeError(failure_text(proc, "cargo update failed"))
        _enforce_version_ceilings(ws)
    _restore_lowered_crates(ws, before)
    return [*remaining, *young]
