"""Canary holds for unproven Rethunk-Tech/gh-actions tags."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from _helpers import actions_run

from repo_ops_upgrade import actions as actions_mod
from repo_ops_upgrade.actions import prefetch_tag_info, scan_actions

# conftest stubs actions.prefetch_tag_info; this reference is the real one.

_OLD = "de0fac2e4500dabe0009e67214ff5f5447ce83dd"
_NEW = "11bd71901bbe5b1630ceea73d27597364c9af683"
_CHECKOUT_OLD = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
_CHECKOUT_NEW = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
_GH = "Rethunk-Tech/gh-actions"
_TAG = "v1.31"


def _which(name: str) -> str | None:
    return "/usr/bin/gh" if name == "gh" else None


@pytest.fixture
def run_for_tags(make_tags_proc: Any) -> Callable[..., Any]:
    def _run(cmd: list[str], *_args: object, **_kwargs: object) -> Any:
        joined = " ".join(cmd)
        if f"repos/{_GH}/tags" in joined:
            return make_tags_proc(f"{_TAG} {_NEW}", f"v1.30 {_OLD}", "v1 {_NEW}")
        if "repos/actions/checkout/tags" in joined:
            return make_tags_proc(
                f"v6.0.3 {_CHECKOUT_NEW}", f"v6.0.2 {_CHECKOUT_OLD}", f"v6 {_CHECKOUT_NEW}"
            )
        return MagicMock(returncode=0, stdout="", stderr="")

    return _run


@pytest.fixture(autouse=True)
def _isolate_canary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("HOME", str(tmp_path / "no-home"))
    actions_mod._reset_canary_sweep()
    yield
    actions_mod._reset_canary_sweep()


def test_unproven_gh_actions_tag_canaries_first_repo_and_holds_rest(
    tmp_path: Path, write_workflow: Any, run_for_tags: Any
) -> None:
    alpha = tmp_path / "alpha"
    beta = tmp_path / "beta"
    alpha_wf = write_workflow(
        alpha,
        f"jobs:\n  ci:\n    steps:\n      - uses: {_GH}@{_OLD}  # v1.30\n",
    )
    beta_wf = write_workflow(
        beta,
        f"jobs:\n  ci:\n    steps:\n"
        f"      - uses: {_GH}@{_OLD}  # v1.30\n"
        f"      - uses: actions/checkout@{_CHECKOUT_OLD}  # v6.0.2\n",
    )

    with (
        patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which),
        actions_run(side_effect=run_for_tags),
        patch("repo_ops_upgrade.actions._gate_policy_findings", return_value={}),
    ):
        scan_actions(alpha, apply=True)
        beta_bumps, _ = scan_actions(beta, apply=True)

    assert _NEW in alpha_wf.read_text(encoding="utf-8")
    beta_text = beta_wf.read_text(encoding="utf-8")
    assert _OLD in beta_text
    assert _NEW not in beta_text
    assert _CHECKOUT_NEW in beta_text
    held = [b for b in beta_bumps if b.detail and "held for canary (alpha)" in b.detail]
    assert [b.latest for b in held] == [_TAG]


def test_proven_gh_actions_tag_bumps_every_repo(
    tmp_path: Path, write_workflow: Any, run_for_tags: Any
) -> None:
    state = tmp_path / "xdg-state" / "repo-ops"
    state.mkdir(parents=True)
    (state / "gh-actions-proven.json").write_text(json.dumps({"proven": [_TAG]}), encoding="utf-8")
    alpha_wf = write_workflow(
        tmp_path / "alpha",
        f"jobs:\n  ci:\n    steps:\n      - uses: {_GH}@{_OLD}  # v1.30\n",
    )
    beta_wf = write_workflow(
        tmp_path / "beta",
        f"jobs:\n  ci:\n    steps:\n      - uses: {_GH}@{_OLD}  # v1.30\n",
    )

    with (
        patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which),
        actions_run(side_effect=run_for_tags),
        patch("repo_ops_upgrade.actions._gate_policy_findings", return_value={}),
    ):
        scan_actions(tmp_path / "alpha", apply=True)
        scan_actions(tmp_path / "beta", apply=True)

    assert _NEW in alpha_wf.read_text(encoding="utf-8")
    assert _NEW in beta_wf.read_text(encoding="utf-8")


def _gh_run_list(runs: list[dict[str, str]]) -> MagicMock:
    return MagicMock(returncode=0, stdout=json.dumps(runs), stderr="")


@pytest.mark.parametrize(
    ("runs", "green"),
    [
        # CodeQL and Scorecard passed while CI failed on the same SHA.
        (
            [
                {"conclusion": "success", "headSha": _NEW, "workflowName": "CodeQL"},
                {"conclusion": "success", "headSha": _NEW, "workflowName": "Scorecard"},
                {"conclusion": "failure", "headSha": _NEW, "workflowName": "CI"},
            ],
            False,
        ),
        # Only security workflows ran.
        ([{"conclusion": "success", "headSha": _NEW, "workflowName": "CodeQL"}], False),
        # CI passed but another run on the SHA was cancelled.
        (
            [
                {"conclusion": "success", "headSha": _NEW, "workflowName": "CI"},
                {"conclusion": "cancelled", "headSha": _NEW, "workflowName": "Release"},
            ],
            False,
        ),
        ([{"conclusion": "success", "headSha": _NEW, "workflowName": "CI"}], True),
    ],
)
def test_ci_green_needs_a_non_security_success_and_no_failure(
    tmp_path: Path, runs: list[dict[str, str]], green: bool
) -> None:
    with (
        patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which),
        actions_run(return_value=_gh_run_list(runs)),
        patch("repo_ops_upgrade.actions._repo_slug", return_value="Rethunk-Tech/x"),
        patch("repo_ops_upgrade.actions._default_branch", return_value="main"),
        patch("repo_ops_upgrade.actions._commit_gh_actions_tags", return_value={_TAG}),
    ):
        assert (_TAG in actions_mod._ci_green_gh_actions_tags(tmp_path)) is green


def test_a_dirty_skipped_repo_is_not_the_canary(
    tmp_path: Path,
    init_git_repo,
    monkeypatch: pytest.MonkeyPatch,
    write_workflow: Any,
    run_for_tags: Any,
) -> None:
    from repo_ops_upgrade.run import main_apply

    pinned = f"jobs:\n  ci:\n    steps:\n      - uses: {_GH}@{_OLD}  # v1.30\n"
    wfs = {}
    for name in ("alpha", "beta"):
        repo = tmp_path / "fleet" / name
        init_git_repo(repo)
        wfs[name] = write_workflow(repo, pinned)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "wf"], check=True)
    (tmp_path / "fleet" / "alpha" / "notes.txt").write_text("operator work\n")
    monkeypatch.setattr("repo_ops_core.cli.default_roots", lambda: [str(tmp_path / "fleet")])

    with (
        patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which),
        actions_run(side_effect=run_for_tags),
        patch("repo_ops_upgrade.actions._gate_policy_findings", return_value={}),
    ):
        main_apply(["--no-commit"])

    assert _OLD in wfs["alpha"].read_text(encoding="utf-8")
    assert _NEW in wfs["beta"].read_text(encoding="utf-8")


def test_green_ci_records_every_tag_pinned_and_unproven_newest_falls_back_to_proven(
    tmp_path: Path, write_workflow: Any
) -> None:
    state = tmp_path / "xdg-state" / "repo-ops"
    state.mkdir(parents=True)
    (state / "gh-actions-proven.json").write_text(
        json.dumps({"proven": ["v1.30"]}), encoding="utf-8"
    )
    green_repo = tmp_path / "green"
    write_workflow(green_repo, f"jobs:\n  ci:\n    steps:\n      - uses: {_GH}@{_OLD}  # v1.31\n")
    runs = [{"conclusion": "success", "headSha": _NEW, "workflowName": "CI"}]
    with (
        patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which),
        actions_run(return_value=_gh_run_list(runs)),
        patch("repo_ops_upgrade.actions._repo_slug", return_value="Rethunk-Tech/x"),
        patch("repo_ops_upgrade.actions._default_branch", return_value="main"),
        patch(
            "repo_ops_upgrade.actions._commit_gh_actions_tags",
            return_value={"v1.31", "v1.32"},
        ),
    ):
        actions_mod._prove_latest_gh_actions_tag([green_repo])
    assert actions_mod._proven_tags() >= {"v1.30", "v1.31", "v1.32"}


def test_non_canary_repo_advances_to_highest_proven_tag_below_unproven_newest(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any
) -> None:
    state = tmp_path / "xdg-state" / "repo-ops"
    state.mkdir(parents=True)
    (state / "gh-actions-proven.json").write_text(
        json.dumps({"proven": ["v1.30", "v1.31"]}), encoding="utf-8"
    )
    mid = "cccccccccccccccccccccccccccccccccccccccc"
    new = "dddddddddddddddddddddddddddddddddddddddd"

    def run_tags(cmd: list[str], *_a: object, **_k: object) -> MagicMock:
        if f"repos/{_GH}/tags" in " ".join(cmd):
            return make_tags_proc(f"v1.32 {new}", f"v1.31 {mid}", f"v1.30 {_OLD}")
        return MagicMock(returncode=0, stdout="", stderr="")

    wfs = {
        n: write_workflow(
            tmp_path / n,
            f"jobs:\n  ci:\n    steps:\n      - uses: {_GH}@{_OLD}  # v1.30\n",
        )
        for n in ("alpha", "beta")
    }
    with (
        patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which),
        actions_run(side_effect=run_tags),
        patch("repo_ops_upgrade.actions._gate_policy_findings", return_value={}),
    ):
        scan_actions(tmp_path / "alpha", apply=True)
        scan_actions(tmp_path / "beta", apply=True)
    assert new in wfs["alpha"].read_text(encoding="utf-8")
    assert mid in wfs["beta"].read_text(encoding="utf-8")


def _held_setup(
    tmp_path: Path, pins: dict[str, str], make_tags_proc: Any, write_workflow: Any
) -> tuple[dict[str, Path], Callable[..., MagicMock]]:
    state = tmp_path / "xdg-state" / "repo-ops"
    state.mkdir(parents=True)
    (state / "gh-actions-proven.json").write_text(
        json.dumps({"proven": ["v1.30", "v1.31"]}), encoding="utf-8"
    )
    mid = "cccccccccccccccccccccccccccccccccccccccc"
    new = "dddddddddddddddddddddddddddddddddddddddd"
    shas = {"v1.30": _OLD, "v1.31": mid}

    def run_tags(cmd: list[str], *_a: object, **_k: object) -> MagicMock:
        if f"repos/{_GH}/tags" in " ".join(cmd):
            return make_tags_proc(f"v1.32 {new}", f"v1.31 {mid}", f"v1.30 {_OLD}")
        return MagicMock(returncode=0, stdout="", stderr="")

    repos = {}
    for name, tag in pins.items():
        write_workflow(
            tmp_path / name,
            f"jobs:\n  ci:\n    steps:\n      - uses: {_GH}@{shas[tag]}  # {tag}\n",
        )
        repos[name] = tmp_path / name
    return repos, run_tags


def test_single_clone_non_canary_reports_unproven_tag_held(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any
) -> None:
    repos, run_tags = _held_setup(tmp_path, {"beta": "v1.31"}, make_tags_proc, write_workflow)
    with (
        patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which),
        actions_run(side_effect=run_tags),
        patch("repo_ops_upgrade.actions._gate_policy_findings", return_value={}),
    ):
        actions_mod._designate_canary([repos["beta"]], fleet=False)
        bumps, _ = scan_actions(repos["beta"], apply=False)
    assert [b.latest for b in bumps] == ["v1.32"]
    assert "v1.32 held for canary" in (bumps[0].detail or "")


def test_fleet_apply_names_hold_for_non_canary_on_proven_tag(
    tmp_path: Path, make_tags_proc: Any, write_workflow: Any
) -> None:
    repos, run_tags = _held_setup(
        tmp_path, {"alpha": "v1.30", "beta": "v1.31"}, make_tags_proc, write_workflow
    )
    with (
        patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which),
        actions_run(side_effect=run_tags),
        patch("repo_ops_upgrade.actions._gate_policy_findings", return_value={}),
    ):
        actions_mod._designate_canary(list(repos.values()), fleet=True)
        scan_actions(repos["alpha"], apply=True)
        bumps, _ = scan_actions(repos["beta"], apply=True)
    assert [b.detail for b in bumps if b.detail and "held for canary (" in b.detail]
    assert not [b for b in bumps if b.detail == "SHA-pinned; report only"]


def test_state_dir_follows_gate_rule(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", "relative")
    monkeypatch.delenv("GATE_STATE_DIR", raising=False)
    assert actions_mod._state_dir() == tmp_path / "home" / ".local" / "state" / "repo-ops"
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    assert actions_mod._state_dir() == tmp_path / "xdg" / "repo-ops"
    monkeypatch.setenv("GATE_STATE_DIR", str(tmp_path / "gate"))
    assert actions_mod._state_dir() == tmp_path / "gate" / "repo-ops"


def test_save_proven_tags_keeps_tags_another_process_proved() -> None:
    actions_mod._save_proven_tags({"v1.1"})
    actions_mod._CANARY_SWEEP["proven"] = {"v1.2"}  # this process never saw v1.1
    actions_mod._save_proven_tags({"v1.2"})

    assert json.loads(actions_mod._proven_tags_path().read_text())["proven"] == ["v1.1", "v1.2"]


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (OSError("no git"), "main"),
        (subprocess.TimeoutExpired("git", 10), "main"),
        (MagicMock(returncode=1, stdout="", stderr=""), "main"),
        (MagicMock(returncode=0, stdout="origin/trunk\n", stderr=""), "trunk"),
    ],
)
def test_default_branch_falls_back_to_main(tmp_path: Path, outcome: object, expected: str) -> None:
    effect = (
        {"side_effect": outcome}
        if isinstance(outcome, BaseException)
        else {"return_value": outcome}
    )
    with patch("repo_ops_upgrade.actions.run_git", **effect):
        assert actions_mod._default_branch(tmp_path) == expected


def test_tag_nodes_to_info_peels_annotated_tags_and_flags_truncation() -> None:
    nodes = [
        {"name": "v2", "target": {"oid": "tagobj", "target": {"oid": "CCC"}}},
        {"name": "v2.1.0", "target": {"oid": "ddd"}},
        {"name": "nightly", "target": {"oid": "eee"}},
        {"name": None, "target": {"oid": "fff"}},
    ]
    info = actions_mod._tag_nodes_to_info(nodes, truncated=True)
    assert info["sha_to_tags"] == {"ccc": ["v2"], "ddd": ["v2.1.0"], "eee": ["nightly"]}
    assert info["bare_majors"] == {2}
    assert info["max_major"] == 2
    assert info["truncated"] is True


def test_ci_green_lists_a_run_page_past_a_push_burst(tmp_path: Path) -> None:
    run = MagicMock(return_value=_gh_run_list([]))
    with (
        patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which),
        actions_run(run),
        patch("repo_ops_upgrade.actions._repo_slug", return_value="Rethunk-Tech/x"),
        patch("repo_ops_upgrade.actions._default_branch", return_value="main"),
    ):
        actions_mod._ci_green_gh_actions_tags(tmp_path)
    argv = run.call_args.args[0]
    assert int(argv[argv.index("-L") + 1]) > 30


def test_prefetch_tag_info_fills_store_from_batched_graphql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def node(name: str, oid: str) -> dict:
        return {"name": name, "target": {"oid": oid}}

    payload = {
        "data": {
            "a0": {"refs": {"totalCount": 1, "nodes": [node("v4", "aaa")]}},
            "a1": {"refs": {"totalCount": 500, "nodes": [node("v2.1.0", "bbb")]}},
            "a2": None,
        }
    }
    monkeypatch.setattr(actions_mod, "_GRAPHQL_BATCH", 3)
    run = MagicMock(return_value=MagicMock(returncode=0, stdout=json.dumps(payload), stderr=""))
    store: dict = {"seen/repo": None}
    with (
        patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which),
        patch("repo_ops_upgrade.actions.run_gh", run),
    ):
        prefetch_tag_info(["a/one", "b/two/sub", "c/gone", "seen/repo", "d/four"], store)
    # Sorted, deduped to owner/repo, already-stored skipped: 4 repos in batches of 3.
    assert run.call_count == 2
    assert store["a/one"]["bare_majors"] == {4}
    assert store["a/one"]["truncated"] is False
    assert store["b/two"]["truncated"] is True
    assert "c/gone" not in store


def test_prefetch_tag_info_leaves_store_when_gh_unavailable() -> None:
    store: dict = {}
    with (
        patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which),
        patch("repo_ops_upgrade.actions.run_gh", return_value=None),
    ):
        prefetch_tag_info(["a/one"], store)
    assert store == {}


def test_repeat_check_of_one_repo_spends_one_ci_slot(tmp_path: Path) -> None:
    actions_mod._reset_canary_sweep()
    with patch("repo_ops_upgrade.actions._ci_green_gh_actions_tags", return_value=set()) as ci:
        for tag in ("v1.31", "v1.32", "v1.33"):
            actions_mod._maybe_prove_gh_actions_tag(tmp_path, tag)
    assert ci.call_count == 1


def test_commit_tags_reads_every_sha_in_one_grep(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    git("init", "-q")
    wf = tmp_path / ".github" / "workflows" / "ci.yml"
    wf.parent.mkdir(parents=True)
    shas = []
    for tag in ("v1.30", "v1.31"):
        wf.write_text(f"- uses: {_GH}/x@{_OLD}  # {tag}\n", encoding="utf-8")
        git("add", ".")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", tag)
        shas.append(git("rev-parse", "HEAD"))
    assert actions_mod._commit_gh_actions_tags(tmp_path, shas) == {"v1.30", "v1.31"}


def test_pinned_unproven_tags_reuses_given_file_lists(tmp_path: Path) -> None:
    actions_mod._reset_canary_sweep()
    wf = tmp_path / "ci.yml"
    wf.write_text(f"- uses: {_GH}/x@{_OLD}  # v9.9\n", encoding="utf-8")
    with patch("repo_ops_upgrade.actions.discover_workflow_files") as discover:
        pinned = actions_mod._pinned_unproven_tags([tmp_path], {tmp_path: ([wf], [])})
    assert pinned == {tmp_path: "v9.9"}
    discover.assert_not_called()


@pytest.mark.parametrize(("status", "expect_head"), [("ahead", True), ("behind", False)])
def test_act_stamp_pin(
    status: str,
    expect_head: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_tags_proc: Any,
    write_workflow: Any,
) -> None:
    home = tmp_path / "home"
    (home / ".cache" / "nomad-hud").mkdir(parents=True)
    head = "e" * 40
    (home / ".cache" / "nomad-hud" / "act-stamp").write_text(head + "\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    state = tmp_path / "xdg-state" / "repo-ops"
    state.mkdir(parents=True)
    (state / "gh-actions-proven.json").write_text(json.dumps({"proven": ["v1.30"]}), "utf-8")
    new = "dddddddddddddddddddddddddddddddddddddddd"

    def run_tags(cmd: list[str], *_a: object, **_k: object) -> MagicMock:
        if f"repos/{_GH}/tags" in " ".join(cmd):
            return make_tags_proc(f"v1.32 {new}", f"v1.30 {_OLD}")
        if "/compare/" in " ".join(cmd):
            return MagicMock(returncode=0, stdout=status + "\n", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    wf = write_workflow(
        tmp_path / "alpha",
        f"jobs:\n  ci:\n    steps:\n      - uses: {_GH}@{_OLD}  # v1.30\n",
    )
    with (
        patch("repo_ops_upgrade.actions.shutil.which", side_effect=_which),
        actions_run(side_effect=run_tags),
        patch("repo_ops_upgrade.actions._gate_policy_findings", return_value={}),
    ):
        actions_mod._designate_canary([tmp_path / "alpha"], fleet=False)
        scan_actions(tmp_path / "alpha", apply=True)
    assert (f"{_GH}@{head}" in wf.read_text(encoding="utf-8")) is expect_head
    assert ("# v1.30" in wf.read_text(encoding="utf-8")) is not expect_head
    # Behind the tag, the unproven newest tag stays held and the proven pin stays put.
    assert (f"{_GH}@{_OLD}" in wf.read_text(encoding="utf-8")) is not expect_head
