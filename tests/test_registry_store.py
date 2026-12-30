import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

import forge.db
from forge.cli_registry import agent_app, registry_app, skill_app
from forge.config import ROOT, Settings
from forge.contract import ExecutionRequest
from forge.db import DB, now
from forge.definitions import Composed, ContextEntry, Problem, RegistryError
from forge.registry import Registry
from forge.registry_store import RegistryStore
from forge.telemetry import RunRepository

AGENT = """id: dev
name: Dev
department: engineering
profile: code_implementation
capabilities: [backend.api]
required_skills: [style]
skills: [api]
instructions: Build it.
"""


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, "utf-8")
    return path


def skill(folder: Path, id: str, body="Do it well.", extra="", version="1.0.0") -> Path:
    name = id.split(".")[1]
    head = f"---\nid: {id}\nname: {name}\nversion: {version}\ndescription: About {name}\n{extra}---\n"
    return write(folder / name / "SKILL.md", head + body + "\n")


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "root"
    listed = "capabilities:\n  - {id: backend.api, description: APIs}\n"
    write(root / "config/capabilities.yaml", listed)
    write(root / "agents/dev.yaml", AGENT)
    skill(root / "skills/global", "global.style")
    skill(root / "skills/engineering", "engineering.api", extra="dependencies: ['global.style@^1.0']\n")
    return root


@pytest.fixture
def db(tmp_path):
    db = DB(tmp_path / "forge.db")
    yield db
    db.close()


def load(root, **kw) -> Registry:
    return Registry.load(Settings(), root=root, strict=False, **kw)


def project(db, path: Path) -> int:
    return db.insert("projects", name="p", path=str(path), config="{}", created_at=now())


def rows(db, sql):
    return [tuple(r) for r in db.all(sql)]


INDEX = ("agents", "capabilities", "agent_capabilities", "skills", "skill_dependencies", "agent_skills")


def index(db):
    return {t: rows(db, f"SELECT * FROM {t} ORDER BY 1, 2") for t in INDEX}


def events(db):
    sql = "SELECT event_type, entity_type, entity_id, details_json FROM registry_events ORDER BY event_id"
    return [(a, b, c, json.loads(d)) for a, b, c, d in rows(db, sql)]


def test_migrates_a_version_3_database_without_losing_rows(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    for file in sorted((Path(forge.db.__file__).parent / "migrations").glob("00[123]_*.sql")):
        old.executescript(file.read_text("utf-8"))
    old.executescript(
        "PRAGMA user_version=3;"
        "INSERT INTO projects VALUES (1,'p','x','{}','t');"
        "INSERT INTO workflow_runs (id,project_id,request,stage,status,base_sha,config,created_at,updated_at)"
        " VALUES ('r',1,'q','plan','done','s','{}','t','t');"
        "INSERT INTO tasks (id,run_id,key,kind,title,description,agent,acceptance,status)"
        " VALUES (1,'r','k','build','t','d','dev','[]','done');"
        "INSERT INTO agent_runs (id,run_id,task_id,stage,agent,engine,status,log_dir,started_at)"
        " VALUES (1,'r',1,'build','dev','claude','succeeded','','t');"
    )
    old.close()
    db = DB(path)
    newest = max(int(f.name[:3]) for f in (Path(forge.db.__file__).parent / "migrations").glob("*.sql"))
    assert db.one("PRAGMA user_version")[0] == newest
    for table in ("projects", "workflow_runs", "tasks", "agent_runs"):
        assert db.one(f"SELECT COUNT(*) FROM {table}")[0] == 1
    assert db.one("SELECT capabilities FROM tasks")[0] == "[]"
    assert db.one("SELECT context_id FROM agent_runs")[0] is None
    db.close()


def test_sync_indexes_the_files_once(root, db):
    store = RegistryStore(db)
    assert len(store.sync(load(root))) == 3
    assert rows(db, "SELECT skill_id, relation FROM agent_skills ORDER BY 1") == [
        ("engineering.api", "default"), ("global.style", "required"),
    ]  # fmt: skip
    assert rows(db, "SELECT * FROM skill_dependencies") == [(0, "engineering.api", "global.style", "^1.0")]
    assert rows(db, "SELECT capability_id, priority FROM agent_capabilities") == [("backend.api", 0)]
    before = db.conn.total_changes
    assert store.sync(load(root)) == []
    assert db.conn.total_changes == before


def test_changed_removed_returned_and_rebuilt(root, db):
    store = RegistryStore(db)
    store.sync(load(root))
    store.set_enabled("skill", "engineering.api", False)
    file = skill(root / "skills/engineering", "engineering.api", body="New text.")
    assert store.sync(load(root)) == [("changed", "skill", "engineering.api")]
    details = events(db)[-1][3]
    assert details["version_unchanged"] is True and details["old_hash"] != details["hash"]
    assert rows(db, "SELECT * FROM skill_dependencies") == []
    assert store.off() == {"engineering.api"}

    text = file.read_text("utf-8")
    file.unlink()
    assert store.sync(load(root)) == [("removed", "skill", "engineering.api")]
    assert db.one("SELECT present, enabled FROM skills WHERE id = 'engineering.api'")[:] == (0, 0)
    assert store.sync(load(root)) == []
    write(file, text)
    assert store.sync(load(root)) == [("added", "skill", "engineering.api")]
    assert store.off() == {"engineering.api"}

    full = index(db)
    for table in reversed(INDEX):
        db.run(f"DELETE FROM {table}")
    store.sync(load(root))
    rebuilt = index(db)
    assert rebuilt.pop("skills") != full.pop("skills")  # the choice went with the rows
    assert rebuilt == full


def test_a_broken_file_is_not_treated_as_gone(root, db):
    store = RegistryStore(db)
    store.sync(load(root))
    full = index(db)
    write(root / "agents/dev.yaml", "id: [")
    assert store.sync(load(root)) == []
    assert index(db) == full


def test_project_skills_belong_to_their_project(root, db, tmp_path):
    repo, store = tmp_path / "repo", RegistryStore(db)
    pid = project(db, repo)
    extra = "overrides: global.style\n"
    skill(repo / ".forge/skills", "project.ours", extra=extra)
    store.sync(load(root, project=repo), pid)
    assert rows(db, "SELECT project_id, skill_id FROM project_skill_overrides") == [(pid, "global.style")]
    store.set_enabled("skill", "project.ours", False, pid)
    assert store.off(pid) == {"project.ours"} and store.off() == set()
    before = db.conn.total_changes
    assert store.sync(load(root)) == [] and store.sync(load(root, project=repo), pid) == []
    assert db.conn.total_changes == before


def test_set_enabled_records_only_changes(root, db):
    store = RegistryStore(db)
    with pytest.raises(RegistryError, match="no agent dev"):
        store.set_enabled("agent", "dev", False)
    store.sync(load(root))
    count = len(events(db))
    store.set_enabled("agent", "dev", True)
    assert len(events(db)) == count
    store.set_enabled("agent", "dev", False)
    assert store.events(1)[0]["event_type"] == "disabled" and store.off() == {"dev"}
    assert [e["entity_id"] for e in store.events(entity="agent")] == ["dev", "dev"]


def test_project_and_validation_events(db, tmp_path):
    store = RegistryStore(db)
    pid = project(db, tmp_path)
    for digest in ("a", "a", "b"):
        store.record_project(pid, "forge.yaml", ["python"], digest)
    assert [e[3]["hash"] for e in events(db)] == ["a", "b"]
    assert db.one("SELECT stack_json FROM projects")[0] == '["python"]'
    problems = [Problem(f"f{n}", "bad") for n in range(30)]
    store.record_validation(problems)
    store.record_validation(problems[::-1])
    store.record_validation([])
    found = [e[3] for e in events(db) if e[0] == "validated"]
    assert [(d["errors"], len(d["messages"])) for d in found] == [(30, 20), (0, 0)]


def test_a_context_is_recorded_as_it_was(root, db, tmp_path):
    store = RegistryStore(db)
    db.insert(
        "workflow_runs", id="r", project_id=project(db, tmp_path), request="q", stage="build",
        status="running", base_sha="s", config="{}", created_at=now(), updated_at=now(),
    )  # fmt: skip
    secret = "sk-ant-api03-" + "a1B2c3D4e5" * 4
    entries = [
        ContextEntry(item_type="skill", item_id="global.style", content_hash="h1", reason=f"key {secret}",
                     estimated_tokens=5),
        ContextEntry(item_type="skill", item_id="engineering.api", included=False, reason="no room",
                     estimated_tokens=100),
    ]  # fmt: skip
    composed = Composed(
        prompt="p", agent="dev", agent_version="1.0.0", agent_hash="a", entries=entries,
        context_hash="c", estimated_tokens=1,
    )  # fmt: skip
    first = store.record_context(composed, run_id="r", stage="build", task_id="api")
    second = store.record_context(composed, run_id="r", stage="fix", task_id="api")
    saved = [tuple(r) for r in store.context(first)]
    assert [r["item_id"] for r in store.context(first)] == ["global.style", "engineering.api"]
    assert secret not in str(saved)
    assert [(r["context_id"], r["stage"], r["tokens"]) for r in store.contexts("r")] == [
        (first, "build", 5), (second, "fix", 5),
    ]  # fmt: skip
    skill(root / "skills/global", "global.style", body="Changed.")
    store.sync(load(root))
    assert [tuple(r) for r in store.context(first)] == saved


@pytest.fixture
def cli(root, tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_HOME", str(tmp_path / "home"))
    real = Registry.load.__func__

    def patched(cls, settings=None, **kw):
        return real(cls, settings, **{"root": root} | kw)

    monkeypatch.setattr(Registry, "load", classmethod(patched))

    def invoke(app, *args, code=0):
        result = CliRunner().invoke(app, list(args), env={"COLUMNS": "200"})
        assert result.exit_code == code, (result.output, result.exception)
        return result.output

    return invoke


def test_cli_lists_shows_and_switches(cli):
    assert "dev" in cli(agent_app, "list")
    shown = cli(agent_app, "show", "dev")
    assert "no shell, no network" in shown and "global.style (required)" in shown
    assert "engineering.api" in cli(skill_app, "list", "about", "api")
    assert "global.style" not in cli(skill_app, "list", "about", "api")
    assert "Do it well." in cli(skill_app, "show", "api", "--body")
    assert "Do it well." not in cli(skill_app, "show", "api")
    assert "1 agents, 2 skills, no problems" in cli(agent_app, "validate")
    assert "engineering.api is off" in cli(skill_app, "disable", "api")
    assert "on: no" in cli(skill_app, "show", "api")
    assert "engineering.api is on" in cli(skill_app, "enable", "api")
    assert "no agent called nobody" in cli(agent_app, "disable", "nobody", code=1)
    assert "disabled  skill engineering.api" in cli(registry_app, "events", "--entity", "engineering.api")


def test_cli_refuses_to_turn_off_what_is_needed(cli, root, monkeypatch):
    def check(registry):
        return [Problem("dev", "needs style")] if "global.style" in registry.off else []

    monkeypatch.setattr("forge.lint.check_registry", check)
    out = cli(skill_app, "disable", "global.style", code=1)
    assert "needs style" in out and "stays on" in out
    assert "on: yes" in cli(skill_app, "show", "global.style")
    skill(root / "skills/global", "global.style", extra="policy: true\n")
    assert "policy skill" in cli(skill_app, "disable", "global.style", code=1)


def test_cli_doctor_and_project_skills(cli, tmp_path, monkeypatch):
    monkeypatch.setattr("forge.lint.check_project", lambda *a: [], raising=False)
    repo = tmp_path / "repo"
    skill(repo / ".forge/skills", "project.ours")
    out = cli(registry_app, "doctor", "--project", str(repo))
    assert "project.ours" in out and ".forge/skills/ours" in out and "not registered" in out
    assert "The index matched the files." in cli(registry_app, "doctor")
    assert "register the project" in cli(skill_app, "disable", "project.ours", "--project", str(repo), code=1)
    db = DB(tmp_path / "home/forge.db")
    project(db, repo.resolve())
    db.close()
    assert "project.ours is off" in cli(skill_app, "disable", "project.ours", "--project", str(repo))


def test_shipped_definitions_index_cleanly(db):
    store = RegistryStore(db)
    registry = Registry.load(Settings(), root=ROOT, strict=False)
    assert store.sync(registry)
    before = db.conn.total_changes
    assert store.sync(registry) == [] and db.conn.total_changes == before


def test_attempts_keep_their_context(db, tmp_path):
    db.insert(
        "workflow_runs", id="r", project_id=project(db, tmp_path), request="q", stage="build",
        status="running", base_sha="s", config="{}", created_at=now(), updated_at=now(),
    )  # fmt: skip
    request = ExecutionRequest(
        task_id="t", project_id="1", agent_id="dev", engine="claude", working_directory=tmp_path, prompt="p"
    )
    RunRepository(db).create(
        request, stage="build", task_row_id=None, model=None, log_dir="", context_tokens=1,
        workflow_run_id="r", context_id="c", context_hash="h", agent_version="1.0.0", agent_hash="a",
    )  # fmt: skip
    sql = "SELECT context_id, context_hash, agent_version, agent_hash FROM agent_runs"
    assert rows(db, sql) == [("c", "h", "1.0.0", "a")]
