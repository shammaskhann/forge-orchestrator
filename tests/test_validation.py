import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest

from forge import validate
from forge.checks import CheckResult
from forge.config import Paths
from forge.contract import (
    ChangedFile,
    ErrorCategory,
    EventType,
    ExecutionError,
    ExecutionEvent,
    ExecutionRequest,
    ExecutionResult,
    GateResult,
    RequestMetadata,
    ResultStatus,
    Timing,
    Usage,
    utcnow,
)
from forge.db import DB, now
from forge.models import Review
from forge.telemetry import RunRepository
from forge.workspace import Workspace

SECRET = "sk-ant-api03-Zq8vN2mR7tLwX4cK9pJ5hBfD3sGyA6eU1oIqWnTzVxMkPjHrCd"
MIGRATIONS = Path(__file__).parents[1] / "src/forge/migrations"


@pytest.fixture(autouse=True)
def forge_home(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_HOME", str(tmp_path / "h"))
    return tmp_path / "h"


def add_workflow(db, run_id="r1", status="running"):
    db.run(
        "INSERT OR IGNORE INTO projects (id, name, path, config, created_at) VALUES (1, 'p', 'p', '{}', ?)",
        now(),
    )
    db.insert(
        "workflow_runs", id=run_id, project_id=1, request="q", stage="build", status=status,
        base_sha="x", config="{}", created_at=now(), updated_at=now(),
    )  # fmt: skip


@pytest.fixture
def db(forge_home):
    d = DB(forge_home / "forge.db")
    add_workflow(d)
    yield d
    d.close()


@pytest.fixture
def repo(db):
    return RunRepository(db)


def start(repo, tmp, key="k1", engine="claude", tokens=None, prompt="do it"):
    request = ExecutionRequest(
        task_id="t", project_id="1", agent_id="backend-dev", engine=engine, working_directory=tmp,
        prompt=prompt, metadata=RequestMetadata(idempotency_key=key),
    )  # fmt: skip
    repo.create(
        request, stage="build", task_row_id=None, model=None, log_dir="", context_tokens=tokens,
        workflow_run_id="r1",
    )  # fmt: skip
    return request.run_id


def result(run_id, status=ResultStatus.SUCCEEDED, **kw):
    t = utcnow()
    return ExecutionResult(
        run_id=run_id, status=status, timing=Timing(queued_at=t, started_at=t, finished_at=t, duration_ms=2000),
        **kw,
    )  # fmt: skip


def event(run_id, kind, **data):
    return ExecutionEvent(run_id=run_id, task_id="t", engine="claude", type=kind, data=data)


def state(db, run_id):
    return db.one("SELECT state FROM agent_runs WHERE uuid = ?", str(run_id))["state"]


def gates_for(res, root, **kw):
    options = {
        "schema": None, "writes": "code", "paths": Paths(), "allow_manifests": False, "root": root,
        "requires_changes": True,
    }  # fmt: skip
    return validate.run_gates(res, **(options | kw))


def test_VAL_001_claimed_success_without_artifact_fails(tmp_path):
    claim = result(uuid4(), summary="Done, I created src/app.py")
    last = gates_for(claim, tmp_path)[-1]
    assert (last.gate, last.passed, last.category) == ("G4", False, ErrorCategory.EVIDENCE)
    ghost = result(uuid4(), changed_files=[ChangedFile(path="src/app.py", change="added")])
    assert "missing" in gates_for(ghost, tmp_path)[-1].detail


def test_VAL_002_disallowed_path_is_rejected_and_flagged(tmp_path, repo, db):
    run_id = start(repo, tmp_path)
    changed = [ChangedFile(path=".github/ci.yml", change="added")]
    res = result(run_id, changed_files=changed)
    gates = gates_for(res, tmp_path)
    assert [g.gate for g in gates] == ["G1", "G2", "G3"]  # stops at the first failure
    assert ".github/ci.yml (protected)" in gates[-1].detail
    repo.finish(res, gates, "retry with feedback")
    row = db.one("SELECT * FROM agent_runs WHERE uuid = ?", str(run_id))
    assert (row["status"], row["error_kind"], row["state"]) == ("failed", "scope", "failed")
    assert not repo.get(run_id).ok
    assert not validate.check_scope(changed, None, Paths(), False).passed


def test_REC_001_new_connection_reads_the_persisted_result(tmp_path, repo, forge_home):
    run_id = start(repo, tmp_path)
    repo.record(event(run_id, EventType.PROCESS_STARTED, pid=12, started=3.5, log_dir="logs"))
    repo.finish(result(run_id, summary="ok", usage=Usage(input_tokens=5)), [], "done")
    again = DB(forge_home / "forge.db")
    try:
        other = RunRepository(again)
        assert other.get(run_id).summary == "ok"
        assert other.get(str(run_id)).usage.input_tokens == 5
        assert other.get(uuid4()) is None
        row = again.one("SELECT * FROM agent_runs")
        assert (row["pid"], row["pid_started"], row["log_dir"], row["changed_files"]) == (
            12,
            3.5,
            "logs",
            None,
        )
        assert [e.type for e in other.events(run_id)] == [EventType.PROCESS_STARTED]
    finally:
        again.close()


def test_migration_keeps_a_populated_v2_database(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    for name in sorted(MIGRATIONS.glob("00[12]_*.sql")):
        old.executescript(name.read_text("utf-8"))
    old.execute("INSERT INTO projects VALUES (1, 'p', 'p', '{}', 'now')")
    old.execute(
        "INSERT INTO workflow_runs (id, project_id, request, stage, status, base_sha, config, created_at,"
        " updated_at) VALUES ('old', 1, 'q', 'build', 'blocked', 'x', '{}', 'a', 'a')"
    )
    kinds = ["missing", "quota", "malformed", "rejected", "error", "auth", None]
    for kind in kinds:
        old.execute(
            "INSERT INTO agent_runs (run_id, stage, agent, engine, status, error_kind, usage, log_dir,"
            " started_at) VALUES ('old', 'build', 'a', 'claude', 'failed', ?, ?, 'd', 'a')",
            (kind, '{"input_tokens": 3, "cache_read_input_tokens": 9}'),
        )
    old.execute("PRAGMA user_version=2")
    old.commit()
    old.close()
    db = DB(path)
    try:
        rows = db.all("SELECT * FROM agent_runs ORDER BY id")
        assert [r["error_kind"] for r in rows] == [
            "missing_binary", "rate_limit", "invalid_output", "scope", "engine", "auth", None
        ]  # fmt: skip
        assert rows[0]["log_dir"] == "d" and rows[0]["uuid"] is None
        tokens = RunRepository(db).metrics("old")["overall"]["tokens"]
        assert tokens["cached_tokens"] == {"total": 63, "unreported": 0}
        assert tokens["output_tokens"] == {"total": None, "unreported": 7}
    finally:
        db.close()


def test_events_keep_order_and_ignore_illegal_transitions(tmp_path, repo, db):
    run_id = start(repo, tmp_path)
    repo.record(event(run_id, EventType.RUN_QUEUED))
    repo.record(event(run_id, EventType.PROCESS_STARTED, pid=1, started=1.0))
    for size in (10, 20, 30):
        repo.record(event(run_id, EventType.PROCESS_OUTPUT, bytes=size))
    repo.record(event(run_id, EventType.RUN_QUEUED))  # backwards
    assert state(db, run_id) == "running"
    repo.record(event(run_id, EventType.RUN_CANCELLED))
    for late in (EventType.RUN_SUCCEEDED, EventType.PROCESS_OUTPUT, EventType.RUN_CREATED):
        repo.record(event(run_id, late))
        assert state(db, run_id) == "cancelled"
    events = repo.events(run_id)
    assert [e.type for e in events][:4] == ["run.queued", "process.started", "process.output", "run.queued"]
    assert events[2].data["count"] == 4
    assert sum(e.type == "process.output" for e in events) == 1


def test_first_finish_wins(tmp_path, repo):
    run_id = start(repo, tmp_path)
    repo.finish(result(run_id, ResultStatus.CANCELLED), [])
    repo.finish(result(run_id), [])
    assert repo.get(run_id).status == ResultStatus.CANCELLED


def test_no_secret_reaches_any_text_column(tmp_path, repo, db):
    text = f"the key is {SECRET} ok"
    run_id = start(repo, tmp_path, prompt=text)
    repo.record(event(run_id, EventType.PROCESS_OUTPUT, note=text, nested={"list": [text]}))
    repo.record(event(run_id, EventType.ARTIFACT_DISCOVERED, path=text))
    repo.finish(
        result(
            run_id, ResultStatus.FAILED, summary=text, assistant_output=text * 2000,
            structured_output={"a": [text]}, error=ExecutionError(category=ErrorCategory.ENGINE, message=text),
        ),
        [GateResult(gate="G1", passed=False, detail=text)],
        text,
    )  # fmt: skip
    for table in [r[0] for r in db.all("SELECT name FROM sqlite_master WHERE type = 'table'")]:
        for row in db.all(f"SELECT * FROM {table}"):
            assert not [v for v in row if isinstance(v, str) and SECRET in v], table
    assert len(repo.get(run_id).assistant_output) <= 20_000


def test_metrics_keep_unknown_unknown(tmp_path, repo):
    first = start(repo, tmp_path, key="a", tokens=100)
    error = ExecutionError(category=ErrorCategory.TIMEOUT)
    repo.finish(result(first, ResultStatus.TIMED_OUT, error=error), [])
    second = start(repo, tmp_path, key="a", engine="opencode")
    usage = Usage(input_tokens=7, output_tokens=2, usage_source="provider")
    repo.finish(result(second, usage=usage), [])
    repo.finish(result(start(repo, tmp_path, key="b")), [])
    m = repo.metrics("r1")
    all_, claude = m["overall"], m["engines"]["claude"]
    assert (all_["attempts"], all_["succeeded"], all_["pieces"]) == (3, 2, 2)
    assert (all_["retry_ratio"], all_["first_attempt_acceptance"]) == (0.5, 0.5)
    assert all_["tokens"]["input_tokens"] == {"total": 7, "unreported": 2}
    assert claude["tokens"]["input_tokens"] == {"total": None, "unreported": 2}
    assert all_["estimated_context_tokens"] == 100
    assert all_["seconds_by_error"] == {"timeout": 2.0} and all_["wall_seconds"] == 6.0
    assert repo.metrics("none")["overall"]["retry_ratio"] is None


def check(tmp_path, name, content, change="modified"):
    (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / name).write_text(content, "utf-8")
    return validate.check_evidence([ChangedFile(path=name, change=change)], tmp_path, True)


@pytest.mark.parametrize(
    "name, content",
    [
        ("a.py", ""),
        ("a.py", "  \n"),
        ("a.py", "TODO\n"),
        ("a.py", "# TODO: implement\n"),
        ("a.js", "// ...\n"),
        ("a.md", "...\n"),
        ("a.py", "def a():\n    pass\n\n# ... rest of the code unchanged ...\n"),
        ("a.ts", "const a = 1;\n// ... existing code ...\n"),
        ("a.py", "# rest of the file remains the same\nx = 1\n"),
    ],
)
def test_evidence_rejects_placeholders(tmp_path, name, content):
    assert check(tmp_path, name, content).passed is False


@pytest.mark.parametrize(
    "name, content",
    [
        ("pkg/__init__.py", ""),
        (".gitkeep", ""),
        ("pkg/py.typed", ""),
        ("a.py", "def a():\n    # TODO: handle zero\n    return 1\n"),
        ("a.py", "def a() -> None: ...\n"),
        ("a.pyi", "def a():\n    ...\n"),
        ("a.py", "# existing code\nx = 1\n"),
        ("a.py", 'print("...")\n'),
        ("README.md", "# TODO\n\n- write more\n"),
        ("docs.md", "# ... rest of the code unchanged\nis what a lazy agent writes\n"),
    ],
)
def test_evidence_accepts_real_files(tmp_path, name, content):
    assert check(tmp_path, name, content).passed is True


def test_evidence_path_outside_root_and_deletions(tmp_path):
    (tmp_path / "out.py").write_text("x = 1\n")
    (tmp_path / "root").mkdir()
    outside = [ChangedFile(path="../out.py", change="added")]
    assert not validate.check_evidence(outside, tmp_path / "root", True).passed
    gone = [ChangedFile(path="old.py", change="deleted")]
    assert validate.check_evidence(gone, tmp_path / "root", True).passed


def test_format_names_the_fields():
    good = {"summary": "s", "criteria_met": [], "criteria_not_met": [], "findings": []}
    gate, parsed = validate.check_format(result(uuid4(), structured_output=good), Review)
    assert gate.passed and parsed.summary == "s"
    bad = {"summary": "s", "criteria_met": [], "findings": [], "extra": 1}
    gate, parsed = validate.check_format(result(uuid4(), structured_output=bad), Review)
    assert parsed is None and "criteria_not_met" in gate.detail and "extra" in gate.detail
    gate, _ = validate.check_format(result(uuid4(), assistant_output="no json"), Review)
    assert gate.category == ErrorCategory.INVALID_OUTPUT


def test_process_tests_and_acceptance_gates():
    stopped = validate.check_process(result(uuid4(), ResultStatus.TIMED_OUT))
    assert stopped.category == ErrorCategory.TIMEOUT
    assert validate.check_tests([]).passed is None
    assert validate.check_tests([CheckResult("c", False, "", 1)]).passed is False
    assert validate.check_acceptance(["A works."], ["a works"], []).passed is True
    assert validate.check_acceptance(["A works"], ["The thing A is fine"], []).passed is True
    unresolved = validate.check_acceptance(["A", "B"], ["A"], [])
    assert unresolved.passed is None and "1 of 2" in unresolved.detail
    assert validate.check_acceptance(["A"], [], ["A"]).passed is False


def test_changed_files_come_from_the_real_diff(tmp_path):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "keep.py").write_text("a = 1\n")
    (tmp_path / "gone.py").write_text("b = 2\n")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-qm", "c")
    (tmp_path / "keep.py").write_text("a = 3\n")
    (tmp_path / "gone.py").write_text("FORGE-DELETE-THIS-FILE\n")
    (tmp_path / "new file.py").write_text("c = 4\n")
    Workspace(tmp_path, tmp_path, "x").changed(tmp_path)
    found = {f.path: f.change for f in validate.changed_files(tmp_path)}
    assert found == {"keep.py": "modified", "gone.py": "deleted", "new file.py": "added"}


def put(path, days_old, size=10):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    stamp = time.time() - days_old * 86400
    os.utime(path, (stamp, stamp))
    return path


def test_log_retention_removes_only_old_finished_logs(tmp_path, repo, db, forge_home):
    add_workflow(db, "done", "delivered")
    runs = forge_home / "runs"
    old = [put(runs / "done/0001-a-claude/agent.out", 9), put(runs / "done/checks-ab/check-c.err", 9)]
    new = put(runs / "done/0002-a-claude/agent.in", 0)
    kept = [
        put(runs / "done/report.md", 9), put(runs / "done/agent.out", 9), put(runs / "done/attachments/agent.out", 9),
        put(runs / "done/0001-a-claude/notes.patch", 9), put(runs / "r1/0001-a-claude/agent.out", 9),
        put(runs / "unknown/0001-a-claude/agent.out", 9), put(tmp_path / "outside/agent.out", 9),
    ]  # fmt: skip
    if sys.platform == "win32":
        link = str(runs / "done/linked")
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", link, str(tmp_path / "outside")], check=True, capture_output=True
        )
    assert sorted(repo.prune_logs(runs, 7, 100)) == sorted(p.resolve() for p in old)
    assert all(p.exists() for p in [new, *kept])
    with pytest.raises(ValueError):
        repo.prune_logs(tmp_path, 0, 0)


def test_log_retention_size_limit_takes_the_oldest_first(repo, db, forge_home):
    add_workflow(db, "done", "cancelled")
    folder = forge_home / "runs/done/0001-a-claude"
    older = put(folder / "agent.out", 2, 700_000)
    newer = put(folder / "agent.err", 1, 700_000)
    assert repo.prune_logs(forge_home / "runs", 30, 1) == [older.resolve()]
    assert newer.exists()
