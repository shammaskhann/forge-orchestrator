"""What the window can change: agents, integrations, approvals, keys, settings and copies, over its HTTP API."""

import json

import pytest
import yaml
from conftest import plan, task
from test_app import client  # noqa: F401  (client is a fixture)
from test_bridge import attempt, hub, talk  # noqa: F401

from forge import api, live
from forge.config import ROOT, load_settings
from forge.engine import drive

SAMPLES = {"analytics": "analytics?days=7", "audit_export": "audit/export"}


def test_every_screen_answers_before_anything_happened_and_during_a_run(env, client):  # noqa: F811
    for name in live.BUILDERS:
        code, out = client(SAMPLES.get(name, name))
        assert code == 200, (name, out)
    assert client("workflows")[1] == [] and client("overview")[1]["featured"] is None
    env.script()
    run_id = env.start()
    env.drive(run_id)
    for name in live.BUILDERS:
        code, out = client(SAMPLES.get(name, name))
        assert code == 200, (name, out)
    assert client(f"workflow/{run_id}")[1]["plan"] and client("overview")[1]["featured"] == run_id
    project = client("projects")[1][0]["id"]
    assert client(f"repository/{project}")[1]["project"]["id"] == project
    attempt_id = client("runs")[1][0]["id"]
    assert client(f"log/{attempt_id}")[0] == 200


def test_the_sample_data_is_only_at_its_own_address(client):  # noqa: F811
    sample = client("demo")[1]
    assert sample and client("workflows")[1] == []
    assert len(client("templates")[1]) == 9


def test_errors_have_one_shape(client):  # noqa: F811
    for path, body in (
        ("nothing", None),
        ("workflow/none", None),
        ("integration/none/enable", {}),
        ("run", {}),
    ):
        code, out = client(path, body)
        assert code >= 400 and api.ApiError.model_validate(out).message


# ---- agents


@pytest.fixture
def agents(tmp_path, monkeypatch):
    """A copy of FORGE's own definitions, so that saving an agent does not change the real ones."""
    import shutil

    for name in ("agents", "skills", "config"):
        shutil.copytree(ROOT / name, tmp_path / "forge" / name)
    monkeypatch.setattr("forge.registry.ROOT", tmp_path / "forge")
    return tmp_path / "forge" / "agents"


def test_an_agent_is_checked_before_it_is_saved(env, agents, client):  # noqa: F811
    path = agents / "backend-dev.yaml"
    old = path.read_text("utf-8")
    raw = yaml.safe_load(old)
    major, minor, patch = raw["version"].split(".")
    newer = f"{major}.{minor}.{int(patch) + 1}"

    def said(text):
        return client("agent/backend-dev/check", {"yaml": text})[1]["problems"]

    assert said(old) == []
    assert "version" in said(old.replace(raw["purpose"][:12], "Changed text"))[0]
    assert said("id: [") and said(old + "\nshell: true\n") and said(yaml.safe_dump(raw | {"profile": "none"}))
    assert said(yaml.safe_dump(raw | {"id": "other", "version": newer}))
    assert said(yaml.safe_dump(raw | {"version": newer, "required_skills": ["none.such"]}))
    assert client("agent/backend-dev/save", {"yaml": "id: ["})[0] == 409 and path.read_text("utf-8") == old
    new = old.replace(raw["version"], newer, 1)
    answer = client("agent/backend-dev/check", {"yaml": new})[1]
    assert answer["problems"] == [] and f"+version: {newer}" in answer["diff"]
    assert client("agent/backend-dev/save", {"yaml": new}) == (200, {})
    assert next(a for a in client("agents")[1] if a["id"] == "backend-dev")["version"] == newer
    assert client("agent/..%2F..%2Fx/save", {"yaml": new})[0] == 409


def test_an_agent_is_switched_off_and_on(env, client):  # noqa: F811
    def on():
        return next(a for a in client("agents")[1] if a["id"] == "frontend-dev")["enabled"]

    assert client("agent/frontend-dev/disable", {}) == (200, {}) and not on()
    assert client("agent/frontend-dev/enable", {}) == (200, {}) and on()


# ---- integrations


def test_a_server_is_added_off_tested_reviewed_and_called(env, client):  # noqa: F811
    from test_bridge import SERVER, sys

    form = {"id": "mine", "name": "Mine", "transport": "stdio", "command": f'"{sys.executable}" "{SERVER}"'}
    assert "sdk_server" in client("integration/check", form)[1]["yaml"]
    assert client("integration/add", form) == (200, {"id": "mine"})
    assert client("integration/add", form)[0] == 409

    def mine():
        return next(i for i in client("integrations")[1] if i["id"] == "mine")

    assert mine()["enabled"] is False
    call = {"operation": "echo", "arguments": {"text": "hi"}}
    assert client("integration/mine/call", call)[1]["status"] == "denied"
    assert client("integration/mine/enable", {})[0] == 200
    assert client("integration/mine/test", {})[1]["state"] == "healthy"
    echo = next(o for o in mine()["operations"] if o["name"] == "echo")
    assert not echo["reviewed"] and echo["access"] == "denied"
    assert client("integration/mine/call", call)[1]["status"] == "denied"
    assert client("integration/mine/review", {"operation": "echo", "risk": "read_only"})[0] == 200
    out = client("integration/mine/call", call)[1]
    assert out["status"] == "succeeded" and "hi" in out["text"] and out["untrusted"]
    assert client("integration/mine/disable", {})[0] == 200
    assert client("integration/mine/call", call)[1]["status"] == "denied"
    assert len(client("calls")[1]) == 4


@pytest.mark.parametrize(
    "form",
    [
        {"id": "x", "name": "x", "transport": "stdio", "command": "npx some-server"},  # no exact version
        {"id": "x", "name": "x", "transport": "stdio", "command": "cmd /c dir"},
        {"id": "x", "name": "x", "transport": "streamable_http", "endpoint": "http://example.com/mcp"},
        {"id": "../x", "name": "x", "transport": "stdio", "command": "uvx a==1.0"},
        {"id": "x", "name": "x", "transport": "stdio", "command": "uvx a==1.0", "secret": "just/aname"},
    ],
)
def test_an_unsafe_server_is_refused(env, client, form):  # noqa: F811
    assert client("integration/add", form)[0] in (400, 409)
    assert not (env.home / "integrations" / "x.yaml").exists()


def test_a_key_is_only_ever_named(env, client):  # noqa: F811
    form = {"id": "x", "name": "x", "transport": "streamable_http", "endpoint": "https://example.com/mcp"}
    text = client("integration/check", form | {"secret": "x/token"})[1]["yaml"]
    assert "secretref://x/token" in text
    typed = "sk-ant-api03-" + "a1B2c3D4e5" * 4
    code, out = client("integration/add", form | {"secret": typed})
    assert code in (400, 409) and typed not in json.dumps(out)


# ---- approvals


def test_a_tool_call_is_approved_once_from_the_page(env, hub, client):  # noqa: F811
    hub.allow("demo", "big")
    attempt(env)
    talk(("demo__big", {"size": 5}), ("demo__big", {"size": 6}))
    first, second = [a for a in client("approvals")[1] if a["status"] == "pending"]
    assert first["kind"] == "tool" and first["preview"]
    code, out = client(f"approval/{first['id']}/approve", {"comment": "", "confirm": first["confirm"]})
    assert code == 200 and out["untrusted"]
    assert client(f"approval/{first['id']}/approve", {})[0] == 409
    assert client(f"approval/{second['id']}/reject", {"comment": "no"}) == (200, {})
    done = env.db.one("SELECT COUNT(*) n FROM tool_invocations WHERE status = 'succeeded'")["n"]
    assert done == 1


def test_a_risky_task_is_decided_from_the_approvals_page(env, client):  # noqa: F811
    env.script(cto=[plan(task("api", "backend-dev", risk="high"), task("tests", "test-engineer"))])
    run_id = env.start()
    env.drive(run_id)
    [ask] = [a for a in client("approvals")[1] if a["status"] == "pending"]
    assert client(f"approval/{ask['id']}/reject", {})[0] == 409  # it has to say why
    assert client(f"approval/{ask['id']}/approve", {}) == (200, {})
    assert client.server.launched == [run_id]
    assert client(f"approval/{ask['id']}/approve", {})[0] == 409
    assert drive(env.orc(), run_id) == "waiting"
    [ask] = [a for a in client("approvals")[1] if a["status"] == "pending"]
    assert ask["kind"] == "task"
    assert client(f"approval/{ask['id']}/approve", {}) == (200, {})
    assert drive(env.orc(), run_id) == "waiting"
    [ask] = [a for a in client("approvals")[1] if a["status"] == "pending"]
    assert ask["kind"] == "delivery" and client(f"approval/{ask['id']}/approve", {})[0] == 409
    assert client("approval/other:1/approve", {})[0] == 409


# ---- routing, settings and copies


def test_routing_is_shown_without_starting_anything(env, client):  # noqa: F811
    env.script()
    env.script("opencode")
    out = client("routing/preview", {"work": "coding", "edit": True})[1]
    assert out["chosen"] == "claude"
    by = {c["id"]: c for c in out["candidates"]}
    assert not by["antigravity"]["eligible"] and by["antigravity"]["reason"]
    assert (
        client("routing/preview", {"work": "coding", "edit": True, "pin": "opencode"})[1]["chosen"]
        == "opencode"
    )
    assert client("routing/preview", {"work": "coding", "edit": True, "pin": "nobody"})[1]["chosen"] is None
    assert env.db.one("SELECT COUNT(*) n FROM agent_runs")["n"] == 0


def test_plain_settings_can_be_changed_and_others_cannot(env, client):  # noqa: F811
    path = env.home / "config.yaml"
    before = path.read_text("utf-8") if path.exists() else None
    shown = {s["key"]: s for s in client("system")[1]["settings"]}
    assert "max_fix_rounds" in shown
    for key, value in (("engines", {}), ("routing.profiles", {}), ("nope", 1), ("max_fix_rounds", "many"),
                       ("max_fix_rounds", -5), ("max_fix_rounds", True)):  # fmt: skip
        assert client("settings", {"key": key, "value": value})[0] in (400, 409), (key, value)
    assert (path.read_text("utf-8") if path.exists() else None) == before
    assert client("settings", {"key": "max_fix_rounds", "value": 3}) == (200, {})
    assert load_settings().max_fix_rounds == 3


def test_only_a_finished_run_lets_go_of_its_copy(env, client):  # noqa: F811
    env.script()
    run_id, _ = env.to_delivery()
    project = env.db.one("SELECT id FROM projects")["id"]
    body = {"project": project, "run": run_id, "task": "main"}
    assert client("worktree/remove", body)[0] == 409
    assert client(f"run/{run_id}/accept", {})[0] == 200
    code, out = client("worktree/remove", body | {"task": "../../x"})
    assert code == 409, out
    assert client("worktree/remove", body)[0] in (200, 409)
    assert f"forge/{run_id}" in env.git("branch", "--list", f"forge/{run_id}")
