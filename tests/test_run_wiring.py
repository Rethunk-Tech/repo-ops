"""Tests that run.py wires new flags correctly into orchestration."""

from __future__ import annotations

from unittest.mock import patch


def test_jobs_default_resolves_to_gate_sized_pool():
    """--jobs default None resolves to the gate-sized default in run_upgrade."""
    from repo_ops_core.cli import default_jobs
    from repo_ops_upgrade.run import run_upgrade

    called_with_jobs: list[int] = []

    def _fake_body(**kwargs):
        called_with_jobs.append(kwargs["args"].jobs)
        return 0

    with patch("repo_ops_upgrade.run._run_upgrade_body", _fake_body):
        run_upgrade(apply=False, argv=["/tmp"])

    assert len(called_with_jobs) == 1
    expected = default_jobs()
    assert called_with_jobs[0] == expected


def test_jobs_explicit_not_overridden():
    """--jobs 3 stays 3 (not overridden by cpu_count resolution)."""
    from repo_ops_upgrade.run import run_upgrade

    called_with_jobs: list[int] = []

    def _fake_body(**kwargs):
        called_with_jobs.append(kwargs["args"].jobs)
        return 0

    with patch("repo_ops_upgrade.run._run_upgrade_body", _fake_body):
        run_upgrade(apply=False, argv=["/tmp", "--jobs", "3"])

    assert called_with_jobs[0] == 3
