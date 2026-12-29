"""Decide what may start now, from task dependencies, the agent limit and free memory."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal

import psutil

from .config import Settings
from .models import Resource

Kind = Literal["agent", "light", "heavy"]


def free_mb() -> int:
    return psutil.virtual_memory().available // 2**20


@dataclass(frozen=True)
class Candidate:
    """A task as the scheduler sees it. It knows nothing of engines or of what agents are called for."""

    id: int
    key: str
    agent: str = ""  # empty when FORGE does the work itself or the agent is chosen later
    resource: Resource = Resource.STANDARD
    writes: str | None = None  # code, tests or docs. Roles cannot write each other's files (gate G3)
    files: tuple[str, ...] = ()  # patterns it is expected to change; empty means not known
    exclusive: bool = False  # works in the run's main worktree, so nothing may run beside it
    path_length: int = 1  # tasks in the longest chain that starts here
    priority: int = 0
    passed_over: int = 0  # times a later-ranked task was started instead


@dataclass(frozen=True)
class Limits:
    total: int = 1
    heavy: int = 1
    agents: dict[str, int] = field(default_factory=dict)  # agent -> its own max_parallel_runs
    patience: int = 3  # a task passed over this often goes first


def pick(
    ready: list[Candidate], running: list[Candidate], limits: Limits
) -> tuple[list[Candidate], dict[int, str]]:
    """What to start now, best first, and for each task left waiting the reason in plain words."""
    raise NotImplementedError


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

    async def wait(
        self, say: Callable[[str], None], cancelled: Callable[[], bool], need: int | None = None
    ) -> None:
        need = self.min_free if need is None else need
        while self._lock.locked():  # a cancelled launch must not queue behind one still waiting
            if cancelled():
                return
            await asyncio.sleep(min(self.poll, 0.2))
        async with self._lock:  # one launch at a time, so two waiters cannot claim the same memory
            told, clock = False, asyncio.get_running_loop().time
            while (free := self.free()) < need and not cancelled():
                if not told:
                    say(f"waiting for memory: {free} MB free, {need} MB needed. Close some apps to continue.")
                    told = True
                again = clock() + self.poll
                while (left := again - clock()) > 0 and not cancelled():
                    await asyncio.sleep(min(left, 0.2))


class ResourceGuard:
    """Limits on what runs at once. In-process is enough: only one FORGE process works at a time."""

    WHY = {
        "agent": "waiting for a free agent slot or for checks to finish",
        "light": "waiting for another docs or tests agent to finish",
        "heavy": "waiting for the coding agent or other checks to finish before running checks",
    }

    def __init__(self, settings: Settings, gate: MemoryGate | None = None):
        self.settings = settings
        self.gate = gate or MemoryGate(settings.min_free_mb, settings.memory_poll_seconds)
        self.limits: dict[str, int] = {
            "agent": settings.max_coding_agents,
            "light": settings.max_light_workers,
            "heavy": settings.max_heavy_checks,
        }
        self.busy: dict[str, int] = dict.fromkeys(self.limits, 0)

    def need_mb(self, engine: str | None) -> int:
        """Free memory wanted before a launch. A gate set to 0 never waits."""
        if not self.gate.min_free:
            return 0
        expected = self.settings.expected_mb(engine) if engine else 0
        return max(self.gate.min_free, expected + self.settings.memory_reserve_mb if expected else 0)

    def _open(self, kind: Kind) -> bool:
        # A coding agent and a build or test run together are too much for 8 GB.
        other = {"agent": "heavy", "heavy": "agent"}.get(kind)
        return self.busy[kind] < self.limits[kind] and not (other and self.busy[other])

    @asynccontextmanager
    async def slot(
        self,
        kind: Kind,
        engine: str | None,
        say: Callable[[str], None],
        cancelled: Callable[[], bool],
    ) -> AsyncIterator[bool]:
        """Hold a place while the block runs. Yields False, holding nothing, if cancelled while queued.

        Do not nest slots: a coding agent that waits for a check inside its own slot waits for ever.
        """
        told = False
        while not cancelled() and not self._open(kind):
            if not told:
                say(self.WHY[kind])
                told = True
            await asyncio.sleep(min(self.gate.poll, 0.2))
        if cancelled():
            yield False
            return
        self.busy[kind] += 1  # no await since _open, so no one else took the place
        try:
            await self.gate.wait(say, cancelled, self.need_mb(engine))
            yield not cancelled()
        finally:
            self.busy[kind] -= 1
