import base64
import http.client
import json
import re
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import psutil
import pytest
from conftest import GOOD, plan, task

from forge import live, projects, view
from forge import server as server_module
from forge.activity import read_activity
from forge.adapters.fake import Fake
from forge.config import ROOT
from forge.db import DB
from forge.engine import drive
from forge.server import Server
from forge.workspace import GitError, violations


class Client:
    def __init__(self, server):
        self.server = server

    def raw(self, method, path, body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=30)
        try:
            c.request(method, path, body, headers)
            r = c.getresponse()
            return r.status, r.read(), dict(r.getheaders())
        finally:
            c.close()

    def __call__(self, path, body=None):
        headers = {"X-Forge-Token": self.server.token}
        data = None if body is None else json.dumps(body)
        code, out, _ = self.raw("GET" if body is None else "POST", f"/api/{path}", data, **headers)
        return code, json.loads(out)


@pytest.fixture
def client(env, monkeypatch):
    writers = {"claude": True, "opencode": True, "antigravity": False}
    fakes = {name: Fake(env.settings, name, can_write) for name, can_write in writers.items()}
    monkeypatch.setattr("forge.engine.all_adapters", lambda settings: fakes)
    monkeypatch.setattr("forge.server.load_settings", lambda: env.settings)
    server = Server(0)
    server.launched = []
    server.app.launch = server.launched.append
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield Client(server)
    server.shutdown()
    server.server_close()


def file(name, data=b"x"):
    return {"name": name, "data": base64.b64encode(data).decode()}


def work(env, client):
    """Do what the worker process would do for the last launched run."""
    return drive(env.orc(), client.server.launched[-1])


def open_repo(env, client):
    info = client("project/inspect", {"path": str(env.repo)})[1]
    code, out = client("project/save", info)
    assert code == 200, out
    return out["id"]


# ---- who may talk to the server


def test_only_the_page_can_use_the_api(client):
    token, port = client.server.token, client.server.server_port
    assert client.server.server_address[0] == "127.0.0.1"
    assert client.raw("GET", "/api/overview")[0] == 403
    assert client.raw("GET", "/api/overview", **{"X-Forge-Token": "wrong"})[0] == 403
    assert client.raw("GET", "/api/overview", **{"X-Forge-Token": "\u00e9"})[0] == 403
    assert client.raw("POST", "/api/run", "{}", Origin="https://evil.example")[0] == 403
    # DNS rebinding: another site's name that resolves to 127.0.0.1
    evil = {"X-Forge-Token": token, "Host": f"evil.example:{port}"}
    assert client.raw("GET", "/api/overview", **evil)[0] == 403
    assert client.raw("GET", "/", Host=f"evil.example:{port}")[0] == 403
    assert client("overview")[0] == 200


def test_pages_are_a_fixed_list_with_strict_headers(client):
    code, body, headers = client.raw("GET", "/")
    assert code == 200 and client.server.token.encode() in body
    assert "script-src 'self';" in headers["Content-Security-Policy"]
    assert headers["X-Frame-Options"] == "DENY" and "Access-Control-Allow-Origin" not in headers
    for path in (
        "/../server.py",
        "/..%2fserver.py",
        "/forge.ico/../../cli.py",
        "/js/../../server.py",
        "/index.html",
    ):
        assert client.raw("GET", path)[0] == 403


def test_page_script_never_builds_html_from_text():
    for path in (ROOT / "src/forge/console/js").rglob("*.js"):
        script = path.read_text("utf-8")
        assert not re.search(
            r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function", script
        ), path


def test_bad_requests_are_answered(client):
    assert client("nothing")[0] == 404
    assert client("run", {})[0] == 400
    assert client("workflow/none")[0] == 409
    assert client("run/../../x")[0] in (404, 409)
    token = {"X-Forge-Token": client.server.token}
    for body in ("[1]", "{", "null"):
        assert client.raw("POST", "/api/run", body, **token)[0] == 400
    assert client.raw("POST", "/api/run", "x", **token | {"Content-Length": str(10**9)})[0] == 409
    assert client.raw("POST", "/api/run", "x", **token | {"Content-Length": "-1"})[0] == 400


def test_first_requests_can_arrive_together(tmp_path):
    for n in range(8):
        path = tmp_path / str(n) / "forge.db"
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(lambda _, p=path: DB(p).close(), range(6)))
        db = DB(path)
        db.conn.execute("PRAGMA busy_timeout=100")
        db.event(None, "x", "writable")  # nobody still holds the lock
        db.close()


def test_internal_errors_reach_the_window(client, monkeypatch):
    monkeypatch.setitem(live.BUILDERS, "overview", lambda orc: 1 / 0)
    code, out = client("overview")
    assert code == 500 and "division" in out["message"] and out["correlation_id"]


# ---- working with runs


def test_whole_run_from_the_window(env, client):
    env.script()
    project = open_repo(env, client)
    code, out = client("run", {"project": project, "text": "build it", "files": [file("spec.md", b"SPEC")]})
    assert code == 200 and client.server.launched == [out["id"]]
    run, page = f"run/{out['id']}", f"workflow/{out['id']}"
    assert work(env, client) == "waiting"
    detail = client(page)[1]
    assert detail["waiting_for"] == "plan" and detail["attachments"] == ["1-spec.md"]
    assert client(f"{run}/merge", {})[0] == 409  # nothing to deliver yet
    assert client(f"{run}/reject", {"text": " "})[0] == 409
    assert client(f"{run}/approve", {})[0] == 200
    assert work(env, client) == "waiting"
    detail = client(page)[1]
    assert detail["waiting_for"] == "delivery" and detail["report"]
    assert {a["agent"] for a in detail["attempts"]} >= {"cto", "backend-dev", "code-reviewer"}
    assert [m["decision"] for m in detail["conversation"] if m["decision"]] == ["approved", "pending"]
    assert "+GOOD" in client(f"{run}/diff")[1]["diff"]
    assert client(f"{run}/approve", {})[0] == 409  # must choose whether to merge
    before = len(client.server.launched)
    assert client(f"{run}/merge", {}) == (200, {})
    assert len(client.server.launched) == before
    assert (env.repo / "src/app.py").read_text() == "GOOD\n"
    assert client(page)[1]["card"]["status"] == "delivered"


def test_accept_leaves_main_alone(env, client):
    env.script()
    run_id, _ = env.to_delivery()
    assert client(f"run/{run_id}/accept", {})[0] == 200
    assert not (env.repo / "src/app.py").exists() and env.run(run_id)["status"] == "delivered"


def test_uncommitted_work_is_shown_then_committed(env, client):
    env.script()
    project = open_repo(env, client)
    (env.repo / "mine.txt").write_text("draft")
    request = {"project": project, "text": "build it"}
    assert client("run", request)[1] == {"uncommitted": ["?? mine.txt"]}
    assert client.server.launched == []
    assert client(f"project/{project}/commit", {})[0] == 200
    assert "id" in client("run", request)[1]


def test_attachments_reach_agents_but_never_the_branch(env, client):
    env.script()
    project = open_repo(env, client)
    names = ["..\\..\\evil.txt", "../../CON", "a.png", "a.png", "..", ""]
    out = client("run", {"project": project, "text": "x", "files": [file(n) for n in names]})[1]
    folder = env.home / "runs" / out["id"] / "attachments"
    saved = sorted(p.name for p in folder.iterdir())
    assert saved == ["1-evil.txt", "2-CON", "3-a.png", "4-a.png", "5-file", "6-file"]
    assert not (env.home / "evil.txt").exists() and not (env.home / "runs/evil.txt").exists()
    work(env, client)
    client(f"run/{out['id']}/approve", {})
    assert work(env, client) == "waiting"
    assert "a.png" not in env.git("ls-tree", "-r", "--name-only", f"forge/{out['id']}")
    log = (env.home / "fake/log.jsonl").read_text("utf-8").splitlines()
    prompts = {x["agent"]: x["prompt"] for x in map(json.loads, log)}
    for agent in ("cto", "backend-dev", "code-reviewer"):
        assert "/attachments/" in prompts[agent] and "3-a.png" in prompts[agent]


def test_too_many_or_broken_files_create_no_run(env, client):
    project = open_repo(env, client)
    for files in ([file("a")] * 11, [file("big", b"x" * (10 * 2**20 + 1))], [{"name": "a", "data": "%%%"}]):
        assert client("run", {"project": project, "text": "x", "files": files})[0] in (400, 409)
    assert client("workflows")[1] == []


def test_dead_worker_shows_as_interrupted(env, client):
    env.script()
    run_id = env.start()
    old = "2020-01-01T00:00:00+00:00"
    env.db.run(
        "UPDATE workflow_runs SET status='running', owner_pid=NULL, updated_at=? WHERE id=?", old, run_id
    )
    assert client(f"workflow/{run_id}")[1]["card"]["status"] == "interrupted"
    assert client(f"run/{run_id}/resume", {})[0] == 200
    assert client.server.launched == [run_id]


# ---- opening projects


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"package.json": '{"scripts": {"test": "vitest", "build": "x"}}', "package-lock.json": "{}"},
         ["npm run test", "npm run build"]),
        ({"package.json": '{"scripts": {"test": "echo no test specified"}}'}, []),
        ({"package.json": "broken"}, []),
        ({"pubspec.yaml": ""}, ["flutter analyze", "flutter test"]),
        ({"requirements.txt": ""}, ["python -m pytest -q"]),
        ({"uv.lock": "", "pyproject.toml": ""}, ["uv run --no-sync pytest -q"]),
        ({"Cargo.toml": ""}, ["cargo test"]),
        ({"go.mod": ""}, ["go test ./..."]),
        ({"pom.xml": ""}, ["mvn -q verify"]),
        ({"pom.xml": "", "mvnw": "", "mvnw.cmd": ""}, ["./mvnw -q verify"]),
        ({"build.gradle.kts": "", "gradlew": ""}, ["./gradlew check"]),
        ({}, []),
    ],
)  # fmt: skip
def test_checks_are_suggested(tmp_path, files, expected):
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    assert [" ".join(c.command) for c in projects.suggest_checks(tmp_path)[1]] == expected


def test_java_tests_stay_where_java_keeps_them(tmp_path):
    (tmp_path / "pom.xml").write_text("")
    paths = projects.suggest_paths(tmp_path)
    for f in ("src/test/java/com/x/AppTests.java", "api/src/test/resources/a.yaml", "tests/x.py"):
        assert violations([f], "tests", paths, False) == [] and violations([f], "code", paths, False)
    assert violations(["src/main/java/com/x/App.java"], "tests", paths, False)
    assert violations(["mvnw.cmd", ".mvn/wrapper/maven-wrapper.properties"], "code", paths, True)


def test_plain_folder_becomes_a_repository_without_its_secrets(env, client, monkeypatch, tmp_path):
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@localhost")
    folder = tmp_path / "plain"
    folder.mkdir()
    (folder / "a.py").write_text("1")
    (folder / ".env").write_text("KEY=1")
    info = client("project/inspect", {"path": str(folder)})[1]
    assert info["git"] is False
    body = info | {"checks": [{"name": "t", "command": ["python", "-V"]}]}
    assert client("project/save", body)[0] == 409 and not (folder / ".git").exists()
    assert client("project/save", body | {"create_git": True})[0] == 200
    tracked = subprocess.run(["git", "ls-files"], cwd=folder, capture_output=True, text=True).stdout.split()
    assert sorted(tracked) == [".gitignore", "a.py", "forge.yaml"]


def test_a_folder_ignored_by_its_parent_repository_is_its_own_project(env):
    (env.repo / ".gitignore").write_text("sandbox/\n")
    ignored, tracked = env.repo / "sandbox/new", env.repo / "part"
    ignored.mkdir(parents=True)
    tracked.mkdir()
    info = projects.inspect(str(ignored))
    assert info["path"] == str(ignored.resolve()) and info["git"] is False
    assert projects.inspect(str(tracked))["path"] == str(env.repo.resolve())


def test_saving_a_project_commits_only_its_config(env, client):
    (env.repo / "mine.txt").write_text("draft")
    env.git("add", "mine.txt")
    info = client("project/inspect", {"path": str(env.repo)})[1]
    assert client("project/save", info | {"name": "renamed"})[0] == 200
    assert env.git("show", "--name-only", "--format=", "HEAD").split() == ["forge.yaml"]
    assert env.git("status", "--porcelain").strip() == "A  mine.txt"


def test_missing_folder(tmp_path):
    for bad in ("", str(tmp_path / "nope")):
        with pytest.raises(GitError):
            projects.inspect(bad)


# ---- live activity


def test_activity_of_each_engine(tmp_path):
    def steps(engine, *events, tail=""):
        (tmp_path / "agent.out").write_text("\n".join(json.dumps(e) for e in events) + tail, "utf-8")
        return [(s["kind"], s["text"]) for s in read_activity(engine, str(tmp_path))]

    path = "C:\\Users\\me\\.forge\\wt\\r1\\api\\src\\a.py"
    claude = {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Edit", "input": {"file_path": path}},
        {"type": "tool_use", "name": "Grep", "input": {"pattern": "def x", "path": path}},
        {"type": "text", "text": "Done"},
    ]}}  # fmt: skip
    assert steps("claude", claude, tail='\n{"type": "assis') == [
        ("edit", "src/a.py"), ("search", "def x"), ("say", "Done"),
    ]  # fmt: skip
    tool = {"step_type": "tool", "tool_name": "read_file", "tool_info": {"parameters": {"Path": path}}}
    updates = [
        {"event": "step_update", "step_update": tool | {"state": s}} for s in ("ACTIVE", "DONE", "ERROR")
    ]
    assert steps("antigravity", *updates) == [("read", "src/a.py"), ("denied", "src/a.py")]
    part = {"tool": "write", "state": {"status": "completed", "input": {"filePath": path}}}
    assert steps("opencode", {"type": "tool_use", "part": part}) == [("edit", "src/a.py")]
    assert read_activity("claude", "") == [] and read_activity("claude", str(tmp_path / "none")) == []


def test_a_server_from_before_an_update_is_replaced(env):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        record = {"url": "http://x/", "pid": child.pid, "started": psutil.Process(child.pid).create_time()}
        (env.home / "ui.json").write_text(json.dumps(record | {"code": server_module._code()}))
        assert server_module.running_url() == "http://x/" and child.poll() is None
        (env.home / "ui.json").write_text(json.dumps(record))
        assert server_module.running_url() is None and child.wait(10) is not None
    finally:
        child.kill()


# ---- what the engines did


def test_attempts_and_metrics_in_plain_words_without_secrets(env, client):
    secret = "sk-ant-api03-" + "a1B2c3D4e5" * 4
    env.script(backend_dev=[{"error": f"usage limit reached, token {secret}"}])
    env.script("opencode", backend_dev=[GOOD | {"usage": {"input_tokens": 1200, "output_tokens": 30}}])
    env.script("antigravity")  # reviews, while claude waits out its limit
    run_id, status = env.to_delivery()
    assert status == "waiting", env.said
    detail = client(f"workflow/{run_id}")[1]
    failed, done = [a for a in detail["attempts"] if a["agent"] == "backend-dev"]
    assert failed["outcome"] == "usage limit reached" and failed["tokens"]["source"] == "unavailable"
    assert failed["next"] == "The usage limit was reached. Switching to another engine."
    assert (
        done["outcome"] == "succeeded"
        and done["tokens"]["input"] == 1200
        and done["tokens"]["cached"] is None
    )
    metrics = view.metrics(env.db, run_id)
    assert "usage limit reached" in metrics["overall"]["lost"]
    assert metrics["engines"]["claude"]["tokens"]["input_tokens"]["total"] is None
    for answer in (detail, metrics):
        text = json.dumps(answer, default=str)
        assert secret not in text and "assistant_output" not in text


def test_routing_and_empty_metrics(env, client):
    routes = client("routing")[1]
    code = next(r for r in routes if r["work"] == "Writing code")
    assert "backend-dev" in code["agents"] and code["chosen"] == "claude"
    assert code["candidates"][0]["eligible"] and code["candidates"][0]["reason"] == "preferred"
    run_id = env.start()
    assert view.metrics(env.db, run_id)["overall"]["attempts"] == 0


def test_attempts_from_before_this_milestone_still_show(env, client):
    run_id = env.start()
    env.db.insert(
        "agent_runs", run_id=run_id, stage="plan", agent="cto", engine="claude", status="failed",
        error_kind="rate_limit", log_dir="", started_at="2026-01-01T00:00:00+00:00",
        ended_at="2026-01-01T00:00:05+00:00",
        usage='{"input_tokens": 7, "cache_read_input_tokens": 3, "plan_five_hour": 0.5, "plan_seven_day": 0.1}',
    )  # fmt: skip
    (old,) = client(f"workflow/{run_id}")[1]["attempts"]
    assert old["outcome"] == "usage limit reached" and old["next"] == ""
    assert (old["tokens"]["input"], old["tokens"]["output"], old["tokens"]["cached"]) == (7, None, 3)
    assert client("overview")[1]["pulse"]["plan_usage"] == {"five_hour": 0.5, "seven_day": 0.1}
    assert view.metrics(env.db, run_id)["overall"]["tokens"]["cached_tokens"]["total"] == 3


# ---- the task graph in the window


def test_a_task_waits_for_approval_is_refused_and_tried_again(env, client):
    env.script(cto=[plan(task("api", "backend-dev", risk="high"), task("tests", "test-engineer"))])
    run_id = env.start()
    run, page = f"run/{run_id}", f"workflow/{run_id}"
    assert env.drive(run_id) == "waiting"
    assert client(f"{run}/pause", {})[0] == 409  # nothing is running
    assert client(f"{run}/approve", {})[0] == 200
    assert client.server.launched == [run_id]
    assert work(env, client) == "waiting", env.said
    detail = client(page)[1]
    (asked,) = [a for a in detail["approvals"] if a["status"] == "pending"]
    tasks = {t["key"]: t for t in detail["tasks"]}
    assert detail["waiting_for"] == "task" and asked["kind"] == "task" and asked["reason"]
    assert asked["task_id"] == tasks["api"]["id"] and tasks["api"]["risk"] == "high"
    assert tasks["_design"]["status"] == "succeeded" and tasks["_design"]["attempts"] == 1
    assert tasks["api"]["status"] == "waiting_approval" and "retry:api" not in detail["can"]
    assert tasks["_check-1"]["reason"].startswith("waits for") and "_" not in tasks["_check-1"]["reason"]
    assert {n["condition"] for n in tasks["_check-1"]["depends_on"]} == {"succeeded"}
    # the audit trail is not part of the conversation
    assert all(m["kind"] != "audit" for m in detail["conversation"])
    assert [(m["ask"], m["decision"]) for m in detail["conversation"] if m["decision"]] == [
        ("plan", "approved"), ("task", "pending")
    ]  # fmt: skip

    assert client(f"{run}/reject", {"task": "api"})[0] == 409  # a reason is required
    assert client(f"{run}/approve", {"task": "tests"})[0] == 409
    assert client(f"{run}/reject", {"task": "api", "text": "not now"})[0] == 200
    assert work(env, client) == "blocked", env.said
    detail = client(page)[1]
    api = next(t for t in detail["tasks"] if t["key"] == "api")
    assert api["status"] == "blocked" and "not now" in api["reason"] and "retry:api" in detail["can"]
    assert client(f"{run}/retry", {})[0] == 409
    assert client(f"{run}/retry", {"task": "_design"})[0] == 409
    before = len(client.server.launched)
    assert client(f"{run}/retry", {"task": "api"}) == (200, {})
    assert len(client.server.launched) == before + 1
    assert work(env, client) == "waiting"
    decisions = [m["decision"] for m in client(page)[1]["conversation"] if m["ask"] == "task"]
    assert decisions == ["rejected", "pending"]


def test_decisions_while_a_worker_is_on_the_run(env, client, monkeypatch):
    run_id = env.start()
    env.db.run("UPDATE workflow_runs SET status='running' WHERE id=?", run_id)
    env.orc().state.ask(run_id, "task", action="a")  # an approval with no message, as far as the page cares
    monkeypatch.setattr("forge.engine.Orchestrator.active", lambda self: run_id)
    monkeypatch.setattr("forge.engine.Orchestrator._working", lambda self, run: True)
    assert client(f"run/{run_id}/pause", {})[0] == 200
    assert "pause" not in client(f"workflow/{run_id}")[1]["can"]
    assert client(f"run/{run_id}/resume", {})[0] == 409
    monkeypatch.setattr("forge.engine.Orchestrator.active", lambda self: "another")
    assert client(f"run/{run_id}/reject", {"text": "no"})[0] == 409
    assert client.server.launched == []


def test_a_paused_run_resumes(env, client):
    run_id = env.start()
    env.db.run("UPDATE workflow_runs SET status='running' WHERE id=?", run_id)
    assert client(f"run/{run_id}/pause", {}) == (200, {"message": "paused"})
    assert client(f"workflow/{run_id}")[1]["card"]["status"] == "paused"
    assert client.server.launched == []
    assert client(f"run/{run_id}/resume", {})[0] == 200
    assert client.server.launched == [run_id]


def test_an_edited_plan_and_old_approvals_pair_with_their_messages(env, client):
    env.script()
    run_id = env.start()
    assert env.drive(run_id) == "waiting"
    edited = env.orc().plan(run_id).model_dump(mode="json")
    edited["summary"] = "mine"
    env.orc().edit_plan(run_id, edited)
    asked = [m["decision"] for m in client(f"workflow/{run_id}")[1]["conversation"] if m["decision"]]
    assert asked == ["cancelled", "pending"]
    assert client("approvals")[1][0]["reason"] == "mine"
    # before the audit trail: no typed events and an empty payload
    env.db.run("DELETE FROM events WHERE run_id=? AND type IS NOT NULL", run_id)
    env.db.run("UPDATE approvals SET payload='{}' WHERE run_id=?", run_id)
    detail = client(f"workflow/{run_id}")[1]
    assert [m["decision"] for m in detail["conversation"] if m["decision"]] == ["cancelled", "pending"]
    assert detail["waiting_for"] == "plan"
