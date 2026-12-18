"""Tests for SHA-pin digest refresh within a major and cross-major re-pin.

Keeps an action pinned by commit digest (supply-chain hardening) but advances
the SHA to the newest vN.M.P release within its current major — the same kind of
bump Dependabot makes when it security-pins by commit.  It also crosses major
boundaries (Dependabot parity for major-bump PRs).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

from repo_ops_upgrade.actions import scan_actions

# v6.0.2 commit (the current pin) and v6.0.3 commit (the within-major refresh target).
_OLD = "de0fac2e4500dabe0009e67214ff5f5447ce83dd"
_NEW = "11bd71901bbe5b1630ceea73d27597364c9af683"
_OTHER = "ffffffffffffffffffffffffffffffffffffffff"
# v7.0.1 commit — the cross-major target for cross-major tests.
_V7 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


def _which(name: str) -> str | None:
    return None if name in ("actionlint", "gate") else "/usr/bin/gh"


def test_refresh_advances_digest_within_major_and_keeps_comment(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    """# v6 SHA pin at v6.0.2 → digest rewritten to v6.0.3's commit; # v6 preserved."""
    wf = write_workflow(
        tmp_path,
        f"jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@{_OLD}  # v6\n",
    )
    tags_proc = make_tags_proc(
        f"v6.0.3 {_NEW}",
        f"v6.0.2 {_OLD}",
        f"v6.0.1 {_OTHER}",
        f"v6 {_OTHER}",
    )

    with gh_run(tags_proc), patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        bumps, scanned = scan_actions(tmp_path, apply=True)

    assert scanned == 1
    checkout = [b for b in bumps if b.action == "actions/checkout"]
    assert len(checkout) == 1, bumps
    b = checkout[0]
    assert b.pin == _OLD
    assert b.latest == _NEW
    assert "refresh SHA digest to v6.0.3" in (b.detail or "")
    assert "report only" not in (b.detail or "").lower()

    text = wf.read_text(encoding="utf-8")
    assert _NEW in text
    assert _OLD not in text
    assert "# v6" in text  # digest stays pinned; audit hint preserved


def test_refresh_rewrites_exact_comment_to_new_release(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    """# v6.0.2 hint on a within-major refresh to v6.0.3 → # v6.0.3; trailing text kept."""
    wf = write_workflow(
        tmp_path,
        f"jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@{_OLD} #v6.0.2 audited\n",
    )
    tags_proc = make_tags_proc(f"v6.0.3 {_NEW}", f"v6.0.2 {_OLD}", f"v6 {_NEW}")

    with gh_run(tags_proc), patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        scan_actions(tmp_path, apply=True)

    assert wf.read_text(encoding="utf-8").endswith(f"@{_NEW} #v6.0.3 audited\n")


def test_refresh_resolves_major_via_tags_api_without_comment(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    """No # vN comment: the major is resolved from the tags API, then refreshed."""
    wf = write_workflow(
        tmp_path,
        f"jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@{_OLD}\n",
    )
    tags_proc = make_tags_proc(
        f"v6.0.3 {_NEW}",
        f"v6.0.2 {_OLD}",  # current SHA → v6.0.2 → major 6
    )

    with gh_run(tags_proc), patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        bumps, _ = scan_actions(tmp_path, apply=True)

    checkout = [b for b in bumps if b.action == "actions/checkout"]
    assert len(checkout) == 1
    assert checkout[0].latest == _NEW
    assert _NEW in wf.read_text(encoding="utf-8")


def test_refresh_already_current_is_report_only(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    """When the pin is already the newest in-major digest, nothing is rewritten."""
    wf = write_workflow(
        tmp_path,
        f"jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@{_NEW}  # v6\n",
    )
    original = wf.read_text(encoding="utf-8")
    tags_proc = make_tags_proc(
        f"v6.0.3 {_NEW}",  # newest in-major points at the current pin
        f"v6.0.2 {_OLD}",
    )

    with gh_run(tags_proc), patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        bumps, _ = scan_actions(tmp_path, apply=True)

    checkout = [b for b in bumps if b.action == "actions/checkout"]
    assert len(checkout) == 1
    b = checkout[0]
    assert b.latest == _NEW
    assert b.detail == "SHA-pinned; report only"
    assert wf.read_text(encoding="utf-8") == original


def test_refresh_two_part_tags_orders_by_semver_and_rewrites_comment(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    """gh-actions case: v1.10 > v1.9 despite two-part tags; floating v1 still at v1.9.

    The sub-path action's tags are fetched from its owner/repo.
    """
    action = "Rethunk-Tech/gh-actions/setup-go"
    wf = write_workflow(
        tmp_path,
        f"jobs:\n  ci:\n    steps:\n      - uses: {action}@{_OLD} # v1.9\n",
    )
    tags_proc = make_tags_proc(f"v1.10 {_NEW}", f"v1.9 {_OLD}", f"v1.8 {_OTHER}", f"v1 {_OLD}")

    with (
        gh_run(tags_proc) as run_mock,
        patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which),
    ):
        bumps, _ = scan_actions(tmp_path, apply=True)

    assert any("repos/Rethunk-Tech/gh-actions/tags" in c.args[0] for c in run_mock.call_args_list)
    checkout = [b for b in bumps if b.action == action]
    assert len(checkout) == 1, bumps
    assert checkout[0].latest == _NEW
    assert "refresh SHA digest to v1.10" in (checkout[0].detail or "")
    assert wf.read_text(encoding="utf-8").endswith(f"@{_NEW} # v1.10\n")


def test_refresh_mixed_two_and_three_part_tags_picks_highest(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    """v1.10 outranks v1.9.3; a bare floating v1 on a newer commit is never a release."""
    wf = write_workflow(
        tmp_path,
        f"jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@{_OLD} # v1.9.3\n",
    )
    tags_proc = make_tags_proc(
        f"v1 {_V7}", f"v1.9.3 {_OLD}", f"v1.10.0 {_NEW}", f"v1.10 {_NEW}", f"v1.9 {_OTHER}"
    )

    with gh_run(tags_proc), patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        bumps, _ = scan_actions(tmp_path, apply=True)

    checkout = [b for b in bumps if b.action == "actions/checkout"]
    assert checkout[0].latest == _NEW
    assert _NEW in wf.read_text(encoding="utf-8")


def test_refresh_bare_major_only_is_report_only(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    """A floating v1 on a newer commit with no newer vN.M release does not move the pin."""
    wf = write_workflow(
        tmp_path,
        f"jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@{_OLD} # v1.9\n",
    )
    original = wf.read_text(encoding="utf-8")
    tags_proc = make_tags_proc(f"v1 {_NEW}", f"v1.9 {_OLD}")

    with gh_run(tags_proc), patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        bumps, _ = scan_actions(tmp_path, apply=True)

    assert [b.detail for b in bumps if b.action == "actions/checkout"] == [
        "SHA-pinned; report only"
    ]
    assert wf.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------------------
# Cross-major SHA re-pin tests
# ---------------------------------------------------------------------------


def test_cross_major_refresh_latest_updates_sha_and_comment(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    """A v6 SHA pin advances to the v7 digest; # v6 comment → # v7."""
    wf = write_workflow(
        tmp_path,
        f"jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@{_OLD}  # v6\n",
    )
    # _OLD tags as v6.0.2; _V7 is v7.0.1 (the newer major's release).
    tags_proc = make_tags_proc(
        f"v7.0.1 {_V7}",
        f"v7 {_V7}",
        f"v6.0.2 {_OLD}",
        f"v6 {_OTHER}",
    )

    with gh_run(tags_proc), patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        bumps, scanned = scan_actions(
            tmp_path,
            apply=True,
        )

    assert scanned == 1
    checkout = [b for b in bumps if b.action == "actions/checkout"]
    assert len(checkout) == 1, bumps
    b = checkout[0]
    assert b.pin == _OLD
    assert b.latest == _V7
    assert "v6" in (b.detail or "") and "v7" in (b.detail or "")
    assert "cross-major" in (b.detail or "").lower()

    text = wf.read_text(encoding="utf-8")
    assert _V7 in text, "new SHA not written"
    assert _OLD not in text, "old SHA still present"
    assert "# v7" in text, "comment not updated to v7"
    assert "# v6" not in text, "old comment still present"


def test_cross_major_refresh_no_newer_major_exact_tag_stays_within(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    """Bare-major safety: v7 exists but only as bare tag (no v7.M.P) → stay in v6."""
    wf = write_workflow(
        tmp_path,
        f"jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@{_OLD}  # v6\n",
    )
    # v7 has only a bare tag, no vN.M.P release — _highest_exact_digest_in_major returns None.
    tags_proc = make_tags_proc(
        f"v7 {_V7}",
        f"v6.0.3 {_NEW}",
        f"v6.0.2 {_OLD}",
        f"v6 {_OTHER}",
    )

    with gh_run(tags_proc), patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        bumps, _ = scan_actions(
            tmp_path,
            apply=True,
        )

    checkout = [b for b in bumps if b.action == "actions/checkout"]
    assert len(checkout) == 1
    b = checkout[0]
    # Falls back to within-v6 refresh.
    assert b.latest == _NEW
    assert "v6.0.3" in (b.detail or "")
    assert "cross-major" not in (b.detail or "").lower()
    text = wf.read_text(encoding="utf-8")
    assert "# v6" in text
    assert "# v7" not in text


def test_cross_major_refresh_already_current_on_new_major_is_noop(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    """Pin already at v7's digest → already_current short-circuit, report only."""
    wf = write_workflow(
        tmp_path,
        f"jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@{_V7}  # v7\n",
    )
    original = wf.read_text(encoding="utf-8")
    tags_proc = make_tags_proc(
        f"v7.0.1 {_V7}",
        f"v7 {_V7}",
        f"v6.0.2 {_OLD}",
        f"v6 {_OTHER}",
    )

    with gh_run(tags_proc), patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        bumps, _ = scan_actions(
            tmp_path,
            apply=True,
        )

    checkout = [b for b in bumps if b.action == "actions/checkout"]
    assert len(checkout) == 1
    b = checkout[0]
    assert b.detail == "SHA-pinned; report only"
    assert wf.read_text(encoding="utf-8") == original


def test_refresh_never_moves_a_pin_back_to_an_older_release(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    """A pin at v6.0.4 (newer than any tag the stale list has) stays put rather than dropping to v6.0.3."""
    pinned = "cccccccccccccccccccccccccccccccccccccccc"
    wf = write_workflow(
        tmp_path,
        f"jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@{pinned} # v6.0.4\n",
    )
    tags_proc = make_tags_proc(f"v6.0.3 {_NEW}", f"v6.0.2 {_OLD}", f"v6 {_NEW}")

    with gh_run(tags_proc), patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        bumps, _ = scan_actions(tmp_path, apply=True)

    assert pinned in wf.read_text(encoding="utf-8")
    assert not [b for b in bumps if b.action == "actions/checkout" and b.latest == _NEW], bumps


def test_refresh_never_repins_a_release_to_a_prerelease(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    """A newer rc in the pin's major, or an rc-only next major, is not a release to pin."""
    wf = write_workflow(
        tmp_path,
        f"jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@{_OLD}  # v6.0.2\n",
    )
    tags_proc = make_tags_proc(
        f"v7.0.0-beta.1 {_V7}",
        f"v6.1.0-rc.1 {_NEW}",
        f"v6.0.2 {_OLD}",
        f"v6 {_OLD}",
    )

    with gh_run(tags_proc), patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        bumps, _ = scan_actions(tmp_path, apply=True)

    text = wf.read_text(encoding="utf-8")
    assert _OLD in text, bumps
    assert _NEW not in text and _V7 not in text


def test_truncated_graphql_page_falls_back_to_rest_for_an_unlisted_sha(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    """A SHA pin with no # vN hint that is past the GraphQL page resolves over REST."""
    from repo_ops_upgrade import actions as actions_mod

    wf = write_workflow(
        tmp_path, f"jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@{_OLD}\n"
    )
    page = actions_mod._tag_info_from_pairs([("v7.0.1", _V7)], truncated=True)
    cache: dict = {"actions/checkout": page}
    rest = make_tags_proc(f"v7.0.1 {_V7}", f"v6.0.3 {_NEW}", f"v6.0.2 {_OLD}")

    with gh_run(rest) as run, patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        scan_actions(tmp_path, apply=False, tag_cache=cache)

    assert run.called
    assert cache["actions/checkout"]["truncated"] is False
    assert _OLD in cache["actions/checkout"]["sha_to_tags"]
    assert wf.read_text(encoding="utf-8").count(_OLD) == 1


def test_truncated_tag_page_paginates_once_for_repeated_pins(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any, gh_run: Any
) -> None:
    from repo_ops_upgrade import actions as actions_mod

    write_workflow(
        tmp_path,
        "jobs:\n  ci:\n    steps:\n"
        "      - uses: actions/checkout@v6\n"
        "      - uses: actions/checkout@v6\n",
    )
    # A prerelease-only page resolves no digest, so both pins reach the tag-normalize fallback.
    page = actions_mod._tag_info_from_pairs([("v7.0.0-beta.1", _V7)], truncated=True)
    cache: dict = {"actions/checkout": page}
    rest = make_tags_proc(
        f"v7.0.0-beta.1 {_V7}",
        f"v6.0.3 {_NEW}",
        f"v6.0.2 {_OLD}",
        f"v6 {_OLD}",
    )

    with gh_run(rest) as run, patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which):
        scan_actions(tmp_path, apply=False, tag_cache=cache)

    assert run.call_count == 1
    assert cache["actions/checkout"]["truncated"] is False
