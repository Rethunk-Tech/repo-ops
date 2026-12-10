"""The real gh_fork_lookup, which the autouse fixture in conftest replaces."""

from __future__ import annotations

from pathlib import Path

import pytest

from repo_ops_core.owned import gh_fork_lookup as _real_gh_fork_lookup


def test_gh_fork_lookup_asks_gh_once_then_answers_from_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    gh = bin_dir / "gh"
    gh.write_text(
        f'#!/bin/sh\necho x >> "{calls}"\necho \'{{"data":{{"r0":{{"isFork":true}}}}}}\'\n'
    )
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    assert _real_gh_fork_lookup({"org/repo"}) == {"org/repo": True}
    assert _real_gh_fork_lookup({"org/repo"}) == {"org/repo": True}
    assert len(calls.read_text().splitlines()) == 1


def test_gh_fork_lookup_write_does_not_use_a_fixed_tmp_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text('#!/bin/sh\necho \'{"data":{"r0":{"isFork":true}}}\'\n')
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    # A sibling run holding the fixed name must not break this write.
    (tmp_path / "cache" / "repo-ops" / "forks.tmp").mkdir(parents=True)

    assert _real_gh_fork_lookup({"org/repo"}) == {"org/repo": True}
    assert (tmp_path / "cache" / "repo-ops" / "forks.json").is_file()


def test_gh_fork_lookup_passes_slug_as_variables_and_leaves_unanswered_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    args = tmp_path / "args"
    gh = bin_dir / "gh"
    gh.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{args}"\necho \'{{"data":null}}\'\n')
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    assert _real_gh_fork_lookup({'a"b/c'}) == {}
    lines = args.read_text().splitlines()
    assert 'o0=a"b' in lines
    assert 'a"b' not in lines[lines.index("-f") + 1].split("query=")[-1]
