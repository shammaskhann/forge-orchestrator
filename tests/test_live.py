import asyncio
import json
import time

import pytest
from conftest import GOOD, finding
from pydantic import TypeAdapter

from forge import api, live
from forge.db import now
from forge.integrations.contract import Caller, ToolCall

SECRET = "zz-very-private-value-91827364"


def dumped(found):
    if isinstance(found, list):
        return [x.model_dump(mode="json") for x in found]
    return found.model_dump(mode="json")


def everything(env, run_id=None) -> dict:
    """Every answer the page can ask for, each checked against its shape."""
    orc = env.orc()
    calls = {name: (lambda f=f: f(orc)) for name, f in live.BUILDERS.items()}
    calls["analytics"] = lambda: live.analytics(orc, 7)
    if run_id:
        calls["workflow"] = lambda: live.workflow(orc, run_id)
        calls["repository"] = lambda: live.repository(orc, 1)
    found = {}
    for name, call in calls.items():
        result = call()
        if name != "audit_export":
            result = TypeAdapter(api.RESPONSES[name]).validate_python(dumped(result))
            result = dumped(result)
        found[name] = json.loads(json.dumps(result))
    missing = set(api.RESPONSES) - set(found)
    assert missing <= (set() if run_id else {"workflow", "repository"})
    return found


def ask_for_a_comment(env, run_id, body):
    """An agent asks for a tool that needs the user's yes. Nothing is contacted."""
    hub = env.orc().integrations
    hub.refresh()
    hub.registry.enable("github")
    call = ToolCall(
        integration_id="github",
        operation="comment_create",
        arguments={"owner": "o", "repo": "r", "number": 1, "body": body},
        caller=Caller(agent_id="backend-dev", project_id=1, run_id=run_id),
    )
    result = asyncio.run(hub.gateway.call(call))
    assert result.status == "approval_required", result
    return result.approval_id


def test_an_empty_database(env):
    found = everything(env)
    assert found["overview"]["workflows"] == [] and found["overview"]["featured"] is None
    assert found["overview"]["tokens"]["input"] is None
    assert found["overview"]["pulse"]["database"] == "ok"
    assert found["approvals"] == found["runs"] == found["projects"] == []
    assert {a["id"] for a in found["agents"]} >= {"cto", "backend-dev"}
    assert [r["work"] for r in found["routing"]][0] == "Planning and design"
    assert {i["id"] for i in found["integrations"]} >= {"claude", "github"}
    assert found["audit_export"] == {"rows": []}


def test_a_run_waiting_for_its_plan(env):
    run_id = env.start()
    assert env.drive(run_id) == "waiting", env.said
    found = everything(env, run_id)
    flow = found["workflow"]
    assert flow["waiting_for"] == "plan" and flow["can"] == ["approve", "reject", "cancel"]
    assert flow["card"]["needs_you"] and flow["card"]["current"] == "Start building this plan"
    assert flow["card"]["agents"] == ["cto"]
    assert [m["ask"] for m in flow["conversation"] if m["ask"]] == ["plan"]
    assert flow["revisions"][0]["tasks"] and flow["plan"]["tasks"]
    [ask] = [a for a in found["approvals"] if a["status"] == "pending"]
    assert ask["id"].startswith("workflow:") and ask["agent"] == "cto" and ask["reason"] == "s"
    assert ask["created_at"] == next(m["at"] for m in flow["conversation"] if m["ask"])
    over = found["overview"]
    assert over["featured"] == run_id and over["approvals_pending"] == 1 and over["counts"]["waiting"] == 1
    assert over["attention"][0]["link"] == "/approvals"
    context = flow["attempts"][0]["context"]
    assert context["tokens"] is not None and context["hash"]


def test_a_finished_run(env):
    run_id, status = env.to_delivery()
    assert status == "waiting", env.said
    flow = everything(env, run_id)["workflow"]
    assert flow["can"] == ["accept", "merge", "reject", "cancel"] and flow["report"]
    assert flow["card"]["done"] == flow["card"]["total"] > 0

    assert env.approve(run_id) == "delivered"
    found = everything(env, run_id)
    flow = found["workflow"]
    assert flow["can"] == [] and flow["card"]["status"] == "delivered" and flow["report"]
    assert flow["gates"] and flow["artifacts"] and flow["events"]
    assert all(t["status"] == "succeeded" for t in flow["tasks"])
    assert flow["attempts"][0]["gates"][0]["name"] == "Process"
    assert found["overview"]["counts"] == {"active": 0, "waiting": 0, "failed": 0, "delivered": 1}
    assert found["quality"]["passed"] == 1 and found["quality"]["runs"][0]["checks"][0]["passed"]
    assert found["activity"][0]["id"] > found["activity"][-1]["id"]
    assert found["runs"][0]["id"] > found["runs"][-1]["id"]
    repository = found["repository"]
    assert repository["commits"] and repository["project"]["branch"] == "main"
    assert repository["project"]["changed"] == 0 and repository["checks"][0]["name"] == "c"
    [project] = found["projects"]
    assert project["head"] == repository["project"]["head"] and project["workflows"] == 1
    assert any(s["used"] for s in found["skills"])
    for days in (0, 1, 30):
        TypeAdapter(api.RESPONSES["analytics"]).validate_python(dumped(live.analytics(env.orc(), days)))


@pytest.mark.parametrize("why", ["checks", "review"])
def test_a_blocked_run(env, why):
    env.settings = env.settings.model_copy(update={"max_fix_rounds": 0})
    if why == "checks":
        env.script(backend_dev=[GOOD | {"write": {"src/app.py": "BAD\n"}}])
    else:
        env.script(code_reviewer=[finding()])
    run_id, status = env.to_delivery()
    assert status == "blocked", env.said
    found = everything(env, run_id)
    flow = found["workflow"]
    assert flow["can"][0] == "resume" and flow["can"][-1] == "cancel" and flow["card"]["reason"]
    assert flow["can"][1:-1] and all(c.startswith("retry:") for c in flow["can"][1:-1])
    assert flow["card"]["current"].startswith("Stopped")
    assert found["overview"]["counts"]["failed"] == 1
    assert [a["link"] for a in found["overview"]["attention"]] == [f"/workflows/{run_id}"]
    assert found["quality"]["failed"] == 1


def test_a_failed_task_is_offered_again(env):
    run_id, _ = env.to_delivery()
    env.db.run("UPDATE workflow_runs SET status = 'blocked' WHERE id = ?", run_id)
    task = env.db.one("SELECT * FROM tasks WHERE run_id = ? AND kind = 'build'", run_id)
    env.db.update("tasks", task["id"], status="blocked", failure="approval_rejected")
    orc = env.orc()
    assert f"retry:{task['key']}" in live.workflow(orc, run_id).can
    orc.retry_task(run_id, task["key"])  # the engine agrees
    env.db.run("UPDATE workflow_runs SET status = 'running', pause_requested = 1 WHERE id = ?", run_id)
    assert "pause" not in live.workflow(env.orc(), run_id).can


def test_a_run_whose_process_died_is_interrupted(env):
    run_id = env.start()
    env.db.run(
        "UPDATE workflow_runs SET owner_pid = 999999, owner_started = 1, updated_at = '2020-01-01T00:00:00+00:00'"
    )
    found = everything(env, run_id)
    assert found["workflow"]["card"]["status"] == "interrupted"
    assert found["workflow"]["can"] == ["pause", "resume", "cancel"]
    assert found["overview"]["counts"]["failed"] == 1 and found["overview"]["counts"]["active"] == 0


def test_a_tool_that_waits_for_the_user(env):
    run_id = env.start()
    assert env.drive(run_id) == "waiting", env.said
    number = ask_for_a_comment(env, run_id, "hello there")
    found = everything(env, run_id)
    [ask] = [a for a in found["approvals"] if a["kind"] == "tool"]
    assert ask["id"] == f"tool:{number}" and ask["status"] == "pending" and ask["confirm"] == ""
    assert ask["preview"]["body"] == "hello there" and ask["project"] == "p"
    assert found["overview"]["approvals_pending"] == 2
    [call] = found["calls"]
    assert call["decision"] == "approval_required" and call["approval_id"] == number
    assert call["arguments"]["body"] == "hello there"
    assert found["workflow"]["calls"] == found["calls"]
    github = next(i for i in found["integrations"] if i["id"] == "github")
    assert github["enabled"] and github["affects"] == [run_id] and github["calls"] == 1
    assert github["auth_status"] == "missing"
    access = {o["name"]: o["access"] for o in github["operations"]}
    assert access["issue_get"] == "allowed" and access["comment_create"] == "approval_required"
    row = next(r for r in found["security"]["rows"] if r["operation"] == "comment_create")
    assert row["access"]["backend-dev"] == "approval_required"
    patch = next(r for r in found["security"]["rows"] if r["operation"] == "apply_patch")
    assert set(patch["access"].values()) == {"not_offered"}  # FORGE's own; no agent is given it
    agent = next(a for a in found["agents"] if a["id"] == "backend-dev")
    assert "github/issue_get" in agent["tools"] and "forge/read_file" not in agent["tools"]
    assert found["security"]["secrets"][0]["command"].startswith("forge secret set ")

    env.orc().integrations.gateway.reject(number, "no")
    decided = [a for a in everything(env, run_id)["approvals"] if a["kind"] == "tool"]
    assert [(a["status"], a["comment"]) for a in decided] == [("rejected", "no")]


def test_a_stored_secret_never_comes_out(env):
    run_id = env.start()
    assert env.drive(run_id) == "waiting", env.said
    ask_for_a_comment(env, run_id, f"the value is {SECRET}")
    # Everything below was written before the value was known to be a secret.
    env.db.event(run_id, "check", f"output: {SECRET}")
    env.db.run("UPDATE workflow_runs SET reason = ?, request = ?", SECRET, f"use {SECRET}")
    env.db.run("UPDATE agent_runs SET error = ?, decision = ?", f"{'x' * 590} {SECRET}", SECRET)
    env.db.run("UPDATE tasks SET reason = ?, title = ?", SECRET, SECRET)
    env.db.run("UPDATE events SET payload = ? WHERE type = 'workflow_started'", json.dumps({"why": SECRET}))
    env.db.run("UPDATE tool_invocations SET error = ?", f"failed with {SECRET}")
    env.db.run("UPDATE workflow_runs SET plan = replace(plan, '\"r1\"', ?)", json.dumps(SECRET))
    env.orc().integrations.secrets.put("secretref://github/token", SECRET)
    found = everything(env, run_id)
    for name, result in found.items():
        assert SECRET not in json.dumps(result), name
    assert "redacted" in json.dumps(found["workflow"]).lower()
    attempt = found["runs"][0]["id"]
    log = live.log(env.orc(), attempt)
    assert SECRET not in json.dumps(log)


def test_the_log_of_an_attempt(env):
    run_id = env.start()
    folder = env.home / "out"
    folder.mkdir()
    line = {"type": "assistant", "message": {"content": [{"type": "text", "text": "Reading the code"}]}}
    (folder / "agent.out").write_text(json.dumps(line) + "\n")
    number = env.db.insert(
        "agent_runs", run_id=run_id, stage="build", agent="backend-dev", engine="claude", status="running",
        log_dir=str(folder), started_at=now(), usage=None,
    )  # fmt: skip
    assert live.log(env.orc(), number) == [{"kind": "say", "text": "Reading the code"}]
    with pytest.raises(Exception, match="no attempt"):
        live.log(env.orc(), number + 1)


def fill(env, count):
    first = env.start()
    project = env.db.one("SELECT * FROM workflow_runs WHERE id = ?", first)
    for i in range(count - 1):
        run_id = f"run-{i:03}"
        env.db.insert(
            "workflow_runs", id=run_id, project_id=1, request="build it", stage="build",
            status=("delivered", "blocked", "waiting", "running")[i % 4], base_sha=project["base_sha"],
            config=project["config"], created_at=now(), updated_at=now(),
        )  # fmt: skip
        task = env.db.insert(
            "tasks", run_id=run_id, key="api", kind="build", title="API", description="", agent="backend-dev",
            acceptance="[]", status="succeeded",
        )  # fmt: skip
        env.db.insert(
            "agent_runs", run_id=run_id, task_id=task, stage="build", agent="backend-dev", engine="claude",
            status="succeeded", log_dir="", started_at=now(), ended_at=now(),
            usage=json.dumps({"input_tokens": 10, "output_tokens": 2, "usage_source": "cli_report"}),
        )  # fmt: skip
        if i % 4 == 2:
            env.db.insert("approvals", run_id=run_id, kind="plan", created_at=now())


def test_the_overview_stays_cheap(env):
    fill(env, 30)
    orc = env.orc()
    asked = []
    env.db.conn.set_trace_callback(asked.append)
    try:
        found = live.overview(orc)
    finally:
        env.db.conn.set_trace_callback(None)
    assert len(found.workflows) == 30
    assert len(asked) <= 60, "\n".join(asked)


def test_many_runs_are_answered_quickly(env):
    fill(env, 50)
    orc = env.orc()
    live.overview(orc)  # the first call also loads the secret store and looks at the database
    began = time.perf_counter()
    live.overview(orc)
    assert time.perf_counter() - began < 1  # the aim is 0.15 s; a busy PC needs room
