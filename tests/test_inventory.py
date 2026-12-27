"""``repo-ops inventory`` groups direct dependencies across checkouts."""

from __future__ import annotations

import json
from pathlib import Path

from _git import git

from repo_ops.cli import main


def test_inventory_groups_direct_deps_across_repos(tmp_path: Path, monkeypatch, capsys) -> None:
    config = tmp_path / "config"
    (config / "repo-ops").mkdir(parents=True)
    (config / "repo-ops" / "config.toml").write_text('owned_orgs = ["Acme"]\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    root = tmp_path / "src"
    for name, version in (("a", "^1.0.0"), ("b", "^2.0.0")):
        repo = root / name
        (repo / "test" / "fixtures").mkdir(parents=True)
        (repo / "package.json").write_text(
            json.dumps({"name": name, "dependencies": {"zod": version, "s": "link:../s"}})
        )
        (repo / "test" / "fixtures" / "package.json").write_text('{"dependencies":{"no":"1"}}')
        (repo / "go.mod").write_text(
            "module m\nrequire (\n\tx.io/a v1.0.0\n\tx.io/t v1.0.0 // indirect\n)\n"
        )
        (repo / ".gitignore").write_text("scratch/\n")
        (repo / "scratch").mkdir()
        (repo / "scratch" / "Dockerfile").write_text("FROM ignored:1\n")
        (repo / "Dockerfile").write_text("FROM alpine:3 AS base\nFROM base\n")
        git(repo, "init", "-q")

    assert main(["inventory", str(root), "--json"]) == 0

    result = json.loads(capsys.readouterr().out)
    assert set(result) == {"checkouts", "container", "go", "node"}
    a = next(v for v in result["checkouts"].values() if v["paths"] == [str(root / "a")])
    assert a["provides"] == {"go": ["m"], "node": ["a"]}
    assert a["local"] == {"node": ["s"]}
    assert [(r["package"], r["versions"], len(r["repos"])) for r in result["node"]] == [
        ("zod", ["^1.0.0", "^2.0.0"], 2)
    ]
    assert [r["package"] for r in result["go"]] == ["x.io/a"]
    assert [r["package"] for r in result["container"]] == ["alpine"]
