"""Decide what may start now, from the limits, the files each task touches and how busy the PC is."""

import asyncio
import shutil
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal

import psutil

from .config import Settings, home
from .graph import overlap
from .models import Resource

Kind = Literal["agent", "light", "heavy"]


def free_mb() -> int:
    return psutil.virtual_memory().available // 2**20


def free_disk_mb() -> int:
    """Free space where FORGE keeps its data, which may not exist yet."""
    path = home().resolve()
    while not path.exists() and path != path.parent:
        path = path.parent
    return shutil.disk_usage(path).free // 2**20


def _cached(read: Callable[[], float], seconds: float = 2) -> Callable[[], float]:
    last = [float("-inf"), 0.0]

    def cached() -> float:
        if time.monotonic() - last[0] >= seconds:
            last[:] = time.monotonic(), read()
        return last[1]

    return cached


@dataclass(frozen=True)
class Pressure:
    """Readings of how busy the PC is."""

    # Cached: counting processes is slow on Windows, and CPU load over a very short window jumps about.
    cpu_percent: Callable[[], float] = field(
        default_factory=lambda: _cached(lambda: psutil.cpu_percent(interval=None))
    )
    processes: Callable[[], float] = field(default_factory=lambda: _cached(lambda: len(psutil.pids())))
    free_disk_mb: Callable[[], int] = free_disk_mb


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


def _rank(task: Candidate) -> tuple[int, int, int]:
    """Smaller goes first: longer path, then higher priority, then lower id."""
    return -task.path_length, -task.priority, task.id


def _blocker(task: Candidate, others: list[Candidate], limits: Limits) -> str | None:
    """Why the task cannot start beside the others, or None if it can."""

    def names(tasks: list[Candidate]) -> str:
        return ", ".join(t.key for t in tasks)

    if len(others) >= limits.total:
        busy = f": {names(others)}" if others else ""
        return f"waiting for a free slot, at most {limits.total} task(s) run at once{busy}"
    heavy = [t for t in others if t.resource == Resource.HEAVY]
    if task.resource == Resource.HEAVY and len(heavy) >= limits.heavy:
        return f"waiting for heavy work to finish: {names(heavy)}" if heavy else "no heavy work is allowed"
    cap = limits.agents.get(task.agent)
    same = [t for t in others if t.agent == task.agent]
    if cap is not None and len(same) >= cap:
        busy = f": {names(same)}" if same else ""
        return f"waiting for agent {task.agent}, which runs at most {cap} task(s) at once{busy}"
    for other in others:
        if task.exclusive:
            return f"must run alone, so it waits for {other.key}"
        if other.exclusive:
            return f"waiting for {other.key}, which must run alone"
        if task.writes is not None and task.writes == other.writes and overlap(task.files, other.files):
            return f"may change the same files as {other.key}"
    return None


def pick(
    ready: list[Candidate], running: list[Candidate], limits: Limits
) -> tuple[list[Candidate], dict[int, str]]:
    """What to start now, best first, and for each task left waiting the reason in plain words."""

    def order(task: Candidate) -> tuple:
        starving = task.passed_over >= limits.patience
        return not starving, -task.passed_over if starving else 0, _rank(task)

    chosen: list[Candidate] = []
    reasons: dict[int, str] = {}
    first: Candidate | None = None  # a starving task left waiting; nothing may overtake it
    for task in sorted(ready, key=order):
        if first:
            reasons[task.id] = f"waiting for {first.key} to start first, it has been passed over too often"
        elif why := _blocker(task, running + chosen, limits):
            reasons[task.id] = why
            if task.passed_over >= limits.patience:
                first = task
        else:
            chosen.append(task)
    return chosen, reasons


async def run_graph(
    ready: Callable[[], list[Candidate]],
    start: Callable[[Candidate], Awaitable[bool]],
    limits: Callable[[], Limits],
    *,
    stop: Callable[[], bool] = lambda: False,
    waiting: Callable[[dict[int, str], list[int]], None] = lambda reasons, overtaken: None,
) -> bool:
    """Run tasks until none are ready. After a failure nothing new starts, but running work finishes."""
    active: dict[int, tuple[Candidate, asyncio.Task[bool]]] = {}
    ok, told = True, {}
    try:
        while True:
            if ok and not stop():
                queued = [c for c in ready() if c.id not in active]
                chosen, reasons = pick(queued, [c for c, _ in active.values()], limits())
                for task in chosen:
                    active[task.id] = task, asyncio.create_task(start(task))
                if chosen or reasons != told:
                    overtaken = [
                        c.id for c in queued if c.id in reasons and any(_rank(s) > _rank(c) for s in chosen)
                    ]
                    waiting(reasons, overtaken)
                    told = reasons
                if queued and not active:
                    raise RuntimeError(f"no task can start: {reasons}")
            if not active:
                return ok
            await asyncio.wait([t for _, t in active.values()], return_when=asyncio.FIRST_COMPLETED)
            for task_id in [i for i, (_, t) in active.items() if t.done()]:
                ok = active.pop(task_id)[1].result() and ok
    finally:
        for _, t in active.values():
            t.cancel()
        await asyncio.gather(*(t for _, t in active.values()), return_exceptions=True)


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

    def __init__(self, settings: Settings, gate: MemoryGate | None = None, pressure: Pressure | None = None):
        self.settings = settings
        self.pressure = pressure or Pressure()
        self.gate = gate or MemoryGate(settings.min_free_mb, settings.memory_poll_seconds)
        self.limits: dict[str, int] = {
            "agent": settings.max_coding_agents,
            "light": settings.max_light_workers,
            "heavy": settings.max_heavy_checks,
        }
        self.busy: dict[str, int] = dict.fromkeys(self.limits, 0)
        self.engines: Counter[str] = Counter()  # running per engine, whatever the kind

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

    def _hold(self, kind: Kind, engine: str | None) -> tuple[str, str] | None:
        """What holds a launch back now, as (which limit, what to tell the user), or None."""
        if not self._open(kind):
            return "kind", self.WHY[kind]
        cap = self.settings.engine(engine).max_processes if engine else None
        if cap is not None and self.engines[engine] >= cap:
            return "engine", f"waiting for {engine} to finish other work, it runs at most {cap} at once"
        s, read = self.settings, self.pressure
        if s.min_free_disk_mb and (free := read.free_disk_mb()) < s.min_free_disk_mb:
            need = s.min_free_disk_mb
            return "disk", f"waiting for disk space: {free} MB free, {need} MB needed. Free some to continue."
        # Only beside our own work, or other programs could make FORGE wait for ever.
        if not any(self.busy.values()):
            return None
        if s.max_cpu_percent and read.cpu_percent() >= s.max_cpu_percent:
            return "cpu", "waiting because the processor is busy"
        if s.max_processes and read.processes() >= s.max_processes:
            return "processes", "waiting because too many programs are running on this PC"
        return None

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
        told: set[str] = set()
        while not cancelled() and (hold := self._hold(kind, engine)):
            if hold[0] not in told:
                say(hold[1])
                told.add(hold[0])
            await asyncio.sleep(min(self.gate.poll, 0.2))
        if cancelled():
            yield False
            return
        self.busy[kind] += 1  # no await since _hold, so no one else took the place
        if engine:
            self.engines[engine] += 1
        try:
            await self.gate.wait(say, cancelled, self.need_mb(engine))
            yield not cancelled()
        finally:
            self.busy[kind] -= 1
            if engine:
                self.engines[engine] -= 1
