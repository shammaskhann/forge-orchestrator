import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from forge.config import RetrySettings, Settings, load_settings
from forge.contract import ErrorCategory as C
from forge.contract import ExecutionError
from forge.db import DB
from forge.policy import RULES, Action, decide, retryable
from forge.registry import load_agents
from forge.router import Router
from forge.scheduler import MemoryGate, ResourceGuard


@pytest.fixture(autouse=True)
def forge_home(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_HOME", str(tmp_path))
    return tmp_path


def after(category, attempts=1, history=(), fallback=True, wrote=False, settings=None, retry_after=None):
    error = ExecutionError(category=category, retry_after_seconds=retry_after)
    return decide(
        error, attempts_on_engine=attempts, history=list(history), has_fallback=fallback,
        wrote_files=wrote, settings=settings or Settings(),
    )  # fmt: skip


# category, has a fallback, first failure, second failure of the same kind
TABLE = [
    (C.NETWORK, True, Action.RETRY, Action.FALLBACK),
    (C.NETWORK, False, Action.RETRY, Action.STOP),
    (C.RATE_LIMIT, True, Action.FALLBACK, Action.FALLBACK),
    (C.RATE_LIMIT, False, Action.RETRY, Action.STOP),
    (C.AUTH, True, Action.FALLBACK, Action.FALLBACK),
    (C.AUTH, False, Action.STOP, Action.STOP),
    (C.MISSING_BINARY, True, Action.FALLBACK, Action.FALLBACK),
    (C.MISSING_BINARY, False, Action.STOP, Action.STOP),
    (C.PERMISSION, True, Action.FALLBACK, Action.FALLBACK),
    (C.PERMISSION, False, Action.STOP, Action.STOP),
    (C.INVALID_OUTPUT, True, Action.REPAIR, Action.FALLBACK),
    (C.INVALID_OUTPUT, False, Action.REPAIR, Action.STOP),
    (C.SCOPE, True, Action.FEEDBACK, Action.FALLBACK),
    (C.SCOPE, False, Action.FEEDBACK, Action.STOP),
    (C.EVIDENCE, True, Action.FEEDBACK, Action.FALLBACK),
    (C.EVIDENCE, False, Action.FEEDBACK, Action.STOP),
    (C.TIMEOUT, True, Action.FALLBACK, Action.FALLBACK),
    (C.TIMEOUT, False, Action.RETRY, Action.STOP),
    (C.STALLED, True, Action.RETRY, Action.FALLBACK),
    (C.STALLED, False, Action.RETRY, Action.STOP),
    (C.ENGINE, True, Action.RETRY, Action.FALLBACK),
    (C.ENGINE, False, Action.RETRY, Action.STOP),
    (C.CANCELLED, True, Action.STOP, Action.STOP),
    (C.CANCELLED, False, Action.STOP, Action.STOP),
]


@pytest.mark.parametrize("category,fallback,first,second", TABLE)
def test_decision_table(category, fallback, first, second):
    assert after(category, fallback=fallback).action == first
    assert after(category, 2, [category], fallback).action == second


def test_every_category_has_a_rule():
    assert set(RULES) == set(C) == {row[0] for row in TABLE}
    assert [c for c in C if not retryable(c)] == [C.MISSING_BINARY, C.AUTH, C.PERMISSION, C.CANCELLED]


@pytest.mark.parametrize("category", list(C))
def test_written_files_are_always_reconciled(category):
    for fallback in (True, False):
        assert after(category, fallback=fallback, wrote=True).reconcile
        assert not after(category, fallback=fallback).reconcile


def test_scope_and_evidence_share_one_feedback():
    assert after(C.EVIDENCE, 2, [C.SCOPE], settings=Settings(retry={"max_attempts": 5})).action == "fallback"


def test_limits_come_from_settings():
    off = Settings(retry=RetrySettings(transient_network=False, malformed_output=0, max_attempts=1))
    assert after(C.NETWORK, settings=off).action == Action.FALLBACK
    assert after(C.INVALID_OUTPUT, fallback=False, settings=off).action == Action.STOP
    assert after(C.ENGINE, settings=off).action == Action.FALLBACK


def test_RET_001_rate_limit_backs_off_boundedly_or_falls_back():
    assert after(C.RATE_LIMIT).action == Action.FALLBACK
    assert after(C.RATE_LIMIT, fallback=False).delay_seconds == 30
    assert after(C.RATE_LIMIT, fallback=False, retry_after=90).delay_seconds == 90
    assert after(C.RATE_LIMIT, fallback=False, retry_after=3600).action == Action.STOP
    assert after(C.RATE_LIMIT, 2, [C.RATE_LIMIT], False).action == Action.STOP
    many = Settings(retry={"max_attempts": 9, "max_backoff_seconds": 40})
    assert after(C.NETWORK, 2, [C.NETWORK], settings=many).delay_seconds == 10
    assert after(C.NETWORK, 8, [C.NETWORK] * 7, settings=many).delay_seconds == 40


def test_RET_002_timeout_after_partial_changes_reconciles_before_any_rerun():
    moved = after(C.TIMEOUT, wrote=True)
    assert (moved.action, moved.reconcile) == (Action.FALLBACK, True)
    alone = after(C.TIMEOUT, fallback=False, wrote=True)
    assert (alone.action, alone.reconcile) == (Action.RETRY, True)
    assert after(C.TIMEOUT, 2, [C.TIMEOUT], False, True).action == Action.STOP


def test_default_profiles_keep_each_agents_engine_order():
    assert {a.id: a.engines for a in load_agents().values()} == {
        "architect": ["claude", "antigravity"],
        "backend-dev": ["claude", "opencode"],
        "code-reviewer": ["antigravity", "claude"],
        "cto": ["claude", "antigravity"],
        "database-engineer": ["claude", "opencode"],
        "frontend-dev": ["claude", "opencode"],
        "technical-writer": ["opencode", "claude"],
        "test-engineer": ["opencode", "claude"],
    }


def test_overriding_one_profile_keeps_the_others(forge_home):
    (forge_home / "config.yaml").write_text("routing:\n  profiles:\n    review:\n      preferred: claude\n")
    assert len(load_settings().routing.profiles) == 6
    agents = load_agents()
    assert agents["code-reviewer"].engines == ["claude"]
    assert agents["cto"].engines == ["claude", "antigravity"]


@pytest.mark.parametrize(
    "raw",
    [
        {"routing": {"profiles": {"reveiw": {"preferred": "claude"}}}},
        {"routing": {"profiles": {"review": {"preferred": "gemini"}}}},
        {"routing": {"profiles": {"review": {"preferred": "claude", "fallback": ["native"]}}}},
        {"engines": {"gemini": {}}},
    ],
)
def test_unknown_profile_or_engine_names_are_rejected(raw):
    with pytest.raises(ValidationError):
        Settings.model_validate(raw)


class Stub:
    def __init__(self, name, can_write=True, enabled=True, path="x"):
        self.name, self.can_write, self.path = name, can_write, path
        self.config = Settings(engines={name: {"enabled": enabled}}).engine(name)

    def executable(self):
        return self.path


def stamp(seconds_ago):
    return (datetime.now(UTC) - timedelta(seconds=seconds_ago)).isoformat(timespec="seconds")


def failed(db, seconds_ago, kind="rate_limit", retry_after=None, column=True):
    if not db.one("SELECT 1 FROM projects"):
        db.insert("projects", name="p", path="p", config="{}", created_at=stamp(0))
        db.insert(
            "workflow_runs", id="r", project_id=1, request="q", stage="s", status="s", base_sha="x",
            config="{}", created_at=stamp(0), updated_at=stamp(0),
        )  # fmt: skip
    values = {"retry_after_seconds": retry_after} if column else {}
    db.insert(
        "agent_runs", run_id="r", stage="s", agent="a", engine="claude", status="failed", error_kind=kind,
        log_dir="", started_at=stamp(seconds_ago), ended_at=stamp(seconds_ago), **values,
    )  # fmt: skip


def has_column(db):
    return any(r["name"] == "retry_after_seconds" for r in db.all("PRAGMA table_info(agent_runs)"))


def test_candidates_record_why_each_engine_was_skipped(forge_home):
    router = Router(DB(forge_home / "a.db"), {"claude": Stub("claude", path=None)}, 30)
    backend = load_agents()["backend-dev"]
    assert router.candidates(backend) == ([], ["claude: not installed", "opencode: disabled"])
    router.adapters = {"claude": Stub("claude", enabled=False), "opencode": Stub("opencode", False)}
    assert router.candidates(backend)[1] == ["claude: disabled", "opencode: read-only engine"]
    router.adapters = {"claude": Stub("claude"), "opencode": Stub("opencode")}
    choices = router.explain(backend, avoid={"claude"})
    assert [(c.engine, c.eligible) for c in choices] == [("opencode", True), ("claude", True)]
    assert [a.name for a in router.candidates(backend, {"claude"})[0]] == ["opencode", "claude"]


@pytest.mark.parametrize("kind", ["rate_limit", "quota"])
def test_cooldown_without_the_retry_after_column(forge_home, kind):
    db = DB(forge_home / "a.db")
    if has_column(db):
        pytest.skip("migration 003 is present")
    router = Router(db, {}, 30)
    failed(db, 3600, kind, column=False)
    assert not router.cooling("claude")
    failed(db, 60, kind, column=False)
    assert router.cooling("claude") and not router.cooling("opencode")


def test_retry_after_from_the_latest_failure_is_honoured(forge_home):
    db = DB(forge_home / "a.db")
    if not has_column(db):
        db.run("ALTER TABLE agent_runs ADD COLUMN retry_after_seconds REAL")
    router = Router(db, {}, 30)
    failed(db, 120, retry_after=7200)
    assert router.cooling("claude")
    failed(db, 90, retry_after=10)  # newer, and already over
    assert not router.cooling("claude")
    failed(db, 60)  # no retry-after: the configured cooldown
    assert router.cooling("claude")


def quiet():
    return False


def guard(min_free=0, free=lambda: 10**6, **settings):
    return ResourceGuard(Settings(min_free_mb=0, **settings), MemoryGate(min_free, 0.01, free))


def test_RES_001_low_memory_queues_then_releases():
    readings, said = iter([100, 100, 5000]), []
    g = guard(1500, lambda: next(readings, 5000))

    async def go():
        async with g.slot("agent", "claude", said.append, quiet) as ok:
            return ok

    assert asyncio.run(go()) and len(said) == 1 and "waiting for memory" in said[0]
    assert next(readings, None) is None and g.busy["agent"] == 0


def test_memory_need_depends_on_the_engine():
    assert guard(0).need_mb("opencode") == 0
    g = guard(500)
    assert (g.need_mb(None), g.need_mb("claude"), g.need_mb("opencode")) == (500, 510, 760)
    assert guard(1000).need_mb("opencode") == 1000


@pytest.mark.parametrize(
    "first,second,together",
    [
        ("agent", "agent", False), ("light", "light", False), ("heavy", "heavy", False),
        ("agent", "heavy", False), ("heavy", "agent", False), ("agent", "light", True),
    ],
)  # fmt: skip
def test_slot_limits(first, second, together):
    g, events, said = guard(), [], []

    async def use(kind, name):
        async with g.slot(kind, None, said.append, quiet):
            events.append(f"+{name}")
            await asyncio.sleep(0.05)
            events.append(f"-{name}")

    async def go():
        await asyncio.wait_for(asyncio.gather(use(first, "a"), use(second, "b")), 5)

    asyncio.run(go())
    assert (events[:2] == ["+a", "+b"]) == together
    assert len(said) == (not together) and not any(g.busy.values())


def test_slot_is_released_after_an_error_or_task_cancellation():
    g = guard(1500, lambda: 0)

    async def hold():
        async with g.slot("agent", None, lambda m: None, quiet):
            pass

    async def go():
        task = asyncio.create_task(hold())  # stuck waiting for memory
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        g.gate.free = lambda: 5000
        with pytest.raises(RuntimeError):
            async with g.slot("agent", None, print, quiet):
                raise RuntimeError
        await asyncio.wait_for(hold(), 1)

    asyncio.run(go())
    assert not any(g.busy.values())


@pytest.mark.parametrize("stuck_on", ["slot", "memory", "memory lock"])
def test_cancel_ends_any_wait(stuck_on):
    g, stop = guard(0 if stuck_on == "slot" else 1500, lambda: 0), []

    async def use(cancelled):
        async with g.slot("agent" if stuck_on != "memory lock" else "light", None, str, cancelled) as ok:
            await asyncio.sleep(0.3)
            return ok

    async def other():
        async with g.slot("agent", None, str, lambda: bool(stop)):
            await asyncio.sleep(0.5 if stuck_on == "slot" else 0)

    async def go():
        first = asyncio.create_task(other()) if stuck_on != "memory" else None
        await asyncio.sleep(0.02)
        mine = []
        second = asyncio.create_task(use(lambda: bool(mine)))
        await asyncio.sleep(0.05)
        mine.append(1)
        assert await asyncio.wait_for(second, 1) is False
        stop.append(1)
        if first:
            await asyncio.wait_for(first, 2)

    asyncio.run(go())
    assert not any(g.busy.values())
