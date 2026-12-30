"""Injected failures: FORGE dying at every boundary, competing decisions, limits and approvals."""

import asyncio
import subprocess
import sys
import time

import psutil
import pytest
from conftest import GOOD, TRIAGE, finding, plan, task
from test_failures import wait_for

from forge.engine import ForgeError
from forge.execution import ExecutionService
from forge.state import IllegalTransition

BAD = {"write": {"src/app.py": "bad\n"}, "text": "x"}
FAIL = {"error": "boom"}


def risky(*more):
    api = task("api", "backend-dev", risk="high", files=["src/app.py"])
    return plan(api, task("t", "test-engineer"), *more)


# ---- helpers


def tasks(env, run_id):
    return {t["key"]: t for t in env.db.all("SELECT * FROM tasks WHERE run_id = ? ORDER BY id", run_id)}


def approved(env, **script):
    """A run with its plan approved and no work started."""
    if script:
        env.script(**script)
    run_id = env.start()
    assert env.drive(run_id) == "waiting", env.said
    env.orc().approve(run_id)
    return run_id


def resume(env, run_id, **kw):
    env.orc().prepare_resume(run_id, **kw)
    return env.drive(run_id)


def commits(env, run_id, key):
    return env.git("log", f"forge/{run_id}", "--format=%B").count(f"task {key},")


def assert_clean(env):
    assert not env.db.all("SELECT * FROM task_leases")
    assert not env.db.all("SELECT * FROM agent_runs WHERE status = 'running'")
    live = "('queued', 'running', 'validating', 'retry_wait')"
    assert not env.db.all(f"SELECT key FROM tasks WHERE status IN {live}")


def assert_no_worktrees(env, run_id):
    assert env.git("worktree", "list", "--porcelain").count("worktree ") == 1
    assert env.git("branch", "--list", f"forge/{run_id}-*") == ""


def assert_chain(env, run_id):
    """Every attempt is kept, numbered and linked to the one before."""
    seen = {}
    for r in env.db.all("SELECT * FROM agent_runs WHERE run_id = ? ORDER BY id", run_id):
        key = r["task_id"] or r["stage"]
        before = seen.setdefault(key, [])
        assert (r["attempt"], r["previous_uuid"]) == (len(before) + 1, before[-1] if before else None)
        before.append(r["uuid"])


def revisions(env):
    return [
        (r["revision"], r["graph_json"], r["plan_hash"])
        for r in env.db.all("SELECT * FROM workflow_revisions ORDER BY id")
    ]


# ---- FORGE dies at a boundary (a real process death, with os._exit)

DIE = """
import os, sys
sys.path[:0] = ["src"]
from forge.adapters.fake import Fake
from forge.config import Settings, home
from forge.db import DB
from forge.engine import Orchestrator, drive
from forge.execution import ExecutionService
from forge.graph_store import GraphStore
from forge.state import StateService
from forge.workspace import Workspace

def die(cls, name, when=lambda *a, **k: True, before=False):
    original = getattr(cls, name)
    def wrapper(*a, **k):
        if before and when(*a, **k):
            os._exit(7)
        result = original(*a, **k)
        if not before and when(*a, **k):
            os._exit(7)
        return result
    setattr(cls, name, wrapper)

def moves(to):
    return lambda s, i, new, **k: new == to and s.db.one("SELECT key FROM tasks WHERE id = ?", i)["key"] == "api"

exec(sys.argv[3])
s = Settings.model_validate_json(sys.argv[2])
fakes = {n: Fake(s, n) for n in ("claude", "opencode")}
drive(Orchestrator(DB(home() / "forge.db"), s, fakes), sys.argv[1])
"""

BOUNDARIES = {
    "before-queue": "die(StateService, 'task', moves('queued'), before=True)",
    "queued": "die(StateService, 'task', moves('queued'))",
    "leased": "die(StateService, 'task', moves('running'))",
    "engine-done": "die(Workspace, 'changed', lambda w, cwd: cwd.name == 'api', before=True)",
    "after-gates": "die(ExecutionService, '_finish', lambda s, work, *a: work.task_id == 'api')",
    "after-commit": "die(Workspace, 'commit', lambda w, cwd, *a: cwd.name == 'api')",
    "after-merge": "die(Workspace, 'merge_task', lambda w, key: key == 'api')",
    "in-final-tx": "die(Orchestrator, '_save', lambda o, run, task, done: task['key'] == 'api')",
    "before-drop": "die(Workspace, 'drop_task', lambda w, key: key == 'api', before=True)",
    "in-triage-tx": "die(GraphStore, 'extend', lambda g, r, nodes, why, **k: nodes[0].kind == 'triage')",
    "in-fix-tx": "die(GraphStore, 'extend', lambda g, r, nodes, why, **k: nodes[0].kind == 'fix')",
    "marked-waiting": "die(StateService, 'task', moves('waiting_approval'))",
    "in-ask-task-tx": "die(StateService, 'ask', lambda s, r, kind, **k: kind == 'task')",
    "before-settle": "die(Orchestrator, '_settle', before=True)",
    "in-ask-delivery-tx": "die(StateService, 'ask', lambda s, r, kind, **k: kind == 'delivery')",
}


def die_at(env, run_id, code):
    done = subprocess.run(
        [sys.executable, "-c", DIE, run_id, env.settings.model_dump_json(), code],
        capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    assert done.returncode == 7, f"the boundary was not reached: {done.stdout}\n{done.stderr}"


def crash_and_finish(env, boundary):
    script = {"cto": [plan(task("api", "backend-dev"), task("t", "test-engineer"))]}
    if "tx" in boundary and ("triage" in boundary or "fix" in boundary):
        script = {"cto": [plan(task("api", "backend-dev"), task("t", "test-engineer")), TRIAGE],
                  "backend_dev": [BAD, GOOD]}  # fmt: skip
    elif "task" in boundary or "waiting" in boundary:
        script = {"cto": [risky()]}
    run_id = approved(env, **script)
    die_at(env, run_id, BOUNDARIES[boundary])
    status = resume(env, run_id)
    if (asked := env.orc().pending(run_id)) and asked["kind"] == "task":
        assert not env.tries("backend-dev")
        status = env.approve(run_id, task="api")
    assert status == "waiting", env.said
    assert env.orc().pending(run_id)["kind"] == "delivery"
    assert len(env.db.all("SELECT * FROM approvals WHERE status = 'pending'")) == 1
    assert_clean(env)
    assert_chain(env, run_id)
    return run_id


@pytest.mark.parametrize("boundary", BOUNDARIES)
def test_death_at_any_boundary_accepts_each_piece_of_work_once(env, boundary):
    run_id = crash_and_finish(env, boundary)
    fixes = [k for k in tasks(env, run_id) if k.startswith("fix-")]
    assert len(fixes) == ("triage" in boundary or "fix" in boundary)
    assert [commits(env, run_id, k) for k in ["api", "t", *fixes]] == [1] * (2 + len(fixes))
    assert env.branch_file(run_id, "src/app.py") == "GOOD\n"


def test_death_after_the_final_transaction_leaks_no_worktree(env):
    run_id = crash_and_finish(env, "before-drop")
    assert env.approve(run_id) == "delivered"
    assert_no_worktrees(env, run_id)


def test_discarded_attempt_is_not_counted_as_accepted(env):
    crash_and_finish(env, "after-gates")
    assert [r["status"] for r in env.tries("backend-dev")].count("succeeded") == 1


def test_death_around_a_merge_conflict_can_still_be_left(env):
    env.settings.max_coding_agents = 2
    run_id = approved(
        env,
        cto=[plan(task("a", "backend-dev", files=["src/a.py"]), task("b", "frontend-dev", files=["src/b.py"]),
                  task("t", "test-engineer", ["a", "b"]))],
        backend_dev=[{"write": {"src/app.py": "GOOD one\n"}, "text": "x", "sleep": 1}],
        frontend_dev=[{"write": {"src/app.py": "GOOD two\n"}, "text": "x", "sleep": 1}],
    )  # fmt: skip
    # The conflict has been found and its patch is being written; the task is not marked failed yet.
    die_at(env, run_id, "die(Orchestrator, 'artifact', lambda o, r, kind, *a: kind == 'conflict')")
    env.orc().prepare_resume(run_id)
    errors = []
    for step in (lambda: env.drive(run_id), lambda: env.orc().cancel(run_id)):
        try:
            step()
        except Exception as e:
            errors.append(type(e).__name__)
    assert not errors and env.run(run_id)["status"] == "cancelled"


def test_merge_conflict_then_resume_redoes_only_the_loser(env):
    env.settings.max_coding_agents = 2
    run_id = approved(
        env,
        cto=[plan(task("a", "backend-dev", files=["src/a.py"]), task("b", "frontend-dev", files=["src/b.py"]),
                  task("t", "test-engineer", ["a", "b"]))],
        backend_dev=[{"write": {"src/app.py": "GOOD one\n"}, "text": "x", "sleep": 1}],
        frontend_dev=[{"write": {"src/app.py": "GOOD two\n"}, "text": "x", "sleep": 1}],
    )  # fmt: skip
    assert env.drive(run_id) == "blocked" and "conflicts" in env.run(run_id)["reason"]
    assert_clean(env)
    assert resume(env, run_id) == "waiting", env.said
    assert [commits(env, run_id, k) for k in "abt"] == [1, 1, 1]
    assert len(env.tries("backend-dev")) + len(env.tries("frontend-dev")) == 3
    assert_chain(env, run_id)


# ---- real kills


def test_killed_during_a_check_leaves_no_check_running(env):
    mark, once = f"forge-inj-{time.time_ns()}", env.repo.parent / "slept"
    check = (
        f"import pathlib, time\nm = pathlib.Path({str(once)!r})\n"
        "if pathlib.Path('src/app.py').exists() and not m.exists():\n"
        f"    m.touch(); time.sleep(90)  # {mark}"
    )
    env.write_config({"name": "c", "command": [sys.executable, "-c", check]})
    env.commit()
    run_id = approved(env)

    def checks():
        found = []
        for p in psutil.process_iter(["cmdline"]):
            if mark in " ".join(p.info["cmdline"] or []):
                found.append(p)
        return found

    driver = "import os, sys\nsys.argv.insert(3, '')\n" + DIE
    forge = subprocess.Popen(
        [sys.executable, "-c", driver, run_id, env.settings.model_dump_json()],
        stdout=subprocess.DEVNULL,
    )
    try:
        wait_for(lambda: once.exists() and checks(), 60)
        me = psutil.Process(forge.pid)
        killed = [p for p in [me, *me.children()] if "forge-inj" not in " ".join(p.cmdline())]
        for p in killed:
            p.kill()
        assert not psutil.wait_procs(killed, timeout=10)[1]
        assert resume(env, run_id) == "waiting", env.said
        assert not checks()
    finally:
        for p in [*checks(), *([psutil.Process(forge.pid)] if forge.poll() is None else [])]:
            p.kill()


# ---- competing decisions and every state a run can be cancelled in


def reach(env, state):
    if state in ("draft", "ready"):
        run_id = env.start()
        if state == "draft":
            env.db.run("UPDATE workflow_runs SET status = 'draft' WHERE id = ?", run_id)
        else:
            env.drive(run_id)
            env.orc().approve(run_id, start=False)
    elif state == "waiting-plan":
        run_id = env.start()
        env.drive(run_id)
    elif state == "waiting-task":
        run_id = approved(env, cto=[risky()])
        env.drive(run_id)
    elif state == "blocked":
        run_id = approved(env, backend_dev=[FAIL])
        env.drive(run_id)
    elif state == "paused":
        run_id = approved(env)
        env.orc().pause(run_id)
    else:  # failed, with a task half done
        run_id = approved(env)
        orc = env.orc()

        async def broken(run, row):
            orc.state.task(row["id"], "running", run_uuid="x")
            raise KeyError("bug")

        orc.steps.do = broken
        with pytest.raises(KeyError):
            asyncio.run(orc.drive(run_id))
    assert env.run(run_id)["status"] == state.split("-")[0]
    return run_id


@pytest.mark.parametrize(
    "state", ["draft", "ready", "waiting-plan", "waiting-task", "paused", "blocked", "failed"]
)
def test_cancel_from_any_state_leaves_nothing_open(env, state):
    run_id = reach(env, state)
    env.orc().cancel(run_id)
    assert env.run(run_id)["status"] == "cancelled"
    assert not env.db.all("SELECT * FROM approvals WHERE status = 'pending'")
    open_states = "('succeeded', 'failed', 'cancelled', 'skipped')"
    assert not env.db.all(f"SELECT key FROM tasks WHERE status NOT IN {open_states}")
    assert_clean(env)
    assert_no_worktrees(env, run_id)
    for again in (
        lambda: env.orc().cancel(run_id),
        lambda: env.orc().approve(run_id),
        lambda: env.orc().reject(run_id, "no"),
        lambda: env.orc().prepare_resume(run_id),
        lambda: env.orc().start(run_id),
        lambda: env.orc().pause(run_id),
    ):
        with pytest.raises(ForgeError):
            again()
    assert env.drive(run_id) == "cancelled"


def test_decisions_cannot_be_repeated_and_a_second_driver_is_refused(env):
    run_id = env.start()
    env.drive(run_id)
    env.orc().approve(run_id)
    for late in (lambda: env.orc().approve(run_id), lambda: env.orc().reject(run_id, "late")):
        with pytest.raises(ForgeError, match="not waiting"):
            late()
    first, second = env.orc(), env.orc()

    async def both():
        return await asyncio.gather(first.drive(run_id), second.drive(run_id), return_exceptions=True)

    done, refused = asyncio.run(both())
    assert done == "waiting" and isinstance(refused, ForgeError) and "is active" in str(refused)
    assert len(env.tries("backend-dev")) == 1
    assert_clean(env)


def test_the_loser_of_two_approvals_gets_a_plain_error(env):
    run_id = env.start()
    env.drive(run_id)
    orc = env.orc()
    asked = orc._asked

    def then_someone_else(*a):
        found = asked(*a)
        env.orc().approve(run_id)
        return found

    orc._asked = then_someone_else
    try:
        orc.approve(run_id)
    except IllegalTransition as e:
        pytest.fail(f"raw {e}")
    except ForgeError:
        pass


def test_a_delivery_rejected_meanwhile_is_not_merged(env):
    run_id, _ = env.to_delivery()
    orc = env.orc()
    asked = orc._asked

    def then_rejected(*a):
        found = asked(*a)
        env.orc().reject(run_id, "no")
        return found

    orc._asked = then_rejected
    before = env.git("rev-parse", "main")
    with pytest.raises(ForgeError):
        orc.approve(run_id, merge=True)
    assert env.git("rev-parse", "main") == before


@pytest.mark.parametrize("answer", ["approve", "reject"])
def test_an_answer_that_overlaps_the_run_starting_to_wait_is_not_stranded(env, answer):
    """The run is still `running` when the answer reads it, and waiting by the time it is written."""
    run_id = approved(env, cto=[risky()])
    env.drive(run_id)  # this asks about the task
    env.db.run("UPDATE workflow_runs SET status = 'running'")  # as while other work still goes on
    orc = env.orc()
    asked = orc._asked

    def then_the_driver_stops(*a):
        found = asked(*a)
        assert env.drive(run_id) == "waiting"
        return found

    orc._asked = then_the_driver_stops
    args = (run_id,) if answer == "approve" else (run_id, "no")
    getattr(orc, answer)(*args, task="api")
    assert env.run(run_id)["status"] == "running"


def test_an_answer_given_as_forge_exits_is_picked_up(env):
    run_id = approved(env, cto=[risky()])
    orc = env.orc()
    settle = orc._settle

    def then_answer(r):
        settle(r)
        if (q := orc.pending(r)) and q["kind"] == "task":
            assert not env.orc().approve(r, task="api")  # FORGE is still there, so no second driver

    orc._settle = then_answer
    assert asyncio.run(orc.drive(run_id)) == "waiting"
    assert env.orc().pending(run_id)["kind"] == "delivery" and len(env.tries("backend-dev")) == 1
    assert_clean(env)


def test_a_delivery_accepted_just_after_a_cancel_request_does_not_crash(env):
    run_id = approved(env)
    orc = env.orc()
    settle = orc._settle

    def cancel_then_accept(r):
        settle(r)
        env.orc().cancel(r)  # FORGE is still there, so this only asks it to stop
        with pytest.raises(ForgeError, match="being cancelled"):
            env.orc().approve(r)

    orc._settle = cancel_then_accept
    assert asyncio.run(orc.drive(run_id)) == "cancelled"


@pytest.mark.parametrize("then", ["resume", "cancel"])
def test_pause_twice_during_planning(env, then):
    run_id = env.start()
    orc = env.orc()
    propose = orc._propose

    def pause_first(*a):
        env.orc().pause(run_id)
        env.orc().pause(run_id)
        propose(*a)

    orc._propose = pause_first
    assert asyncio.run(orc.drive(run_id)) == "waiting"  # the plan question comes first
    env.orc().approve(run_id)
    env.orc().pause(run_id)  # no process is on it, so it pauses at once
    assert env.run(run_id)["status"] == "paused" and env.drive(run_id) == "paused"
    assert not env.tries("backend-dev")
    if then == "cancel":
        env.orc().cancel(run_id)
        assert env.run(run_id)["status"] == "cancelled"
    else:
        assert resume(env, run_id) == "waiting"
    assert_clean(env)


def test_cancel_accepted_while_planning_is_honoured(env):
    run_id = env.start()
    orc = env.orc()
    propose = orc._propose

    def cancel_first(*a):
        assert "cancel requested" in env.orc().cancel(run_id)
        propose(*a)

    orc._propose = cancel_first
    assert asyncio.run(orc.drive(run_id)) == "cancelled"


def during_checks(env, action):
    """Run to the check step, then act from another orchestrator while the check process runs."""
    mark = f"forge-inj-{time.time_ns()}"
    flag = env.repo.parent / "checking"
    check = (
        f"import pathlib, time\nif pathlib.Path('src/app.py').exists():\n"
        f"    pathlib.Path({str(flag)!r}).touch(); time.sleep(3)  # {mark}"
    )
    env.write_config({"name": "c", "command": [sys.executable, "-c", check]})
    env.commit()
    run_id = approved(env)

    async def both():
        driving = asyncio.create_task(env.orc().drive(run_id))
        while not flag.exists():
            assert not driving.done()
            await asyncio.sleep(0.05)
        action(env.orc(), run_id)
        return await driving

    status = asyncio.run(both())
    left = [p for p in psutil.process_iter(["cmdline"]) if mark in " ".join(p.info["cmdline"] or [])]
    assert not left
    return run_id, status


def test_cancel_during_a_check_kills_it(env):
    run_id, status = during_checks(env, lambda orc, r: orc.cancel(r))
    assert status == "cancelled" and not env.tries("code-reviewer")
    assert_clean(env)
    assert_no_worktrees(env, run_id)


def test_pause_twice_during_a_check_then_resume(env):
    run_id, status = during_checks(env, lambda orc, r: (orc.pause(r), orc.pause(r)))
    assert status == "paused" and not env.tries("code-reviewer")
    with pytest.raises(ForgeError, match="nothing to pause"):
        env.orc().pause(run_id)
    assert resume(env, run_id) == "waiting" and len(env.tries("code-reviewer")) == 1
    assert_clean(env)


@pytest.mark.parametrize("change", [False, True], ids=["lease-respected", "nothing-changed"])
def test_live_lease_of_another_process(env, change):
    run_id = approved(env)
    env.orc().state.workflow(run_id, "paused")
    env.orc().prepare_resume(run_id)
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        owner = f"{other.pid}:{psutil.Process(other.pid).create_time()}"
        row = env.db.one("SELECT id FROM tasks WHERE key = 'api'")["id"]
        env.db.run("UPDATE tasks SET status = 'running' WHERE id = ?", row)
        env.db.run(
            "INSERT INTO task_leases VALUES (?, 'theirs', ?, ?, ?)",
            row, owner, time.time(), time.time() + 600,
        )  # fmt: skip
        before = dict(env.run(run_id))
        for act in (env.orc().cancel, env.orc().pause, env.drive):
            with pytest.raises((ForgeError, IllegalTransition)):
                act(run_id)
        if change:
            after = dict(env.run(run_id))
            assert {k for k in after if after[k] != before[k]} <= {"updated_at"}
        else:
            assert env.db.one("SELECT run_uuid FROM task_leases")["run_uuid"] == "theirs"
            assert tasks(env, run_id)["api"]["status"] == "running" and not env.tries("backend-dev")
            # Once it expires it may be taken over, even though the process is alive.
            env.db.run("UPDATE task_leases SET expires_at = 0")
            env.db.run("UPDATE workflow_runs SET cancel_requested = 0, pause_requested = 0")
            assert env.drive(run_id) == "waiting"
    finally:
        other.kill()
        other.wait()


# ---- timeouts and retries


@pytest.mark.parametrize("fault", ["error", "invalid", "timeout"])
def test_retries_are_bounded_and_every_attempt_is_kept(env, monkeypatch, fault):
    step = {"error": FAIL, "invalid": {"write": {}, "text": "did nothing"}, "timeout": {"sleep": 30}}[fault]
    if fault == "timeout":
        request = ExecutionService._request

        def short(self, work, *a):
            r = request(self, work, *a)
            return r.model_copy(update={"timeout_seconds": 1}) if work.task_id == "api" else r

        monkeypatch.setattr(ExecutionService, "_request", short)
    env.settings.retry.max_attempts = 5
    run_id = approved(env, backend_dev=[step])
    env.db.run("UPDATE tasks SET max_attempts = 2 WHERE key = 'api'")
    assert env.drive(run_id) == "blocked"
    first = len(env.tries("backend-dev"))
    assert 1 <= first <= 2
    assert resume(env, run_id) == "blocked" and len(env.tries("backend-dev")) == 2 * first
    assert {r["status"] for r in env.tries("backend-dev")} == {"failed"}
    assert_chain(env, run_id)
    assert_clean(env)


# ---- approvals


def test_no_path_starts_a_task_before_the_user_says_yes(env):
    run_id = approved(env, cto=[risky()])
    assert env.drive(run_id) == "waiting"
    for refused in (
        lambda: env.orc().prepare_resume(run_id),
        lambda: env.orc().retry_task(run_id, "api"),
        lambda: env.orc().pause(run_id),
    ):
        with pytest.raises(ForgeError):
            refused()
    # Forced past the question: the run first, then the task too.
    env.db.run("UPDATE workflow_runs SET status = 'running'")
    assert env.drive(run_id) == "waiting"
    env.db.run("UPDATE workflow_runs SET status = 'running'")
    env.db.run("UPDATE tasks SET status = 'ready' WHERE key = 'api'")
    assert env.drive(run_id) == "waiting"
    env.db.run("UPDATE workflow_runs SET status = 'running'")
    env.orc().pause(run_id)
    assert resume(env, run_id) == "waiting"
    assert not env.tries("backend-dev")
    env.orc().reject(run_id, "no", task="api")
    assert env.drive(run_id) == "blocked"
    for _ in range(2):
        assert resume(env, run_id) == "blocked"
    assert not env.tries("backend-dev")
    env.orc().retry_task(run_id, "api")
    assert env.drive(run_id) == "waiting" and not env.tries("backend-dev")
    with pytest.raises(ForgeError, match="--task api"):
        env.orc().approve(run_id)
    assert env.approve(run_id, task="api") == "waiting" and len(env.tries("backend-dev")) == 1


@pytest.mark.parametrize("order", [("api", "db"), ("db", "api")])
def test_two_open_questions_are_answered_by_task(env, order):
    other = task("db", "database-engineer", risk="high", files=["src/db.py"])
    env.script(database_engineer=[{"write": {"src/db.py": "x"}, "text": "x"}])
    env.script(cto=[risky(other)], database_engineer=[{"write": {"src/db.py": "x"}, "text": "x"}])
    run_id = approved(env)
    assert env.drive(run_id) == "waiting"
    agents = {"api": "backend-dev", "db": "database-engineer"}
    yes, later = order
    assert env.approve(run_id, task=yes) == "waiting"
    assert env.tries(agents[yes]) and not env.tries(agents[later])
    with pytest.raises(ForgeError, match="not waiting"):
        env.orc().approve(run_id, task=yes)
    env.orc().reject(run_id, "not this one", task=later)
    assert env.drive(run_id) == "blocked" and not env.tries(agents[later])


# ---- fix rounds and graph growth


def test_fix_budget_and_more_fixes_keep_old_versions_unchanged(env):
    env.settings.max_fix_rounds = 1
    run_id = approved(
        env,
        cto=[plan(task("api", "backend-dev"), task("t", "test-engineer")), TRIAGE],
        backend_dev=[BAD, {"write": {"src/app.py": "still bad\n"}, "text": "x"}],
    )
    assert env.drive(run_id) == "blocked" and env.run(run_id)["fix_round"] == 1
    old = revisions(env)
    for _ in range(2):
        assert resume(env, run_id) == "blocked"
    assert len(env.tries("backend-dev")) == 2 and revisions(env) == old
    env.script(cto=[TRIAGE], backend_dev=[GOOD])
    assert resume(env, run_id, more_fixes=True) == "waiting", env.said
    assert revisions(env)[: len(old)] == old and len(revisions(env)) > len(old)
    assert_clean(env)


def test_a_delivery_rejected_twice_with_an_optional_task_failing(env):
    extra = task("page", "frontend-dev", optional=True, files=["src/page.js"])
    revise = {"data": {"code_instructions": "more", "test_instructions": "", "docs_instructions": ""}}
    again = {"write": {"src/more.py": "x\n"}, "text": "x"}
    third = {"write": {"src/third.py": "x\n"}, "text": "x"}
    run_id = approved(
        env, cto=[plan(task("api", "backend-dev"), extra, task("t", "test-engineer")), revise],
        backend_dev=[GOOD, again, third], frontend_dev=[FAIL],
    )  # fmt: skip
    assert env.drive(run_id) == "waiting", env.said
    old = revisions(env)
    for n, why in enumerate(("once", "twice"), 1):
        env.orc().reject(run_id, why)
        assert env.drive(run_id) == "waiting", env.said
        assert commits(env, run_id, f"fix-{n}") == 1 and env.run(run_id)["fix_round"] == 1
    assert revisions(env)[: len(old)] == old
    assert_clean(env)


def test_a_check_fix_round_with_a_failed_optional_task(env):
    extra = task("page", "frontend-dev", optional=True, files=["src/page.js"])
    run_id = approved(
        env, cto=[plan(task("api", "backend-dev"), extra, task("t", "test-engineer", ["page"])), TRIAGE],
        backend_dev=[BAD, GOOD], frontend_dev=[FAIL],
    )  # fmt: skip
    assert env.drive(run_id) == "waiting", env.said
    assert tasks(env, run_id)["page"]["status"] == "failed" and commits(env, run_id, "fix-1") == 1
    assert len(env.tries("frontend-dev")) == 2 and commits(env, run_id, "page") == 0
    assert_clean(env)


def test_a_failed_fix_then_resume_checks_again_and_finishes(env):
    run_id = approved(
        env, cto=[plan(task("api", "backend-dev"), task("t", "test-engineer")), TRIAGE],
        backend_dev=[BAD, FAIL, FAIL, GOOD],
    )  # fmt: skip
    env.settings.max_fix_rounds = 1
    assert env.drive(run_id) == "blocked"
    env.script(cto=[TRIAGE], backend_dev=[GOOD])
    assert resume(env, run_id) == "waiting", env.said
    assert env.run(run_id)["fix_round"] == 1
    assert_clean(env)


def test_a_failed_review_fix_is_retried_on_resume(env):
    run_id = approved(env, backend_dev=[GOOD, FAIL], code_reviewer=[finding(), finding("minor")])
    assert env.drive(run_id) == "blocked"
    env.script(backend_dev=[{"write": {"src/app.py": "GOOD\nfixed\n"}, "text": "x"}],
               code_reviewer=[finding("minor")])  # fmt: skip
    assert resume(env, run_id) == "waiting", env.said
    assert commits(env, run_id, "fix-1") == 1 and commits(env, run_id, "api") == 1


@pytest.mark.parametrize("limit", [6, 7])
def test_the_graph_cannot_grow_past_its_limit(env, limit):
    env.settings.max_graph_tasks = limit
    run_id = approved(
        env, cto=[plan(task("api", "backend-dev"), task("t", "test-engineer")), TRIAGE], backend_dev=[BAD]
    )
    assert env.drive(run_id) == "blocked" and "max_graph_tasks" in env.run(run_id)["reason"]
    for _ in range(2):
        try:
            assert resume(env, run_id) == "blocked"
        except ForgeError as e:
            assert "max_graph_tasks" in str(e)
        assert env.run(run_id)["status"] == "blocked" and len(tasks(env, run_id)) <= limit
    assert_clean(env)
    env.orc().cancel(run_id)
    assert env.run(run_id)["status"] == "cancelled"


# ---- runs from before the graph


def test_old_run_that_died_with_a_running_task_and_no_lease(env):
    run_id = approved(env, cto=[plan(task("api", "backend-dev"), task("t", "test-engineer", ["api"]))])
    own = "SELECT id FROM tasks WHERE key LIKE '~_%' ESCAPE '~'"
    for sql in (
        f"DELETE FROM task_dependencies WHERE task_id IN ({own}) OR depends_on IN ({own})",
        "DELETE FROM tasks WHERE key LIKE '~_%' ESCAPE '~'",
        "DELETE FROM workflow_revisions",
        "UPDATE workflow_runs SET graph_version = 0, stage = 'build'",
        "UPDATE tasks SET status = 'running' WHERE key = 'api'",
        "UPDATE tasks SET status = 'pending' WHERE key = 't'",
    ):
        env.db.run(sql)
    env.db.run(
        "UPDATE workflow_runs SET design = ?", '{"overview":"o","files":[],"interfaces":"i","decisions":[]}'
    )
    assert resume(env, run_id) == "waiting", env.said
    assert [commits(env, run_id, k) for k in ("api", "t")] == [1, 1]
    assert_clean(env)
