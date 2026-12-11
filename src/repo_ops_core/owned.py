"""Only checkouts whose own origin org is ours may be applied to, committed in or pushed."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from repo_ops_core.config import ConfigError, global_config_path, load_global_config
from repo_ops_core.exclude import merge_exclude_patterns, repo_matches_exclude
from repo_ops_core.filesystem import cache_dir, read_json_file, write_json_atomic
from repo_ops_core.gh import run_gh
from repo_ops_core.git import remote_urls

_SCP_RE = re.compile(r"^(?:[^@/\s]+@)?([^:/\s]+):(?!//)(.+)$")


class _MissingConfig(ConfigError):
    def __init__(self, path: Path) -> None:
        super().__init__(path, "owned_orgs is not set")
        self.args = (f'missing {path}: add owned_orgs = ["<org>"] to that file',)


def owned_orgs() -> set[str]:
    """Lowercase allow-list from global config ``owned_orgs``; no key, no owned org."""
    configured = load_global_config().get("owned_orgs")
    if configured is None:
        path = global_config_path()
        raise ConfigError(path, "owned_orgs is not set") if path.exists() else _MissingConfig(path)
    return {str(o).lower() for o in configured}


def adopted_repos() -> set[str]:
    """Lowercase ``org/repo`` slugs from global config ``adopted``: forks swept like our own."""
    configured = load_global_config().get("adopted")
    return {str(s).lower() for s in configured} if isinstance(configured, list) else set()


def _origin(repo: Path) -> tuple[str, list[str]] | None:
    """Host and path segments (lowercase) of *repo*'s origin URL, or None with no origin."""
    url = remote_urls(repo).get("origin", "")
    if not url:
        return None
    if m := _SCP_RE.match(url):
        host, path = m.group(1), m.group(2)
    else:
        parsed = urlsplit(url)
        host, path = parsed.hostname or "", parsed.path
    host = host.lower()
    parts = [p for p in path.split("/") if p]
    if host in ("dev.azure.com", "ssh.dev.azure.com"):
        if parts[:1] == ["v3"]:
            parts = parts[1:]
    elif host != "github.com":
        return host, []
    return host, [p.lower() for p in parts]


def _org_of(origin: tuple[str, list[str]] | None) -> str | None:
    if origin is None:
        return None
    return origin[1][0] if origin[1] else ""


def _slug_of(origin: tuple[str, list[str]] | None) -> str:
    parts = (origin or ("", []))[1]
    return "/".join(parts[:2]).removesuffix(".git") if len(parts) >= 2 else ""


def origin_org(repo: Path) -> str | None:
    """Org (or Azure DevOps namespace) of *repo*'s ``remote.origin.url``, lowercase."""
    return _org_of(_origin(repo))


def origin_slug(repo: Path) -> str:
    """``org/repo`` of *repo*'s origin, lowercase, without ``.git``; empty when unknown."""
    return _slug_of(_origin(repo))


def _fork_cache() -> Path:
    return cache_dir() / "forks.json"


def gh_fork_lookup(slugs: set[str]) -> dict[str, bool]:
    """Whether GitHub says each ``org/repo`` is a fork; a slug gh cannot answer for is absent
    (callers must then treat it as foreign).

    Whether a repo is a fork never changes, so every answer is kept on disk and
    one aliased query asks for the rest.
    """
    cache_path = _fork_cache()
    known: dict[str, bool] = read_json_file(cache_path) or {}
    todo = sorted(s for s in slugs if s not in known)
    if todo:
        params = "".join(f"$o{i}: String!, $n{i}: String!, " for i in range(len(todo)))
        fields = " ".join(
            f"r{i}: repository(owner: $o{i}, name: $n{i}) {{ isFork }}" for i in range(len(todo))
        )
        variables = [
            arg
            for i, slug in enumerate(todo)
            for arg in ("-f", f"o{i}={slug.split('/')[0]}", "-f", f"n{i}={slug.split('/')[1]}")
        ]
        proc = run_gh(
            ["api", "graphql", "-f", f"query=query({params}) {{ {fields} }}", *variables],
            timeout=60,
        )
        try:
            data = (json.loads(proc.stdout).get("data") or {}) if proc else {}
        except ValueError:
            data = {}
        for i, slug in enumerate(todo):
            node = data.get(f"r{i}")
            if isinstance(node, dict) and isinstance(node.get("isFork"), bool):
                known[slug] = node["isFork"]
        write_json_atomic(cache_path, known)
    return {s: known[s] for s in slugs if s in known}


def foreign_repos(
    repos: list[Path], fork_lookup: Callable[[set[str]], dict[str, bool]] | None = None
) -> dict[Path, str]:
    """Repos a sweep must leave alone, mapped to the reason.

    Not-our-org origins, and forks (an ``upstream`` remote, or a GitHub origin
    GitHub says is a fork) unless the global ``adopted`` list names them. A repo
    with no origin cannot be pushed, so it stays.
    """
    allowed = owned_orgs()
    adopted = adopted_repos()
    ask = fork_lookup or gh_fork_lookup
    out: dict[Path, str] = {}
    undecided: dict[Path, str] = {}
    for repo in repos:
        if not repo.is_dir():
            continue
        origin = _origin(repo)
        org = _org_of(origin)
        slug = _slug_of(origin)
        if org is not None and org not in allowed:
            out[repo] = f"not our org: {repo} ({org or 'unrecognised origin'})"
        elif slug in adopted:
            continue
        elif "upstream" in remote_urls(repo):
            out[repo] = f"fork: {repo}"
        elif slug and origin and origin[0] == "github.com":
            undecided[repo] = slug
    forks = ask(set(undecided.values())) if undecided else {}
    for repo, slug in undecided.items():
        if slug not in forks:
            out[repo] = f"fork status unknown: {repo}"
        elif forks[slug]:
            out[repo] = f"fork: {repo}"
    return out


def filter_owned(repos: list[Path]) -> list[Path]:
    """*repos* minus the ones :func:`foreign_repos` names; each skip is printed."""
    skipped = foreign_repos(repos)
    for reason in skipped.values():
        print(f"skipped: {reason}")
    return [r for r in repos if r not in skipped]


def build_owned_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="repo-ops owned",
        description="Say which checkouts a sweep would touch: ours, or skipped as excluded, "
        "not our org or a fork. Reads the same config as plan and apply.",
        epilog="exit codes: 0 verdicts printed, 2 bad config. Reference: docs/usage.md.",
    )
    parser.add_argument("paths", nargs="+", help="Checkout roots to judge")
    parser.add_argument(
        "--json",
        action="store_true",
        help='Print {"<path>": {"owned": bool, "reason": str|null}} for every path',
    )
    return parser


def main_owned(argv: list[str] | None = None) -> int:
    args = build_owned_parser().parse_args(argv)
    try:
        patterns = merge_exclude_patterns(None, load_global_config().get("exclude"))
        paths = [Path(p) for p in args.paths]
        excluded = {p for p in paths if repo_matches_exclude(str(p), str(p), patterns)}
        not_checkout = {p for p in paths if p not in excluded and not (p / ".git").exists()}
        skipped = foreign_repos([p for p in paths if p not in excluded | not_checkout])
    except ConfigError as exc:
        print(f"repo-ops owned: {exc}", file=sys.stderr)
        return 2
    verdicts: dict[str, dict[str, object]] = {}
    for path in paths:
        if path in excluded:
            reason: str | None = "excluded"
        elif path in not_checkout:
            reason = "not a checkout"
        else:
            reason = skipped.get(path, "").split(":")[0] or None
        verdicts[str(path)] = {"owned": reason is None, "reason": reason}
    if args.json:
        print(json.dumps(verdicts))
    else:
        for path, v in verdicts.items():
            print(f"{'owned' if v['owned'] else 'skipped: ' + str(v['reason'])}\t{path}")
    return 0
