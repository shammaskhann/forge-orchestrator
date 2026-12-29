"""StateService: legal moves, leases, races, approvals, transactions, the audit trail and migration 005."""

import json
import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import psutil
import pytest

import forge.db
from forge.db import DB
from forge.models import (
    TASK_LEASED,
    TASK_MOVES,
    TASK_RECOVERY,
    WORKFLOW_MOVES,
    WORKFLOW_RECOVERY,
    ApprovalStatus,
    Status,
    TaskStatus,
)
from forge.state import IllegalTransition, LeaseLost, StateService, owner_alive, process_owner

SECRET = "ghp_" + "a1B2c3" * 6
DEAD = f"{os.getpid()}:1.0"  # this pid, but of a process that started long ago


class Clock:
    def __init__(self):
        self.at = 1000.0

    def __call__(self):
        return self.at


def seed(db, runs=("r",)):
    db.insert("projects", id=1, name="p", path="p", config="{}", created_at="t")
    for run_id in runs:
        add_run(db, run_id)


def add_run(db, run_id, status="running"):
    db.insert(
        "workflow_runs", id=run_id, project_id=1, request="q", stage="build", status=status, base_sha="s",
        config="{}", created_at="t", updated_at="t",
    )  # fmt: skip


def add_task(db, status="pending", run_id="r", key=None):
    key = key or f"k{db.one('SELECT COUNT(*) FROM tasks')[0]}"
    return db.insert(
        "tasks", run_id=run_id, key=key, kind="build", title="t", description="d", agent="a",
        acceptance="[]", status=status,
    )  # fmt: skip


def add_lease(db, task_id, owner, run_uuid="u", expires=1e12):
    db.insert(
        "task_leases", task_id=task_id, run_uuid=run_uuid, owner=owner, acquired_at=0, expires_at=expires
    )


def rows(db, sql, *args):
    return [dict(r) for r in db.all(sql, *args)]


def status(db, task_id):
    return db.one("SELECT status FROM tasks WHERE id = ?", task_id)[0]


def lease(db, task_id):
    row = db.one("SELECT * FROM task_leases WHERE task_id = ?", task_id)
    return row and dict(row)


def events(db, type=None):
    found = rows(db, "SELECT * FROM events ORDER BY id")
    return [e for e in found if type is None or e["type"] == type]


def snapshot(db):
    return [
        rows(db, f"SELECT * FROM {t} ORDER BY 1") for t in ("workflow_runs", "tasks", "task_leases", "events")
    ]


@pytest.fixture
def path(tmp_path):
    return tmp_path / "forge.db"


@pytest.fixture
def db(path):
    d = DB(path)
    seed(d)
    yield d
    d.close()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def svc(db, clock):
    return StateService(db, lease_seconds=60, clock=clock)


def service(db, clock, owner):
    return StateService(db, lease_seconds=60, clock=clock, owner=owner)


def other_owner():
    """A live process that is not this one."""
    parent = psutil.Process(os.getppid())
    return f"{parent.pid}:{parent.create_time()}"


# ---- every pair of states


@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("old", list(Status))
@pytest.mark.parametrize("to", list(Status))
def test_workflow_pair(db, svc, old, to, recover):
    db.run("UPDATE workflow_runs SET status = ?, reason = 'was' WHERE id = 'r'", old)
    before = snapshot(db)
    if to in WORKFLOW_MOVES[old] or (recover and to in WORKFLOW_RECOVERY.get(old, ())):
        svc.workflow("r", to, reason="why", recover=recover)
        row = db.one("SELECT * FROM workflow_runs")
        assert (row["status"], row["reason"]) == (to, "why")
        [event] = events(db)
        assert json.loads(event["payload"])["before"] == old
        assert json.loads(event["payload"])["after"] == to
    else:
        with pytest.raises(IllegalTransition):
            svc.workflow("r", to, reason="why", recover=recover)
        assert snapshot(db) == before


@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("old", list(TaskStatus))
@pytest.mark.parametrize("to", list(TaskStatus))
def test_task_pair(db, svc, old, to, recover):
    task_id = add_task(db, old)
    legal = to in TASK_MOVES[old] or (recover and to in TASK_RECOVERY.get(old, ()))
    if old in TASK_LEASED or not legal:
        add_lease(db, task_id, svc.owner)
    before = snapshot(db)
    if legal:
        svc.task(task_id, to, reason="why", run_uuid="u", recover=recover)
        assert status(db, task_id) == to
        assert db.one("SELECT reason FROM tasks")[0] == "why"
        assert (lease(db, task_id) is not None) == (to in TASK_LEASED)
        assert len(events(db)) == 1
    else:
        with pytest.raises(IllegalTransition) as caught:
            svc.task(task_id, to, reason="why", run_uuid="u", recover=recover)
        assert caught.type is IllegalTransition
        assert snapshot(db) == before


def accepted_sources(db, svc, kind, to, recover):
    """The states from which the service really lets something go to `to`."""
    found = set()
    for old in kind:
        if kind is Status:
            db.run("UPDATE workflow_runs SET status = ? WHERE id = 'r'", old)
        else:
            task_id = add_task(db, old)
            if old in TASK_LEASED:
                add_lease(db, task_id, svc.owner)
        try:
            if kind is Status:
                svc.workflow("r", to, recover=recover)
            else:
                svc.task(task_id, to, run_uuid="u", recover=recover)
        except IllegalTransition:
            continue
        found.add(str(old))
    return found


@pytest.mark.parametrize(
    "to, sources",
    [("succeeded", {"validating"}), ("running", {"queued"}), ("validating", {"running"})],
)
@pytest.mark.parametrize("recover", [False, True])
def test_only_way_into_a_task_state(db, svc, to, sources, recover):
    assert accepted_sources(db, svc, TaskStatus, TaskStatus(to), recover) == sources


@pytest.mark.parametrize("recover", [False, True])
def test_delivered_only_from_waiting(db, svc, recover):
    assert accepted_sources(db, svc, Status, Status.DELIVERED, recover) == {"waiting"}


@pytest.mark.parametrize(
    "kind, final, recovery",
    [
        (TaskStatus, "succeeded", set()),
        (TaskStatus, "cancelled", set()),
        (TaskStatus, "skipped", set()),
        (TaskStatus, "failed", {"pending", "skipped"}),
        (Status, "delivered", set()),
        (Status, "cancelled", set()),
        (Status, "failed", {"running", "cancelled"}),
    ],
)
def test_final_states(db, svc, kind, final, recovery):
    for recover in (False, True):
        left = {
            str(to)
            for to in kind
            if final in accepted_sources(db, svc, kind, to, recover)
        }  # fmt: skip
        assert left == (recovery if recover else set())


@pytest.mark.parametrize("call", ["workflow", "task"])
def test_unknown_id(db, svc, call):
    with pytest.raises(IllegalTransition):
        getattr(svc, call)("nope" if call == "workflow" else 99, "cancelled")
    assert not events(db)


def test_expect_refuses_a_passed_state(db, svc):
    task_id = add_task(db, "ready")
    before = snapshot(db)
    with pytest.raises(IllegalTransition):
        svc.task(task_id, TaskStatus.QUEUED, expect=TaskStatus.PENDING)
    with pytest.raises(IllegalTransition):
        svc.workflow("r", Status.PAUSED, expect=Status.DRAFT)
    assert snapshot(db) == before


@pytest.mark.parametrize(
    "old, to, name",
    [
        ("draft", "running", "workflow_started"),
        ("ready", "running", "workflow_started"),
        ("paused", "running", "workflow_resumed"),
        ("waiting", "delivered", "workflow_completed"),
        ("running", "paused", "workflow_paused"),
    ],
)
def test_workflow_event_names(db, svc, old, to, name):
    db.run("UPDATE workflow_runs SET status = ?", old)
    svc.workflow("r", Status(to))
    assert [e["type"] for e in events(db)] == [name]


# ---- leases


def running(db, svc, run_uuid="a", run_id="r"):
    task_id = add_task(db, "queued", run_id)
    svc.task(task_id, TaskStatus.RUNNING, run_uuid=run_uuid)
    return task_id


def test_owner_is_pid_and_start_time():
    me = psutil.Process()
    assert process_owner() == f"{me.pid}:{me.create_time()}"
    assert owner_alive(process_owner())


@pytest.mark.parametrize("n", range(6))
def test_owner_not_alive(n):
    owner = ["", "x", "1", "a:b", f"{os.getpid()}:", DEAD][n]
    assert not owner_alive(owner)


@pytest.mark.parametrize("run_uuid", [None, ""])
def test_running_needs_an_attempt(db, svc, run_uuid):
    task_id = add_task(db, "queued")
    before = snapshot(db)
    with pytest.raises(LeaseLost):
        svc.task(task_id, TaskStatus.RUNNING, run_uuid=run_uuid)
    assert snapshot(db) == before


def test_lease_contents(db, svc, clock):
    task_id = running(db, svc)
    assert lease(db, task_id) == {
        "task_id": task_id, "run_uuid": "a", "owner": svc.owner, "acquired_at": 1000.0, "expires_at": 1060.0,
    }  # fmt: skip


def test_second_attempt_on_a_running_task(db, svc):
    task_id = running(db, svc)
    before = snapshot(db)
    with pytest.raises(IllegalTransition):
        svc.task(task_id, TaskStatus.RUNNING, run_uuid="b")
    assert snapshot(db) == before


@pytest.mark.parametrize("holder", ["same", "other"])
def test_live_lease_cannot_be_taken(db, svc, clock, holder):
    task_id = add_task(db, "queued")
    add_lease(db, task_id, svc.owner if holder == "same" else other_owner(), expires=1000.1)
    before = snapshot(db)
    with pytest.raises(LeaseLost):
        svc.task(task_id, TaskStatus.RUNNING, run_uuid="b")
    assert snapshot(db) == before


@pytest.mark.parametrize(
    "owner, expires", [("live", 1000.0), ("live", 5.0), (DEAD, 1e12), ("junk", 1e12)],
    ids=["expired-now", "expired", "dead", "junk"],
)  # fmt: skip
def test_takeover(db, svc, owner, expires):
    task_id = add_task(db, "queued")
    add_lease(db, task_id, other_owner() if owner == "live" else owner, "old", expires)
    svc.task(task_id, TaskStatus.RUNNING, run_uuid="new")
    assert (lease(db, task_id)["run_uuid"], lease(db, task_id)["owner"]) == ("new", svc.owner)


@pytest.mark.parametrize(
    "old, to", [("running", "validating"), ("validating", "succeeded"), ("validating", "retry_wait")]
)
@pytest.mark.parametrize("wrong", ["uuid", "owner", "no lease"])
def test_result_needs_the_lease(db, svc, old, to, wrong):
    task_id = add_task(db, old)
    if wrong != "no lease":
        add_lease(db, task_id, other_owner() if wrong == "owner" else svc.owner, "a")
    before = snapshot(db)
    with pytest.raises(LeaseLost):
        svc.task(task_id, TaskStatus(to), run_uuid="b" if wrong == "uuid" else "a")
    assert snapshot(db) == before


def test_result_without_run_uuid_is_refused(db, svc):
    task_id = running(db, svc)
    with pytest.raises(LeaseLost):
        svc.task(task_id, TaskStatus.VALIDATING)


def taken_over(db, clock):
    """Attempt `a` expires, the task is recovered and attempt `b` of another service takes it."""
    first, second = service(db, clock, other_owner()), service(db, clock, process_owner())
    task_id = running(db, first, "a")
    clock.at += 61
    second.task(task_id, TaskStatus.PENDING)
    for to in (TaskStatus.READY, TaskStatus.QUEUED):
        second.task(task_id, to)
    second.task(task_id, TaskStatus.RUNNING, run_uuid="b")
    return first, second, task_id


@pytest.mark.parametrize("to", ["validating", "succeeded", "retry_wait"])
def test_late_result_after_takeover(db, clock, to):
    first, second, task_id = taken_over(db, clock)
    if to != "validating":
        second.task(task_id, TaskStatus.VALIDATING, run_uuid="b")
    before = snapshot(db)
    with pytest.raises(LeaseLost):
        first.task(task_id, TaskStatus(to), run_uuid="a")
    assert first.renew("r") == 0
    assert snapshot(db) == before


@pytest.mark.parametrize("to", ["failed", "pending", "cancelled"])
def test_late_failure_after_takeover(db, clock, to):
    first, _, task_id = taken_over(db, clock)
    with pytest.raises(LeaseLost):
        first.task(task_id, TaskStatus(to), run_uuid="a")


def test_expired_holder_not_yet_replaced_may_still_report(db, svc, clock):
    task_id = running(db, svc)
    clock.at += 1000
    svc.task(task_id, TaskStatus.VALIDATING, run_uuid="a")


def test_lease_lasts_through_validating_only(db, svc):
    task_id = running(db, svc)
    held = lease(db, task_id)
    svc.task(task_id, TaskStatus.VALIDATING, run_uuid="a")
    assert lease(db, task_id) == held
    svc.task(task_id, TaskStatus.RETRY_WAIT, run_uuid="a")
    assert lease(db, task_id) is None
    assert events(db, "retry_scheduled")[0]["run_uuid"] == "a"


def test_renew(db, svc, clock):
    add_run(db, "s")
    mine = running(db, svc, "a")
    elsewhere = running(db, svc, "b", "s")
    theirs = running(db, service(db, clock, other_owner()), "c")
    clock.at += 30
    assert svc.renew("r") == 1
    assert [lease(db, t)["expires_at"] for t in (mine, elsewhere, theirs)] == [1090.0, 1060.0, 1060.0]
    assert svc.renew("none") == 0


# ---- races


def queued_tasks(db, count=30):
    return [add_task(db, "queued") for _ in range(count)]


@pytest.mark.parametrize(
    "start, to", [("queued", "running"), ("ready", "queued"), ("validating", "succeeded")]
)  # fmt: skip
def test_two_threads(db, path, start, to):
    tasks = [add_task(db, start) for _ in range(30)]
    if start == "validating":
        for t in tasks:
            add_lease(db, t, process_owner())
    barrier = threading.Barrier(2, timeout=60)
    won, lost, broken = [], [], []

    def race(name):
        mine = DB(path)
        try:
            svc = StateService(mine)
            for t in tasks:
                barrier.wait()
                try:
                    svc.task(t, TaskStatus(to), run_uuid="u" if start == "validating" else name)
                    won.append(t)
                except IllegalTransition as e:
                    lost.append((t, type(e)))
        except BaseException as e:
            broken.append(e)
            barrier.abort()
        finally:
            mine.close()

    threads = [threading.Thread(target=race, args=(n,)) for n in "ab"]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    assert not broken
    assert sorted(won) == tasks
    assert sorted(lost) == [(t, IllegalTransition) for t in tasks]
    assert sorted(e["task_id"] for e in events(db)) == tasks


CHILD = """
import sys
from pathlib import Path
from forge.db import DB
from forge.state import IllegalTransition, StateService
db = DB(Path(sys.argv[1]))
svc = StateService(db)
print("ready", flush=True)
sys.stdin.readline()
for t in map(int, sys.argv[2:]):
    try:
        svc.task(t, "running", run_uuid="child")
        print(t, flush=True)
    except IllegalTransition:
        pass
print("done", flush=True)
sys.stdin.readline()
"""


def start_child(path, tasks):
    env = os.environ | {"PYTHONPATH": str(Path(forge.db.__file__).parents[1])}
    child = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(path), *map(str, tasks)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env,
    )  # fmt: skip
    assert child.stdout.readline().strip() == "ready"
    return child


def go(child):
    child.stdin.write("\n")
    child.stdin.flush()


def test_two_processes(db, path):
    tasks = queued_tasks(db)
    child = start_child(path, tasks)
    try:
        go(child)
        svc, mine = StateService(db), []
        for t in tasks:
            try:
                svc.task(t, TaskStatus.RUNNING, run_uuid="parent")
                mine.append(t)
            except IllegalTransition:
                pass
        theirs = []
        while (line := child.stdout.readline().strip()) != "done":
            theirs.append(int(line))
        assert sorted(mine + theirs) == tasks
        assert sorted(e["task_id"] for e in events(db, "run_started")) == tasks
        holders = {r["task_id"]: r["run_uuid"] for r in db.all("SELECT * FROM task_leases")}
        assert holders == {t: "parent" for t in mine} | {t: "child" for t in theirs}
    finally:
        child.kill()
        child.wait()


def test_lease_of_an_ended_process(db, path):
    [task_id] = queued_tasks(db, 1)
    child = start_child(path, [task_id])
    try:
        go(child)
        assert child.stdout.readline().strip() == str(task_id)
        assert child.stdout.readline().strip() == "done"
        svc = StateService(db)
        held = db.one("SELECT * FROM task_leases")
        assert not svc.abandoned(held)
        go(child)
        child.wait(60)
        assert svc.abandoned(held)
    finally:
        child.kill()
        child.wait()


# ---- approvals


def test_same_request_once(db, svc):
    first = svc.ask("r", "plan", revision=1, why="w")
    assert svc.ask("r", "plan", revision=1, why="w") == first
    assert len(rows(db, "SELECT * FROM approvals")) == 1
    [event] = events(db, "approval_requested")
    assert json.loads(event["payload"]) == {"kind": "plan", "approval": first, "why": "w"}


def test_different_requests(db, svc):
    add_run(db, "s")
    task_id = add_task(db)
    asked = [
        svc.ask("r", "plan"),
        svc.ask("r", "delivery"),
        svc.ask("r", "plan", task_id=task_id),
        svc.ask("s", "plan"),
    ]
    assert len(set(asked)) == 4


@pytest.mark.parametrize("first", ["approved", "rejected", "cancelled"])
@pytest.mark.parametrize("second", list(ApprovalStatus))
def test_decided_once(db, svc, first, second):
    asked = svc.ask("r", "plan")
    svc.decide(asked, ApprovalStatus(first), "ok")
    before = rows(db, "SELECT * FROM approvals"), events(db)
    with pytest.raises(IllegalTransition):
        svc.decide(asked, second, "again")
    assert (rows(db, "SELECT * FROM approvals"), events(db)) == before
    [event] = events(db, "approval_decided")
    assert event["actor"] == "user"
    assert json.loads(event["payload"])["decision"] == first
    assert svc.ask("r", "plan") != asked


@pytest.mark.parametrize("approval, to", [(1, "pending"), (99, "approved")])
def test_impossible_decision(db, svc, approval, to):
    svc.ask("r", "plan")
    with pytest.raises(IllegalTransition):
        svc.decide(approval, ApprovalStatus(to))
    assert not events(db, "approval_decided")


# ---- transactions


class Boom(Exception):
    pass


def test_caught_inner_failure_undoes_only_the_inner_step(db, svc):
    a, b = add_task(db, "ready"), add_task(db, "queued")
    with db.tx():
        svc.task(a, TaskStatus.QUEUED)
        with pytest.raises(Boom), db.tx():
            svc.task(b, TaskStatus.RUNNING, run_uuid="u")
            raise Boom
        svc.task(a, TaskStatus.PENDING)
    assert (status(db, a), status(db, b), lease(db, b)) == ("pending", "queued", None)
    assert [e["task_id"] for e in events(db)] == [a, a]
    assert not db.conn.in_transaction


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_uncaught_failure_undoes_everything(db, svc, depth):
    task_id = running(db, svc)
    before = snapshot(db)

    def step(left):
        with db.tx():
            if left:
                step(left - 1)
            else:
                svc.task(task_id, TaskStatus.VALIDATING, run_uuid="a")
                svc.task(task_id, TaskStatus.SUCCEEDED, run_uuid="a")
                raise Boom

    with pytest.raises(Boom):
        step(depth)
    assert snapshot(db) == before
    assert not db.conn.in_transaction


def test_refused_move_inside_a_larger_step(db, svc):
    a, b = add_task(db, "ready"), add_task(db, "succeeded")
    with db.tx():
        svc.task(a, TaskStatus.QUEUED)
        with pytest.raises(IllegalTransition):
            svc.task(b, TaskStatus.PENDING)
    assert status(db, a) == "queued"
    assert len(events(db)) == 1


def test_event_failure_undoes_the_move(db, svc, monkeypatch):
    task_id = add_task(db, "queued")
    before = snapshot(db)
    monkeypatch.setattr(svc, "event", lambda *a, **k: (_ for _ in ()).throw(Boom))
    with pytest.raises(Boom):
        svc.task(task_id, TaskStatus.RUNNING, run_uuid="u")
    assert snapshot(db) == before


# ---- the audit trail and gates


def test_secrets_in_reasons_are_masked_in_events(db, svc):
    task_id = add_task(db, "ready")
    svc.task(task_id, TaskStatus.BLOCKED, reason=f"token {SECRET} refused", failure=SECRET)
    svc.workflow("r", Status.BLOCKED, reason=f"token {SECRET}")
    svc.decide(svc.ask("r", "plan", why=SECRET), ApprovalStatus.REJECTED, comment=SECRET)
    svc.gate("r", "final", "tests", False, detail=f"saw {SECRET}")
    assert SECRET not in json.dumps(events(db))
    assert SECRET not in db.one("SELECT detail FROM gate_results")[0]


def test_secrets_in_nested_payload_are_masked(db, svc):
    svc.ask("r", "plan", files=[f"{SECRET}.txt"], choices={"a": SECRET})
    assert SECRET not in json.dumps(events(db))


@pytest.mark.parametrize("table", ["tasks", "workflow_runs"])
def test_secrets_in_reason_columns_are_masked(db, svc, table):
    if table == "tasks":
        svc.task(add_task(db, "ready"), TaskStatus.BLOCKED, reason=SECRET)
    else:
        svc.workflow("r", Status.BLOCKED, reason=SECRET)
    assert SECRET not in db.one(f"SELECT reason FROM {table}")[0]


def test_secret_across_the_cut_is_masked(db, svc):
    svc.event("r", "x", note="." * 290 + " " + SECRET)
    assert "ghp_" not in events(db)[0]["payload"]


def test_long_text_is_bounded(db, svc):
    task_id = add_task(db, "ready")
    svc.task(task_id, TaskStatus.BLOCKED, reason="x " * 10_000)
    assert len(db.one("SELECT reason FROM tasks")[0]) == 4000
    assert len(json.loads(events(db)[0]["payload"])["reason"]) == 300
    svc.gate("r", "final", "tests", False, detail="start " + "x " * 10_000 + "end")
    detail = db.one("SELECT detail FROM gate_results")[0]
    assert len(detail) == 4000 and detail.endswith("end")


def test_long_workflow_reason_is_bounded(db, svc):
    svc.workflow("r", Status.BLOCKED, reason="x " * 10_000)
    assert len(db.one("SELECT reason FROM workflow_runs")[0]) <= 4000


@pytest.mark.parametrize(
    "passed, stored, verdict", [(True, 1, "gate_passed"), (False, 0, "gate_failed"), (None, None, "gate_undecided")]
)  # fmt: skip
def test_gate(db, svc, passed, stored, verdict):
    svc.gate("r", "final", "tests", passed, detail="d", evidence="e")
    [row] = rows(db, "SELECT * FROM quality_gate_results")
    assert (row["gate_type"], row["name"], row["passed"], row["detail"], row["evidence"]) == (
        "final", "tests", stored, "d", "e",
    )  # fmt: skip
    assert [e["type"] for e in events(db)] == [verdict]


def test_view_joins_attempt_gates(db, svc):
    task_id = add_task(db)
    svc.gate("r", "final", "whole", True, task_id=task_id)
    gates = [
        {"gate": "scope", "passed": True, "detail": "ok"},
        {"gate": "tests", "passed": False, "detail": "no"},
    ]
    for n, value in enumerate([json.dumps(gates), "[]", None]):
        db.insert(
            "agent_runs", run_id="r", task_id=task_id, stage="build", agent="a", engine="e", status="failed",
            log_dir="logs", started_at="t", ended_at="t2", uuid=f"u{n}", gates=value,
        )  # fmt: skip
    found = rows(db, "SELECT * FROM quality_gate_results ORDER BY gate_type, name")
    assert [(r["gate_type"], r["name"], r["passed"], r["detail"], r["run_uuid"]) for r in found] == [
        ("attempt", "scope", 1, "ok", "u0"),
        ("attempt", "tests", 0, "no", "u0"),
        ("final", "whole", 1, "", None),
    ]
    assert all(r["run_id"] == "r" and r["task_id"] == task_id for r in found)


# ---- migration 005

OLD_TASKS = ["pending", "running", "done", "failed", "superseded"]
OLD_TABLES = ["projects", "workflow_runs", "tasks", "task_dependencies", "approvals", "events", "agent_runs"]


def version_4(path):
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    for file in sorted((Path(forge.db.__file__).parent / "migrations").glob("00[1-4]_*.sql")):
        conn.executescript(file.read_text("utf-8"))
    conn.execute("PRAGMA user_version=4")
    conn.executescript(
        """INSERT INTO projects (id, name, path, config, created_at) VALUES (1, 'p', 'p', '{}', 't');
        INSERT INTO workflow_runs (id, project_id, request, stage, status, base_sha, config, created_at, updated_at)
          VALUES ('r', 1, 'q', 'build', 'waiting', 's', '{}', 't', 't');"""
    )
    for n, state in enumerate(OLD_TASKS, 1):
        conn.execute(
            "INSERT INTO tasks (id, run_id, key, kind, title, description, agent, acceptance, status, summary)"
            " VALUES (?, 'r', ?, 'build', 't', 'd', 'a', '[]', ?, 'sum')",
            (n, state, state),
        )
    conn.executescript(
        """INSERT INTO task_dependencies VALUES (2, 3);
        INSERT INTO approvals (id, run_id, kind, created_at) VALUES (1, 'r', 'plan', 't');
        INSERT INTO events (id, run_id, at, kind, message) VALUES (1, 'r', 't', 'info', 'hello');
        INSERT INTO agent_runs (id, run_id, task_id, stage, agent, engine, status, log_dir, started_at, uuid)
          VALUES (1, 'r', 3, 'build', 'a', 'e', 'succeeded', 'l', 't', 'u');"""
    )
    old = {t: [dict(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")] for t in OLD_TABLES}
    conn.close()
    return old


def test_migration(path):
    old = version_4(path)
    for task, new in zip(old["tasks"], ["pending", "running", "succeeded", "failed", "skipped"], strict=True):
        task["status"] = new
    DB(path).close()
    db = DB(path)  # again: nothing more happens
    try:
        assert db.one("PRAGMA user_version")[0] >= 5
        for table, before in old.items():
            after = rows(db, f"SELECT * FROM {table} ORDER BY 1")
            assert [{k: r[k] for k in before[0]} for r in after] == before, table
        defaults = {
            "tasks": {
                "revision": 0, "priority": 0, "resource": "standard", "risk": "low", "approval": "",
                "optional": 0, "files": "[]", "timeout_minutes": None, "max_attempts": None, "passed_over": 0,
                "reason": "", "failure": None, "result": None,
            },
            "task_dependencies": {"condition": "succeeded"},
            "workflow_runs": {"graph_version": 0, "pause_requested": 0, "requested_by": "user"},
            "approvals": {"task_id": None, "revision": None, "payload": "{}"},
            "agent_runs": {"attempt": None, "previous_uuid": None},
            "events": {"type": None, "task_id": None, "run_uuid": None, "actor": "forge", "payload": "{}"},
        }  # fmt: skip
        for table, wanted in defaults.items():
            for row in rows(db, f"SELECT * FROM {table}"):
                assert {k: row[k] for k in wanted} == wanted, table
        assert not db.all("PRAGMA foreign_key_check")
        assert not db.all("SELECT * FROM task_leases")
        assert not db.all("SELECT * FROM quality_gate_results")
        StateService(db).decide(1, ApprovalStatus.APPROVED)
    finally:
        db.close()
