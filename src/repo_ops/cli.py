"""repo-ops dispatcher: plan, apply, gates, dependabot."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from repo_ops_core.process import GATE_MEMORY_DEFAULT, _no_expand_flag, scope_prefix


def _lazy(module: str, attr: str, **fixed: object) -> Callable[..., Any]:
    """Import *module* on first call so `--version` and `--help` skip the subcommand packages."""

    def call(*args: object) -> Any:
        return getattr(importlib.import_module(module), attr)(*args, **fixed)

    return call


@dataclass(frozen=True)
class _Subcommand:
    """One dispatcher row: handler + parser-builder + help text, co-located
    so adding a subcommand can't add a handler without its help builder."""

    handler: Callable[[list[str] | None], int | None]
    help_builder: Callable[[], argparse.ArgumentParser]
    help_text: str


_SUBCOMMANDS: dict[str, _Subcommand] = {
    "plan": _Subcommand(
        _lazy("repo_ops_upgrade.run", "main_plan"),
        _lazy("repo_ops_core.cli", "build_upgrade_parser", apply=False),
        "Upgrade plan: deps + Actions + remediations (read-only)",
    ),
    "apply": _Subcommand(
        _lazy("repo_ops_upgrade.run", "main_apply"),
        _lazy("repo_ops_core.cli", "build_upgrade_parser", apply=True),
        "Update, verify and commit dependencies",
    ),
    "gates": _Subcommand(
        _lazy("repo_ops_gates.gates", "main_gates"),
        _lazy("repo_ops_gates.gates", "build_gates_parser"),
        "Run every repo's own gate across the fleet; exits non-zero on any failure",
    ),
    "dependabot": _Subcommand(
        _lazy("repo_ops_dependabot.dependabot", "main"),
        _lazy("repo_ops_dependabot.dependabot", "build_dependabot_parser"),
        "List superseded Dependabot PRs; --close closes them",
    ),
    "inventory": _Subcommand(
        _lazy("repo_ops_upgrade.inventory", "main"),
        _lazy("repo_ops_upgrade.inventory", "build_inventory_parser"),
        "List every direct dependency across checkouts, by ecosystem (read-only)",
    ),
    "owned": _Subcommand(
        _lazy("repo_ops_core.owned", "main_owned"),
        _lazy("repo_ops_core.owned", "build_owned_parser"),
        "Say which checkouts a sweep touches or skips (excluded, not our org, fork)",
    ),
    "report": _Subcommand(
        _lazy("repo_ops_upgrade.run", "main_report"),
        _lazy("repo_ops_upgrade.run", "build_report_parser"),
        "Print failed, skipped and held packages from a run (read-only)",
    ),
}

_REGISTER_COMMANDS = frozenset({"plan", "apply"})


def _resolve_version() -> str:
    """Installed repo-ops version, plus the git commit when installed from a VCS URL."""
    import importlib.metadata

    try:
        dist = importlib.metadata.distribution("repo-ops")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"
    try:
        commit = json.loads(dist.read_text("direct_url.json") or "{}").get("vcs_info", {})
        sha = str(commit.get("commit_id", ""))[:7]
    except ValueError:
        sha = ""
    return f"{dist.version} ({sha})" if sha else dist.version


_TOP_LEVEL_DESCRIPTION = """\
Dependency maintenance for local checkouts (plan, apply, gates, dependabot, inventory, owned, report).

When no root is passed, subcommands scan the default roots
(see repo-ops plan --help).
"""

_TOP_LEVEL_EPILOG = """\
examples:
  repo-ops apply
  repo-ops apply /path/to/checkout
  repo-ops apply --retry-failed
  repo-ops plan /path/to/checkout
  repo-ops report
  repo-ops inventory --filter go
  repo-ops dependabot --close

Use repo-ops <subcommand> --help for all flags on that subcommand.
"""


def _wants_subcommand_help(remainder: list[str]) -> bool:
    return remainder in (["--help"], ["-h"])


# Sweeps that run every checkout's package managers, linters and tests: their memory, page cache and
# socket buffers otherwise land in the caller's cgroup (an agent session's cap), so they get their own.
_SCOPED_COMMANDS = frozenset({"plan", "apply", "gates"})


def _in_own_scope() -> bool:
    try:
        cgroup = Path("/proc/self/cgroup").read_text()
    except OSError:
        return True
    return "/repo-ops-" in cgroup


def _scope_argv(argv: list[str]) -> list[str] | None:
    """The argv that re-runs this command in its own memory-capped user scope, or None to run in place."""
    if not argv or argv[0] not in _SCOPED_COMMANDS or _in_own_scope():
        return None
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").strip():
        return None
    extra = ["--collect", f"--unit=repo-ops-{os.getpid()}"]
    if _no_expand_flag():  # the same systemd generation takes OOMPolicy on a scope
        # systemd's default stops the whole scope with the killed process, leaving every repo half
        # applied; surviving fails that one gate, which is reverted and retried alone.
        extra += ["-p", "OOMPolicy=continue"]
    return [
        *scope_prefix(GATE_MEMORY_DEFAULT, extra=extra),
        sys.executable,
        "-m",
        "repo_ops.cli",
        *argv,
    ]


def main(argv: list[str] | None = None) -> int:
    # Only the console entry (argv None) re-execs; a caller passing argv runs in its own process.
    scoped = _scope_argv(sys.argv[1:]) if argv is None else None
    if scoped is not None:
        try:
            return subprocess.run(scoped, check=False).returncode
        except FileNotFoundError:
            pass
    # Parallel workers run `git status` in umbrella repos while sibling workers
    # `git add` in their submodules; status's opportunistic index refresh
    # recurses into submodules and takes their index.lock, failing the add
    # (27/300 adds in a local repro, 0/300 with this set). Inherited by every
    # git subprocess, including ones gates spawn.
    os.environ.setdefault("GIT_OPTIONAL_LOCKS", "0")
    if (
        argv is not None
        and len(argv) >= 2
        and argv[0] in _SUBCOMMANDS
        and _wants_subcommand_help(argv[1:])
    ):
        _SUBCOMMANDS[argv[0]].help_builder().print_help()
        return 0

    parser = argparse.ArgumentParser(
        prog="repo-ops",
        description=_TOP_LEVEL_DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_TOP_LEVEL_EPILOG,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"repo-ops {_resolve_version()}",
        help="Print the repo-ops version and exit.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name, sc in _SUBCOMMANDS.items():
        # add_help=False: delegate --help to the full subcommand parser so flags
        # and roots are documented; parse_known_args forwards real argv.
        sub.add_parser(name, help=sc.help_text, add_help=False)

    args, remainder = parser.parse_known_args(argv)
    if _wants_subcommand_help(remainder):
        _SUBCOMMANDS[args.command].help_builder().print_help()
        return 0

    if args.command in _REGISTER_COMMANDS:
        from repo_ops._register import register_all

        register_all()

    handler = _SUBCOMMANDS[args.command].handler
    # Forward the remainder as-is (possibly an empty list). Using `remainder or
    # None` would pass None for a bare subcommand (e.g. `repo-ops plan`), and the
    # handler's argparse then falls back to sys.argv[1:] — re-consuming the
    # subcommand token "plan" as a positional root. Passing [] lets defaults
    # (the default roots) apply correctly.
    code = handler(remainder)
    return 0 if code is None else code


if __name__ == "__main__":
    sys.exit(main())
