"""An annotated tag resolves to the commit it points at, not its tag object."""

from __future__ import annotations

from unittest.mock import patch

from repo_ops_upgrade.tags import fetch_tag_refs


def test_annotated_tag_resolves_to_its_peeled_commit(make_proc) -> None:
    out = (
        "6b928d8858cd\trefs/tags/v1.24.0\n"
        "6fd43833bb36\trefs/tags/v1.24.0^{}\n"
        "aaaaaaaaaaaa\trefs/tags/v1.25.0\n"
    )
    with patch("subprocess.run", return_value=make_proc(stdout=out)):
        refs = fetch_tag_refs("https://example.invalid/r.git", timeout=5)
    assert refs == [("6fd43833bb36", "v1.24.0"), ("aaaaaaaaaaaa", "v1.25.0")]


def test_ls_remote_lines_with_empty_sha_or_tag_are_dropped(make_proc) -> None:
    out = "\trefs/tags/v1\naaaaaaaaaaaa\trefs/tags/\nbbbbbbbbbbbb\trefs/tags/v2\n"
    with patch("subprocess.run", return_value=make_proc(stdout=out)):
        refs = fetch_tag_refs("https://example.invalid/r.git", timeout=5)
    assert refs == [("bbbbbbbbbbbb", "v2")]
