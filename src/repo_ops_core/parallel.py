"""Bounded thread-pool execution for upgrade plan/apply."""

from __future__ import annotations

import concurrent.futures
import logging
from collections.abc import Callable

_LOG = logging.getLogger(__name__)


def run_bounded_pool[T, R](
    pool: concurrent.futures.Executor,
    items: list[T],
    fn: Callable[[T], R],
    *,
    max_in_flight: int,
) -> list[R]:
    """Run *fn* over *items* with at most *max_in_flight* tasks at once.

    A raising worker does not stop the others: every item runs, then the
    failures are raised together as an ExceptionGroup, so a dropped item can
    never read as success. Workers that must not raise catch their own errors.
    """
    results: dict[int, R] = {}
    failures: list[Exception] = []
    pending = list(enumerate(items))
    futures: dict[concurrent.futures.Future[R], tuple[int, T]] = {}
    while pending or futures:
        while pending and len(futures) < max_in_flight:
            index, item = pending.pop(0)
            fut = pool.submit(fn, item)
            futures[fut] = (index, item)
        if not futures:
            break
        done, _ = concurrent.futures.wait(
            futures.keys(),
            return_when=concurrent.futures.FIRST_COMPLETED,
        )
        for fut in done:
            index, item = futures.pop(fut)
            try:
                result = fut.result()
            except Exception as exc:
                failures.append(exc)
                _LOG.exception(
                    "run_bounded_pool worker failed for item=%r",
                    item,
                )
                continue
            results[index] = result
    if failures:
        raise ExceptionGroup("run_bounded_pool workers failed", failures)
    return [results[index] for index in range(len(items))]
