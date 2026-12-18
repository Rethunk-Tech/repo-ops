"""Tests for bounded thread-pool execution."""

from __future__ import annotations

import concurrent.futures

import pytest

from repo_ops_core.parallel import run_bounded_pool


def test_run_bounded_pool_returns_results_in_input_order(monkeypatch):
    class ImmediateExecutor(concurrent.futures.Executor):
        def submit(self, fn, /, *args, **kwargs):
            future = concurrent.futures.Future()
            future.set_result(fn(*args, **kwargs))
            return future

    def wait_for_latest(fs, *, return_when):
        futures = list(fs)
        done = {futures[-1]}
        return done, set(futures) - done

    monkeypatch.setattr(concurrent.futures, "wait", wait_for_latest)

    results = run_bounded_pool(ImmediateExecutor(), [0, 1, 2], lambda x: x * 10, max_in_flight=2)

    assert results == [0, 10, 20]


def test_run_bounded_pool_raising_task_finishes_the_rest_then_raises(caplog):
    """Every item runs; the failure is raised afterwards, never dropped."""
    import logging

    ran: list[int] = []

    def worker(x: int) -> int:
        ran.append(x)
        if x == 1:
            raise ValueError("boom")
        return x * 10

    with (
        caplog.at_level(logging.ERROR, logger="repo_ops_core.parallel"),
        concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool,
        pytest.raises(ExceptionGroup) as info,
    ):
        run_bounded_pool(pool, [0, 1, 2], worker, max_in_flight=2)

    assert [str(e) for e in info.value.exceptions] == ["boom"]
    assert sorted(ran) == [0, 1, 2]
    assert any("worker failed" in rec.message for rec in caplog.records)
