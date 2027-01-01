"""Node overrides/resolutions audit."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path

from repo_ops_core.filesystem import guarded_write, read_json_file
from repo_ops_core.version_utils import normalize_version
from repo_ops_js.guards import _semver_lt_pre
from repo_ops_lockfiles.snapshots import package_json_paths, resolved_version_from_node_modules


def _override_package_name(name: str) -> str:
    target = name.split(">", 1)[-1].strip()
    if target.startswith("@"):
        m = re.match(r"^(@[^/@]+/[^@/]+)", target)
        return m.group(1) if m else target
    return target.split("@", 1)[0]


def _pins_from_package_json(pkg: dict[str, object], manager: str) -> dict[str, str]:
    """Collect resolution/override pins from one manifest.

    ``manager`` selects which keys are preferred first; all known pin keys are
    still read so cross-PM monorepo pins are not invisible.
    """
    pins: dict[str, str] = {}
    # Prefer manager-typical keys first so later identical keys from other
    # sections do not clobber the primary pin source for that PM.
    key_order = ("resolutions", "overrides") if manager == "yarn" else ("overrides", "resolutions")
    for key in key_order:
        val = pkg.get(key)
        if isinstance(val, dict):
            pins.update({str(k): str(v) for k, v in val.items()})
    pnpm = pkg.get("pnpm") or {}
    if isinstance(pnpm, dict) and isinstance(pnpm.get("overrides"), dict):
        # Always surface pnpm.overrides (even for yarn/npm workspaces that
        # happen to carry them); for pnpm they are the primary pin source.
        pins.update({str(k): str(v) for k, v in pnpm["overrides"].items()})
    return pins


_INDENT_RE = re.compile(r'^([ \t]+)"', re.MULTILINE)


def write_manifest_json(path: Path, data: dict[str, object], root: Path, appender: str) -> None:
    """Rewrite a manifest in place, keeping its indent, final newline, non-ASCII and mode."""
    original = path.read_text(encoding="utf-8")
    m = _INDENT_RE.search(original)
    text = json.dumps(data, indent=m.group(1) if m else 2, ensure_ascii=False)
    if original.endswith("\n"):
        text += "\n"
    guarded_write(path, text.encode("utf-8"), root, appender=appender)


def release_unheld_pin(mdir: Path, pkg_name: str) -> bool:
    """Delete a legacy ``resolutions``/``overrides``/``pnpm.overrides`` pin for
    ``pkg_name`` from every manifest under ``mdir``, so a targeted bump can
    actually move the package instead of ghost-bumping against it.

    Callers only reach this for packages with no active hold rule (see
    ``repo_ops_js.holds``) — an operator-tracked hold (with a reason and
    optional expiry) is left completely untouched. A naked pin predates the
    hold feature (added 2026-07-25) or was a one-off fix that was never
    promoted to a tracked hold; treating it as a permanent, silent hard stop
    just accumulates dependency debt instead of surfacing it. This is safe:
    every ``targeted_bump_behind`` caller snapshots the workspace first and
    reverts the whole snapshot (manifest edit included) when the retry
    install doesn't actually land, so a bad release never persists.

    Matches pin keys the same way :func:`_pins_from_package_json` reads them
    (via :func:`_override_package_name`), so npm-style nested override paths
    like ``"foo>pkg_name"`` are released too, not just a bare top-level key.

    Returns ``True`` if any manifest was changed.
    """
    changed = False
    for pkg_path in package_json_paths(mdir):
        data = read_json_file(pkg_path)
        if not isinstance(data, dict):
            continue
        pkg_changed = False
        for key in ("resolutions", "overrides"):
            block = data.get(key)
            if not isinstance(block, dict):
                continue
            for pin_key in list(block):
                if _override_package_name(pin_key) != pkg_name:
                    continue
                value = block[pin_key]
                if isinstance(value, dict):
                    # npm nested block: only its own "." pin is this package's.
                    if "." in value:
                        del value["."]
                        pkg_changed = True
                    if value:
                        continue
                del block[pin_key]
                pkg_changed = True
            if not block:
                del data[key]
        pnpm = data.get("pnpm")
        if isinstance(pnpm, dict) and isinstance(pnpm.get("overrides"), dict):
            po = pnpm["overrides"]
            for pin_key in list(po):
                if _override_package_name(pin_key) == pkg_name:
                    del po[pin_key]
                    pkg_changed = True
            if not po:
                del pnpm["overrides"]
        if pkg_changed:
            write_manifest_json(pkg_path, data, mdir, "release-unheld-pin")
            changed = True
    return changed


# Matches an exact semver pin: optionally a leading "v", then three
# dot-separated numeric components, with an optional pre-release / build
# suffix.  Anything with a leading operator (^, ~, >=, >, <=, <) or
# wildcard/partial spec (1.x, 1.*, *, 1.2) does NOT match and is treated
# as a range pin, for which in-range resolution is valid and must not
# trigger a "stale" warning.
_EXACT_RE = re.compile(r"^v?\d+\.\d+\.\d+(?:[-+].*)?$")


def align_direct_overrides(
    mdir: Path, is_held: Callable[[str], bool] = lambda _name: False
) -> None:
    """Move an ``overrides`` entry for a direct dependency to that dependency's range.

    npm rejects the manifest (EOVERRIDE) when the two differ, and a range bump
    only rewrites the dependency.

    A held package is never moved onto its range, which would loosen its hold.
    An exact override on a held package is the pin, so the dependency takes that
    exact version instead (the two still match); a held range override is left as is.
    """
    sections = ("dependencies", "devDependencies", "optionalDependencies")
    for pkg_path in package_json_paths(mdir):
        data = read_json_file(pkg_path)
        if not isinstance(data, dict) or not isinstance(data.get("overrides"), dict):
            continue
        direct: dict[str, object] = {}
        for key in sections:
            direct.update(data.get(key) or {})
        stale = {
            name: direct[name]
            for name, spec in data["overrides"].items()
            if isinstance(spec, str)
            and not spec.startswith(("$", *PROTOCOL_PREFIXES))
            and name in direct
            and spec != direct[name]
        }
        changed = False
        for name, range_spec in stale.items():
            if not is_held(name):
                data["overrides"][name] = range_spec
                changed = True
                continue
            pin = data["overrides"][name]
            if _EXACT_RE.match(pin):
                for key in sections:
                    block = data.get(key)
                    if isinstance(block, dict) and name in block:
                        block[name] = pin
                changed = True
        if changed:
            write_manifest_json(pkg_path, data, mdir, "align-direct-override")


PROTOCOL_PREFIXES = (
    "workspace:",
    "file:",
    "link:",
    "portal:",
    "git+",
    "github:",
    "https:",
    "http:",
    "npm:",
    "catalog:",
    "patch:",
)


def overrides_audit(mdir: Path, manager: str) -> list[dict[str, str]]:
    """Warn about stale/blocking overrides across the workspace root and members."""

    paths = package_json_paths(mdir)
    if not paths:
        # Non-workspace / missing root: still try the root package.json.
        root = mdir / "package.json"
        paths = [root] if root.is_file() else []

    out: list[dict[str, str]] = []
    seen_pins: set[tuple[str, str]] = set()
    for pkg_path in paths:
        pkg = read_json_file(pkg_path) or {}
        if not isinstance(pkg, dict):
            continue
        pins = _pins_from_package_json(pkg, manager)
        for name, pinned in pins.items():
            dedupe_key = (name, pinned)
            if dedupe_key in seen_pins:
                continue
            seen_pins.add(dedupe_key)
            # Protocol-style pins are intentional references (monorepo workspace,
            # local path, git URL, etc.) — they are never semver and cannot be
            # stale in the same sense as a version pin.  Skip them entirely so we
            # don't fire spurious "OVERRIDE stale:" warnings.
            if pinned.startswith(PROTOCOL_PREFIXES):
                continue
            pkg_name = _override_package_name(name)
            # Extract the raw version spec (strip any scoped-package @version suffix).
            raw_spec = pinned.split("@")[-1] if "@" in pinned else pinned
            pinned_ver = normalize_version(raw_spec)
            resolved = resolved_version_from_node_modules(mdir, pkg_name)
            if not resolved:
                out.append(
                    {
                        "level": "warn",
                        "detail": (
                            f"OVERRIDE [{manager}] {name} pinned {pinned_ver} — "
                            f"not found in node_modules"
                        ),
                    }
                )
                continue
            # Use pre-release-aware comparison so that resolved "4.0.0-rc.1" is
            # correctly identified as less than a stable pin "4.0.0" (semver §11.3).
            if _semver_lt_pre(resolved, raw_spec):
                out.append(
                    {
                        "level": "warn",
                        "detail": (
                            f"OVERRIDE [{manager}] blocks upgrade: {name} pinned "
                            f"{pinned_ver} but tree resolves {resolved}"
                        ),
                    }
                )
                continue
            # For range pins (^, ~, >=, x-ranges, partial versions, …) the floor
            # check above already guarantees resolved >= floor.  Any higher
            # in-range resolution is valid — suppress the stale warning.
            # Only fire for exact pins where the resolved version must match exactly.
            # Compare raw values so a pre-release resolved ("4.0.0-rc.1") against an
            # exact stable pin ("4.0.0") correctly triggers the stale warning.
            if _EXACT_RE.match(raw_spec) and resolved != raw_spec:
                out.append(
                    {
                        "level": "warn",
                        "detail": (
                            f"OVERRIDE [{manager}] stale: {name} pinned {pinned_ver} "
                            f"but lock/tree has {resolved}"
                        ),
                    }
                )
    return out
