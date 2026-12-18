"""Tests for pinning a floating tag Action (@vN or @vN.M.P) to a commit SHA."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

from _helpers import actions_run

from repo_ops_upgrade.actions import scan_actions

_V7_0_1 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
_V7_0_0 = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
_V8_0_0 = "dddddddddddddddddddddddddddddddddddddddd"


def _which(name: str) -> str | None:
    return None if name in ("actionlint", "gate") else "/usr/bin/gh"


def test_pin_sha_bare_major_tag_pins_to_highest_exact_release_no_prior_comment(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    """@v7 with no comment at all -> SHA of v7.0.1, with a new # v7.0.1 comment added."""
    wf = write_workflow(tmp_path, "jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@v7\n")
    tags_proc = make_tags_proc(
        f"v7.0.1 {_V7_0_1}",
        f"v7.0.0 {_V7_0_0}",
        f"v7 {_V7_0_1}",
    )

    with gh_run(tags_proc), patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        bumps, scanned = scan_actions(tmp_path, apply=True)

    assert scanned == 1
    checkout = [b for b in bumps if b.action == "actions/checkout"]
    assert len(checkout) == 1, bumps
    b = checkout[0]
    assert b.pin == "v7"
    assert b.latest == _V7_0_1
    assert "pin floating v7 to SHA" in (b.detail or "")

    text = wf.read_text(encoding="utf-8")
    assert f"@{_V7_0_1}" in text
    assert "@v7\n" not in text
    assert "# v7.0.1" in text


def test_pin_sha_exact_tag_pins_to_own_sha_and_replaces_no_comment(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    """@v7.0.0 with an existing (different) comment -> SHA pin, comment replaced."""
    wf = write_workflow(
        tmp_path,
        "jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@v7.0.0  # stale note\n",
    )
    tags_proc = make_tags_proc(f"v7.0.1 {_V7_0_1}", f"v7.0.0 {_V7_0_0}")

    with gh_run(tags_proc), patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        bumps, _ = scan_actions(tmp_path, apply=True)

    checkout = [b for b in bumps if b.action == "actions/checkout"]
    assert len(checkout) == 1
    # Stays within v7 (the pin's own major); resolves to the highest exact
    # release in that major, the same as a digest refresh.
    assert checkout[0].latest == _V7_0_1

    text = wf.read_text(encoding="utf-8")
    assert f"@{_V7_0_1}" in text
    assert "# v7.0.1" in text
    assert "stale note" not in text


def test_pin_sha_crosses_majors(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    wf = write_workflow(tmp_path, "jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@v7\n")
    tags_proc = make_tags_proc(
        f"v8.0.0 {_V8_0_0}",
        f"v8 {_V8_0_0}",
        f"v7.0.1 {_V7_0_1}",
        f"v7 {_V7_0_1}",
    )

    with gh_run(tags_proc), patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        bumps, _ = scan_actions(tmp_path, apply=True)

    checkout = [b for b in bumps if b.action == "actions/checkout"]
    assert len(checkout) == 1
    assert checkout[0].latest == _V8_0_0

    text = wf.read_text(encoding="utf-8")
    assert f"@{_V8_0_0}" in text
    assert "# v8.0.0" in text


def test_pin_sha_no_exact_release_in_major_falls_back_to_tag_normalize(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    """Only a bare v7 tag exists (no vN.M.P release) -> can't compute a digest;
    falls through to the existing tag-normalize path instead of crashing/no-op."""
    wf = write_workflow(
        tmp_path,
        "jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@v7.0.0\n",
    )
    tags_proc = make_tags_proc(f"v7 {_V7_0_1}")  # no vN.M.P release at all

    with gh_run(tags_proc), patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        bumps, _ = scan_actions(tmp_path, apply=True)

    checkout = [b for b in bumps if b.action == "actions/checkout"]
    assert len(checkout) == 1
    # No SHA digest available in-major -> stays tag-pinned (normalize path).
    assert "pin floating" not in (checkout[0].detail or "")
    text = wf.read_text(encoding="utf-8")
    assert _V7_0_1 not in text


def test_pin_sha_under_a_hold_advances_to_the_highest_allowed_major(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any
) -> None:
    """A newest major over the ceiling must not leave an exact tag loosened or a pin stale."""
    from repo_ops_core.holds import HoldRule

    wf = write_workflow(
        tmp_path,
        "jobs:\n  ci:\n    steps:\n      - uses: actions/cache@v4.0.0\n"
        f"      - uses: actions/upload-artifact@{_V7_0_0} # v4.4.0\n",
    )
    tags_proc = make_tags_proc(
        f"v8.0.0 {_V8_0_0}",
        f"v8 {_V8_0_0}",
        f"v4.6.2 {_V7_0_1}",
        f"v4.4.0 {_V7_0_0}",
        f"v4.0.0 {'e' * 40}",
    )
    rule = HoldRule(package="x", max_version="4")

    with (
        patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which),
        actions_run(return_value=tags_proc),
        patch("repo_ops_upgrade.actions._resolve_actions_hold", return_value=rule),
    ):
        scan_actions(tmp_path, apply=True)

    text = wf.read_text(encoding="utf-8")
    assert f"actions/cache@{_V7_0_1}" in text and "actions/cache@v4" not in text
    assert f"actions/upload-artifact@{_V7_0_1} # v4.6.2" in text
