"""Fleet gate run: which gates failed, and what the exit code says."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from repo_ops_gates.gates import (
    GateResult,
    _failures_from_record,
    _matching_record,
    _print_report,
    _report_document,
    _run_one,
)


def test_a_repo_with_no_gate_is_not_counted_as_broken(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("repo_ops_gates.gates._gate_listing", lambda repo, *, e2e: ([], "", 0))
    result = _run_one(tmp_path, [str(tmp_path)])
    assert result.status == "none"
    assert result.failed == []


def test_a_failure_without_a_record_names_no_gate(tmp_path: Path, monkeypatch, make_proc):
    monkeypatch.setattr(
        "repo_ops_gates.gates._gate_listing", lambda repo, *, e2e: (["lint", "test"], "", 0)
    )
    monkeypatch.setattr(
        "repo_ops_gates.gates.run",
        lambda *a, **k: make_proc(returncode=1, stdout="gate: FAIL exit 1  bun run lint  2s\n"),
    )
    result = _run_one(tmp_path, [str(tmp_path)])
    assert result.status == "fail"
    assert result.failed == []
    assert "bun run lint" in result.detail
    assert result.logs == []


def test_a_gate_over_the_run_ceiling_is_an_error_not_a_dropped_repo(
    tmp_path: Path, monkeypatch
) -> None:
    """A hung gate raises TimeoutExpired, which must not fall out of the pool.

    a worker that raises makes ``run_bounded_pool`` raise, so a
    swallowed timeout would otherwise abort the whole fleet report.
    """
    monkeypatch.setattr(
        "repo_ops_gates.gates._gate_listing", lambda repo, *, e2e: (["test"], "", 0)
    )

    def time_out(*_a, **_k):
        raise subprocess.TimeoutExpired(["gate", "run"], 1800)

    monkeypatch.setattr("repo_ops_gates.gates.run", time_out)
    result = _run_one(tmp_path, [str(tmp_path)])
    assert result.status == "error"
    assert "timed out" in result.detail.lower() or "1800" in result.detail


_RECORD_CMD = ["gate", "--timeout", "0", "--json", "record"]


def _record_view(
    head: str,
    finished: datetime,
    gates: list[dict[str, object]],
    *,
    schema: int = 2,
    stale: bool = False,
    exit_code: int | None = None,
    partial: bool | None = None,
    fingerprint_changed: bool = False,
) -> dict[str, object]:
    """What ``gate --json record`` prints, with gate's own order for ``reason``."""
    body: dict[str, object] = {
        "schema": schema,
        "root": "/repo",
        "head": head,
        "finished": finished.isoformat(),
        "gates": gates,
    }
    if schema == 2:
        body["status"] = "0" * 64
    if exit_code is not None:
        body["exit"] = exit_code
    if partial is not None:
        body["partial"] = partial
    reason = None
    if stale:
        reason = "stale"
    elif exit_code != 0:
        reason = "failed"
    elif partial:
        reason = "partial"
    current = {"head": head, "status": "0" * 64, "dirty": False}
    reuse_reason = reason or ("fingerprint" if fingerprint_changed else None)
    reuse = {"reusable": reuse_reason is None, **({"reason": reuse_reason} if reuse_reason else {})}
    return {**body, "fresh": reason is None, "reason": reason, "current": current, "reuse": reuse}


def _serve(monkeypatch, make_proc, state: dict[str, object], inner=None) -> None:
    """Answer ``gate --json record`` from ``state["view"]``; anything else goes to *inner*."""

    def fake_run(cmd, cwd, timeout):
        if cmd == _RECORD_CMD:
            view = state.get("view") or {"fresh": False, "reason": "missing"}
            assert isinstance(view, dict)
            return make_proc(returncode=0 if view["fresh"] else 1, stdout=json.dumps(view))
        if inner is None:
            return make_proc(returncode=0)
        return inner(cmd, cwd, timeout)

    monkeypatch.setattr("repo_ops_gates.gates.run", fake_run)


def test_a_matching_record_names_timeout_and_interrupted_with_logs(
    tmp_path: Path, monkeypatch, make_proc, init_git_repo, capsys
):
    head = init_git_repo(tmp_path, commit=True)
    assert head is not None
    log = "/var/tmp/gate/sleep-30.log"
    state: dict[str, object] = {}
    state["view"] = _record_view(
        head,
        datetime.now().astimezone() + timedelta(hours=1),
        [
            {
                "name": "lint",
                "display": "bun run lint",
                "status": "ok",
                "log": "/var/tmp/gate/lint.log",
            },
            {
                "name": "test",
                "display": "bun run test",
                "status": "timeout",
                "log": log,
            },
            {"display": "cargo test", "status": "interrupted", "log": "/var/tmp/gate/cargo.log"},
            {"display": "uv run ruff check .", "status": "fail", "log": "/var/tmp/gate/ruff.log"},
            {"name": "vuln", "status": "error", "log": "/var/tmp/gate/vuln.log"},
            {"name": "e2e", "display": "playwright", "status": "skipped"},
            {"name": "missing", "display": "gone", "status": "not-found"},
            {"name": "soft", "display": "make soft", "status": "fail", "allowed": True},
            {"name": "late", "display": "make late", "status": "cancelled"},
        ],
    )
    seen: dict[str, object] = {}

    def fake_run(cmd, cwd, timeout):
        seen["cmd"] = cmd
        seen["timeout"] = timeout
        return make_proc(returncode=124, stderr="gate: TIMEOUT after 30s  bun run test\n")

    monkeypatch.setattr(
        "repo_ops_gates.gates._gate_listing",
        lambda repo, *, e2e: (["lint", "test"], str(tmp_path), 0),
    )
    _serve(monkeypatch, make_proc, state, fake_run)
    result = _run_one(tmp_path, [str(tmp_path)])
    assert seen["cmd"] == ["gate", "--timeout", "0", "--force"]
    assert seen["timeout"] == 1800
    assert result.status == "fail"
    assert result.failed == ["bun run test", "cargo test", "uv run ruff check .", "vuln", "gone"]
    assert result.logs == [
        log,
        "/var/tmp/gate/cargo.log",
        "/var/tmp/gate/ruff.log",
        "/var/tmp/gate/vuln.log",
        "",
    ]
    assert result.to_json()["logs"] == result.logs
    _print_report([result], elapsed=1.0)
    report = capsys.readouterr().out
    assert f"bun run test  {log}" in report
    assert "cargo test  /var/tmp/gate/cargo.log" in report


def test_a_record_from_another_run_names_no_gate(
    tmp_path: Path, monkeypatch, make_proc, init_git_repo
):
    head = init_git_repo(tmp_path, commit=True)
    assert head is not None
    monkeypatch.setattr(
        "repo_ops_gates.gates._gate_listing", lambda repo, *, e2e: (["lint"], str(tmp_path), 0)
    )
    state: dict[str, object] = {}
    _serve(
        monkeypatch,
        make_proc,
        state,
        lambda *a, **k: make_proc(returncode=1, stdout="gate: FAIL exit 1  bun run lint  2s\n"),
    )

    state["view"] = _record_view(
        "0" * 40,
        datetime.now().astimezone() + timedelta(hours=1),
        [{"display": "sleep 30", "status": "timeout", "log": "/var/tmp/gate/sleep.log"}],
        stale=True,
    )
    wrong_head = _run_one(tmp_path, [str(tmp_path)])
    assert wrong_head.failed == []
    assert wrong_head.logs == []

    state["view"] = _record_view(
        head,
        datetime.now().astimezone() - timedelta(hours=1),
        [{"display": "sleep 30", "status": "timeout", "log": "/var/tmp/gate/sleep.log"}],
    )
    stale = _run_one(tmp_path, [str(tmp_path)])
    assert stale.failed == []
    assert stale.logs == []
    assert stale.status == "fail"


def test_failures_from_record_reads_only_a_well_formed_record_of_this_run(
    tmp_path: Path, monkeypatch, make_proc
) -> None:
    state: dict[str, object] = {}
    _serve(monkeypatch, make_proc, state)
    root = str(tmp_path)
    started = datetime.now().astimezone()
    later = started + timedelta(hours=1)
    gates: list[dict[str, object]] = [
        {"status": "fail", "display": "from-display", "log": "/tmp/a.log"},
        {"status": "timeout", "name": "from-name", "log": "/tmp/b.log"},
        {"status": "error", "argv": ["go", "test"], "log": 123},
        {"status": "interrupted"},
        {"status": "fail", "argv": ["go", 1]},
        {"status": "ok", "name": "passed"},
        "not-a-dict",
    ]

    def view(**overrides: object) -> dict[str, object]:
        body = _record_view("h", later, gates, exit_code=1)
        return {**body, **overrides}

    state["view"] = view()
    assert _failures_from_record(root, started) == (
        ["from-display", "from-name", "go test"],
        ["/tmp/a.log", "/tmp/b.log", ""],
    )

    for bad in (
        {"finished": later.replace(tzinfo=None).isoformat()},
        {"finished": 1},
        {"finished": "not-a-date"},
        {"finished": (started - timedelta(hours=1)).isoformat()},
        {"gates": "nope"},
    ):
        state["view"] = view(**bad)
        assert _failures_from_record(root, started) is None, bad


def test_a_passing_process_stays_passing_when_a_record_names_a_timeout(
    tmp_path: Path, monkeypatch, make_proc, init_git_repo
):
    head = init_git_repo(tmp_path, commit=True)
    assert head is not None
    state: dict[str, object] = {
        "view": _record_view(
            head,
            datetime.now().astimezone() + timedelta(hours=1),
            [{"display": "bun run test", "status": "timeout", "log": "/var/tmp/gate/sleep.log"}],
        )
    }
    monkeypatch.setattr(
        "repo_ops_gates.gates._gate_listing", lambda repo, *, e2e: (["test"], str(tmp_path), 0)
    )
    _serve(monkeypatch, make_proc, state)
    result = _run_one(tmp_path, [str(tmp_path)])
    assert result.status == "ok"
    assert result.failed == []


def test_to_json_round_trips_the_fields_the_report_reads():
    r = GateResult(repo=Path("/x"), label="x", status="fail", failed=["lint"], elapsed_s=1.234)
    payload = r.to_json()
    assert payload["status"] == "fail"
    assert payload["failed"] == ["lint"]
    assert payload["elapsed_s"] == 1.23
    assert payload["e2e_left_out"] == 0


def test_matching_record_reports_the_reason_gate_record_gives(
    tmp_path: Path, monkeypatch, make_proc
) -> None:
    state: dict[str, object] = {}
    _serve(monkeypatch, make_proc, state)
    root = str(tmp_path)
    finished = datetime.now().astimezone()
    gates: list[dict[str, object]] = [{"name": "lint", "status": "ok"}]

    assert _matching_record(root) == (None, "missing")
    assert _matching_record("") == (None, "missing")

    state["view"] = _record_view("h", finished, gates, exit_code=0)
    record, reason = _matching_record(root)
    assert reason is None
    assert record is not None and record["gates"] == gates
    assert not {"fresh", "reason", "current"} & record.keys()

    state["view"] = _record_view("h", finished, gates, exit_code=0, partial=True)
    assert _matching_record(root)[1] == "partial"
    state["view"] = _record_view("h", finished, gates, exit_code=1, partial=True)
    assert _matching_record(root)[1] == "failed"
    state["view"] = _record_view("h", finished, gates, exit_code=1, stale=True)
    assert _matching_record(root) == (None, "stale")


def test_an_unreadable_gate_record_is_stale(tmp_path: Path, monkeypatch, make_proc) -> None:
    root = str(tmp_path)

    def serve(stdout: str) -> None:
        monkeypatch.setattr(
            "repo_ops_gates.gates.run", lambda *a, **k: make_proc(returncode=1, stdout=stdout)
        )

    serve("not json")
    assert _matching_record(root) == (None, "stale")
    serve("[]")
    assert _matching_record(root) == (None, "stale")
    serve(json.dumps({"gates": [{"argv": ["record"]}]}))
    assert _matching_record(root) == (None, "stale")
    serve(json.dumps({"fresh": False, "reason": "bogus"}))
    assert _matching_record(root) == (None, "stale")

    def absent(*a, **k):
        raise FileNotFoundError("gate")

    monkeypatch.setattr("repo_ops_gates.gates.run", absent)
    assert _matching_record(root) == (None, "stale")


def test_a_record_for_another_tree_names_no_gate(
    tmp_path: Path, monkeypatch, make_proc, init_git_repo
) -> None:
    head = init_git_repo(tmp_path, commit=True)
    assert head is not None
    (tmp_path / "note").write_text("hello\n", encoding="utf-8")
    state: dict[str, object] = {
        "view": _record_view(
            head,
            datetime.now().astimezone() + timedelta(hours=1),
            [{"display": "sleep 30", "status": "timeout", "log": "/var/tmp/gate/sleep.log"}],
            stale=True,
        )
    }
    monkeypatch.setattr(
        "repo_ops_gates.gates._gate_listing", lambda repo, *, e2e: (["test"], str(tmp_path), 0)
    )
    _serve(
        monkeypatch,
        make_proc,
        state,
        lambda *a, **k: make_proc(
            returncode=124,
            stderr="gate: TIMEOUT after 30s  bun run test  (killed, not failed)\n",
        ),
    )
    result = _run_one(tmp_path, [str(tmp_path)])
    assert result.failed == []
    assert result.logs == []

    state["view"] = _record_view(
        head,
        datetime.now().astimezone() + timedelta(hours=1),
        [{"display": "sleep 30", "status": "timeout", "log": "/var/tmp/gate/sleep.log"}],
        schema=1,
        stale=True,
    )
    old = _run_one(tmp_path, [str(tmp_path)])
    assert old.failed == []
    assert old.logs == []


def test_e2e_gates_are_left_out_unless_requested(tmp_path: Path, monkeypatch, make_proc) -> None:
    listing = json.dumps(
        {
            "schema": 1,
            "root": str(tmp_path),
            "gates": [
                {"name": "lint"},
                {"name": "e2e", "e2e": True, "skipped": "opt-in"},
                {"name": "fuzz", "fuzz": True, "skipped": "opt-in"},
            ],
        }
    )
    with_e2e = json.dumps(
        {
            "schema": 1,
            "root": str(tmp_path),
            "gates": [
                {"name": "lint"},
                {"name": "e2e", "e2e": True},
                {"name": "fuzz", "fuzz": True, "skipped": "opt-in"},
            ],
        }
    )
    calls: list[list[str]] = []

    def fake_run(cmd, cwd, timeout):
        calls.append(cmd)
        if "--json" in cmd:
            return make_proc(returncode=0, stdout=with_e2e if "--e2e" in cmd else listing)
        return make_proc(returncode=0)

    monkeypatch.setattr("repo_ops_gates.gates.run", fake_run)
    skipped = _run_one(tmp_path, [str(tmp_path)])
    assert calls[-1] == ["gate", "--timeout", "0", "--force"]
    assert skipped.status == "ok"
    assert skipped.e2e_left_out == 1
    assert skipped.gates == ["lint"]

    ran = _run_one(tmp_path, [str(tmp_path)], e2e=True)
    assert calls[-1] == ["gate", "--timeout", "0", "--force", "--e2e"]
    assert ran.e2e_left_out == 0
    assert ran.gates == ["lint", "e2e"]


def test_a_repo_whose_only_gate_is_e2e_counts_as_gated(
    tmp_path: Path, monkeypatch, make_proc
) -> None:
    listing = json.dumps(
        {
            "schema": 1,
            "root": str(tmp_path),
            "gates": [{"name": "e2e", "e2e": True, "skipped": True}],
        }
    )
    monkeypatch.setattr(
        "repo_ops_gates.gates.run",
        lambda *a, **k: make_proc(returncode=0, stdout=listing),
    )
    result = _run_one(tmp_path, [str(tmp_path)])
    assert result.status == "ok"
    assert result.gates == []
    assert result.e2e_left_out == 1


def test_summary_counts_the_repo_and_names_e2e_gates_left_out(capsys) -> None:
    results = [
        GateResult(repo=Path("/a"), label="a", status="ok", e2e_left_out=2),
        GateResult(repo=Path("/b"), label="b", status="none"),
    ]
    _print_report(results, elapsed=1)
    out = capsys.readouterr().out
    assert "repos gated       1" in out
    assert "passing           1" in out
    assert "skipped           0" in out
    assert "e2e left out      2" in out


def test_summary_counts_a_skipped_repo_apart_from_ones_that_ran(capsys) -> None:
    results = [
        GateResult(repo=Path("/a"), label="a", status="skipped"),
        GateResult(repo=Path("/b"), label="b", status="ok"),
        GateResult(repo=Path("/c"), label="c", status="none"),
    ]
    _print_report(results, elapsed=1)
    out = capsys.readouterr().out
    assert "repos gated       1" in out
    assert "passing           1" in out
    assert "skipped           1" in out
    assert "no gate declared  1" in out


def test_skip_fresh_does_not_run_a_passing_tree_and_reruns_a_dirty_one(
    tmp_path: Path, monkeypatch, make_proc, init_git_repo
) -> None:
    head = init_git_repo(tmp_path, commit=True)
    assert head is not None
    calls: list[list[str]] = []

    def fake_run(cmd, cwd, timeout):
        calls.append(list(cmd))
        return make_proc(returncode=0)

    monkeypatch.setattr(
        "repo_ops_gates.gates._gate_listing",
        lambda repo, *, e2e: (["lint", "e2e"] if e2e else ["lint"], str(tmp_path), 0 if e2e else 1),
    )
    state: dict[str, object] = {}
    _serve(monkeypatch, make_proc, state, fake_run)
    state["view"] = _record_view(
        head,
        datetime.now().astimezone(),
        [{"name": "lint", "display": "bun run lint", "status": "ok"}],
        exit_code=0,
    )

    fresh = _run_one(tmp_path, [str(tmp_path)], skip_fresh=True)
    assert calls == []
    assert fresh.status == "skipped"
    assert fresh.to_json()["status"] == "skipped"
    assert fresh.to_json()["skip_reason"] == "fresh"
    assert "gate_record_reason" not in fresh.to_json()
    assert fresh.gates == ["lint"]

    with_e2e = _run_one(tmp_path, [str(tmp_path)], e2e=True, skip_fresh=True)
    assert calls == []
    assert with_e2e.status == "skipped"
    assert with_e2e.to_json()["skip_reason"] == "fresh"

    without_flag = _run_one(tmp_path, [str(tmp_path)])
    assert calls == [["gate", "--timeout", "0", "--force"]]
    assert without_flag.status == "ok"
    assert "skip_reason" not in without_flag.to_json()
    assert "gate_record_reason" not in without_flag.to_json()
    calls.clear()

    state["view"] = _record_view(
        head,
        datetime.now().astimezone(),
        [{"name": "lint", "display": "bun run lint", "status": "ok"}],
        exit_code=0,
        stale=True,
    )
    dirty = _run_one(tmp_path, [str(tmp_path)], e2e=True, skip_fresh=True)
    assert calls == [["gate", "--timeout", "0", "--force", "--e2e"]]
    assert dirty.status == "ok"
    assert "skip_reason" not in dirty.to_json()
    assert dirty.to_json()["gate_record_reason"] == "stale"
    calls.clear()

    # Fresh tree, but gate's fingerprint (config, toolchain) changed: not reusable.
    state["view"] = _record_view(
        head,
        datetime.now().astimezone(),
        [{"name": "lint", "display": "bun run lint", "status": "ok"}],
        exit_code=0,
        fingerprint_changed=True,
    )
    changed = _run_one(tmp_path, [str(tmp_path)], skip_fresh=True)
    assert calls == [["gate", "--timeout", "0", "--force"]]
    assert changed.status == "ok"
    assert changed.to_json()["gate_record_reason"] == "fingerprint"


def test_skip_fresh_still_runs_a_failed_or_missing_record(
    tmp_path: Path, monkeypatch, make_proc, init_git_repo
) -> None:
    head = init_git_repo(tmp_path, commit=True)
    assert head is not None
    calls: list[list[str]] = []

    def fake_run(cmd, cwd, timeout):
        calls.append(list(cmd))
        return make_proc(returncode=1, stdout="gate: FAIL exit 1  bun run lint  2s\n")

    monkeypatch.setattr(
        "repo_ops_gates.gates._gate_listing",
        lambda repo, *, e2e: (["lint"], str(tmp_path), 0),
    )
    state: dict[str, object] = {}
    _serve(monkeypatch, make_proc, state, fake_run)

    missing = _run_one(tmp_path, [str(tmp_path)], skip_fresh=True)
    assert calls == [["gate", "--timeout", "0", "--force"]]
    assert missing.status == "fail"
    assert missing.to_json()["gate_record_reason"] == "missing"
    calls.clear()

    state["view"] = _record_view(
        head,
        datetime.now().astimezone(),
        [{"display": "bun run lint", "status": "fail"}],
        exit_code=1,
    )
    failed = _run_one(tmp_path, [str(tmp_path)], skip_fresh=True)
    assert calls == [["gate", "--timeout", "0", "--force"]]
    assert failed.status == "fail"
    assert failed.to_json()["gate_record_reason"] == "failed"


def test_skip_fresh_reruns_a_partial_pass_and_skips_a_full_one(
    tmp_path: Path, monkeypatch, make_proc, init_git_repo
) -> None:
    head = init_git_repo(tmp_path, commit=True)
    assert head is not None
    calls: list[list[str]] = []

    def fake_run(cmd, cwd, timeout):
        calls.append(list(cmd))
        return make_proc(returncode=0)

    monkeypatch.setattr(
        "repo_ops_gates.gates._gate_listing",
        lambda repo, *, e2e: (["lint"], str(tmp_path), 0),
    )
    state: dict[str, object] = {}
    _serve(monkeypatch, make_proc, state, fake_run)

    state["view"] = _record_view(
        head,
        datetime.now().astimezone(),
        [{"name": "lint", "display": "bun run lint", "status": "ok"}],
        exit_code=0,
        partial=True,
    )
    partial = _run_one(tmp_path, [str(tmp_path)], skip_fresh=True)
    assert calls == [["gate", "--timeout", "0", "--force"]]
    assert partial.status == "ok"
    assert partial.status != "skipped"
    assert partial.to_json()["record_partial"] is True
    assert partial.to_json()["gate_record_reason"] == "partial"
    assert "skip_reason" not in partial.to_json()
    calls.clear()

    state["view"] = _record_view(
        head,
        datetime.now().astimezone(),
        [{"name": "lint", "display": "bun run lint", "status": "ok"}],
        exit_code=0,
        partial=False,
    )
    full = _run_one(tmp_path, [str(tmp_path)], skip_fresh=True)
    assert calls == []
    assert full.status == "skipped"
    assert full.to_json()["skip_reason"] == "fresh"
    assert "gate_record_reason" not in full.to_json()
    assert "record_partial" not in full.to_json()
    report = _report_document(
        [partial, full],
        roots=[str(tmp_path)],
        elapsed=0,
        excluded=0,
        exit_code=0,
    )
    assert report["record_partial"] == 1


def test_broken_gate_toml_is_an_error_with_the_parse_message(tmp_path: Path):
    import shutil

    import pytest

    if not shutil.which("gate"):
        pytest.skip("gate not on PATH")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gate.toml").write_text("name = \n")
    result = _run_one(tmp_path, [str(tmp_path)])
    assert result.status == "error"
    assert "toml" in result.detail


@pytest.mark.skipif(shutil.which("gate") is None, reason="needs the gate CLI")
@pytest.mark.xfail(strict=True, reason="needs gate record to honour --timeout")
def test_a_repo_gated_by_repo_ops_is_skipped_as_fresh_next_time(
    tmp_path: Path, init_git_repo
) -> None:
    # tmp_path also holds the conftest's xdg dirs, which would dirty the tree.
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gate.toml").write_text('[gates.hello]\nrun = "true"\n')
    init_git_repo(repo, commit=True)
    subprocess.run(["git", "-C", str(repo), "add", ".gate.toml"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "gate"], check=True)
    roots = [str(repo)]

    first = _run_one(repo, roots, skip_fresh=True)
    second = _run_one(repo, roots, skip_fresh=True)

    assert first.status == "ok"
    assert second.status == "skipped"
    assert second.skip_reason == "fresh"
