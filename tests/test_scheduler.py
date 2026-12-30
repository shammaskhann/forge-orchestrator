import asyncio

import pytest

from forge.config import Settings
from forge.models import Resource
from forge.scheduler import Candidate, Limits, MemoryGate, Pressure, ResourceGuard, pick, run_graph


def task(id, **kw):
    return Candidate(id=id, key=f"t{id}", **kw)


def ids(tasks):
    return [t.id for t in tasks]


def test_order_is_path_then_priority_then_id():
    ready = [task(1), task(2, priority=5), task(3, path_length=2), task(4)]
    chosen, reasons = pick(ready, [], Limits(total=3))
    assert ids(chosen) == [3, 2, 1]
    assert "t3" in reasons[4]


def test_heavy_and_per_agent_limits():
    heavy = task(1, resource=Resource.HEAVY)
    chosen, why = pick([task(2, resource=Resource.HEAVY), task(3)], [heavy], Limits(total=3))
    assert ids(chosen) == [3] and "t1" in why[2]
    ready = [task(1, agent="a"), task(2, agent="a"), task(3, agent="b")]
    chosen, why = pick(ready, [], Limits(total=3, agents={"a": 1}))
    assert ids(chosen) == [1, 3] and "agent a" in why[2] and "t1" in why[2]


def test_exclusive_runs_alone():
    for new, old in ((True, False), (False, True)):
        chosen, why = pick([task(2, exclusive=new)], [task(1, exclusive=old)], Limits(total=3))
        assert not chosen and "t1" in why[2]


def test_file_scopes_conflict_only_within_a_role():
    running = [task(1, writes="code", files=("a.py",))]
    ready = [
        task(2, writes="code", files=("a.py",)),
        task(3, writes="code", files=("b.py",)),
        task(4, writes="tests", files=("a.py",)),
        task(5),
    ]
    chosen, why = pick(ready, running, Limits(total=9))
    assert ids(chosen) == [3, 4, 5] and "t1" in why[2]


def test_starving_task_goes_first_and_is_not_overtaken():
    chosen, _ = pick([task(1, path_length=9), task(2, passed_over=3), task(3, passed_over=4)], [], Limits())
    assert ids(chosen) == [3]
    ready = [task(2, exclusive=True, passed_over=3), task(3, path_length=9)]
    chosen, why = pick(ready, [task(1)], Limits(total=5))
    assert not chosen and "t2" in why[3]


def run(needs, start_result=lambda i: True, limits=Limits(total=2), agents=None, **kw):
    """Run a little graph; returns the outcome and the order tasks started in."""
    done, order = set(), []

    def ready():
        return [
            task(i, agent=(agents or {}).get(i, ""))
            for i, deps in needs.items()
            if i not in done and set(deps) <= done
        ]

    async def start(c):
        order.append(c.id)
        await asyncio.sleep(0.01)
        done.add(c.id)
        return start_result(c.id)

    return asyncio.run(run_graph(ready, start, lambda: limits, **kw)), order


def test_run_graph_follows_dependencies():
    assert run({1: [], 2: [], 3: [1, 2]}) == (True, [1, 2, 3])


def test_run_graph_reports_overtaking():
    told = []
    run(
        {1: [], 2: [], 3: []},
        agents={1: "a", 2: "a"},
        limits=Limits(total=2, agents={"a": 1}),
        waiting=lambda reasons, overtaken: told.append((set(reasons), overtaken)),
    )
    assert told[0] == ({2}, [2])


def test_run_graph_stops_after_a_failure_or_on_request():
    assert run({1: [], 2: [], 3: []}, lambda i: i != 1) == (False, [1, 2])
    assert run({1: []}, stop=lambda: True) == (True, [])


def test_run_graph_refuses_to_loop_when_nothing_can_start():
    with pytest.raises(RuntimeError, match="free slot"):
        run({1: []}, limits=Limits(total=0))


def test_run_graph_cancels_the_others_when_one_raises():
    cancelled = []

    async def start(c):
        if c.id == 1:
            await asyncio.sleep(0.01)
            raise ValueError("boom")
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.append(c.id)
            raise
        return True

    with pytest.raises(ValueError):
        asyncio.run(run_graph(lambda: [task(1), task(2)], start, lambda: Limits(total=2)))
    assert cancelled == [2]


def guard(cpu=0, processes=0, disk=10_000, **settings):
    now = {"cpu": cpu, "processes": processes, "disk": disk}
    pressure = Pressure(lambda: now["cpu"], lambda: now["processes"], lambda: now["disk"])
    kwargs = {"min_free_mb": 0, "max_light_workers": 3, **settings}
    return ResourceGuard(Settings(**kwargs), MemoryGate(0, 0.01), pressure), now


async def enter(g, said, engine=None, cancelled=lambda: False, hold=None):
    async with g.slot("light", engine, said.append, cancelled) as got:
        if hold:
            await hold.wait()
        return got


async def held_until(g, free, engine=None, busy=True):
    """Check a second launch waits, saying why once, until `free` is called."""
    said, release = [], asyncio.Event()
    first = asyncio.create_task(enter(g, [], engine, hold=release)) if busy else None
    await asyncio.sleep(0.01)
    second = asyncio.create_task(enter(g, said, engine))
    await asyncio.sleep(0.05)
    assert not second.done() and len(said) == 1
    assert g.busy["light"] == int(busy)  # waiting holds no place
    free(release)
    assert await asyncio.wait_for(second, 1)
    release.set()
    if first:
        await first
    assert g.busy["light"] == 0 and not +g.engines
    return said[0]


def test_engine_limit():
    g, _ = guard(engines={"claude": {"max_processes": 1}})
    assert "claude" in asyncio.run(held_until(g, lambda release: release.set(), "claude"))


@pytest.mark.parametrize(
    "reading, settings, word",
    [("cpu", {"max_cpu_percent": 90}, "processor"), ("processes", {"max_processes": 50}, "programs")],
)
def test_a_busy_pc_holds_back_only_beside_other_work(reading, settings, word):
    g, now = guard(**{reading: 99}, **settings)

    async def alone():
        return await enter(g, [])

    assert asyncio.run(asyncio.wait_for(alone(), 1))
    assert word in asyncio.run(held_until(g, lambda release: now.update({reading: 0})))


def test_low_disk_holds_back_every_launch():
    g, now = guard(disk=10, min_free_disk_mb=500)
    said = asyncio.run(held_until(g, lambda release: now.update(disk=1000), busy=False))
    assert "disk space" in said


def test_cancel_while_held_back():
    g, _ = guard(disk=10)
    stop, said = [], []

    async def go():
        waiting = asyncio.create_task(enter(g, said, "claude", cancelled=lambda: bool(stop)))
        await asyncio.sleep(0.03)
        stop.append(True)
        return await asyncio.wait_for(waiting, 1)

    assert asyncio.run(go()) is False
    assert len(said) == 1 and g.busy["light"] == 0 and not +g.engines


def test_default_readings_work(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_HOME", str(tmp_path / "not" / "there"))
    read = Pressure()
    assert read.free_disk_mb() > 0 and read.processes() > 0 and read.cpu_percent() >= 0
