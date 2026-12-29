import asyncio
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta

import psutil
import pytest
from conftest import DEFAULT_PLAN, GOOD, TESTS, plan, task

from forge.engine import ForgeError
from forge.process import clean_env, run_process
from forge.scheduler import MemoryGate


def spans(env, *agents):
    log = env.log()
    return [
        [next(x["at"] for x in log if x["agent"] == a and x["event"] == e) for e in ("start", "end")]
        for a in agents
    ]


@pytest.mark.parametrize("limit", [1, 2])
def test_agent_limit(env, limit):
    env.settings.max_coding_agents = limit
    env.script(backend_dev=[GOOD | {"sleep": 2}], test_engineer=[TESTS | {"sleep": 2}])
    env.to_delivery()
    (s1, e1), (s2, e2) = spans(env, "backend-dev", "test-engineer")
    assert (max(s1, s2) < min(e1, e2)) == (limit == 2)


def test_dependencies_run_first_and_are_visible(env):
    env.settings.max_coding_agents = 2
    env.script(cto=[plan(task("t", "test-engineer", ["api"]), task("api", "backend-dev"))])
    run_id, status = env.to_delivery()
    (_, end), (start, _) = spans(env, "backend-dev", "test-engineer")
    assert end < start and status == "waiting"


@pytest.mark.parametrize("error", ["usage limit reached", "Not logged in"])
def test_engine_fault_moves_to_the_fallback_at_once(env, error):
    env.script("opencode")
    env.script("antigravity")
    env.script(backend_dev=[{"error": error}])
    _, status = env.to_delivery()
    assert status == "waiting"
    assert [(r["engine"], r["status"]) for r in env.tries("backend-dev")] == [
        ("claude", "failed"), ("opencode", "succeeded"),
    ]  # fmt: skip


def test_quota_cooldown_skips_the_engine_then_expires(env):
    env.script("antigravity")
    env.script(cto=[{"error": "429 rate limit"}])
    run_id = env.start()
    env.drive(run_id)
    router = env.orc().router
    assert router.cooling("claude")
    old = (datetime.now(UTC) - timedelta(hours=2)).isoformat(timespec="seconds")
    env.db.run("UPDATE agent_runs SET ended_at = ?", old)
    assert not router.cooling("claude")


def test_malformed_answer_is_retried_with_feedback(env):
    bad = plan(task("api", "backend-dev", ["nope"]), task("t", "test-engineer"))
    env.script(cto=[bad, {"raw": "not json"}])
    env.script("antigravity")
    run_id = env.start()
    assert env.drive(run_id) == "waiting"
    assert [r["engine"] for r in env.tries("cto")] == ["claude", "claude", "antigravity"]
    assert "depends on unknown task" in [x for x in env.log() if x["event"] == "start"][1]["prompt"]


def test_no_engine_left_blocks_with_the_reason(env):
    env.script(cto=[{"error": "boom"}])
    run_id = env.start()
    assert env.drive(run_id) == "blocked"
    assert "boom" in env.run(run_id)["reason"]


@pytest.mark.parametrize(
    "path",
    ["tests/test_app.py", "forge.yaml", ".github/workflows/x.yml", "sub/.env", "pyproject.toml", "ruff.toml"],
)
def test_developer_cannot_change_files_outside_the_role(env, path):
    env.script(backend_dev=[{"write": {"src/app.py": "GOOD\n", path: "x"}, "text": "x"}, GOOD])
    run_id, status = env.to_delivery()
    assert status == "waiting"
    files = env.git("ls-tree", "-r", "--name-only", f"forge/{run_id}").split()
    assert "src/app.py" in files
    if path in ("sub/.env", "pyproject.toml", "ruff.toml", ".github/workflows/x.yml"):
        assert path not in files
    assert [r["status"] for r in env.tries("backend-dev")] == ["failed", "succeeded"]
    assert "outside your role" in env.tries("backend-dev")[0]["error"]


def test_approved_dependency_allows_the_manifest(env):
    env.script(
        cto=[plan(task("api", "backend-dev"), task("t", "test-engineer"), deps=["pyjwt"])],
        backend_dev=[{"write": {"src/app.py": "GOOD\n", "pyproject.toml": "x"}, "text": "x"}],
    )
    run_id, _ = env.to_delivery()
    assert env.branch_file(run_id, "pyproject.toml") == "x"


def test_change_to_the_main_checkout_stops_the_run(env):
    env.script(
        backend_dev=[{"write": {str(env.repo / "leak.txt"): "x", "src/app.py": "GOOD\n"}, "text": "x"}]
    )
    run_id, status = env.to_delivery()
    assert status == "blocked" and "your checkout" in env.run(run_id)["reason"]


def test_merge_conflict_stops_and_keeps_the_patch(env):
    env.settings.max_coding_agents = 2
    env.script(
        cto=[
            plan(  # the plan promises different files, but both change the same one
                task("a", "backend-dev", files=["src/a.py"]),
                task("b", "frontend-dev", files=["src/b.py"]),
                task("t", "test-engineer"),
            )
        ],
        backend_dev=[{"write": {"src/app.py": "one\n"}, "sleep": 1.5, "text": "x"}],
        frontend_dev=[{"write": {"src/app.py": "two\n"}, "sleep": 1.5, "text": "x"}],
    )
    run_id, status = env.to_delivery()
    assert status == "blocked" and "conflicts in: src/app.py" in env.run(run_id)["reason"]
    assert list((env.home / "runs" / run_id).glob("*-conflict.patch"))


def test_low_memory_queues_instead_of_launching(env):
    readings = iter([100, 100, 5000])
    env.gate = MemoryGate(1500, 0.05, lambda: next(readings, 5000))
    run_id = env.start()
    assert env.drive(run_id) == "waiting"
    assert sum("waiting for memory" in s for s in env.said) == 1


def test_uncommitted_changes_are_refused(env):
    (env.repo / "README.md").write_text("edited\n")
    with pytest.raises(ForgeError, match="uncommitted"):
        env.start()


def test_merge_needs_a_clean_checkout_and_can_be_repeated(env):
    run_id, _ = env.to_delivery()
    (env.repo / "README.md").write_text("mine\n")
    with pytest.raises(Exception, match="uncommitted"):
        env.approve(run_id, merge=True)
    assert env.orc().pending(run_id)
    env.git("checkout", "README.md")
    assert env.approve(run_id, merge=True) == "delivered"


DRIVER = """
import sys
sys.path.insert(0, sys.argv[2])
from forge.adapters.fake import Fake
from forge.config import Settings, home
from forge.db import DB
from forge.engine import Orchestrator, drive
s = Settings(min_free_mb=0)
fakes = {n: Fake(s, n) for n in ("claude", "opencode")}
print(drive(Orchestrator(DB(home() / "forge.db"), s, fakes), sys.argv[1]))
"""


def wait_for(condition, seconds=20):
    end = time.time() + seconds
    while time.time() < end:
        if value := condition():
            return value
        time.sleep(0.1)
    raise AssertionError("timed out waiting")


def background(env, run_id):
    return subprocess.Popen([sys.executable, "-c", DRIVER, run_id, "src"], stdout=subprocess.PIPE, text=True)


def agent_pid(env, agent):
    row = env.db.one("SELECT pid FROM agent_runs WHERE agent = ? AND status = 'running'", agent)
    log = env.home / "fake/log.jsonl"
    started = log.exists() and any(x["agent"] == agent for x in env.log())
    return row and started and row["pid"]


def test_killed_mid_task_then_resumed(env):
    first = plan(task("api", "backend-dev"), task("t", "test-engineer", ["api"]))
    env.script(cto=[first], test_engineer=[TESTS | {"sleep": 30}, TESTS])
    run_id = env.start()
    env.drive(run_id)
    env.orc().approve(run_id)
    forge = background(env, run_id)
    agent = psutil.Process(wait_for(lambda: agent_pid(env, "test-engineer")))
    with pytest.raises(ForgeError, match="already running"):
        env.orc().prepare_resume(run_id)
    tree = [psutil.Process(forge.pid), *psutil.Process(forge.pid).children()]
    killed = [p for p in tree if "fake_cli.py" not in " ".join(p.cmdline())]
    for p in killed:
        p.kill()  # FORGE only; its agent is left behind, as in a real crash
    assert not psutil.wait_procs(killed, timeout=10)[1]  # the venv launcher and Python end separately
    env.orc().prepare_resume(run_id)
    assert env.drive(run_id) == "waiting"
    assert not agent.is_running()
    assert len(env.tries("backend-dev")) == 1  # finished work is not redone
    assert [r["status"] for r in env.tries("test-engineer")] == ["interrupted", "succeeded"]
    assert list((env.home / "runs" / run_id).glob("t-interrupted-*.patch"))


def test_crash_between_commit_and_merge_keeps_the_work(env):
    run_id = env.start()
    env.drive(run_id)
    orc = env.orc()
    orc.approve(run_id)
    ws = orc.workspace(env.run(run_id))
    cwd, sha = ws.create_task("api")
    (cwd / "src").mkdir()
    (cwd / "src/app.py").write_text("GOOD\n")
    ws.commit(cwd, "backend-dev", "m")
    env.db.run("UPDATE tasks SET status = 'running', base_sha = ? WHERE key = 'api'", sha)
    assert env.drive(run_id) == "waiting"
    assert not env.tries("backend-dev")
    assert env.branch_file(run_id, "src/app.py") == "GOOD\n"


def test_cancel_from_another_process_stops_the_agent(env):
    env.script(cto=[DEFAULT_PLAN | {"sleep": 30}])
    run_id = env.start()
    forge = background(env, run_id)
    agent = psutil.Process(wait_for(lambda: agent_pid(env, "cto")))
    env.orc().cancel(run_id)
    assert forge.communicate(timeout=20)[0].strip().endswith("cancelled")
    assert not agent.is_running()


@pytest.mark.parametrize("how", ["timeout", "cancel"])
def test_no_child_process_survives(tmp_path, how):
    mark = f"forge-test-{how}-{time.time_ns()}"
    child = f"import time; time.sleep(60) # {mark}"
    code = f"import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',{child!r}]); time.sleep(60)"
    began = time.time()
    limit = 2 if how == "timeout" else 60
    r = asyncio.run(
        run_process([sys.executable, "-c", code], tmp_path, tmp_path / "l", timeout=limit,
                    cancelled=lambda: how == "cancel" and time.time() > began + 2)
    )  # fmt: skip
    assert (r.timed_out, r.cancelled) == (how == "timeout", how == "cancel")
    left = [p for p in psutil.process_iter(["cmdline"]) if mark in " ".join(p.info["cmdline"] or [])]
    assert not left


def test_secrets_are_not_passed_on(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    env = clean_env()
    assert "ANTHROPIC_API_KEY" not in env and "GITHUB_TOKEN" not in env and "PATH" in {k.upper() for k in env}


def test_a_credential_printed_by_a_check_reaches_no_agent(env):
    secret = "ghp_" + "a1B2" * 9
    env.write_config(
        {"name": "c", "command": [sys.executable, "-c", f"import sys; sys.exit('token {secret}')"]}
    )
    env.commit()
    env.drive(env.start())
    assert "[redacted]" in env.log()[0]["prompt"]  # the plan names the checks that already fail
    baseline = next((env.home / "runs").glob("*/baseline.json")).read_text("utf-8")
    assert secret not in baseline
