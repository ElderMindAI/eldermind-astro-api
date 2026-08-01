"""Concurrency guard for CPU-bound work (§2.5, condition 2).

The production box has **one vCPU**, shared with the report backend, its RQ
worker, the Next.js frontend and an unrelated service. A bundle costs ~41 ms of
CPU and a transit scan ~932 ms. Python's GIL makes that work serial anyway, so
letting requests pile up does not make them faster — it just starves everything
else on the machine.

So calculations run inside a semaphore and, crucially, on a worker thread. The
thread matters: a CPU-bound function called directly in an async handler blocks
the event loop, and then even `/health` stops answering.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, TypeVar

from app.config import get_settings
from app.errors import ApiError

T = TypeVar("T")

_semaphore: asyncio.Semaphore | None = None


def get_semaphore() -> asyncio.Semaphore:
    """Lazily created so it binds to the running loop, not to import time."""
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(get_settings().max_concurrent_calculations)
    return _semaphore


def reset_semaphore() -> None:
    """Drop the semaphore so the next call rebuilds it. For tests."""
    global _semaphore
    _semaphore = None


async def run_calculation(func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run a CPU-bound engine call under the concurrency limit.

    Raises:
        ApiError: `SERVICE_BUSY` when no slot frees up in time. A 503 with
            `Retry-After` is a better answer than an open connection: the client
            can back off, and we do not accumulate work we cannot do.
    """
    settings = get_settings()
    semaphore = get_semaphore()

    try:
        await asyncio.wait_for(
            semaphore.acquire(), timeout=settings.calculation_queue_timeout_seconds
        )
    except asyncio.TimeoutError as exc:
        raise ApiError(
            "SERVICE_BUSY",
            "The calculation queue is saturated. Retry shortly.",
            headers={"Retry-After": "5"},
        ) from exc

    try:
        return await asyncio.to_thread(func, *args, **kwargs)
    finally:
        semaphore.release()
