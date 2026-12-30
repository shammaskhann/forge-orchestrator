"""Whole workflows on the scripted engine: the graph, approvals, pause, recovery and what is kept."""

import json
import time
from datetime import UTC, datetime

import pytest
from conftest import DESIGN, GOOD, TESTS, TRIAGE, plan, task

from forge.engine import ForgeError, Orchestrator
from forge.models import Status, TaskStatus
from forge.summary import summary

DOCS = {"write": {"README.md": "docs\n"}, "text": "docs"}
SLOW = {"sleep": 1.5}


def tasks(env, run_id):
    return {t["key"]: t for t in env.db.all("SELECT * FROM tasks WHERE run_id = ? ORDER BY id", run_id)}


def audit(env, run_id, *types):
    rows = env.db.all("SELECT * FROM events WHERE run_id = ? AND type IS NOT NULL ORDER BY id", run_id)
    return [r for r in rows if not types or r["type"] in types]


def spans(env):
    log = env.log()
    return {
        e["agent"]: (e["at"], next(x["at"] for x in log if x["agent"] == e["agent"] and x["event"] == "end"))
        for e in log
        if e["event"] == "start"
    }


def write(path):
    return {"write": {path: "GOOD\n"}, "text": "x"}


def test_specialists_run_in_parallel_then_pass_a_gate_and_a_review(env):
    env.settings.max_coding_agents = 2
    env.settings.max_light_workers = 1
    api = task("api", "backend-dev", files=["src/app.py"])
    page = task("page", "frontend-dev", files=["src/page.js"])
    env.script(
        cto=[plan(api, page, task("tests", "test-engineer", ["api", "page"]))],
        backend_dev=[GOOD | SLOW], frontend_dev=[write("src/page.js") | SLOW],
    )  # fmt: skip
    run_id, status = env.to_delivery()
    assert status == "waiting", env.said
    done = tasks(env, run_id)
    assert list(done) == ["_design", "api", "page", "tests", "_check-1", "_review-1", "_report-1"]
    assert {t["status"] for t in done.values()} == {"succeeded"}
    when = spans(env)
    assert max(when["backend-dev"][0], when["frontend-dev"][0]) < min(
        when["backend-dev"][1], when["frontend-dev"][1]
    )
    assert when["test-engineer"][0] > max(when["backend-dev"][1], when["frontend-dev"][1])
    gates = env.db.all("SELECT * FROM quality_gate_results WHERE run_id = ?", run_id)
    assert {"test", "diff", "security", "review", "attempt"} <= {g["gate_type"] for g in gates}
    result = json.loads(done["api"]["result"])
    assert result["changed_files"] == ["src/app.py"] and result["correlation_id"] == run_id
    kinds = {
        env.db.one("SELECT kind FROM artifacts WHERE id = ?", a.split(":")[1])["kind"]
        for a in result["artifacts"]
    }
    assert "patch" in kinds
    assert not env.db.all("SELECT * FROM task_leases")


def test_tasks_that_name_the_same_files_do_not_run_together(env):
    env.settings.max_coding_agents = 2
    one, two = (task(k, a, files=["src/*.py"]) for k, a in (("a", "backend-dev"), ("b", "database-engineer")))
    env.script(
        cto=[plan(one, two, task("t", "test-engineer", ["a", "b"]))],
        backend_dev=[GOOD | SLOW], database_engineer=[write("src/db.py") | SLOW],
    )  # fmt: skip
    _, status = env.to_delivery()
    when = spans(env)
    assert status == "waiting" and when["backend-dev"][1] < when["database-engineer"][0]


def risky():
    return plan(task("api", "backend-dev", risk="high", files=["src/app.py"]), task("t", "test-engineer"))


def test_a_risky_task_runs_only_after_its_own_approval(env):
    env.script(cto=[risky()])
    run_id, status = env.to_delivery()
    assert status == "waiting" and not env.tries("backend-dev") and env.tries("test-engineer")
    asked = env.orc().pending(run_id)
    payload = json.loads(asked["payload"])
    assert asked["kind"] == "task" and payload["files"] == ["src/app.py"]
    assert payload["risk"] == "high" and payload["choices"] and payload["reason"] and payload["action"]
    with pytest.raises(ForgeError, match="--task api"):  # a yes meant for the plan must not start it
        env.approve(run_id)
    assert env.approve(run_id, task="api") == "waiting" and len(env.tries("backend-dev")) == 1
    assert env.orc().pending(run_id)["kind"] == "delivery"


def test_a_refused_task_stays_blocked_until_it_is_approved(env):
    env.script(cto=[risky()])
    run_id, _ = env.to_delivery()
    env.orc().reject(run_id, "too dangerous", "api")
    assert env.drive(run_id) == "blocked" and "too dangerous" in env.run(run_id)["reason"]
    env.orc().prepare_resume(run_id)
    assert env.drive(run_id) == "blocked" and not env.tries("backend-dev")
    env.orc().retry_task(run_id, "api")
    assert env.drive(run_id) == "waiting" and not env.tries("backend-dev")
    assert env.approve(run_id, task="api") == "waiting" and env.tries("backend-dev")
    said = [a["status"] for a in env.db.all("SELECT * FROM approvals WHERE task_id IS NOT NULL ORDER BY id")]
    assert said == ["rejected", "approved"]


def test_an_answer_given_as_forge_lets_go_is_not_lost(env, monkeypatch):
    run_id = env.start()
    release, answered = Orchestrator._released, []

    def slow(orc, run):
        if orc.pending(run) and not answered:
            answered.append(env.orc().approve(run))
        return release(orc, run)

    monkeypatch.setattr(Orchestrator, "_released", slow)
    assert env.drive(run_id) == "waiting" and answered == [False]  # this process went on by itself
    assert env.orc().pending(run_id)["kind"] == "delivery"


def test_an_optional_task_may_fail_or_be_refused(env):
    extra = task("page", "frontend-dev", optional=True, files=["src/page.js"])
    env.script(
        cto=[
            plan(
                task("api", "backend-dev", files=["src/app.py"]), extra, task("t", "test-engineer", ["page"])
            )
        ],
        frontend_dev=[{"error": "Not logged in"}],
    )
    run_id, status = env.to_delivery()
    assert status == "waiting" and env.run(run_id)["stage"] == "delivery"
    assert tasks(env, run_id)["page"]["status"] == "failed" and env.tries("test-engineer")


def test_pause_finishes_running_work_and_resume_goes_on(env):
    run_id = env.start()
    env.drive(run_id)
    orc = env.orc()
    orc.approve(run_id)
    do = orc.steps.do

    async def then_pause(run, row):
        done = await do(run, row)
        if row["key"] == "api":
            orc.pause(run_id)
        return done

    orc.steps.do = then_pause
    from forge.engine import drive

    assert drive(orc, run_id) == "paused"
    assert env.tries("backend-dev") and not env.tries("test-engineer")
    env.orc().prepare_resume(run_id)
    assert env.drive(run_id) == "waiting" and len(env.tries("backend-dev")) == 1
    names = [e["type"] for e in audit(env, run_id)]
    assert "workflow_resumed" in names[names.index("workflow_paused") :]


def test_an_edited_plan_is_what_runs_and_every_version_is_kept(env):
    run_id = env.start()
    env.drive(run_id)
    orc = env.orc()
    data = orc.plan(run_id).model_dump(mode="json")
    data["tasks"][0] |= {"title": "My title", "approval": "I want to look first", "priority": 5}
    with pytest.raises(ValueError, match="unknown task"):
        bad = json.loads(json.dumps(data))
        bad["tasks"][0]["depends_on"] = ["nope"]
        orc.edit_plan(run_id, bad)
    orc.edit_plan(run_id, data)
    assert orc.problems(run_id) == []
    orc.approve(run_id, start=False)
    assert env.run(run_id)["status"] == Status.READY
    env.orc().start(run_id)
    assert env.drive(run_id) == "waiting"
    assert env.orc().pending(run_id)["kind"] == "task" and tasks(env, run_id)["api"]["title"] == "My title"
    kept = env.db.all("SELECT * FROM workflow_revisions ORDER BY revision")
    assert [(k["author"], bool(k["approved_at"])) for k in kept] == [("planner", False), ("user", True)]


def test_an_approved_plan_is_reused_for_the_same_request_and_code(env):
    first = env.start()
    env.drive(first)
    env.orc().approve(first, start=False)
    second = env.start()
    assert env.drive(second) == "waiting"
    assert len(env.tries("cto")) == 1 and any("reusing the plan" in s for s in env.said)
    assert env.orc().pending(second)["kind"] == "plan"  # the user still decides


def test_a_writer_with_nothing_left_to_write_does_not_fail(env):
    env.script(
        cto=[
            plan(
                task("api", "backend-dev"),
                task("t", "test-engineer"),
                task("docs", "technical-writer", ["api"]),
            )
        ],
        backend_dev=[{"write": {"src/app.py": "GOOD\n", "README.md": "all of it\n"}, "text": "x"}],
        technical_writer=[{"write": {}, "text": "The README already says all this."}],
    )
    run_id, status = env.to_delivery()
    assert status == "waiting" and len(env.tries("technical-writer")) == 1, env.said
    assert env.branch_file(run_id, "README.md") == "all of it\n"


def test_resume_after_a_failed_triage_checks_again_and_can_finish(env):
    fixed = env.repo.parent / "fixed"
    check = f"import pathlib, sys; sys.exit(0 if pathlib.Path({str(fixed)!r}).exists() else 'broken')"
    import sys

    env.write_config({"name": "c", "command": [sys.executable, "-c", check]})
    env.commit()
    no_fix = {"data": TRIAGE["data"] | {"environment_problem": True, "cause": "the database is off"}}
    env.script(cto=[plan(task("api", "backend-dev"), task("t", "test-engineer")), no_fix])
    run_id, status = env.to_delivery()
    assert status == "blocked" and "the database is off" in env.run(run_id)["reason"]
    fixed.touch()
    env.orc().prepare_resume(run_id)
    assert env.drive(run_id) == "waiting" and env.run(run_id)["fix_round"] == 0
    assert tasks(env, run_id)["_check-1"]["status"] == "failed"  # history stays


@pytest.mark.parametrize("stage", ["design", "build", "check", "delivery", "revise"])
def test_a_run_from_before_the_graph_carries_on(env, stage):
    """Milestone 3 kept a stage and only the planned tasks."""
    revision = {"code_instructions": "", "test_instructions": "", "docs_instructions": "say more"}
    env.script(
        cto=[plan(task("api", "backend-dev"), task("t", "test-engineer", ["api"])), {"data": revision}]
    )
    run_id, status = env.to_delivery()
    db = env.db
    own = "SELECT id FROM tasks WHERE key LIKE '~_%' ESCAPE '~'"
    for sql in (
        f"DELETE FROM task_dependencies WHERE task_id IN ({own}) OR depends_on IN ({own})",
        f"UPDATE agent_runs SET task_id = NULL WHERE task_id IN ({own})",
        f"UPDATE artifacts SET task_id = NULL WHERE task_id IN ({own})", "DELETE FROM gate_results",
        "DELETE FROM tasks WHERE key LIKE '~_%' ESCAPE '~'", "DELETE FROM workflow_revisions",
        "UPDATE approvals SET payload = '{}', revision = NULL", "DELETE FROM events WHERE type IS NOT NULL",
        "UPDATE workflow_runs SET graph_version = 0",
    ):  # fmt: skip
        db.run(sql)
    if stage == "delivery":
        assert env.approve(run_id, merge=True) == "delivered"
        return
    if stage == "revise":
        env.orc().reject(run_id, "more docs")
        assert env.drive(run_id) == "waiting"
        assert "fix-1" in tasks(env, run_id)
        return
    db.run("DELETE FROM approvals WHERE kind = 'delivery'")
    db.run("UPDATE workflow_runs SET stage = ?, status = 'running'", stage)
    if stage in ("design", "build"):
        db.run("UPDATE tasks SET status = 'pending' WHERE key = 't'")
    built = len(env.tries("backend-dev"))
    env.orc().prepare_resume(run_id)
    if stage != "check":
        env.script(
            test_engineer=[TESTS | {"write": {"tests/test_two.py": "def test(): pass\n"}}], architect=[DESIGN]
        )
    assert env.drive(run_id) == "waiting", env.said
    assert len(env.tries("backend-dev")) == built and env.run(run_id)["stage"] == "delivery"


def test_the_audit_trail_explains_every_state(env):
    env.script(backend_dev=[{"raw": "no json"}, GOOD])
    run_id, _ = env.to_delivery()
    env.approve(run_id, merge=True)
    state = {}
    for e in audit(env, run_id):
        facts = json.loads(e["payload"])
        assert e["at"] and e["actor"]
        if "after" in facts and "before" in facts:
            assert state.get(e["task_id"], facts["before"]) == facts["before"], dict(e)
            state[e["task_id"]] = facts["after"]
    assert state.pop(None) == Status.DELIVERED
    assert {t["status"] for t in tasks(env, run_id).values()} == set(state.values()) == {TaskStatus.SUCCEEDED}
    first, second = env.tries("backend-dev")
    assert (first["attempt"], second["attempt"], second["previous_uuid"]) == (1, 2, first["uuid"])
    assert audit(env, run_id, "retry_scheduled") and audit(env, run_id, "workflow_completed")


def test_a_failed_run_says_why_and_can_be_recovered(env, monkeypatch):
    run_id = env.start()
    env.drive(run_id)
    orc = env.orc()
    orc.approve(run_id)

    async def boom(run, row):
        raise OSError("disk unplugged")

    orc.steps.do = boom
    from forge.engine import drive

    with pytest.raises(OSError):
        drive(orc, run_id)
    assert env.run(run_id)["status"] == "failed" and "disk unplugged" in env.run(run_id)["reason"]
    env.orc().prepare_resume(run_id)
    assert env.drive(run_id) == "waiting"


def test_what_cannot_be_done_is_refused(env):
    run_id = env.start()
    env.drive(run_id)
    orc = env.orc()
    for wrong in (
        lambda: orc.pause(run_id), lambda: orc.start(run_id), lambda: orc.prepare_resume(run_id),
        lambda: orc.retry_task(run_id, "api"), lambda: orc.approve(run_id, task="api"),
    ):  # fmt: skip
        with pytest.raises(ForgeError):
            wrong()
    assert env.run(run_id)["status"] == "waiting"


def test_time_with_forge_off_does_not_count_as_work(env):
    run_id = env.start()
    env.drive(run_id)
    env.orc().approve(run_id)
    api = tasks(env, run_id)["api"]["id"]
    gone = time.time() - 7200  # FORGE died two hours ago, in the middle of this task
    env.db.run("UPDATE tasks SET status = 'running' WHERE id = ?", api)
    env.db.run("INSERT INTO task_leases VALUES (?, 'old', '0:0', ?, ?)", api, gone, gone)
    env.db.run(
        """INSERT INTO agent_runs (run_id, task_id, stage, agent, engine, status, log_dir, uuid, started_at)
           VALUES (?, ?, 'build', 'backend-dev', 'claude', 'running', '', 'old', ?)""",
        run_id, api, datetime.fromtimestamp(gone - 60, UTC).isoformat(timespec="seconds"),
    )  # fmt: skip
    env.db.run("UPDATE workflow_runs SET created_at = ?", datetime.fromtimestamp(gone - 90, UTC).isoformat())
    env.orc().prepare_resume(run_id)
    assert env.drive(run_id) == "waiting"
    assert env.tries("backend-dev")[0]["ended_at"] < datetime.now(UTC).isoformat()[:13]
    times = summary(env.db, run_id)["times"]
    assert times["elapsed"] > 7200 and times["working"] < 600
