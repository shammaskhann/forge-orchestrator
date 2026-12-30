import json
import subprocess
import sys

import pytest

from forge.adapters.fake import Fake
from forge.config import Settings, load_project
from forge.db import DB, now
from forge.engine import Orchestrator, drive

CHECK = "import pathlib,sys; t=pathlib.Path('src/app.py'); sys.exit(0 if t.exists() and 'GOOD' in t.read_text() else 'app.py is not GOOD')"


def task(key, agent, depends_on=(), **more):
    return {
        "key": key, "title": key, "description": f"do {key}", "agent": agent,
        "depends_on": list(depends_on), "acceptance": [], **more,
    }  # fmt: skip


def plan(*tasks, questions=(), deps=()):
    return {"data": {
        "summary": "s", "requirements": ["r1"], "acceptance_criteria": ["c1"], "open_questions": list(questions),
        "new_dependencies": list(deps), "tasks": list(tasks),
    }}  # fmt: skip


DEFAULT_PLAN = plan(task("api", "backend-dev"), task("tests", "test-engineer"))
DESIGN = {"data": {"overview": "o", "files": ["src/app.py"], "interfaces": "i", "decisions": []}}
GOOD = {"write": {"src/app.py": "GOOD\n"}, "text": "DEV-SUMMARY"}
TESTS = {"write": {"tests/test_app.py": "def test(): pass\n"}, "text": "tests"}
REVIEW_OK = {"data": {"summary": "fine", "criteria_met": ["c1"], "criteria_not_met": [], "findings": []}}
TRIAGE = {"data": {
    "cause": "x", "environment_problem": False, "code_instructions": "write GOOD", "test_instructions": "",
}}  # fmt: skip


def finding(severity="major", area="code"):
    f = {"severity": severity, "area": area, "file": "src/app.py", "issue": "bug", "suggestion": "fix"}
    return {"data": {"summary": "s", "criteria_met": [], "criteria_not_met": [], "findings": [f]}}


class Env:
    def __init__(self, tmp, monkeypatch):
        self.home, self.repo = tmp / "h", tmp / "repo"
        monkeypatch.setenv("FORGE_HOME", str(self.home))
        (self.home / "fake").mkdir(parents=True)
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "t")
        self.git("config", "user.email", "t@localhost")
        self.write_config({"name": "c", "command": [sys.executable, "-c", CHECK]})
        (self.repo / "README.md").write_text("hi\n")
        self.commit()
        # The load of the PC that runs the tests must not decide their outcome.
        self.settings = Settings(min_free_mb=0, memory_poll_seconds=0.05, max_cpu_percent=0)
        self.said = []
        self.db = DB(self.home / "forge.db")
        self.gate = None

    def write_config(self, *checks):
        (self.repo / "forge.yaml").write_text(json.dumps({"name": "p", "checks": list(checks)}))

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "c")

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.repo, check=True, capture_output=True, text=True
        ).stdout

    def script(self, engine="claude", **agents):
        """Script an engine. Unlisted agents get answers that succeed."""
        full = {
            "cto": [DEFAULT_PLAN], "architect": [DESIGN], "backend-dev": [GOOD], "test-engineer": [TESTS],
            "code-reviewer": [REVIEW_OK],
            "technical-writer": [{"write": {"README.md": "docs\n"}, "text": "docs"}],
        }  # fmt: skip
        full |= {k.replace("_", "-"): v for k, v in agents.items()}
        (self.home / "fake" / f"{engine}.json").write_text(json.dumps(full))

    def orc(self):
        names = {"claude": True, "opencode": True, "antigravity": False}
        adapters = {n: Fake(self.settings, n, w) for n, w in names.items()}
        return Orchestrator(self.db, self.settings, adapters, self.said.append, self.gate)

    def start(self):
        cfg = load_project(self.repo)
        self.db.run(
            "INSERT OR REPLACE INTO projects (id, name, path, config, created_at) VALUES (1, ?, ?, ?, ?)",
            cfg.name, str(self.repo), cfg.model_dump_json(), now(),
        )  # fmt: skip
        return self.orc().create_run(self.db.one("SELECT * FROM projects"), "build it")

    def drive(self, run_id):
        return drive(self.orc(), run_id)

    def approve(self, run_id, *args, **kw):
        orc = self.orc()
        return drive(orc, run_id) if orc.approve(run_id, *args, **kw) else self.run(run_id)["status"]

    def to_delivery(self):
        """Start a run, approve its plan and return (run_id, status)."""
        run_id = self.start()
        assert self.drive(run_id) == "waiting", self.said
        return run_id, self.approve(run_id)

    def run(self, run_id):
        return self.db.one("SELECT * FROM workflow_runs WHERE id = ?", run_id)

    def tries(self, agent):
        return self.db.all("SELECT * FROM agent_runs WHERE agent = ? ORDER BY id", agent)

    def log(self):
        return [json.loads(x) for x in (self.home / "fake/log.jsonl").read_text().splitlines()]

    def branch_file(self, run_id, path):
        return self.git("show", f"forge/{run_id}:{path}")


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch)
    e.script()
    yield e
    e.db.close()
