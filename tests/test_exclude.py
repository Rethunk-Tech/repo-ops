from pathlib import Path

from repo_ops_core.exclude import (
    filter_repo_paths,
    merge_exclude_patterns,
    repo_matches_exclude,
    workspace_matches_exclude,
)


def test_repo_matches_exclude_supports_substrings_and_globs() -> None:
    assert repo_matches_exclude("org/vendor-repo", "/src/vendor-repo", ["vendor"])
    assert repo_matches_exclude("org/vendor-repo", "/src/vendor-repo", ["org/*"])
    assert not repo_matches_exclude("org/keep-repo", "/src/keep-repo", ["vendor"])


def test_merge_exclude_patterns_unions_cli_and_config() -> None:
    assert merge_exclude_patterns(["cli"], ["config"]) == ["cli", "config"]
    assert merge_exclude_patterns([], ["config"]) == ["config"]
    assert merge_exclude_patterns(None, "config") == ["config"]
    assert merge_exclude_patterns(["cli"], ["repo"], ["global"]) == ["cli", "repo", "global"]
    assert merge_exclude_patterns(["dup"], ["dup"], None) == ["dup"]


def test_filter_repo_paths_returns_kept_paths_and_count(tmp_path: Path) -> None:
    keep = tmp_path / "keep"
    drop = tmp_path / "drop"
    paths = [keep, drop]

    kept, excluded = filter_repo_paths(paths, ["drop"])

    assert kept == [keep]
    assert excluded == 1


def test_workspace_matches_exclude_uses_repo_relative_path() -> None:
    repo = Path("/src/canon")
    assert workspace_matches_exclude(repo, repo / "go/__patterns/go-mod", ["go/__patterns/go-mod"])
    assert workspace_matches_exclude(repo, repo / "go/__patterns/go-mod", ["go/__patterns/*"])
    assert not workspace_matches_exclude(repo, repo / "mobile-api", ["mobile"])
    assert not workspace_matches_exclude(repo, repo, ["*"])


def test_glob_matches_the_repo_directory_name_under_a_relative_label() -> None:
    assert repo_matches_exclude("Org/archived-foo", "/src/Org/archived-foo", ["archived-*"])
    assert not repo_matches_exclude("Org/foo", "/src/Org/foo", ["archived-*"])
