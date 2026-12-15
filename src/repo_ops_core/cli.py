"""CLI helpers shared by repo-ops commands (argparse types, root handling, common flags)."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from repo_ops_core.constants import default_roots
from repo_ops_core.process import configure_logging

_FIND_PREDICATE_TOKENS = frozenset(
    {
        "-name",
        "-type",
        "-prune",
        "-print",
        "-path",
        "-links",
        "-maxdepth",
        "-mindepth",
    }
)

ECO_FILTER_CHOICES = (
    "node",
    "go",
    "rust",
    "py",
    "dotnet",
    "container",
    "actions",
    "submodules",
)
# Plugin dict names minus ecosystems/sweep paths that are not managers.
MANAGER_FILTER_CHOICES = (
    "bun",
    "npm",
    "pnpm",
    "yarn",
    "go",
    "rust",
    "uv",
    "pip-tools",
    "nuget",
)
PLAN_EPILOG = """\
exit codes: 0 nothing to do, 1 drift exists, 2 bad config, 3 plan failed
(a check or lookup failed, or a named root was refused).
Writes $XDG_STATE_HOME/repo-ops/runs/<utc>-plan/{log,report.json}; both paths
are the last line printed. Reference: docs/usage.md.
"""

APPLY_EPILOG = """\
roots:
  omitted  sweep the default roots: dirty repos skipped, failed verify reverted
  named    that checkout, even if dirty (only files apply touched are
           committed, and nothing if one of them held your uncommitted
           edits), refused when other tracked files are dirty;
           failed verify keeps the changes

exit codes: 0 no workspace failed, 1 any workspace, commit or lookup failed or a
named root was refused, 2 bad config.
Writes $XDG_STATE_HOME/repo-ops/runs/<utc>-apply/{log,report.json}; both paths
are the last line printed. Reference: docs/usage.md.
"""


def positive_int(value: str) -> int:
    """Parse a strictly positive integer for argparse ``type=``."""
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {value!r}") from exc
    if n <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return n


def looks_like_find_predicate(value: str) -> bool:
    """True when *value* resembles a find(1) predicate rather than a directory path."""
    text = value.strip()
    if not text:
        return False
    if text.startswith("-"):
        return True
    parts = text.split()
    return any(part in _FIND_PREDICATE_TOKENS for part in parts)


def resolve_scan_roots(
    roots: list[str] | None,
    parser: argparse.ArgumentParser,
) -> list[str]:
    """Resolve roots to absolute paths; reject missing dirs and find-like tokens.

    A root the caller named explicitly must exist — a path that isn't there is a
    typo worth failing on. The built-in defaults are a different case: they
    describe a layout this machine may simply not use, so a missing one is
    skipped rather than fatal, and only an empty result is an error.
    """
    using_defaults = roots is None
    if roots is None:
        roots = default_roots()
    resolved: list[str] = []
    for raw in roots:
        text = raw.strip()
        if not text:
            parser.error("root path must not be empty")
        if looks_like_find_predicate(text):
            parser.error(
                f"root {text!r} looks like a find(1) predicate; "
                "pass an existing directory path only"
            )
        path = Path(text).expanduser().resolve()
        if not path.is_dir():
            if using_defaults:
                continue
            if not path.exists():
                parser.error(f"root does not exist: {path}")
            parser.error(f"root is not a directory: {path}")
        resolved.append(str(path))
    if not resolved and using_defaults:
        parser.error(
            "none of the default roots exist on this machine ("
            + ", ".join(roots)
            + "); pass a directory to scan, e.g. `.` for the current checkout"
        )
    return resolved


def add_scan_arguments(parser: argparse.ArgumentParser) -> None:
    """Flags every root-scanning subcommand shares: roots, --exclude, --jobs, -v."""
    parser.add_argument(
        "roots",
        nargs="*",
        metavar="root",
        help="Checkouts to process (default: the lines of `bosun roots`, else the built-in list).",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        dest="exclude_patterns",
        default=None,
        metavar="PAT",
        help="Skip discovered repos whose label or path matches PAT (substring or glob; repeatable).",
    )
    parser.add_argument(
        "--jobs",
        type=positive_int,
        default=None,
        metavar="N",
        help="Parallel workers (default: max(4, min(8, cpus/4))).",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Echo subprocesses.")


def default_jobs() -> int:
    """Workers for the repo pool, picked at the knee of the throughput curve.

    Total CPU time is near-flat from 2 to 16 workers, so this only decides how
    fast that work is spent. Wall clock falls steeply up to 8 and flattens
    after: on a 32-thread host, 2 workers ran 80% slower than 8 and 4 ran 17%
    slower, while 16 bought 6% for a third more load. The floor matters more
    than the divisor, because gates are mostly serial and too few workers leave
    cores idle.
    """
    return max(4, min(8, (os.cpu_count() or 4) // 4))


def wire_verbose(args: argparse.Namespace) -> None:
    """Turn --verbose into subprocess echo and debug logging."""
    if getattr(args, "verbose", False):
        configure_logging("debug")


def build_upgrade_parser(*, apply: bool) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="repo-ops apply" if apply else "repo-ops plan",
        description=(
            "Update, verify and commit dependencies in each checkout."
            if apply
            else "Preview what apply would change (read-only)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=APPLY_EPILOG if apply else PLAN_EPILOG,
        allow_abbrev=False,
    )
    add_scan_arguments(parser)
    parser.add_argument(
        "--filter",
        choices=list(ECO_FILTER_CHOICES),
        dest="eco_filter",
        metavar="ECO",
        help="One ecosystem: " + "|".join(ECO_FILTER_CHOICES) + ".",
    )
    parser.add_argument(
        "--manager",
        choices=list(MANAGER_FILTER_CHOICES),
        dest="manager_filter",
        metavar="MANAGER",
        help="One manager: " + "|".join(MANAGER_FILTER_CHOICES) + ".",
    )
    if apply:
        parser.add_argument(
            "--no-commit",
            action="store_true",
            help="Leave changes uncommitted (default: one commit per verified repo; never pushes).",
        )
        parser.add_argument(
            "--local-tags",
            action="store_true",
            help="Go: take fleet pins from a sibling clone's newest unpushed tag via a temporary "
            "file proxy (only go.mod/go.sum change; the tags must be pushed from those commits).",
        )
        parser.add_argument(
            "--no-verify",
            action="store_true",
            help="Skip verification (implies --no-commit).",
        )
        parser.add_argument(
            "--retry-failed",
            nargs="?",
            const="",
            default=None,
            metavar="RUN",
            help="Re-run only failed and skipped paths from RUN's report.json "
            "(newest run if RUN is omitted).",
        )
    return parser
