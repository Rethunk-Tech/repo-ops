"""Reading gate's per-gate result entries: one failure rule for a record and an NDJSON run."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from repo_ops_core.owned import adopted_repos, origin_slug
from repo_ops_core.process import run


def trust_flags(repo: Path) -> list[str]:
    """``--trust`` for an adopted repo: gate refuses a foreign origin without a ``.gate.toml``.

    Only repos the operator listed in ``adopted`` get it; an unknown foreign repo stays refused.
    """
    return ["--trust"] if origin_slug(repo) in adopted_repos() else []


def push_gate_flags(repo: Path) -> list[str]:
    """The flags ``rgit land`` gates with before a push: ``--fuzz``, and ``--isolate`` where a pre-push hook exists.

    gate reuses only a pass that ran with the same flags, so a run without them leaves the push to gate
    the identical tree a second time.
    """
    try:
        hook = run(
            ["git", "rev-parse", "--path-format=absolute", "--git-path", "hooks/pre-push"],
            repo,
            timeout=30,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        hook = ""
    return [
        *trust_flags(repo),
        "--fuzz",
        *(["--isolate"] if hook and Path(hook).is_file() else []),
    ]


# Status words that mean the gate did not pass. A fail-fast ``cancelled`` gate is
# not the failure, and an ``allowed`` gate may fail.
RECORD_FAILURES = frozenset({"fail", "timeout", "interrupted", "not-found", "error"})


def is_failed_gate(entry: object) -> bool:
    """Whether a gate entry (a record ``gates`` item or an NDJSON line) is a real failure."""
    return (
        isinstance(entry, dict)
        and entry.get("status") in RECORD_FAILURES
        and entry.get("allowed") is not True
    )


def ndjson_failures(stdout: str) -> list[dict[str, Any]]:
    """Failed gate entries from ``gate --ndjson`` output; lines that are not entries are ignored."""
    failed: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if is_failed_gate(entry):
            failed.append(entry)
    return failed
