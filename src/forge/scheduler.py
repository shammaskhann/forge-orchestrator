"""Decide what may start now, from task dependencies, the agent limit and free memory."""

import asyncio
from collections.abc import Awaitable, Callable

import psutil


def free_mb() -> int:
    return psutil.virtual_memory().available // 2**20


async def run_graph(
    ready: Callable[[], list[int]], start: Callable[[int], Awaitable[bool]], limit: int
) -> bool:
    """Run tasks until none are ready. After a failure nothing new starts, but running work finishes."""
    active: dict[int, asyncio.Task] = {}
    ok = True
    try:
        while True:
            if ok:
                waiting = [i for i in ready() if i not in active]
                for task_id in waiting[: limit - len(active)]:
                    active[task_id] = asyncio.create_task(start(task_id))
            if not active:
                return ok
            await asyncio.wait(active.values(), return_when=asyncio.FIRST_COMPLETED)
            for task_id in [i for i, t in active.items() if t.done()]:
                ok = active.pop(task_id).result() and ok
    finally:
        for t in active.values():
            t.cancel()
        await asyncio.gather(*active.values(), return_exceptions=True)


class MemoryGate:
    """Hold back a launch until enough memory is free."""

    def __init__(self, min_free: int, poll_seconds: float, free: Callable[[], int] = free_mb):
        self.min_free, self.poll, self.free = min_free, poll_seconds, free
        self._lock = asyncio.Lock()

    async def wait(self, say: Callable[[str], None], cancelled: Callable[[], bool]) -> None:
        async with self._lock:  # one launch at a time, so two waiters cannot claim the same memory
            told = False
            while (free := self.free()) < self.min_free and not cancelled():
                if not told:
                    say(
                        f"waiting for memory: {free} MB free, {self.min_free} MB needed. Close some apps to continue."
                    )
                    told = True
                await asyncio.sleep(self.poll)
