"""Tests for Go upgrade mode alignment."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError

import pytest
from _helpers import completed_proc

from repo_ops_go import go
from repo_ops_go.go import (
    _changes_from_go_list_json,
    _explicit_go_get_targets,
    _raise_on_downgrade,
    _valid_go_get_target,
    apply_go,
    check_go,
)


def test_changes_from_go_list_json_pretty_printed(tmp_path, make_workspace) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    modules = [
        {
            "Path": "example.com/a",
            "Version": "v1.2.3",
            "Update": {"Path": "example.com/a", "Version": "v1.2.4"},
        },
        {
            "Path": "example.com/b",
            "Version": "v2.0.0",
            "Update": {"Path": "example.com/b", "Version": "v2.1.0"},
        },
    ]
    stdout = "\n".join(json.dumps(m, indent="\t") for m in modules)
    fake_run = _fake_run_with_gomod(stdout, ["example.com/a", "example.com/b"])
    with patch("repo_ops_go.go.run", side_effect=fake_run):
        changes = _changes_from_go_list_json(ws)
    assert len(changes) == 2
    assert {c.name for c in changes} == {"example.com/a", "example.com/b"}


def test_check_go_reuses_one_workspace_gomod_parse(tmp_path, make_workspace) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    listing = json.dumps(
        {
            "Path": "example.com/dep",
            "Version": "v1.0.0",
            "Update": {"Path": "example.com/dep", "Version": "v1.1.0"},
        }
    )
    gomod = json.dumps(
        {
            "Require": [
                {"Path": "example.com/dep", "Version": "v1.0.0"},
            ]
        }
    )
    commands: list[list[str]] = []

    def fake_go(args, cwd, timeout):
        commands.append(list(args))
        if args == ["mod", "edit", "-json"]:
            return completed_proc(0, gomod, "")
        if args == ["list", "-m", "-u", "-e", "-json", "all"]:
            return completed_proc(0, listing, "")
        raise AssertionError(f"unexpected go command: {args}")

    with (
        patch.object(go, "_go", side_effect=fake_go),
        patch.object(go, "_held_target", side_effect=lambda _ws, _path, _current, target: target),
        patch.object(
            go, "_screened_target", side_effect=lambda _ws, _path, _current, target: target
        ),
        patch.object(go, "_newer_major_latest", return_value=None),
        patch.object(go, "has_active_holds", return_value=False),
        patch.object(go.localtags, "local_pins", return_value=[]),
    ):
        changes, behind = check_go(ws)

    assert [(change.name, change.to) for change in changes] == [("example.com/dep", "v1.1.0")]
    assert behind == []
    assert commands.count(["mod", "edit", "-json"]) == 1


def test_check_go_plans_tools_mod_updates(tmp_path, make_workspace) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    (ws.path / "tools.mod").write_text("module example.com/main/tools\n")
    tool = {
        "Path": "example.com/tool",
        "Version": "v1.0.0",
        "Update": {"Path": "example.com/tool", "Version": "v1.1.0"},
    }
    # The tool's own dependency must stay where the tool pinned it.
    dep = {
        "Path": "example.com/dep",
        "Version": "v4.0.0-rc.3",
        "Update": {"Path": "example.com/dep", "Version": "v4.0.0"},
    }

    def fake_go(args, cwd, timeout):
        if args[:3] == ["mod", "edit", "-json"]:
            required = (
                [
                    {"Path": "example.com/tool", "Version": "v1.0.0"},
                    {"Path": "example.com/dep", "Version": "v4.0.0-rc.3", "Indirect": True},
                ]
                if len(args) > 3
                else []
            )
            return completed_proc(0, json.dumps({"Require": required}), "")
        if args == ["list", "-modfile=tools.mod", "-m", "-u", "-e", "-json", "all"]:
            return completed_proc(0, json.dumps(tool) + json.dumps(dep), "")
        if args == ["list", "-m", "-u", "-e", "-json", "all"]:
            return completed_proc(0, "", "")
        raise AssertionError(f"unexpected go command: {args}")

    with (
        patch.object(go, "_go", side_effect=fake_go),
        patch.object(go, "_held_target", side_effect=lambda _ws, _path, _current, target: target),
        patch.object(
            go, "_screened_target", side_effect=lambda _ws, _path, _current, target: target
        ),
        patch.object(go, "_newer_major_latest", return_value=None),
        patch.object(go, "has_active_holds", return_value=False),
        patch.object(go.localtags, "local_pins", return_value=[]),
    ):
        changes, _ = check_go(ws)

    assert [(c.name, c.to) for c in changes] == [("example.com/tool", "v1.1.0")]


def _fake_run_with_gomod(list_stdout: str, require_paths: list[str]):
    """Dispatching fake for go.run: answers go list and go mod edit -json."""
    gomod = json.dumps(
        {
            "Module": {"Path": "example.com/main"},
            "Require": [{"Path": p, "Version": "v0.0.0"} for p in require_paths],
        }
    )

    def fake_run(cmd, cwd, timeout=0, env=None):
        stdout = gomod if cmd[:3] == ["go", "mod", "edit"] else list_stdout
        return completed_proc(0, stdout, "")

    return fake_run


def test_explicit_go_get_targets(tmp_path, make_workspace) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    line = json.dumps(
        {
            "Path": "example.com/foo",
            "Version": "v1.0.0",
            "Update": {"Path": "example.com/foo", "Version": "v1.0.1"},
        }
    )
    fake_run = _fake_run_with_gomod(line, ["example.com/foo"])
    with patch("repo_ops_go.go.run", side_effect=fake_run):
        assert _explicit_go_get_targets(ws) == ["example.com/foo@v1.0.1"]


def test_module_with_unloadable_metadata_is_skipped(tmp_path, make_workspace) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    modules = [
        {"Path": "example.com/broken", "Version": "v0.5.1", "Error": {"Err": "404 Not Found"}},
        {
            "Path": "example.com/ok",
            "Version": "v1.0.0",
            "Update": {"Path": "example.com/ok", "Version": "v1.1.0"},
        },
    ]
    stdout = "\n".join(json.dumps(m) for m in modules)
    fake_run = _fake_run_with_gomod(stdout, ["example.com/broken", "example.com/ok"])
    with patch("repo_ops_go.go.run", side_effect=fake_run):
        assert _explicit_go_get_targets(ws) == ["example.com/ok@v1.1.0"]


def test_local_path_replace_is_not_an_upgrade(tmp_path, make_workspace) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    gomod = tmp_path / "go.mod"
    gomod.write_text("module example.com/local\n")
    line = json.dumps(
        {
            "Path": "example.com/local",
            "Version": "v0.0.0-20260101000000-abcdef123456",
            "Replace": {"Path": "../local", "Dir": str(tmp_path), "GoMod": str(gomod)},
            "Update": {
                "Path": "example.com/local",
                "Version": "v0.0.0-20260202000000-fedcba654321",
            },
        }
    )
    fake_run = _fake_run_with_gomod(line, ["example.com/local"])
    with patch("repo_ops_go.go.run", side_effect=fake_run):
        assert _changes_from_go_list_json(ws) == []
        assert _explicit_go_get_targets(ws) == []


def test_graph_only_modules_excluded(tmp_path, make_workspace) -> None:
    """Modules outside go.mod's Require list are ghost upgrades:
    go get bumps them in the graph, go mod tidy drops them, net diff zero.
    Neither check output nor explicit go get targets may include them."""
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    lines = "\n".join(
        json.dumps(m)
        for m in [
            {
                "Path": "example.com/recorded",
                "Version": "v1.0.0",
                "Update": {"Path": "example.com/recorded", "Version": "v1.0.1"},
            },
            {
                # In the module graph but absent from go.mod (e.g. stretchr/objx).
                "Path": "example.com/graph-only",
                "Version": "v0.5.2",
                "Update": {"Path": "example.com/graph-only", "Version": "v0.5.3"},
            },
        ]
    )
    fake_run = _fake_run_with_gomod(lines, ["example.com/recorded"])
    with patch("repo_ops_go.go.run", side_effect=fake_run):
        changes = _changes_from_go_list_json(ws)
        targets = _explicit_go_get_targets(ws)
    assert [c.name for c in changes] == ["example.com/recorded"]
    assert targets == ["example.com/recorded@v1.0.1"]


def test_unreadable_gomod_skips_filtering(tmp_path, make_workspace) -> None:
    """When go mod edit -json fails, fail open: report all updates."""
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    line = json.dumps(
        {
            "Path": "example.com/foo",
            "Version": "v1.0.0",
            "Update": {"Path": "example.com/foo", "Version": "v1.0.1"},
        }
    )

    def fake_run(cmd, cwd, timeout=0, env=None):
        if cmd[:3] == ["go", "mod", "edit"]:
            return completed_proc(1, "", "boom")
        return completed_proc(0, line, "")

    with patch("repo_ops_go.go.run", side_effect=fake_run):
        changes = _changes_from_go_list_json(ws)
    assert [c.name for c in changes] == ["example.com/foo"]


def test_valid_go_get_target_rejects_flag_like_paths() -> None:
    assert _valid_go_get_target("example.com/foo@v1.0.1")
    assert not _valid_go_get_target("-evil@v1.0.0")
    assert not _valid_go_get_target("")


def test_explicit_go_get_targets_skips_flag_like_modules(tmp_path, make_workspace) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    lines = [
        json.dumps(
            {
                "Path": "-evil",
                "Version": "v1.0.0",
                "Update": {"Path": "-evil", "Version": "v9.9.9"},
            }
        ),
        json.dumps(
            {
                "Path": "example.com/foo",
                "Version": "v1.0.0",
                "Update": {"Path": "example.com/foo", "Version": "v1.0.1"},
            }
        ),
    ]
    fake_run = _fake_run_with_gomod("\n".join(lines), ["-evil", "example.com/foo"])
    with patch("repo_ops_go.go.run", side_effect=fake_run):
        assert _explicit_go_get_targets(ws) == ["example.com/foo@v1.0.1"]


def test_apply_go_explicit_mode_uses_get_separator(tmp_path, fake_run: Any, make_workspace) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")

    with (
        patch("repo_ops_go.go.run", side_effect=fake_run),
        patch(
            "repo_ops_go.go._explicit_go_get_targets",
            return_value=["example.com/foo@v1.0.1"],
        ),
    ):
        apply_go(ws)
    assert ["go", "get", "--", "example.com/foo@v1.0.1"] in fake_run.calls
    assert ["go", "mod", "tidy"] in fake_run.calls


def test_apply_go_raises_when_go_get_fails(tmp_path, make_workspace) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")

    def fake_run(cmd, cwd, timeout=0, env=None):
        failed = cmd[:2] == ["go", "get"]
        return type(
            "Proc",
            (),
            {
                "returncode": 1 if failed else 0,
                "stdout": "",
                "stderr": "cannot find module" if failed else "",
            },
        )()

    with (
        patch("repo_ops_go.go.run", side_effect=fake_run),
        patch("repo_ops_go.go._explicit_go_get_targets", return_value=["example.com/foo@v1.0.1"]),
        pytest.raises(RuntimeError, match=r"\[env\].*cannot find module"),
    ):
        apply_go(ws)


def test_raise_on_downgrade_flags_lowered_require_only() -> None:
    before = {"example.com/a": "v1.2.0", "example.com/b": "v0.0.0-20260917231906-eeb232e0883d"}
    _raise_on_downgrade(before, {"example.com/a": "v1.3.0", "example.com/c": "v1.0.0"})
    with pytest.raises(RuntimeError, match=r"example\.com/b"):
        _raise_on_downgrade(
            before,
            {"example.com/a": "v1.2.0", "example.com/b": "v0.0.0-20260901000000-aaaaaaaaaaaa"},
        )


def test_changes_skip_upgrade_that_pulls_held_module_over_ceiling(tmp_path, make_workspace) -> None:
    from repo_ops_core.holds import HoldRule

    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    listing = json.dumps(
        {
            "Path": "example.com/dep",
            "Version": "v1.0.0",
            "Update": {"Path": "example.com/dep", "Version": "v1.1.0"},
        }
    )

    def fake_run(cmd, cwd, timeout=0, env=None):
        if cmd[:4] == ["go", "list", "-m", "-json"]:
            out = json.dumps({"GoMod": "/cache/dep.mod"})
        elif cmd[:4] == ["go", "mod", "edit", "-json"] and len(cmd) == 5:
            out = json.dumps({"Require": [{"Path": "example.com/glob", "Version": "v1.0.0"}]})
        elif cmd[:3] == ["go", "mod", "edit"]:
            out = json.dumps({"Require": [{"Path": "example.com/dep", "Version": "v1.0.0"}]})
        else:
            out = listing
        return completed_proc(0, out, "")

    hold = HoldRule(package="example.com/glob", max_version="0.2")
    with (
        patch("repo_ops_core.holds._global_holds_cached", return_value=(hold,)),
        patch("repo_ops_go.go.run", side_effect=fake_run),
    ):
        assert _changes_from_go_list_json(ws) == []
        assert _explicit_go_get_targets(ws) == []


def test_newer_major_rows_probe_direct_requires_in_go_mod_order(tmp_path, make_workspace) -> None:
    from repo_ops_go import go

    requires = [
        {"Path": "example.com/a", "Version": "v1.0.0"},
        {"Path": "example.com/b", "Version": "v1.0.0", "Indirect": True},
        {"Path": "example.com/c", "Version": "v1.0.0"},
    ]
    latest = {"example.com/a": ("v2.1.0", 2), "example.com/c": None}
    with (
        patch.object(go, "_go", return_value=completed_proc(0, json.dumps({"Require": requires}))),
        patch.object(go, "_newer_major_latest", side_effect=latest.__getitem__) as probe,
    ):
        rows = go._newer_major_rows(
            make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
        )

    assert [(c.name, c.to) for c in rows] == [("example.com/a", "newer major v2 (v2.1.0)")]
    assert probe.call_count == 2


class _ProxyListBody:
    def __init__(self, body: str) -> None:
        self._body = body.encode()

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _ProxyListBody:
        return self

    def __exit__(self, *_: object) -> None:
        return None


def _proxy_docs(url: str, docs: dict[str, object]) -> object:
    if url not in docs:
        raise HTTPError(url, 404, "missing", None, None)
    return docs[url]


def _proxy_lists(url: str, lists: dict[str, str]) -> _ProxyListBody:
    if url not in lists:
        raise ValueError("missing")
    return _ProxyListBody(lists[url])


def test_newer_major_latest_skips_major_with_only_prereleases() -> None:
    from repo_ops_go import go

    go._newer_major_latest.cache_clear()
    docs = {
        "https://proxy.golang.org/cached-only/example.com/mod/v2/@latest": {
            "Version": "v2.0.0-beta.2"
        },
    }
    lists = {
        "https://proxy.golang.org/cached-only/example.com/mod/v2/@v/list": "v2.0.0-alpha.1\nv2.0.0-beta.2\n"
    }
    try:
        with (
            patch.object(go, "get_json", side_effect=lambda url, **_: _proxy_docs(url, docs)),
            patch.object(go, "open_url", side_effect=lambda url, **_: _proxy_lists(url, lists)),
        ):
            assert go._newer_major_latest("example.com/mod") is None
    finally:
        go._newer_major_latest.cache_clear()


def test_newer_major_latest_names_stable_when_latest_is_prerelease() -> None:
    from repo_ops_go import go

    go._newer_major_latest.cache_clear()
    docs = {
        "https://proxy.golang.org/cached-only/example.com/mod/v2/@latest": {
            "Version": "v2.1.0-rc.1"
        },
    }
    lists = {
        "https://proxy.golang.org/cached-only/example.com/mod/v2/@v/list": "v2.0.0\nv2.1.0-rc.1\n",
    }
    try:
        with (
            patch.object(go, "get_json", side_effect=lambda url, **_: _proxy_docs(url, docs)),
            patch.object(go, "open_url", side_effect=lambda url, **_: _proxy_lists(url, lists)),
        ):
            assert go._newer_major_latest("example.com/mod") == ("v2.0.0", 2)
    finally:
        go._newer_major_latest.cache_clear()


def test_newer_major_latest_walks_to_highest_stable_major() -> None:
    from repo_ops_go import go

    go._newer_major_latest.cache_clear()
    docs = {
        "https://proxy.golang.org/cached-only/example.com/mod/v2/@latest": {"Version": "v2.1.0"},
        "https://proxy.golang.org/cached-only/example.com/mod/v3/@latest": {"Version": "v3.4.1"},
    }
    try:
        with (
            patch.object(go, "get_json", side_effect=lambda url, **_: _proxy_docs(url, docs)),
            patch.object(go, "open_url", side_effect=lambda url, **_: _proxy_lists(url, {})),
        ):
            assert go._newer_major_latest("example.com/mod") == ("v3.4.1", 3)
    finally:
        go._newer_major_latest.cache_clear()


def test_newer_major_latest_skips_prerelease_only_higher_major() -> None:
    from repo_ops_go import go

    go._newer_major_latest.cache_clear()
    docs = {
        "https://proxy.golang.org/cached-only/example.com/mod/v2/@latest": {"Version": "v2.1.0"},
        "https://proxy.golang.org/cached-only/example.com/mod/v3/@latest": {
            "Version": "v3.0.0-rc.1"
        },
    }
    lists = {
        "https://proxy.golang.org/cached-only/example.com/mod/v3/@v/list": "v3.0.0-alpha.1\nv3.0.0-rc.1\n",
    }
    try:
        with (
            patch.object(go, "get_json", side_effect=lambda url, **_: _proxy_docs(url, docs)),
            patch.object(go, "open_url", side_effect=lambda url, **_: _proxy_lists(url, lists)),
        ):
            assert go._newer_major_latest("example.com/mod") == ("v2.1.0", 2)
    finally:
        go._newer_major_latest.cache_clear()


@pytest.mark.parametrize("status", [404, 410])
def test_newer_major_latest_missing_next_major(status: int) -> None:
    from repo_ops_go import go

    go._newer_major_latest.cache_clear()
    try:
        with (
            patch.object(go, "get_json", side_effect=HTTPError("", status, "missing", None, None)),
            patch.object(go, "open_url", side_effect=ValueError("missing")),
        ):
            assert go._newer_major_latest("example.com/mod") is None
    finally:
        go._newer_major_latest.cache_clear()


@pytest.mark.parametrize("failure", [HTTPError("", 503, "unavailable", None, None), TimeoutError()])
@pytest.mark.parametrize("endpoint", ["latest", "list"])
def test_newer_major_rows_retries_proxy_failure(
    tmp_path, make_workspace, failure, endpoint
) -> None:
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    document = {"Require": [{"Path": "example.com/mod", "Version": "v1.0.0"}]}
    docs = {
        "https://proxy.golang.org/cached-only/example.com/mod/v2/@latest": {
            "Version": "v2.0.0-rc.1" if endpoint == "list" else "v2.0.0"
        }
    }
    calls = 0

    def get_json(url, **_):
        nonlocal calls
        if endpoint == "latest" and calls == 0:
            calls += 1
            raise failure
        return _proxy_docs(url, docs)

    def open_url(url, **_):
        nonlocal calls
        if calls == 0:
            calls += 1
            raise failure
        return _ProxyListBody("v2.0.0\n")

    go._newer_major_latest.cache_clear()
    try:
        with (
            patch.object(go, "get_json", side_effect=get_json),
            patch.object(go, "open_url", side_effect=open_url),
        ):
            assert go._newer_major_rows(ws, document, read_document=False) == []
            rows = go._newer_major_rows(ws, document, read_document=False)
            assert [(r.name, r.to) for r in rows] == [
                ("example.com/mod", "newer major v2 (v2.0.0)")
            ]
    finally:
        go._newer_major_latest.cache_clear()


def test_apply_tools_mod_never_tidies(tmp_path, make_workspace) -> None:
    """tidy under -modfile copies the main module's requires into tools.mod; only go get may touch it."""
    ws = make_workspace(tmp_path, ecosystem="go", manager="go", label="mod")
    (ws.path / "tools.mod").write_text("module example.com/main/tools\n")
    calls: list[list[str]] = []

    def fake_go(args, cwd, timeout):
        calls.append(args)
        return completed_proc(0, "", "")

    with (
        patch.object(go, "_go", side_effect=fake_go),
        patch.object(go, "_tools_mod_changes", return_value=[]),
    ):
        go._apply_tools_mod(ws)

    assert not any(a[:2] == ["mod", "tidy"] for a in calls)


def test_update_query_is_not_held_to_the_worker_cpu_share(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("GOMAXPROCS", "1")
    with patch.object(go, "run") as run:
        go._go(["list", "-m", "-u", "all"], tmp_path, 1)
        go._go(["mod", "tidy"], tmp_path, 1)
    update, tidy = (call.kwargs["env"] for call in run.call_args_list)
    assert int(update["GOMAXPROCS"]) > 1
    assert "GOMAXPROCS" not in tidy
