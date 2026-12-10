"""Reading gate's per-gate result entries: one failure rule for a record and an NDJSON run."""

from __future__ import annotations

import json
from typing import Any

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
