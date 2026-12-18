"""Direct tests for gate-selection branches in repo_ops_gates.gates."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from repo_ops_gates.gates import (
    GateResult,
    _gate_listing,
    _print_report,
    _report_document,
    _run_one,
    build_gates_parser,
    main_gates,
)

GATE_BODY = """
import json
import sys
from pathlib import Path

cfg_path = Path(".fake-gate.json")
cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
args = sys.argv[1:]
if args in (["--json"], ["--e2e", "--json"]):
    if "listing_raw" in cfg:
        sys.stdout.write(cfg["listing_raw"])
        raise SystemExit(cfg.get("listing_code", 0))
    listing = dict(cfg.get("listing", {"gates": []}))
    listing.setdefault("schema", 1)
    listing.setdefault("root", str(Path.cwd()))
    json.dump(listing, sys.stdout)
    raise SystemExit(cfg.get("listing_code", 0))
if args[-2:] == ["--json", "record"]:
    if "record_raw" in cfg:
        sys.stdout.write(cfg["record_raw"])
        raise SystemExit(0)
    json.dump(cfg.get("record", {"fresh": True}), sys.stdout)
    raise SystemExit(0)
sys.stdout.write(cfg.get("run_stdout", ""))
sys.stderr.write(cfg.get("run_stderr", ""))
raise SystemExit(cfg.get("run_code", 0))
"""


def _install_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cfg: dict) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    listing = cfg.get("listing")
    if isinstance(listing, dict) and listing.get("root") == "$repo":
        cfg = {**cfg, "listing": {**listing, "root": str(repo)}}
    (repo / ".fake-gate.json").write_text(json.dumps(cfg))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    gate = bindir / "gate"
    gate.write_text(f"#!{sys.executable}\n{GATE_BODY}")
    gate.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    return repo


@pytest.mark.parametrize(
    ("cfg", "want"),
    [
        ({"listing": {"gates": [{"skipped": True, "e2e": True}], "root": "r"}}, ([], "r", 1)),
        (
            {
                "listing": {
                    "gates": [{"name": "f", "fuzz": True, "skipped": True}, {"name": "u"}],
                    "root": "r",
                }
            },
            (["u"], "r", 0),
        ),
        (
            {
                "listing": {
                    "gates": [
                        {"name": "f", "fuzz": True, "skipped": True},
                        {"name": "e", "e2e": True, "skipped": True},
                    ],
                    "root": "r",
                }
            },
            ([], "r", 1),
        ),
        ({"listing": {"gates": [{"name": "u"}], "root": 1}}, (["u"], "", 0)),
        ({"listing": {"gates": [], "root": "r"}}, ([], "r", 0)),
    ],
)
def test_gate_listing_selects_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cfg: dict,
    want: tuple[list[str], str, int],
) -> None:
    repo = _install_gate(tmp_path, monkeypatch, cfg)
    assert _gate_listing(repo, e2e=False) == want


@pytest.mark.parametrize(
    "cfg",
    [
        {"listing_raw": "not-json"},
        {"listing_raw": "[]"},
        {"listing": {"schema": 2, "gates": []}},
        {"listing": {"gates": None}},
        {"listing": {"gates": [{}]}},
    ],
)
def test_gate_listing_rejects_a_malformed_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cfg: dict
) -> None:
    repo = _install_gate(tmp_path, monkeypatch, cfg)
    with pytest.raises(ValueError, match="unusable listing"):
        _gate_listing(repo, e2e=False)


@pytest.mark.parametrize(
    ("cfg", "kwargs", "expect"),
    [
        (
            {
                "listing": {"gates": [{"name": "unit"}], "root": "$repo"},
                "run_code": 1,
                "run_stderr": "compiler exploded\n",
                "record": {
                    "fresh": True,
                    "finished": "2099-01-01T00:00:00+00:00",
                    "gates": [
                        {"status": "fail", "display": "from-display", "log": "/tmp/a.log"},
                        {"status": "timeout", "name": "from-name", "log": "/tmp/b.log"},
                        {"status": "error", "argv": ["go", "test"], "log": 123},
                        {"status": "interrupted"},
                        {"status": "ok", "name": "passed"},
                        "not-a-dict",
                    ],
                },
            },
            {},
            {
                "status": "fail",
                "failed": ["from-display", "from-name", "go test"],
                "logs": ["/tmp/a.log", "/tmp/b.log", ""],
            },
        ),
    ],
)
def test_run_one_gate_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cfg: dict,
    kwargs: dict,
    expect: dict,
) -> None:
    repo = _install_gate(tmp_path, monkeypatch, cfg)
    result = _run_one(repo, [str(tmp_path)], **kwargs)
    for key, value in expect.items():
        assert getattr(result, key) == value


def test_run_one_errors_when_gate_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    repo = tmp_path / "repo"
    repo.mkdir()
    result = _run_one(repo, [str(tmp_path)])
    assert result.status == "error"
    assert result.detail


def test_main_gates_without_gate_returns_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert main_gates(["--jobs", "1", str(tmp_path)]) == 2


def test_main_gates_empty_root_exits_0(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_gate(tmp_path, monkeypatch, {"listing": {"gates": []}})
    empty = tmp_path / "empty"
    empty.mkdir()
    assert main_gates(["--jobs", "1", str(empty)]) == 0


def test_main_gates_without_owned_orgs_returns_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _install_gate(tmp_path, monkeypatch, {"listing": {"gates": []}})
    (Path(os.environ["XDG_CONFIG_HOME"]) / "repo-ops" / "config.toml").write_text(
        'exclude = ["x"]\n'
    )
    assert main_gates(["--jobs", "1", str(tmp_path)]) == 2
    assert "owned_orgs is not set" in capsys.readouterr().err


def test_report_helpers(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    args = build_gates_parser().parse_args(["--e2e", "--skip-fresh"])
    assert args.e2e is True
    assert args.skip_fresh is True
    assert build_gates_parser().parse_args([]).skip_fresh is True
    assert build_gates_parser().parse_args(["--force"]).skip_fresh is False

    ok = GateResult(repo=tmp_path, label="a/ok", elapsed_s=1.5, gates=["unit"])
    skipped = GateResult(repo=tmp_path, label="a/skip", status="skipped", skip_reason="fresh")
    none = GateResult(repo=tmp_path, label="a/none", status="none")
    failed = GateResult(
        repo=tmp_path,
        label="a/fail",
        status="fail",
        failed=["lint"],
        logs=["/tmp/lint.log"],
        elapsed_s=3.0,
        e2e_left_out=1,
        record_partial=True,
        gate_record_reason="partial",
    )
    errored = GateResult(
        repo=tmp_path, label="a/err", status="error", detail="boom\nmore", elapsed_s=0.2
    )
    _print_report([ok, skipped, none, failed, errored], elapsed=4.0)
    out = capsys.readouterr().out
    assert "FAIL a/fail" in out
    assert "lint  /tmp/lint.log" in out
    assert "FAIL a/err" in out
    assert "boom" in out
    assert "slowest:" in out

    payload = failed.to_json()
    assert payload["record_partial"] is True
    assert payload["gate_record_reason"] == "partial"
    assert "skip_reason" not in payload
    assert skipped.to_json()["skip_reason"] == "fresh"

    doc = _report_document(
        [ok, skipped, none, failed, errored],
        roots=["/x"],
        elapsed=4.0,
        excluded=2,
        exit_code=1,
    )
    assert doc["skipped"] == 1
    assert doc["record_partial"] == 1
    assert doc["e2e_left_out"] == 1
    assert doc["excluded"] == 2
    assert doc["exit_code"] == 1


def test_gate_listing_nonzero_exit_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _install_gate(tmp_path, monkeypatch, {"listing_code": 1})
    with pytest.raises(ValueError, match="gate --json exited 1"):
        _gate_listing(repo, e2e=False)


def test_a_raising_worker_is_an_error_and_the_report_names_the_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("kaboom")

    monkeypatch.setattr("repo_ops_gates.gates._gate_listing", boom)
    result = _run_one(tmp_path, [str(tmp_path)])
    assert (result.status, result.detail) == ("error", "kaboom")

    result.detail = "gate: FAIL exit 1  lint  1s\nsrc/a.ts:3:1 lint/style error boom"
    _print_report([result], elapsed=1.0)
    assert "src/a.ts:3:1 lint/style error boom" in capsys.readouterr().out


def test_main_gates_sweep_filters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exclude drops discovered repos but never a named root; ignored scratch repos drop."""
    _install_gate(tmp_path, monkeypatch, {"listing": {"gates": []}})
    named, other, scratch = (tmp_path / n for n in ("named", "other", "scratch"))
    for d in (named, other, scratch):
        d.mkdir()
    found = {"n": str(named), "o": str(other), "s": str(scratch)}
    seen: list[Path] = []
    monkeypatch.setattr("repo_ops_gates.gates.discover_repos", lambda roots: found)
    monkeypatch.setattr(
        "repo_ops_gates.gates._unignored_repos",
        lambda repos: [(p, frozenset()) for p in repos.values() if p != str(scratch)],
    )
    monkeypatch.setattr("repo_ops_gates.gates.owned.filter_owned", lambda paths: paths)
    monkeypatch.setattr(
        "repo_ops_gates.gates._run_one",
        lambda repo, roots, **kw: seen.append(repo) or GateResult(repo=repo, label=repo.name),
    )
    assert main_gates(["--jobs", "1", "--exclude", "*", str(named)]) == 0
    assert seen == [named]
