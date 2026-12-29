"""Measure the orchestrator, not the models: fixed workflows on the scripted engine, with known outcomes.

Each scenario is a child process with its own FORGE_HOME and git repository, so no quota is used and the
user's data is never read or written. KPIs come from the scenario's database. See docs/BENCHMARK.md.
"""

import argparse
import json
import os
import shutil
import stat
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

import psutil

from .adapters.fake import Fake
from .config import Settings, home, load_project
from .context import estimate_tokens
from .db import DB, now
from .engine import Orchestrator, drive
from .process import kill_tree

PARALLEL_RUNS = 3
TIMEOUT = 180  # seconds for one scenario
CHECK = (
    "import pathlib,sys; t=pathlib.Path('src/app.py'); "
    "sys.exit(0 if t.exists() and 'GOOD' in t.read_text() else 'app.py is not GOOD')"
)
# Scripted, not measured: it only shows that the sums are right.
USAGE = {"input_tokens": 1000, "output_tokens": 100}


# ---- the scripted answers


def _task(key: str, agent: str, needs=(), **more) -> dict:
    return {
        "key": key, "title": key, "description": f"do {key}", "agent": agent,
        "depends_on": list(needs), "acceptance": [], **more,
    }  # fmt: skip


def _plan(*tasks: dict) -> dict:
    return {"data": {
        "summary": "s", "requirements": ["r1"], "acceptance_criteria": ["c1"], "open_questions": [],
        "new_dependencies": [], "tasks": list(tasks),
    }}  # fmt: skip


def _write(path: str, text: str, **more) -> dict:
    return {"write": {path: text}, "text": f"wrote {path}", **more}


API, TESTER = _task("api", "backend-dev"), _task("tests", "test-engineer", ["api"])
DOCS = _task("docs", "technical-writer", ["api"])
GOOD = _write("src/app.py", "GOOD\n")
TESTS = _write("tests/test_app.py", "def test(): pass\n")
REVIEW_OK = {"data": {"summary": "fine", "criteria_met": ["c1"], "criteria_not_met": [], "findings": []}}
FINDING = {"data": {
    "summary": "s", "criteria_met": ["c1"], "criteria_not_met": [],
    "findings": [{"severity": "major", "area": "code", "file": "src/app.py", "issue": "bug", "suggestion": "x"}],
}}  # fmt: skip
TRIAGE = {"data": {
    "cause": "x", "environment_problem": False, "code_instructions": "write GOOD", "test_instructions": "",
}}  # fmt: skip
ANSWERS = {
    "cto": [_plan(API, TESTER)],
    "architect": [{"data": {"overview": "o", "files": ["src/app.py"], "interfaces": "i", "decisions": []}}],
    "backend-dev": [GOOD],
    "frontend-dev": [_write("src/b.py", "B\n")],
    "database-engineer": [_write("src/purge.py", "P\n")],
    "test-engineer": [TESTS],
    "technical-writer": [_write("README.md", "docs\n")],
    "code-reviewer": [REVIEW_OK],
}


# ---- one scenario


class Unexpected(Exception):
    """A scenario did not get where it should, so the rest of it means nothing."""


class Env:
    """A throwaway FORGE_HOME and repository, and what a user can do with them."""

    def __init__(self, folder: Path, settings: Settings, usage: bool):
        self.home, self.repo, self.usage = folder / "h", folder / "repo", usage
        os.environ["FORGE_HOME"] = str(self.home)  # this process runs one scenario and then ends
        (self.home / "fake").mkdir(parents=True)
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        for key, value in {
            "user.name": "bench", "user.email": "bench@localhost", "core.autocrlf": "false",
            "commit.gpgsign": "false",
        }.items():  # fmt: skip
            self.git("config", key, value)
        checks = [{"name": "app", "command": [sys.executable, "-c", CHECK]}]
        (self.repo / "forge.yaml").write_text(json.dumps({"name": "bench", "checks": checks}))
        (self.repo / "README.md").write_text("hi\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "start")
        self.settings, self.problems = settings, []
        (self.home / "settings.json").write_text(settings.model_dump_json())
        self.db = DB(self.home / "forge.db")
        self.run_id = ""

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.repo, check=True, capture_output=True, text=True
        ).stdout

    def script(self, engine: str = "claude", **agents: list) -> None:
        """What an engine answers. Agents not named get an answer that succeeds."""
        answers = ANSWERS | {name.replace("_", "-"): steps for name, steps in agents.items()}
        if self.usage:
            answers = {a: [{"usage": USAGE} | s for s in steps] for a, steps in answers.items()}
        (self.home / "fake" / f"{engine}.json").write_text(json.dumps(answers))

    def orc(self) -> Orchestrator:
        return _orchestrator(self.db, self.settings)

    def status(self) -> str:
        return self.db.one("SELECT status FROM workflow_runs WHERE id = ?", self.run_id)["status"]

    def expect(self, status: str) -> None:
        if (got := self.status()) != status:
            reason = self.db.one("SELECT reason FROM workflow_runs WHERE id = ?", self.run_id)["reason"]
            raise Unexpected(f"expected {status}, got {got}: {reason}")

    def check(self, ok: bool, problem: str) -> None:
        if not ok:
            self.problems.append(problem)

    def plan(self) -> None:
        """Create the run and drive it until the plan waits for approval."""
        cfg = load_project(self.repo)
        self.db.run(
            "INSERT INTO projects (id, name, path, config, created_at) VALUES (1, ?, ?, ?, ?)",
            cfg.name, str(self.repo), cfg.model_dump_json(), now(),
        )  # fmt: skip
        self.run_id = self.orc().create_run(self.db.one("SELECT * FROM projects"), "build it")
        drive(self.orc(), self.run_id)
        self.expect("waiting")

    def approve(self) -> None:
        orc = self.orc()
        if orc.approve(self.run_id):
            drive(orc, self.run_id)

    def deliver(self) -> None:
        """Approve the plan, then the finished work."""
        self.approve()
        self.expect("waiting")
        self.approve()

    def resume(self) -> None:
        self.orc().prepare_resume(self.run_id)
        drive(self.orc(), self.run_id)

    def background(self) -> subprocess.Popen:
        """Drive the run in another process, as `forge` would."""
        return _child(["--drive", self.run_id], stdout=subprocess.PIPE)

    def working(self, agent: str, proc: subprocess.Popen) -> psutil.Process:
        """Wait until the agent has started its work, and return its process."""
        log, end = self.home / "fake" / "log.jsonl", time.time() + 60
        while time.time() < end and proc.poll() is None:
            row = self.db.one("SELECT pid FROM agent_runs WHERE agent = ? AND status = 'running'", agent)
            if row and row["pid"] and any(x["agent"] == agent for x in _log(log)):
                return psutil.Process(row["pid"])  # remembers its start time, as pids get reused
            time.sleep(0.1)
        kill_tree(proc.pid, psutil.Process(proc.pid).create_time() if proc.poll() is None else 0)
        raise Unexpected(f"{agent} never started")

    def attempts(self, agent: str) -> list[tuple[str, str]]:
        rows = self.db.all("SELECT engine, status FROM agent_runs WHERE agent = ? ORDER BY id", agent)
        return [(r["engine"], r["status"]) for r in rows]

    def spans(self, *agents: str) -> list[list[float]]:
        log = _log(self.home / "fake" / "log.jsonl")
        return [
            [next(x["at"] for x in log if x["agent"] == a and x["event"] == e) for e in ("start", "end")]
            for a in agents
        ]

    def files(self, expected: dict[str, str | None]) -> None:
        """Compare the run's branch. None means the file must not be there."""
        branch = f"forge/{self.run_id}"
        there = self.git("ls-tree", "-r", "--name-only", branch).split()
        for path, text in expected.items():
            if text is None:
                self.check(path not in there, f"{path} must not be on the branch")
            elif path not in there:
                self.check(False, f"{path} is missing from the branch")
            else:
                got = self.git("show", f"{branch}:{path}").replace("\r", "")
                self.check(got == text, f"{path} holds {got!r}, not {text!r}")


def _log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.endswith("}")]


def _orchestrator(db: DB, settings: Settings) -> Orchestrator:
    writes = {"claude": True, "opencode": True, "antigravity": False}
    fakes = {name: Fake(settings, name, can_write) for name, can_write in writes.items()}
    return Orchestrator(db, settings, fakes, say=lambda message: None)


def _child(args: list[str], env: dict | None = None, **kwargs) -> subprocess.Popen:
    env = dict(env or os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(Path(__file__).parents[1]), env.get("PYTHONPATH")]))
    command = [sys.executable, "-m", "forge.bench_workflow", *args]
    return subprocess.Popen(command, env=env, text=True, encoding="utf-8", **kwargs)


# ---- the scenarios


@dataclass(frozen=True)
class Scenario:
    title: str
    status: str  # the run must end in this state
    files: dict[str, str | None]  # on the run's branch
    steps: Callable[[Env], None]
    usage: bool = True  # whether the scripted engine reports tokens
    settings: dict = field(default_factory=dict)


DONE = {"src/app.py": "GOOD\n", "tests/test_app.py": "def test(): pass\n"}


def _success(env: Env) -> None:
    env.script(cto=[_plan(API, TESTER, DOCS)])
    env.plan()
    env.deliver()


def _parallel(env: Env) -> None:
    env.script(
        cto=[
            _plan(
                _task("a", "backend-dev", files=["src/app.py"]),
                _task("b", "frontend-dev", files=["src/b.py"]),
                _task("tests", "test-engineer", ["a", "b"]),
            )
        ],
        backend_dev=[GOOD | {"sleep": 2}],
        frontend_dev=[_write("src/b.py", "B\n", sleep=2)],
    )
    env.plan()
    env.deliver()
    (s1, e1), (s2, e2) = env.spans("backend-dev", "frontend-dev")
    env.check(max(s1, s2) < min(e1, e2), "the two code tasks did not overlap in time")


def _failing_check(env: Env) -> None:
    env.script(cto=[_plan(API, TESTER), TRIAGE], backend_dev=[_write("src/app.py", "BAD\n"), GOOD])
    env.plan()
    env.deliver()
    run = env.db.one("SELECT fix_round FROM workflow_runs")
    env.check(run["fix_round"] == 1, f"{run['fix_round']} fix rounds, not 1")


def _finding(env: Env) -> None:
    env.script(backend_dev=[GOOD, _write("src/app.py", "GOOD fixed\n")], code_reviewer=[FINDING, REVIEW_OK])
    env.plan()
    env.deliver()
    run = env.db.one("SELECT fix_round FROM workflow_runs")
    env.check(run["fix_round"] == 1, f"{run['fix_round']} fix rounds, not 1")


def _rate_limit(env: Env) -> None:
    env.script("opencode")
    env.script("antigravity")  # the reviewer's only other engine; it cannot write
    env.script(backend_dev=[{"error": "usage limit reached"}])
    env.plan()
    env.deliver()
    got = env.attempts("backend-dev")
    env.check(got == [("claude", "failed"), ("opencode", "succeeded")], f"backend-dev attempts were {got}")


def _malformed(env: Env) -> None:
    env.script(code_reviewer=[{"raw": "not json"}, REVIEW_OK])
    env.plan()
    env.deliver()
    got = env.attempts("code-reviewer")
    env.check(got == [("claude", "failed"), ("claude", "succeeded")], f"review attempts were {got}")


def _killed(env: Env) -> None:
    env.script(test_engineer=[TESTS | {"sleep": 30}, TESTS])
    env.plan()
    env.orc().approve(env.run_id)
    forge = env.background()
    agent = env.working("test-engineer", forge)
    # FORGE only: its agent is left behind, as in a real crash. A venv launcher and its Python end separately.
    tree = [psutil.Process(forge.pid), *psutil.Process(forge.pid).children()]
    killed = [p for p in tree if "fake_cli.py" not in " ".join(p.cmdline())]
    for p in killed:
        p.kill()
    env.check(not psutil.wait_procs(killed, timeout=10)[1], "FORGE did not die")
    forge.communicate(timeout=20)
    env.resume()
    env.expect("waiting")
    env.check(not agent.is_running(), "the agent left behind still runs")
    env.check(len(env.attempts("backend-dev")) == 1, "finished work was done again")
    got = [status for _, status in env.attempts("test-engineer")]
    env.check(got == ["interrupted", "succeeded"], f"test-engineer attempts were {got}")
    env.approve()


def _optional(env: Env) -> None:
    env.script(cto=[_plan(API, TESTER, DOCS | {"optional": True})], technical_writer=[{"error": "boom"}])
    env.plan()
    env.deliver()
    task = env.db.one("SELECT status FROM tasks WHERE key = 'docs'")
    env.check(task["status"] == "failed", f"the optional task is {task['status']}, not failed")


def _refused(env: Env) -> None:
    purge = _task("purge", "database-engineer", ["api"], risk="high", optional=True, files=["src/purge.py"])
    env.script(cto=[_plan(API, TESTER, purge)])
    env.plan()
    env.approve()
    env.expect("waiting")
    orc = env.orc()
    if orc.reject(env.run_id, "not wanted", task="purge"):
        drive(orc, env.run_id)
    env.expect("waiting")
    env.approve()
    env.check(not env.attempts("database-engineer"), "the refused task ran")


def _paused(env: Env) -> None:
    env.script(backend_dev=[GOOD | {"sleep": 3}])
    env.plan()
    env.orc().approve(env.run_id)
    forge = env.background()
    env.working("backend-dev", forge)
    env.orc().pause(env.run_id)
    forge.communicate(timeout=60)
    env.expect("paused")
    env.check(not env.attempts("test-engineer"), "a task started after the pause")
    time.sleep(2)  # long enough to show in whole-second timestamps that paused time is left out
    env.resume()
    env.expect("waiting")
    env.approve()
    for agent in ("backend-dev", "test-engineer"):
        env.check(len(env.attempts(agent)) == 1, f"{agent} did not work exactly once")


def _cancelled(env: Env) -> None:
    env.script(test_engineer=[TESTS | {"sleep": 30}])
    env.plan()
    env.orc().approve(env.run_id)
    forge = env.background()
    agent = env.working("test-engineer", forge)
    env.orc().cancel(env.run_id)
    forge.communicate(timeout=60)
    env.check(not agent.is_running(), "the cancelled agent still runs")


SCENARIOS = {
    "success": Scenario(
        "three specialists succeed", "delivered", DONE | {"README.md": "docs\n"}, _success
    ),
    "parallel": Scenario(
        "two code tasks in parallel", "delivered", DONE | {"src/b.py": "B\n"}, _parallel,
        usage=False, settings={"max_coding_agents": 2},
    ),
    "failing-check": Scenario("failing check, one fix round", "delivered", DONE, _failing_check),
    "review-finding": Scenario(
        "serious review finding fixed", "delivered", DONE | {"src/app.py": "GOOD fixed\n"}, _finding
    ),
    "rate-limit": Scenario("rate limit, other engine", "delivered", DONE, _rate_limit),
    "malformed": Scenario("malformed answer repaired", "delivered", DONE, _malformed),
    "killed": Scenario("FORGE killed mid-task, resumed", "delivered", DONE, _killed),
    "optional-fails": Scenario(
        "optional task fails", "delivered", DONE | {"README.md": "hi\n"}, _optional
    ),
    "refused": Scenario("refused task never runs", "delivered", DONE | {"src/purge.py": None}, _refused),
    "pause": Scenario("pause and resume", "delivered", DONE, _paused),
    "cancel": Scenario(
        "cancel mid-task", "cancelled", {"src/app.py": "GOOD\n", "tests/test_app.py": None}, _cancelled
    ),
}  # fmt: skip


# ---- what the database says


def measure(db: DB) -> dict:
    """Counts from one database that can be added to those of others. See `kpis` for the rates."""
    c = Counter()
    failures, seconds = Counter(), []
    for run in db.all("SELECT * FROM workflow_runs ORDER BY id"):
        rid = run["id"]
        tasks = db.all("SELECT * FROM tasks WHERE run_id = ?", rid)
        attempts = db.all("SELECT * FROM agent_runs WHERE run_id = ? ORDER BY id", rid)
        mine: dict[int, list] = {}
        for a in attempts:
            if a["task_id"] is not None:
                mine.setdefault(a["task_id"], []).append(a)
        accepted = 0
        for t in tasks:
            tries = mine.get(t["id"], [])
            if t["kind"] in ("build", "fix"):
                c["work_tasks"] += 1
                accepted += t["status"] == "succeeded"
                c["attempted_work"] += bool(tries)
                c["first_pass"] += len(tries) == 1 and t["status"] == "succeeded"
            if not tries:
                continue
            c["attempted_tasks"] += 1
            c["retried_tasks"] += len(tries) > 1
            c["retries"] += len(tries) - 1
            for before in tries[:-1]:
                cause = "interrupted" if before["status"] == "interrupted" else before["error_kind"]
                failures[cause or "unknown"] += 1
            if any(a["status"] == "interrupted" for a in tries):
                c["interrupted"] += 1
                good = sum(a["status"] == "succeeded" for a in tries)
                c["recovered"] += good == 1 and t["status"] == "succeeded"
        c["accepted"] += accepted
        used = [_tokens(a["usage"]) for a in attempts]
        unknown = sum(u is None for u in used)
        c["attempts"] += len(used)
        c["unknown_attempts"] += unknown
        c["known_tokens"] += sum(u for u in used if u is not None)
        if used and not unknown:  # a total with a gap in it would be a made-up number
            c["complete_tokens"] += sum(used)
            c["complete_accepted"] += accepted
        c["runs"] += 1
        c["intervened"] += _intervened(db, rid)
        seconds.append(_active_seconds(db, rid))
    return dict(c) | {"failures": dict(failures), "seconds": seconds}


def _tokens(usage: str | None) -> int | None:
    """Input plus output tokens of one attempt, or None unless the engine reported both."""
    u = json.loads(usage or "{}")
    if u.get("usage_source") == "estimated":
        return None
    parts = [u.get("input_tokens"), u.get("output_tokens")]
    return None if None in parts else sum(parts)


def _events(db: DB, run_id: str) -> list[tuple[str, datetime, dict, str]]:
    rows = db.all("SELECT * FROM events WHERE run_id = ? AND type IS NOT NULL ORDER BY id", run_id)
    return [(r["type"], datetime.fromisoformat(r["at"]), json.loads(r["payload"]), r["actor"]) for r in rows]


def _active_seconds(db: DB, run_id: str) -> float:
    """Time the run was running: not waiting for the user, not paused. Timestamps are whole seconds."""
    total, since = 0.0, None
    for type, at, payload, _ in _events(db, run_id):
        if not type.startswith("workflow_") or "before" not in payload:
            continue
        if payload.get("after") == "running":
            since = since or at
        elif since:
            total, since = total + (at - since).total_seconds(), None
    return total


def _intervened(db: DB, run_id: str) -> bool:
    """Whether the user had to do more than approve the plan and the delivery."""
    other = db.one(
        "SELECT 1 FROM approvals WHERE run_id = ? AND (kind NOT IN ('plan', 'delivery') OR status = 'rejected')",
        run_id,
    )
    if other:
        return True
    stops = (
        "pause_requested",
        "workflow_paused",
        "workflow_cancelled",
        "workflow_blocked",
        "workflow_failed",
    )
    return any(
        type in stops
        or (type == "workflow_resumed" and actor == "user")
        and (payload.get("before") != "waiting")
        for type, _, payload, actor in _events(db, run_id)
    )


def kpis(results: list["Result"]) -> dict:
    """The rates over all scenarios. None means there was nothing to divide by."""
    c, failures, seconds = Counter(), Counter(), []
    for r in results:
        counts = dict(r.counts)
        failures.update(counts.pop("failures", {}))
        seconds += counts.pop("seconds", [])
        c.update(counts)

    def rate(part: int, whole: int) -> float | None:
        return part / whole if whole else None

    return {
        "workflow_completion_rate": rate(sum(r.status == r.expected for r in results), len(results)),
        "task_first_pass_success": rate(c["first_pass"], c["attempted_work"]),
        "final_acceptance_rate": rate(c["accepted"], c["work_tasks"]),
        "retry_rate": rate(c["retried_tasks"], c["attempted_tasks"]),
        "retries_per_task": rate(c["retries"], c["attempted_tasks"]),
        "retries_by_failure": dict(sorted(failures.items())),
        "known_tokens": c["known_tokens"],
        "attempts": c["attempts"],
        "unknown_usage_attempts": c["unknown_attempts"],
        "tokens_per_accepted_task": rate(c["complete_tokens"], c["complete_accepted"]),
        "critical_path_median_s": statistics.median(seconds) if seconds else None,
        "critical_path_max_s": max(seconds, default=None),
        "recovery_correctness": rate(c["recovered"], c["interrupted"]),
        "interrupted_tasks": c["interrupted"],
        "human_intervention_rate": rate(c["intervened"], c["runs"]),
    }


def handoff_tokens(db: DB) -> list[dict]:
    """For each attempt, the prompt FORGE sent against the same prompt with all earlier ones and answers.

    Tokens are estimates. The history is the simplest alternative to a handoff: send everything.
    """
    rows, history = [], 0
    for a in db.all("SELECT * FROM agent_runs ORDER BY id"):
        prompt = (Path(a["log_dir"]) / "agent.in").read_text("utf-8")
        result = json.loads(a["result"] or "{}")
        data = result.get("structured_output")
        answer = json.dumps(data) if data is not None else result.get("assistant_output", "")
        sent, out = estimate_tokens(prompt), estimate_tokens(answer)
        task = db.one("SELECT key FROM tasks WHERE id = ?", a["task_id"])
        rows.append({
            "task": task["key"] if task else a["stage"], "agent": a["agent"], "sent": sent,
            "full": sent + history, "answer": out,
        })  # fmt: skip
        history += sent + out
    return rows


# ---- running


@dataclass
class Result:
    name: str
    title: str
    expected: str
    status: str  # empty if the scenario never made a run
    problems: list[str]
    counts: dict = field(default_factory=dict)
    handoffs: list[dict] = field(default_factory=list)  # of the three-specialist scenario only
    seconds: float = 0.0  # wall clock of the whole scenario

    @property
    def ok(self) -> bool:
        return self.status == self.expected and not self.problems


@dataclass
class Report:
    scenarios: list[Result]
    seconds: float

    @property
    def kpis(self) -> dict:
        return kpis(self.scenarios)

    @property
    def ok(self) -> bool:
        return all(r.ok for r in self.scenarios)


def _run_here(name: str, folder: Path) -> Result:
    """Run one scenario in this process. Called in the child only, because it sets FORGE_HOME."""
    scenario, start = SCENARIOS[name], time.time()
    base = Settings.model_validate_json((folder / "base.json").read_text("utf-8"))
    # Waiting for memory or a calm processor would measure the PC, not FORGE.
    fixed = {
        "min_free_mb": 0, "min_free_disk_mb": 0, "max_cpu_percent": 0, "max_processes": 0,
        "memory_poll_seconds": 0.05, "max_coding_agents": 1, "max_parallel_tasks": None, "engines": {},
    } | scenario.settings  # fmt: skip
    env = Env(folder, base.model_copy(update=fixed), scenario.usage)
    result = Result(name, scenario.title, scenario.status, "", env.problems)
    try:
        scenario.steps(env)
    except Exception as e:  # a scenario that breaks is a finding, and the others still run
        env.problems.append(f"{type(e).__name__}: {e}")
    try:
        if env.run_id:
            result.status = env.status()
            env.check(result.status == scenario.status, f"ended {result.status}, not {scenario.status}")
            env.files(scenario.files)
            result.counts = measure(env.db)
            if name == "success":
                result.handoffs = handoff_tokens(env.db)
    except Exception as e:
        env.problems.append(f"{type(e).__name__}: {e}")
    env.db.close()
    result.seconds = time.time() - start
    return result


def _run_child(name: str, root: Path, settings: Settings) -> Result:
    folder = root / name
    folder.mkdir()
    (folder / "base.json").write_text(settings.model_dump_json(), "utf-8")
    out, env = folder / "result.json", os.environ | {"FORGE_HOME": str(folder / "h")}
    with (folder / "child.log").open("w", encoding="utf-8") as log:
        child = _child(["--scenario", name, "--folder", str(folder)], env, stdout=log, stderr=log)
        started = psutil.Process(child.pid).create_time()
        try:
            child.wait(TIMEOUT)
        except subprocess.TimeoutExpired:
            kill_tree(child.pid, started)
            child.wait()
    if out.exists():
        return Result(**json.loads(out.read_text("utf-8")))
    said = (folder / "child.log").read_text("utf-8", "replace")[-1500:]
    problem = f"the scenario process ended without a result (exit {child.returncode}): {said}"
    return Result(name, SCENARIOS[name].title, SCENARIOS[name].status, "", [problem])


def _discard(path: Path) -> None:
    def writable(function, name, _error):  # git marks its objects read-only on Windows
        Path(name).chmod(stat.S_IWRITE)
        function(name)

    for _ in range(20):
        try:
            if path.exists():
                shutil.rmtree(path, onexc=writable)
            return
        except OSError:
            time.sleep(0.25)  # a process that just ended may still hold a file


def run(
    settings: Settings | None = None,
    only: list[str] | None = None,
    say: Callable[[str], None] = print,
    folder: Path | None = None,
) -> Report:
    """Run the scenarios, several at once, each in its own process and throwaway folder."""
    names = list(only or SCENARIOS)
    if unknown := sorted(set(names) - set(SCENARIOS)):
        raise ValueError(f"no scenario called {', '.join(unknown)}; there are: {', '.join(SCENARIOS)}")
    parent = Path(folder) if folder else home()
    parent.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="wf-", dir=parent)).resolve()
    start = time.time()

    def one(name: str) -> Result:
        result = _run_child(name, root, settings or Settings())
        say(f"{name}: {'ok' if result.ok else 'UNEXPECTED'} ({result.seconds:.0f} s)")
        return result

    try:
        with ThreadPoolExecutor(PARALLEL_RUNS) as pool:
            results = list(pool.map(one, names))
    finally:
        _discard(root)
    return Report(results, time.time() - start)


# ---- the report


def _table(head: list[str], rows: list[list]) -> list[str]:
    lines = [head, ["---"] * len(head), *rows]
    return ["| " + " | ".join(map(str, row)) + " |" for row in lines]


def _percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0%}"


def _number(value: float | None, unit: str = "") -> str:
    return "unknown" if value is None else f"{value:,.0f}{unit}"


def markdown(report: Report) -> str:
    k = report.kpis
    causes = ", ".join(f"{cause} {n}" for cause, n in k["retries_by_failure"].items()) or "none"
    rows = [
        ["Workflow completion rate (ended in the expected state)", _percent(k["workflow_completion_rate"])],
        ["Task first-pass success (build and fix tasks)", _percent(k["task_first_pass_success"])],
        ["Final acceptance rate (of all build and fix tasks)", _percent(k["final_acceptance_rate"])],
        ["Retry rate (tasks with more than one attempt)", _percent(k["retry_rate"])],
        ["Retries by failure category", causes],
        ["Reported tokens, input and output (scripted)", _number(k["known_tokens"])],
        ["Attempts with unknown usage", f"{k['unknown_usage_attempts']} of {k['attempts']}"],
        ["Tokens per accepted task (scripted, runs with no unknown)", _number(k["tokens_per_accepted_task"])],
        ["Critical-path duration, median and longest",
         f"{_number(k['critical_path_median_s'], ' s')}, {_number(k['critical_path_max_s'], ' s')}"],
        ["Recovery correctness (interrupted tasks accepted exactly once)",
         f"{_percent(k['recovery_correctness'])} of {k['interrupted_tasks']}"],
        ["Human intervention rate (runs)", _percent(k["human_intervention_rate"])],
    ]  # fmt: skip
    lines = _table(["KPI", "Result"], rows) + [""]
    lines += _table(
        ["Scenario", "Expected", "Ended", "As expected", "Seconds"],
        [
            [r.title, r.expected, r.status or "no run", "yes" if r.ok else "NO", f"{r.seconds:.0f}"]
            for r in report.scenarios
        ],
    )
    if problems := [f"- {r.name}: {p}" for r in report.scenarios for p in r.problems]:
        lines += ["", *problems]
    for r in report.scenarios:
        if r.handoffs:
            lines += ["", *_handoff_lines(r)]
    lines += ["", f"{len(report.scenarios)} scenarios in {report.seconds:.0f} s."]
    return "\n".join(lines) + "\n"


def _handoff_lines(result: Result) -> list[str]:
    def saved(sent: int, full: int) -> str:
        return f"{1 - sent / full:.0%}" if full else "n/a"

    rows = [
        [h["task"], h["agent"], h["sent"], h["full"], saved(h["sent"], h["full"])] for h in result.handoffs
    ]
    sent, full, answers = (sum(h[key] for h in result.handoffs) for key in ("sent", "full", "answer"))
    rows.append(["all", "", sent, full, saved(sent, full)])
    lines = ["Prompt tokens (estimated) of the three-specialist run, against sending the full history:", ""]
    lines += _table(["Task", "Agent", "Sent", "Full history", "Saved"], rows)
    if accepted := result.counts.get("accepted"):
        lines += [
            "",
            f"Estimated tokens per accepted task, prompts and answers: {(sent + answers) / accepted:,.0f} "
            f"sent, {(full + answers) / accepted:,.0f} with full history ({accepted} accepted tasks).",
        ]
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark FORGE's workflow engine on a scripted engine.")
    parser.add_argument("--only", help=f"comma-separated, from: {', '.join(SCENARIOS)}")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    # The two below are how this module starts its own child processes.
    parser.add_argument("--scenario", help=argparse.SUPPRESS)
    parser.add_argument("--drive", help=argparse.SUPPRESS)
    parser.add_argument("--folder", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.scenario:
        result = _run_here(args.scenario, args.folder)
        (args.folder / "result.json").write_text(json.dumps(asdict(result)), "utf-8")
        return 0
    if args.drive:  # inside a scenario, whose FORGE_HOME this process inherited
        settings = Settings.model_validate_json((home() / "settings.json").read_text("utf-8"))
        print(drive(_orchestrator(DB(home() / "forge.db"), settings), args.drive))
        return 0
    report = run(only=args.only.split(",") if args.only else None)
    text = markdown(report)
    print(text)
    if args.out:
        args.out.write_text(text, "utf-8")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
