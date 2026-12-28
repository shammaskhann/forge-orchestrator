"""M2-12: the execution service end to end, with a real repository, database and child processes."""

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from forge.adapters.base import Command
from forge.adapters.fake import Fake
from forge.context import ContextPackager, render_context
from forge.db import DB
from forge.execution import Assignment, Blocked, Cancelled, ExecutionService
from forge.models import Triage
from forge.process import kill_tree
from forge.registry import load_agents
from forge.router import Router
from forge.scheduler import MemoryGate, ResourceGuard
from forge.workspace import Workspace

KEY = "sk-abcdefgh12345678abcdefgh"
PASSWORD = "Tr0ub4dor3xyz"
GOOD = {"write": {"src/app.py": "GOOD\n"}, "text": "done"}
ANSWER = {
    "data": {"cause": "c", "environment_problem": False, "code_instructions": "", "test_instructions": ""}
}


class Script(Fake):
    """An engine that runs a given Python program."""

    def __init__(self, settings, name, code):
        super().__init__(settings, name)
        self.code = code

    def executable(self):
        return sys.executable

    def command(self, exe, request, log_dir):
        return Command([exe, "-c", self.code], stdin=request.prompt)


class Unstartable(Fake):
    def command(self, exe, request, log_dir):
        return Command([str(log_dir / "gone.exe")])


class Rig:
    def __init__(self, env):
        self.env, self.db, self.settings = env, env.db, env.settings
        self.run_id = env.start()
        self.ws = Workspace(env.repo, env.home / "worktrees", self.run_id)
        self.ws.ensure_main(env.git("rev-parse", "HEAD").strip())
        self.cwd, _ = self.ws.create_task("t")
        self.agents = load_agents(self.settings)
        self.adapters = {n: Fake(self.settings, n) for n in ("claude", "opencode")}
        self.guard = ResourceGuard(self.settings, env.gate)
        self.said, self.patches, self.cancel = [], [], False

    def script(self, engine="claude", agent="backend-dev", *steps):
        path = self.env.home / "fake" / f"{engine}.json"
        script = json.loads(path.read_text()) if path.exists() else {}
        path.write_text(json.dumps(script | {agent: list(steps)}))

    def work(self, agent="backend-dev", engines=("claude",), prompt="do the task", **more):
        found = self.agents[agent].model_copy(update={"engines": list(engines)})
        return Assignment(
            workflow_run_id=self.run_id, project_id="1", stage="execute", task_id="t", agent=found,
            prompt=prompt, workspace=self.ws, cwd=self.cwd, **more,
        )  # fmt: skip

    def note(self, kind, message):
        self.said.append(f"{kind}: {message}")
        self.db.event(self.run_id, kind, message)

    def save_partial(self):
        dest = self.env.home / f"partial-{len(self.patches)}.patch"
        if self.ws.save_patch(self.cwd, dest):
            self.patches.append(dest)

    def service(self):
        router = Router(self.db, self.adapters, self.settings.quota_cooldown_minutes)
        return ExecutionService(self.db, self.settings, router, self.guard)

    def start(self, work):
        return self.service().run(
            work, cancelled=lambda: self.cancel, note=self.note, save_partial=self.save_partial
        )

    def run(self, work=None):
        return asyncio.run(self.start(work or self.work()))

    def rows(self):
        return self.db.all("SELECT * FROM agent_runs ORDER BY id")

    def events(self, row):
        sql = "SELECT type FROM execution_events WHERE run_uuid = ? ORDER BY id"
        return [r["type"] for r in self.db.all(sql, row["uuid"])]

    def prompts(self, agent="backend-dev"):
        return [x["prompt"] for x in self.env.log() if x["agent"] == agent and x["event"] == "start"]

    def dirty(self):
        return subprocess.run(
            ["git", "status", "--porcelain"], cwd=self.cwd, capture_output=True, text=True, check=True
        ).stdout

    def cancel_when(self, condition, work=None, last="cancelled"):
        """Run, ask for a cancel once `condition` holds, and expect it to end quickly."""

        async def go():
            task = asyncio.create_task(self.start(work or self.work()))
            end = time.monotonic() + 30
            while not condition():
                assert not task.done() and time.monotonic() < end, self.said
                await asyncio.sleep(0.05)
            self.cancel, asked = True, time.monotonic()
            with pytest.raises(Cancelled):
                await task
            return time.monotonic() - asked

        assert asyncio.run(go()) < 8
        assert set(self.guard.busy.values()) == {0}
        assert self.rows()[-1]["state"] == last and self.rows()[-1]["ended_at"]
        assert not [r for r in self.rows() if r["status"] == "running"]


@pytest.fixture
def rig(env):
    for name in ("claude", "opencode"):
        (env.home / "fake" / f"{name}.json").write_text("{}")
    return Rig(env)


def text_in_database(db):
    tables = [r["name"] for r in db.all("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return "\n".join(str(v) for t in tables for row in db.all(f"SELECT * FROM {t}") for v in row)


def test_success_is_recorded_and_readable_from_a_new_connection_REC_001(rig):
    rig.script("claude", "backend-dev", GOOD)
    out = rig.run()
    row = rig.rows()[0]
    assert rig.events(row)[:4] == ["run.created", "run.validated", "run.queued", "process.started"]
    assert rig.events(row)[-1] == "run.succeeded"
    assert row["correlation_id"] == rig.run_id and row["state"] == "succeeded"
    assert json.loads(row["usage"])["usage_source"] == "unavailable"
    assert json.loads(row["usage"])["input_tokens"] is None
    other = DB(rig.env.home / "forge.db")
    try:
        stored = ExecutionService(other, rig.settings, None, None).runs.get(out.result.run_id)
    finally:
        other.close()
    assert stored.ok and [f.path for f in stored.changed_files] == ["src/app.py"]


def test_idempotency_key_follows_the_work_not_the_attempt(rig):
    rig.script("claude", "backend-dev", {"text": "claims"}, GOOD, GOOD)
    rig.run()
    rig.run(rig.work(prompt="different work"))
    first, second, third = (r["idempotency_key"] for r in rig.rows())
    assert first == second != third


def test_missing_binary_falls_back_without_a_second_try_ADP_002(rig):
    rig.adapters["claude"] = Unstartable(rig.settings, "claude")
    rig.script("claude", "backend-dev", GOOD)
    rig.script("opencode", "backend-dev", GOOD)
    assert rig.run(rig.work(engines=("claude", "opencode"))).engine == "opencode"
    assert [(r["engine"], r["error_kind"]) for r in rig.rows()] == [
        ("claude", "missing_binary"),
        ("opencode", None),
    ]


def test_missing_binary_alone_is_a_clear_setup_error_ADP_002(rig):
    rig.adapters["claude"] = Unstartable(rig.settings, "claude")
    rig.script("claude", "backend-dev", GOOD)
    with pytest.raises(Blocked, match="Install it or set its path"):
        rig.run()
    assert len(rig.rows()) == 1 and rig.rows()[0]["state"] == "failed"


def test_expired_sign_in_does_not_loop_ADP_003(rig):
    rig.script("claude", "backend-dev", {"error": "OAuth token has expired, please run /login"})
    with pytest.raises(Blocked, match="Sign in"):
        rig.run()
    assert [r["error_kind"] for r in rig.rows()] == ["auth"]


def test_malformed_json_gets_one_repair_then_a_fallback_ADP_004(rig):
    rig.script("claude", "cto", {"text": '{"cause": "half'})
    rig.script("opencode", "cto", ANSWER)
    task = "TASK-MARKER find the cause"
    out = rig.run(rig.work("cto", ("claude", "opencode"), prompt=task, schema=Triage))
    assert out.engine == "opencode" and out.data.cause == "c"
    assert [r["engine"] for r in rig.rows()] == ["claude", "claude", "opencode"]
    first, repair, fallback = rig.prompts("cto")
    assert '{"cause": "half' in repair and "no JSON object" in repair
    assert task not in repair and task in fallback


def test_timeout_kills_the_tree_and_keeps_the_partial_diff_ADP_005_RET_002(rig):
    pids = rig.env.home / "pids"
    code = f"""
import json, os, pathlib, subprocess, sys, time
log = pathlib.Path({str(rig.env.home)!r})
app = pathlib.Path("src/app.py")
if not (log / "pids").exists():
    app.parent.mkdir(exist_ok=True)
    app.write_text("HALF")
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    (log / "pids").write_text(f"{{os.getpid()}} {{child.pid}}")
    time.sleep(60)
(log / "seen").write_text(str(app.exists()))
app.parent.mkdir(exist_ok=True)
app.write_text("GOOD\\n")
print(json.dumps({{"text": "ok"}}))
"""
    rig.adapters["claude"] = Script(rig.settings, "claude", code)
    work = rig.work()
    work.agent = work.agent.model_copy(update={"timeout_minutes": 0.05})
    rig.run(work)
    assert [r["state"] for r in rig.rows()] == ["timed_out", "succeeded"]
    assert rig.events(rig.rows()[0])[-1] == "run.timed_out"
    assert "+HALF" in rig.patches[0].read_text()
    assert (rig.env.home / "seen").read_text() == "False"  # the next try started clean
    assert not [p for p in pids.read_text().split() if psutil.pid_exists(int(p))]


def test_cancel_while_running_ADP_006(rig):
    rig.script("claude", "backend-dev", GOOD | {"sleep": 60, "spawn_child": True})
    pid = []

    def running():
        row = rig.db.one("SELECT pid FROM agent_runs")
        if row and row["pid"] and (rig.cwd / "src/app.py").exists():
            pid.append(row["pid"])
        return pid

    rig.cancel_when(running)
    assert not psutil.pid_exists(pid[0])
    events = rig.events(rig.rows()[0])
    assert events.index("run.cancel_requested") < events.index("run.cancelled") == len(events) - 1
    assert rig.dirty() == "" and rig.patches


def test_cancel_while_queued_for_a_slot_ADP_006(rig):
    rig.script("claude", "backend-dev", GOOD)
    rig.guard.busy["agent"] = 1  # another agent holds the only place

    async def go():
        task = asyncio.create_task(rig.start(rig.work()))
        await asyncio.sleep(0.3)
        rig.cancel = True
        with pytest.raises(Cancelled):
            await asyncio.wait_for(task, 5)

    asyncio.run(go())
    assert rig.guard.busy["agent"] == 1
    assert rig.rows()[0]["state"] == "cancelled" and rig.rows()[0]["pid"] is None


def test_cancel_while_waiting_for_memory_ADP_006(rig):
    rig.script("claude", "backend-dev", GOOD)
    rig.settings.min_free_mb = 1000
    rig.guard = ResourceGuard(rig.settings, MemoryGate(1000, 0.05, lambda: 10))
    rig.cancel_when(lambda: any("waiting for memory" in s for s in rig.said))
    assert rig.rows()[0]["pid"] is None


def test_cancel_during_a_backoff_sleep_ADP_006(rig):
    rig.script("claude", "backend-dev", {"error": "rate limit, try again in 90 seconds"})
    # The attempt that failed stays failed, and no attempt is recorded for the retry that never began.
    rig.cancel_when(lambda: any(s.startswith("retry") for s in rig.said), last="failed")
    assert len(rig.rows()) == 1


def test_cancelled_service_task_leaves_no_row_running(rig):
    rig.script("claude", "backend-dev", GOOD | {"sleep": 60})

    async def go():
        task = asyncio.create_task(rig.start(rig.work()))
        while not (rig.cwd / "src/app.py").exists():
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert rig.rows()[0]["state"] == "cancelled" and rig.rows()[0]["status"] == "failed"
    assert set(rig.guard.busy.values()) == {0}


def test_git_failure_after_the_run_leaves_no_row_running(rig):
    gitdir = Path((rig.cwd / ".git").read_text().split(":", 1)[1].strip())
    rig.script("claude", "backend-dev", {"write": {str(gitdir / "index.lock"): ""}, "text": "x"})
    with pytest.raises(Exception, match="index.lock"):
        rig.run()
    row = rig.rows()[0]
    assert row["status"] == "failed" and row["state"] == "failed" and "index.lock" in row["error"]
    assert set(rig.guard.busy.values()) == {0}


def test_broken_text_from_an_engine_is_still_recorded(rig):
    rig.script("claude", "backend-dev", GOOD | {"text": "half an emoji \ud83d"})
    out = rig.run()
    assert out.result.ok and rig.rows()[0]["state"] == "succeeded"
    out.result.assistant_output.encode("utf-8")


def test_secrets_never_reach_the_database_CTX_003(rig):
    leak = f'key {KEY} and password = "{PASSWORD}"'
    code = f"import sys; sys.stderr.write('401 unauthorized ' + {leak!r}); sys.exit(1)"
    rig.adapters["claude"] = Script(rig.settings, "claude", code)
    rig.script("opencode", "cto", {"data": ANSWER["data"] | {"cause": leak}, "text": leak})
    out = rig.run(rig.work("cto", ("claude", "opencode"), schema=Triage))
    # What the service hands back is stored by the workflow (task summary, plan, design, review).
    handed_back = out.result.summary + out.result.assistant_output + out.data.model_dump_json()
    rig.script("opencode", "cto", {"error": "401 unauthorized " + leak})
    with pytest.raises(Blocked) as stopped:
        rig.run(rig.work("cto", ("claude", "opencode"), schema=Triage))
    for secret in (KEY, PASSWORD):
        assert secret not in text_in_database(rig.db)
        assert secret not in handed_back + str(stopped.value) + "".join(rig.said)


def test_repository_secrets_are_masked_in_the_prompt_file_CTX_003(rig):
    (rig.cwd / "settings.py").write_text(f'password = "{PASSWORD}"\nTOKEN = "{KEY}"\n')
    (rig.cwd / ".env").write_text(f"API_KEY={KEY}\n")
    subprocess.run(["git", "add", "-f", "-A"], cwd=rig.cwd, check=True)
    pack = ContextPackager(rig.cwd, 8000, rig.work().paths).pack(
        task_summary="fix settings.py", acceptance=[], hints=["settings.py", ".env"], text="settings.py .env"
    )
    subprocess.run(["git", "reset", "-q", "--hard"], cwd=rig.cwd, check=True)
    rig.script("claude", "backend-dev", GOOD)
    out = rig.run(rig.work(prompt=render_context(pack)))
    sent = next(Path(a.path) for a in out.result.artifacts if a.path.endswith("agent.in")).read_text()
    assert "settings.py" in sent and PASSWORD not in sent and KEY not in sent


def test_claimed_success_without_a_change_is_rejected_with_feedback_VAL_001(rig):
    rig.script("claude", "backend-dev", {"text": "I did it"}, GOOD)
    rig.run()
    assert [r["error_kind"] for r in rig.rows()] == ["evidence", None]
    assert "result.validation_failed" in rig.events(rig.rows()[0])
    assert "No files were changed" in rig.prompts()[1]


def test_disallowed_path_is_rejected_and_undone_VAL_002(rig):
    rig.script(
        "claude", "backend-dev", {"write": {"forge.yaml": "x", "src/app.py": "BAD"}, "text": "x"}, GOOD
    )
    states = []
    original = rig.note
    rig.note = lambda kind, m: (states.append((kind, rig.dirty())), original(kind, m))
    rig.run()
    assert [r["error_kind"] for r in rig.rows()] == ["scope", None]
    assert dict(states)["retry"] == ""  # clean before the next try
    assert "forge.yaml" in rig.patches[0].read_text()


def test_read_only_agent_that_changes_files_is_rejected_VAL_002(rig):
    rig.script("claude", "cto", GOOD)
    with pytest.raises(Blocked):
        rig.run(rig.work("cto"))
    assert {r["error_kind"] for r in rig.rows()} == {"scope"} and rig.dirty() == ""


def test_feedback_after_a_repair_still_carries_the_task(rig):
    rig.settings.retry.max_attempts = 3
    rig.script("claude", "cto", {"text": "not json"}, ANSWER | {"write": {"x.py": "x\n"}}, ANSWER)
    rig.run(rig.work("cto", prompt="TASK-MARKER", schema=Triage))
    third = rig.prompts("cto")[2]
    assert "TASK-MARKER" in third and "outside your role" in third


def test_repair_is_not_asked_for_work_that_was_undone(rig):
    class Garbled(Fake):
        def parse(self, proc, request):
            parsed = super().parse(proc, request)
            if parsed.text == "garbled":
                from forge.adapters.base import failure
                from forge.contract import ErrorCategory

                parsed.error = failure("cut off", ErrorCategory.INVALID_OUTPUT)
            return parsed

    rig.adapters["claude"] = Garbled(rig.settings, "claude")
    rig.script("claude", "backend-dev", GOOD | {"text": "garbled"}, GOOD)
    rig.run(rig.work(prompt="TASK-MARKER"))
    assert "TASK-MARKER" in rig.prompts()[1] and "do not redo" not in rig.prompts()[1]


def test_rate_limit_falls_back_RET_001(rig):
    rig.script("claude", "backend-dev", {"error": "usage limit reached"})
    rig.script("opencode", "backend-dev", GOOD)
    assert rig.run(rig.work(engines=("claude", "opencode"))).engine == "opencode"
    assert len(rig.rows()) == 2


def test_rate_limit_alone_waits_as_told_and_is_bounded_RET_001(rig):
    rig.script("claude", "backend-dev", {"error": "rate limit, try again in 1 second"})
    began = time.monotonic()
    with pytest.raises(Blocked, match="usage limit"):
        rig.run()
    assert len(rig.rows()) == 2 and time.monotonic() - began >= 1


def test_rate_limit_with_a_long_wait_stops_at_once_RET_001(rig):
    rig.script("claude", "backend-dev", {"error": "rate limit, try again in 5 hours"})
    with pytest.raises(Blocked):
        rig.run()
    assert len(rig.rows()) == 1


def test_low_memory_queues_says_so_once_and_starts_RES_001(rig):
    rig.script("claude", "backend-dev", GOOD)
    rig.settings.min_free_mb = 1000
    readings = iter([10, 10, 10])
    rig.guard = ResourceGuard(rig.settings, MemoryGate(1000, 0.05, lambda: next(readings, 9000)))
    assert rig.run().result.ok
    assert sum("waiting for memory" in s for s in rig.said) == 1


@pytest.mark.parametrize("step", [GOOD, {"error": "boom"}], ids=["success", "failure"])
def test_a_changed_checkout_blocks_and_leaves_nothing_half_done(rig, step):
    write = step.get("write", {}) | {str(rig.env.repo / "leak.txt"): "x"}
    rig.script("claude", "backend-dev", step | {"write": write})
    with pytest.raises(Blocked, match="your checkout"):
        rig.run()
    row = rig.rows()[0]
    assert row["status"] == "failed" and row["state"] == "failed" and row["result"]
    assert "run.succeeded" not in rig.events(row)
    assert rig.dirty() == "" and set(rig.guard.busy.values()) == {0}
    assert bool(rig.patches) == bool(step.get("write"))  # the discarded work is kept


DRIVER = """
import sys
sys.path.insert(0, "tests")
import asyncio, pathlib
from test_execution import Rig
from forge.config import Settings
from forge.db import DB

class Env:
    home, repo = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
    db, settings, gate = DB(home / "forge.db"), Settings(min_free_mb=0), None
    def start(self):
        return sys.argv[3]
    def git(self, *args):
        return "HEAD"

rig = Rig.__new__(Rig)
rig.env = env = Env()
rig.db, rig.settings, rig.run_id = env.db, env.settings, sys.argv[3]
from forge.workspace import Workspace
rig.ws = Workspace(env.repo, env.home / "worktrees", rig.run_id)
rig.cwd = rig.ws.task_dir("t")
from forge.adapters.fake import Fake
from forge.registry import load_agents
from forge.scheduler import ResourceGuard
rig.agents = load_agents(env.settings)
rig.adapters = {"claude": Fake(env.settings, "claude")}
rig.guard, rig.said, rig.patches, rig.cancel = ResourceGuard(env.settings), [], [], False
rig.run()
"""


def test_a_crash_of_forge_leaves_a_row_that_can_be_recovered(rig):
    rig.script("claude", "backend-dev", GOOD | {"sleep": 60})
    args = [str(rig.env.home), str(rig.env.repo), rig.run_id]
    forge = subprocess.Popen([sys.executable, "-c", DRIVER, *args])
    row = None
    try:
        end = time.monotonic() + 40
        while not (row and row["pid"] and (rig.cwd / "src/app.py").exists()):
            assert forge.poll() is None and time.monotonic() < end
            time.sleep(0.1)
            row = rig.db.one("SELECT * FROM agent_runs")
    finally:
        forge.kill()
        forge.wait()
    try:
        row = rig.rows()[0]
        assert row["status"] == "running" and row["state"] == "running" and row["result"] is None
        assert psutil.pid_exists(row["pid"])
        rig.env.orc()._recover(rig.env.run(rig.run_id))
        assert rig.rows()[0]["status"] == "interrupted"
        assert not psutil.pid_exists(row["pid"])
    finally:
        kill_tree(row["pid"], row["pid_started"])


def test_a_secret_cut_by_the_summary_limit_is_still_masked_CTX_003(rig):
    rig.script("claude", "backend-dev", GOOD | {"text": f"{KEY} " + "a " * 990})
    out = rig.run()
    assert KEY[-12:] not in out.result.summary + text_in_database(rig.db)
