"""SHA-pinned Actions that cannot be refreshed stay report-only."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

from repo_ops_upgrade.actions import scan_actions

_SHA = "abc1234def5678901234567890abc1234def5678"
_SHA2 = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"


# ---------------------------------------------------------------------------
# (c) Unresolvable SHA: left untouched + still reported
# ---------------------------------------------------------------------------


def _which(name: str) -> str | None:
    return None if name in ("actionlint", "gate") else "/usr/bin/gh"


def test_unresolvable_sha_report_only(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    """SHA with no comment and no tag mapping → reported but file unchanged."""
    wf = write_workflow(
        tmp_path,
        f"jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@{_SHA}\n",
    )
    # Tags exist but none map to our SHA
    tags_proc = make_tags_proc(
        f"v4 {_SHA2}",
        f"v4.2.1 {_SHA2}",
    )
    original = wf.read_text(encoding="utf-8")

    with gh_run(tags_proc), patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        bumps, _ = scan_actions(tmp_path, apply=True)

    checkout = [b for b in bumps if b.action == "actions/checkout"]
    assert len(checkout) == 1
    b = checkout[0]
    assert b.pin == _SHA
    assert b.latest == _SHA  # unchanged
    assert "report only" in (b.detail or "").lower()
    # File must be unchanged
    assert wf.read_text(encoding="utf-8") == original
