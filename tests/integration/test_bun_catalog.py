"""Integration test: an out-of-range bump moves a bun catalog entry, never the reference to it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import ghost_workspace, run_bun_install

from repo_ops_js_bun.bun import apply_bun

pytestmark = pytest.mark.integration


def test_out_of_range_bump_keeps_catalog_references(tmp_path: Path) -> None:
    root = {
        "name": "r",
        "private": True,
        "workspaces": {"packages": ["packages/*"], "catalog": {"is-odd": "^2.0.0"}},
        "dependencies": {"is-odd": "catalog:"},
    }
    member = {"name": "a", "version": "0.0.0", "dependencies": {"is-odd": "catalog:"}}
    (tmp_path / "packages" / "a").mkdir(parents=True)
    manifests = [tmp_path / "package.json", tmp_path / "packages" / "a" / "package.json"]
    for path, data in zip(manifests, (root, member), strict=True):
        path.write_text(json.dumps(data), encoding="utf-8")
    run_bun_install(tmp_path)

    behind = apply_bun(ghost_workspace(tmp_path, manager="bun", label="bun-catalog-test"))

    after = [json.loads(p.read_text(encoding="utf-8")) for p in manifests]
    assert not behind
    assert [m["dependencies"]["is-odd"] for m in after] == ["catalog:", "catalog:"]
    assert after[0]["workspaces"]["catalog"]["is-odd"].startswith("^3.")
