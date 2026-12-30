import json
import re

import pytest
import test_cli
import yaml

from forge.config import load_project
from forge.db import now
from forge.summary import summary

cli = test_cli.cli  # the fixture


@pytest.fixture
def project(env):
    """A registered project, as `forge init` leaves it."""
    cfg = load_project(env.repo)
    env.db.run(
        "INSERT INTO projects (id, name, path, config, created_at) VALUES (1, ?, ?, ?, ?)",
        cfg.name, str(env.repo), cfg.model_dump_json(), now(),
    )  # fmt: skip
    return env


def create(cli, project="p"):
    out = cli("workflow", "create", "--project", project, "--request", "build it")
    return re.search(r"run (\S+) created", out)[1]


def data(cli, run_id):
    return json.loads(cli("workflow", "status", run_id, "--json"))


def test_from_draft_to_delivery_with_a_task_that_needs_approval(project, cli, tmp_path):
    env = project
    run_id = create(cli, str(env.repo))
    assert data(cli, run_id)["status"] == "draft" and not env.tries("cto")
    cli("workflow", "start", "nope", code=1)
    cli("workflow", "approve-plan", run_id, code=1)

    out = cli("workflow", "plan", run_id)
    assert "key: api" in out and "forge workflow approve-plan" in out
    file = tmp_path / "plan.yaml"
    cli("workflow", "plan", run_id, "--save", str(file))
    edited = yaml.safe_load(file.read_text("utf-8"))
    edited["tasks"][0] |= {"approval": "it changes the login", "risk": "medium", "files": ["src/app.py"]}
    file.write_text(yaml.safe_dump(edited), "utf-8")
    cli("workflow", "plan", run_id, "--from", str(file))
    plan_md = (env.home / "runs" / run_id / "plan.md").read_text("utf-8")
    assert "Needs your approval before it starts: it changes the login" in plan_md
    assert "Risk: medium" in plan_md and "Files: src/app.py" in plan_md
    file.write_text("tasks: [", "utf-8")
    cli("workflow", "plan", run_id, "--from", str(file), code=1)

    assert "The plan can run." in cli("workflow", "validate", run_id)
    assert "state: not started" in cli("workflow", "inspect", run_id)
    cli("workflow", "approve-plan", run_id)
    assert data(cli, run_id)["status"] == "ready" and not env.tries("backend-dev")

    out = cli("workflow", "start", run_id)
    assert "Task api needs your approval before it starts: it changes the login" in out
    assert f"forge approve {run_id} --task api" in out
    asked = data(cli, run_id)["approvals"]
    assert [(a["kind"], a["task"], a["risk"]) for a in asked] == [("task", "api", "medium")]
    assert "Task api needs your approval" in cli("status", run_id)

    out = cli("workflow", "reject", run_id, "--task", "api", "--reason", "not yet", code=1)
    assert f"forge task retry {run_id}/api" in out and not env.tries("backend-dev")
    assert "api" in [b["task"] for b in data(cli, run_id)["blockers"]]
    cli("task", "retry", "api", code=1)
    cli("task", "retry", f"{run_id}/api")
    assert data(cli, run_id)["approvals"][0]["task"] == "api"
    cli("approve", run_id, "--task", "api")

    found = data(cli, run_id)
    assert [a["kind"] for a in found["approvals"]] == ["delivery"], env.said
    assert found["progress"]["finished"] == found["progress"]["total"]
    assert found["tokens"]["input"]["total"] is None
    assert found["tokens"]["silent"] == found["tokens"]["attempts"] > 0
    assert found["gates"]["passed"] and not found["blockers"] and not found["active"]
    times = found["times"]
    assert times["waiting"] + times["working"] == times["elapsed"]
    out = cli("workflow", "status", run_id)
    assert "in not reported" in out and "forge approve" in out

    report = (env.home / "runs" / run_id / "report.md").read_text("utf-8")
    for text in ("c: passed", "NOT independent", "## Plan versions", "edited by the user",
                 "## Approvals", "not yet", "writing this report", "Tokens in: not reported"):  # fmt: skip
        assert text in report
    out = cli("workflow", "inspect", run_id)
    assert "after: _design (succeeded)" in out and "attempt 1: backend-dev on" in out
    assert "(running): by user" in out and "approved by user" in out

    decided = json.loads(cli("workflow", "events", run_id, "--type", "approval_decided", "--json"))
    assert [e["facts"]["decision"] for e in decided if e["actor"] == "user"] == [
        "approved",
        "rejected",
        "approved",
    ]
    assert "workflow_created" in cli("workflow", "events", run_id)
    assert "workflow_created" not in cli("logs", run_id)

    cli("workflow", "approve", run_id)
    assert data(cli, run_id)["status"] == "delivered"


def test_pause_resume_and_cancel(project, cli):
    run_id = create(cli)
    cli("workflow", "pause", run_id, code=1)
    project.orc().start(run_id)
    assert "paused" in cli("workflow", "pause", run_id)
    assert data(cli, run_id)["status"] == "paused"
    assert "The plan waits for you" in cli("workflow", "resume", run_id)
    assert "cancelled" in cli("workflow", "cancel", run_id)
    assert data(cli, run_id)["approvals"] == []
    assert run_id in cli("workflow", "status")


def test_run_from_before_the_audit_trail(project, cli):
    env = project
    run_id = create(cli)
    env.db.run("DELETE FROM events WHERE type IS NOT NULL")
    env.db.insert(
        "agent_runs", run_id=run_id, stage="plan", agent="cto", engine="claude", status="failed", log_dir="",
        started_at=now(), usage='{"input_tokens": 7}',
    )  # fmt: skip
    found = summary(env.db, run_id)
    assert found["times"]["waiting"] is None and found["times"]["working"] is None
    assert found["tokens"]["input"]["total"] == 7 and found["tokens"]["output"]["total"] is None
    assert found["tokens"]["silent"] == 0
    assert found["failed_attempts"][0]["task"] == "plan"
    assert "no data waiting" in cli("workflow", "status", run_id)
    assert "no audit events" in cli("workflow", "events", run_id)
    assert "attempt" not in cli("workflow", "inspect", run_id, code=1)


def test_a_kind_of_work_can_be_named(project, cli):
    assert "release-readiness: " in cli("workflow", "templates")
    cli("workflow", "create", "--project", "p", "--request", "x", "--template", "nope", code=1)
    out = cli("workflow", "create", "--project", "p", "--request", "x", "--template", "tests")
    run_id = re.search(r"run (\S+) created", out)[1]
    assert project.run(run_id)["template"].startswith("tests@")
