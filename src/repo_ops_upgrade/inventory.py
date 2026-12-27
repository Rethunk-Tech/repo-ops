"""``repo-ops inventory``: every direct dependency across checkouts, grouped by ecosystem.

Read-only: parses manifests, queries nothing.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path

from repo_ops_container import container
from repo_ops_core import owned
from repo_ops_core.cli import (
    ECO_FILTER_CHOICES,
    resolve_scan_roots,
)
from repo_ops_core.config import load_global_config, load_repo_config
from repo_ops_core.discovery import discover_repos
from repo_ops_core.exclude import (
    merge_exclude_patterns,
    repo_matches_exclude,
    workspace_matches_exclude,
)
from repo_ops_core.filesystem import is_under_root, read_json_file, read_toml_file
from repo_ops_core.git import run_git
from repo_ops_core.table import column_width, format_cell
from repo_ops_core.walk import iter_scanned_dirs
from repo_ops_lockfiles.parsers import parse_go_mod_requires
from repo_ops_nuget import nuget
from repo_ops_py.requirements import normalize_requirement_name
from repo_ops_rust.rust import _cargo_dependency_tables
from repo_ops_upgrade.actions import discover_workflow_files
from repo_ops_upgrade.discovery import _unignored_repos
from repo_ops_upgrade.submodules import _parse_gitmodules_file
from repo_ops_upgrade.workflow_uses import WorkflowParseError, parse_workflow_uses

# (ecosystem, package, version spec)
Dep = tuple[str, str, str]

_FIXTURE_DIRS = {"fixtures", "__fixtures__", "testdata", "test-fixtures"}
_PEP508_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9_.-]*)\s*(?:\[[^\]]*\])?\s*([^#]*)")
_NODE_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
_LOCAL_SPECS = ("workspace:", "file:", "link:", "portal:", ".", "/")


def _table(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _node(path: Path) -> Iterator[Dep]:
    document = read_json_file(path) or {}
    for section in _NODE_SECTIONS:
        for name, spec in _table(document.get(section)).items():
            if not isinstance(spec, str):
                continue
            yield ("local:node" if spec.startswith(_LOCAL_SPECS) else "node"), name, spec
    if isinstance(own := document.get("name"), str):
        yield "provides:node", own, ""


def _go(path: Path) -> Iterator[Dep]:
    lines = path.read_text(errors="replace").splitlines()
    direct = "\n".join(line for line in lines if "// indirect" not in line)
    for name, version in parse_go_mod_requires(direct).items():
        yield "go", name, version
    for line in lines:
        if line.startswith("module "):
            yield "provides:go", line.split()[1].strip('"'), ""


def _rust(path: Path) -> Iterator[Dep]:
    document = read_toml_file(path) or {}
    if isinstance(own := _table(document.get("package")).get("name"), str):
        yield "provides:rust", own, ""
    for table in _cargo_dependency_tables(document):
        for name, value in table.items():
            if isinstance(value, str):
                yield "rust", name, value
            elif isinstance(value, dict) and "path" in value:
                yield "local:rust", str(value.get("package") or name), ""
            elif isinstance(value, dict) and not value.get("workspace"):
                spec = value.get("version") or ("git" if "git" in value else "*")
                yield "rust", str(value.get("package") or name), str(spec)


def _requirement(raw: object) -> Iterator[Dep]:
    if not isinstance(raw, str) or raw.lstrip().startswith("-"):
        return
    if match := _PEP508_RE.match(raw):
        spec = match.group(2).split(";")[0].strip()
        yield "py", normalize_requirement_name(match.group(1)), spec or "*"


def _pyproject(path: Path) -> Iterator[Dep]:
    document = read_toml_file(path) or {}
    project = _table(document.get("project"))
    groups = [project.get("dependencies")]
    groups += _table(project.get("optional-dependencies")).values()
    groups += _table(document.get("dependency-groups")).values()
    for group in groups:
        for raw in group if isinstance(group, list) else []:
            yield from _requirement(raw)
    poetry = _table(_table(document.get("tool")).get("poetry"))
    tables = [poetry.get("dependencies"), poetry.get("dev-dependencies")]
    tables += [_table(g).get("dependencies") for g in _table(poetry.get("group")).values()]
    yield from _py_tables(tables)
    if isinstance(own := project.get("name") or poetry.get("name"), str):
        yield "provides:py", normalize_requirement_name(own), ""


def _py_tables(tables: list[object]) -> Iterator[Dep]:
    """Poetry and Pipfile ``name = spec`` tables."""
    for table in tables:
        for name, value in _table(table).items():
            if name == "python" or (isinstance(value, dict) and "path" in value):
                continue
            spec = value.get("version", "*") if isinstance(value, dict) else value
            if isinstance(spec, str):
                yield "py", normalize_requirement_name(name), spec


def _requirements(path: Path) -> Iterator[Dep]:
    for line in path.read_text(errors="replace").splitlines():
        yield from _requirement(line.split(" #")[0])


def _nuget(path: Path) -> Iterator[Dep]:
    for tag in nuget._REF_TAG_RE.findall(path.read_text(errors="replace")):
        include, version = nuget._attr(tag, "Include"), nuget._attr(tag, "Version")
        if include and version:
            yield "dotnet", include.group(2), version.group(2)


def _images(refs: list[dict]) -> Iterator[Dep]:
    for ref in refs:
        image = ref["image"]
        if ref.get("is_stage_ref") or image == "scratch" or "$" in image:
            continue
        sha = ref.get("sha")
        yield "container", image, ref.get("tag") or (str(sha)[:19] if sha else "latest")


def _uses(path: Path) -> Iterator[Dep]:
    try:
        pins = parse_workflow_uses(path)
    except WorkflowParseError as exc:
        print(f"WARN: {exc}", file=sys.stderr)
        return
    for pin in pins:
        if not pin.action.startswith((".", "docker://")):
            yield "actions", pin.action, pin.comment or pin.pin


def _submodules(repo: Path) -> Iterator[Dep]:
    gitmodules = repo / ".gitmodules"
    if not gitmodules.is_file():
        return
    for rel, url in _parse_gitmodules_file(gitmodules):
        name = re.sub(r"^.*?(?:://|@)|\.git$", "", url).replace(":", "/") or rel
        fields = run_git(str(repo), "ls-tree", "HEAD", "--", rel).stdout.split()
        yield "submodules", name, fields[2][:12] if len(fields) > 2 else "?"


def _directory_deps(directory: Path, names: set[str]) -> Iterator[Dep]:
    for name in sorted(names):
        path = directory / name
        if not path.is_file():
            continue
        if name == "package.json":
            yield from _node(path)
        elif name == "go.mod":
            yield from _go(path)
        elif name == "Cargo.toml":
            yield from _rust(path)
        elif name == "pyproject.toml":
            yield from _pyproject(path)
        elif name == "Pipfile":
            document = read_toml_file(path) or {}
            yield from _py_tables([document.get("packages"), document.get("dev-packages")])
        elif name == "requirements.in" or (
            # A requirements.txt beside a source manifest is its compiled, transitive output.
            name == "requirements.txt"
            and not names & {"requirements.in", "pyproject.toml", "Pipfile"}
        ):
            yield from _requirements(path)
        elif name.endswith(nuget.PROJECT_SUFFIXES):
            yield from _nuget(path)
        elif name in ("action.yml", "action.yaml"):
            yield from _uses(path)
        elif container.is_container_file_name(name, names):
            yield from _images(container._parse_image_refs(path))


def _repo_deps(repo: Path, prune: frozenset[str], patterns: list[str]) -> Iterator[Dep]:
    for directory, names in iter_scanned_dirs(repo, prune=prune, prune_nested_repos=True):
        if _FIXTURE_DIRS & set(directory.relative_to(repo).parts):
            continue
        if workspace_matches_exclude(repo, directory, patterns):
            continue
        yield from _directory_deps(
            directory, {n for n in names if is_under_root(repo, directory / n)}
        )
    for workflow in discover_workflow_files(repo):
        yield from _uses(workflow)
        yield from _images(container._parse_image_refs(workflow))
    yield from _submodules(repo)


def collect(roots: list[str], exclude: list[str] | None = None) -> dict:
    """``{ecosystem: [{package, repos, versions}]}``, most-used package first.

    ``checkouts`` maps each repo to its ``paths``, the names it ``provides`` and its
    ``local`` (path or link) dependencies, each ``{ecosystem: [name]}``.
    """
    kept = _unignored_repos(discover_repos(roots))
    foreign = owned.foreign_repos([Path(r) for r, _ in kept])
    global_exclude = load_global_config().get("exclude")
    named = {str(Path(r).resolve()) for r in roots}
    found: dict[str, dict[str, dict[str, set[str]]]] = {}
    paths: dict[str, set[str]] = {}
    names: dict[str, dict[str, dict[str, set[str]]]] = {}
    for repo_s, prune in kept:
        repo = Path(repo_s)
        if repo in foreign or _FIXTURE_DIRS & set(repo.parts):
            continue
        repo_exclude = load_repo_config(repo).get("exclude")
        patterns = merge_exclude_patterns(exclude, global_exclude, repo_exclude)
        if repo_s not in named and repo_matches_exclude(repo.name, repo_s, patterns):
            continue
        # Two clones of one origin are one repo.
        label = owned.origin_slug(repo) or repo_s
        own = merge_exclude_patterns(None, repo_exclude)
        paths.setdefault(label, set()).add(repo_s)
        for eco, package, spec in _repo_deps(repo, prune, own):
            kind, _, local_eco = eco.rpartition(":")
            if kind:
                by_eco = names.setdefault(label, {}).setdefault(kind, {})
                by_eco.setdefault(local_eco, set()).add(package)
                continue
            found.setdefault(eco, {}).setdefault(package, {}).setdefault(label, set()).add(spec)
    print(f"skipped {len(foreign)} repo(s) not our org or a fork", file=sys.stderr)
    result: dict = {
        eco: [
            {
                "package": package,
                "repos": sorted(users),
                "versions": sorted(set().union(*users.values())),
            }
            for package, users in sorted(packages.items(), key=lambda p: (-len(p[1]), p[0]))
        ]
        for eco, packages in sorted(found.items())
    }
    result["checkouts"] = {
        label: {
            "paths": sorted(at),
            **{
                kind: {e: sorted(n) for e, n in names.get(label, {}).get(kind, {}).items()}
                for kind in ("provides", "local")
            },
        }
        for label, at in sorted(paths.items())
    }
    return result


def _print_table(result: dict[str, list[dict]]) -> None:
    for eco, rows in result.items():
        width = min(column_width([r["package"] for r in rows], "package"), 60)
        print(f"\n{eco} ({len(rows)} packages)")
        print("  ".join([format_cell("package", width), "uses", "versions", "repos"]))
        for r in rows:
            print(
                "  ".join(
                    [
                        format_cell(r["package"], width),
                        str(len(r["repos"])).rjust(4),
                        ", ".join(r["versions"]),
                        ", ".join(r["repos"]),
                    ]
                )
            )


def build_inventory_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="repo-ops inventory",
        description="List every direct dependency in each checkout, by ecosystem (read-only).",
        allow_abbrev=False,
    )
    parser.add_argument("roots", nargs="*", metavar="root", help="Checkouts (default roots).")
    parser.add_argument("--json", action="store_true", dest="json_out")
    parser.add_argument(
        "--filter",
        choices=list(ECO_FILTER_CHOICES),
        dest="eco_filter",
        metavar="ECO",
        help="One ecosystem: " + "|".join(ECO_FILTER_CHOICES) + ".",
    )
    parser.add_argument(
        "--exclude", action="append", dest="exclude_patterns", metavar="PATTERN", help="Skip repos."
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_inventory_parser()
    args = parser.parse_args(argv)
    result = collect(resolve_scan_roots(args.roots or None, parser), args.exclude_patterns)
    checkouts = result.pop("checkouts")
    if args.eco_filter:
        result = {eco: rows for eco, rows in result.items() if eco == args.eco_filter}
    if args.json_out:
        print(json.dumps({**result, "checkouts": checkouts}, indent=2))
    else:
        _print_table(result)
    return 0
