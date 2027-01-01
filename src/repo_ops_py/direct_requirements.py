"""Direct-dependency requirement helpers used by the uv manager."""

from __future__ import annotations

import re

from repo_ops_core.filesystem import read_toml_file
from repo_ops_core.holds import HoldRule
from repo_ops_core.requirement import requirement_satisfied as _requirement_satisfied
from repo_ops_core.version_utils import hold_ceiling_spec
from repo_ops_models import Workspace


_REQUIREMENT_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9_.-]*)\s*(.*)$")


def _add_requirements(
    raw_requirements: object,
    dependencies: dict[str, str],
    groups: dict[str, tuple[str, str]],
    group: tuple[str, str] | None,
) -> None:
    if not isinstance(raw_requirements, list):
        return
    for raw_requirement in raw_requirements:
        if not isinstance(raw_requirement, str):
            continue
        match = _REQUIREMENT_RE.match(raw_requirement)
        if match is None:
            continue
        name = match.group(1)
        if name in dependencies:
            continue
        dependencies[name] = match.group(2).strip()
        if group is not None:
            groups[name] = group


def _direct_dependency_tables(
    ws: Workspace,
) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    document = read_toml_file(ws.path / "pyproject.toml") or {}
    dependencies: dict[str, str] = {}
    groups: dict[str, tuple[str, str]] = {}
    project = document.get("project")
    if isinstance(project, dict):
        _add_requirements(project.get("dependencies"), dependencies, groups, None)
        optional = project.get("optional-dependencies")
        if isinstance(optional, dict):
            for extra, raw_requirements in optional.items():
                if isinstance(extra, str):
                    _add_requirements(
                        raw_requirements, dependencies, groups, ("optional", extra)
                    )
    raw_groups = document.get("dependency-groups")
    if isinstance(raw_groups, dict):
        for name, raw_requirements in raw_groups.items():
            if isinstance(name, str):
                _add_requirements(raw_requirements, dependencies, groups, ("group", name))
    return dependencies, groups


def direct_dependencies(ws: Workspace) -> dict[str, str]:
    dependencies, _groups = _direct_dependency_tables(ws)
    return dependencies


def requirement_satisfied(version: str, requirement: str, *, default_operator: str = "^") -> bool:
    """Like the core matcher, but a direct-URL requirement never needs a bump."""
    stripped = requirement.split(";", 1)[0].strip()
    if stripped.startswith("@"):
        return True
    return _requirement_satisfied(version, requirement, default_operator=default_operator)


def _bumped_specifier(stripped: str, latest: str, hold: HoldRule | None) -> str:
    if hold is not None:
        return f">={latest},{hold_ceiling_spec(hold.max_version)}"
    if stripped.startswith("^"):
        return f"^{latest}"
    # PEP 440 has no ``~X``; a compatible-release pin keeps its operator and its
    # component count, so ``~=1.4`` stays a minor-level range.
    if stripped.startswith("~="):
        width = max(len(stripped.removeprefix("~=").strip().split(".")), 2)
        parts = latest.split(".")[:width]
        parts += ["0"] * (width - len(parts))
        return "~=" + ".".join(parts)
    if stripped.startswith("~"):
        return f"~{latest}"
    if stripped.startswith("=="):
        return f"=={latest}"
    # A range that excluded latest keeps room for patch releases instead of freezing at one.
    return f">={latest}"


def bumped_requirement(requirement: str, latest: str, hold: HoldRule | None = None) -> str:
    """The requirement that admits *latest*; under a hold it also keeps the hold's ceiling.

    Extras (``[http2]``) and an environment marker (``; python_version >= "3.12"``)
    stay as written around the rewritten specifier.
    """
    spec, sep, marker = requirement.partition(";")
    spec = spec.strip()
    extras = ""
    if spec.startswith("["):
        end = spec.find("]")
        if end != -1:
            extras, spec = spec[: end + 1], spec[end + 1 :].strip()
    bumped = extras + _bumped_specifier(spec, latest, hold)
    return f"{bumped} ;{marker}" if sep else bumped
