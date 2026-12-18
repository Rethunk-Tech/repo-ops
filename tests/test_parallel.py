"""Tests for bounded thread-pool execution."""

from __future__ import annotations

import concurrent.futures
import threading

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


def test_run_bounded_pool_respects_max_in_flight_and_returns_every_result():
    """Only max_in_flight workers run together, and all items produce results."""
    items = list(range(8))
    limit = 3
    active = 0
    peak = 0
    lock = threading.Lock()
    first_batch = threading.Barrier(limit + 1)
    release = threading.Event()
    results: list[int] = []

    def worker(x: int) -> int:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        if x < limit:
            first_batch.wait()
        release.wait()
        with lock:
            active -= 1
        return x * 10

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(items)) as pool:
        runner = threading.Thread(
            target=lambda: results.extend(
                run_bounded_pool(pool, items, worker, max_in_flight=limit)
            )
        )
        runner.start()
        first_batch.wait()
        assert active == limit
        release.set()
        runner.join(timeout=5)

    assert not runner.is_alive()
    assert peak <= limit
    assert sorted(results) == [x * 10 for x in items]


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
