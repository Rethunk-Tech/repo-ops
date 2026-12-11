"""push_gate_flags matches the flags rgit land gates with, so gate reuses a verify pass at push."""

from __future__ import annotations

import subprocess
from pathlib import Path

from repo_ops_gates.record import push_gate_flags


def _repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return tmp_path


def test_fuzz_always_and_isolate_only_with_a_pre_push_hook(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    assert push_gate_flags(repo) == ["--fuzz"]
    hook = repo / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\nexec gate\n")
    assert push_gate_flags(repo) == ["--fuzz", "--isolate"]
    # A workspace below the root finds the repo's hook too.
    (repo / "sub").mkdir()
    assert push_gate_flags(repo / "sub") == ["--fuzz", "--isolate"]


def test_outside_a_repo_is_fuzz_only(tmp_path: Path) -> None:
    assert push_gate_flags(tmp_path) == ["--fuzz"]
