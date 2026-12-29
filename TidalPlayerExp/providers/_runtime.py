"""Shared bounded blocking executor helpers for provider I/O pools."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any


async def await_detached(awaitable: Any, timeout: float | None = None) -> Any:
    """Await a task/future without cancelling it when the caller times out or cancels."""
    future = asyncio.ensure_future(awaitable)
    done, _ = await asyncio.wait((future,), timeout=timeout)
    if not done:
        raise asyncio.TimeoutError
    return future.result()


class BoundedBlockingExecutor:
    """Run blocking provider calls on a bounded thread pool without starving callers."""

    __slots__ = ("executor", "slots")

    def __init__(self, max_workers: int, thread_name_prefix: str) -> None:
        self.executor: Any = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix=thread_name_prefix,
        )
        self.slots = asyncio.BoundedSemaphore(max_workers)

    async def run(self, func: Callable[[], Any], timeout: float = 10.0) -> Any:
        """Execute ``func`` within ``timeout``, releasing its slot when the worker finishes."""
        if timeout <= 0:
            raise asyncio.TimeoutError
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        await asyncio.wait_for(self.slots.acquire(), timeout=timeout)
        remaining = deadline - loop.time()
        if remaining <= 0:
            self.slots.release()
            raise asyncio.TimeoutError
        try:
            future = loop.run_in_executor(self.executor, func)
        except BaseException:
            self.slots.release()
            raise

        def _completed(completed: asyncio.Future[Any]) -> None:
            self.slots.release()
            if not completed.cancelled():
                completed.exception()

        future.add_done_callback(_completed)
        return await await_detached(future, timeout=remaining)

    def shutdown(self) -> None:
        """Stop accepting new work and cancel queued futures without blocking."""
        self.executor.shutdown(wait=False, cancel_futures=True)
