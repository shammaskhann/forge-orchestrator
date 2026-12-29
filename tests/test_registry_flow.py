"""The registry inside real workflow runs: scripted engines, real git, real database."""

import json
import shutil

import pytest
from conftest import DEFAULT_PLAN, DESIGN, GOOD, plan, task
from test_cli import cli  # noqa: F401  (a fixture)
from test_execution import rig  # noqa: F401  (a fixture)
from typer.testing import CliRunner

from forge import registry as registry_module
from forge.adapters.fake import Fake
from forge.cli import app
from forge.config import ROOT, load_project
from forge.contract import sha256
from forge.definitions import RegistryError
from forge.execution import Blocked
from forge.models import Plan, plan_model
from forge.projects import register

SKILL = """---
id: project.{name}
name: {name}
version: 1.0.0
description: How this project does it.
{extra}
---
{body}
"""


def project_skill(env, name, body="- Do it the shop's way.", extra=""):
    path = env.repo / ".forge" / "skills" / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(SKILL.format(name=name, body=body, extra=extra), "utf-8")


def profile(env, **fields):
    raw = json.loads((env.repo / "forge.yaml").read_text())
    (env.repo / "forge.yaml").write_text(json.dumps(raw | fields))
    env.commit()


def items(env, agent, included=True):
    rows = env.db.all(
        "SELECT * FROM run_context_items WHERE agent_id = ? AND item_type = 'skill' AND included = ?",
        agent, int(included),
    )  # fmt: skip
    return {r["item_id"]: r["selection_reason"] for r in rows}


def prompts(env, agent):
    return [x["prompt"] for x in env.log() if x["agent"] == agent and x["event"] == "start"]


@pytest.fixture
def definitions(tmp_path, monkeypatch):
    """A copy of the shipped definitions that a test may change."""
    root = tmp_path / "root"
    for folder in ("agents", "skills", "config"):
        shutil.copytree(ROOT / folder, root / folder)
    monkeypatch.setattr(registry_module, "ROOT", root)
    return root


def test_a_run_records_what_each_agent_was_sent_and_why(env):
    (env.repo / "app.py").write_text("x = 1\n")
    env.commit()
    run_id, status = env.to_delivery()
    assert status == "waiting", env.said

    sent, left = items(env, "backend-dev"), items(env, "backend-dev", included=False)
    assert {"global.secure-coding", "engineering.python-backend"} <= set(sent)
    assert "does not need" in left["global.debugging"] and "does not need" in left["quality.test-design"]
    assert items(env, "cto") == {}  # planning needs no skill, so none is sent

    row = env.tries("backend-dev")[0]
    prompt = prompts(env, "backend-dev")[0]
    assert row["context_hash"] == sha256(prompt) and row["agent_version"] and row["agent_hash"]
    assert "# Skill: global.secure-coding" in prompt and "# Skill: global.debugging" not in prompt
    total = env.db.one("SELECT COUNT(*) FROM skills")[0]
    assert len(sent) + len(left) == total  # nothing is missing from the record
    assert "Stack: python" in prompt


def test_a_new_agent_and_skill_need_only_files(env, definitions):
    (definitions / "agents" / "mobile-dev.yaml").write_text(
        "id: mobile-dev\nname: Mobile Developer\ndepartment: engineering\npurpose: Phone apps.\n"
        "profile: code_implementation\ncapabilities: [mobile.app]\nwrites: code\ninstructions: You build apps.\n"
    )
    listed = definitions / "config" / "capabilities.yaml"
    listed.write_text(listed.read_text("utf-8") + "  - {id: mobile.app, description: Phone apps}\n", "utf-8")
    folder = definitions / "skills" / "engineering" / "mobile"
    folder.mkdir()
    (folder / "SKILL.md").write_text(
        "---\nid: engineering.mobile\nname: Mobile\ndescription: Apps.\ncapabilities: [mobile.app]\n---\n- MOBILE-RULE\n"
    )
    # The planner names the wrong agent; the declared need decides.
    wrong = task("api", "backend-dev") | {"capabilities": ["mobile.app"]}
    env.script(cto=[plan(wrong, task("tests", "test-engineer"))], mobile_dev=[GOOD])
    run_id, status = env.to_delivery()
    assert status == "waiting", env.said
    assert not env.tries("backend-dev") and env.tries("mobile-dev")
    assert "MOBILE-RULE" in prompts(env, "mobile-dev")[0]
    assert "secure-coding" in prompts(env, "mobile-dev")[0]  # policy reaches agents that do not list it
    assert "mobile-dev (writes code): Phone apps." in prompts(env, "cto")[0]
    assert any("goes to mobile-dev, not backend-dev" in s for s in env.said)
    row = env.db.one("SELECT * FROM tasks WHERE key = 'api'")
    assert row["agent_reason"] == "offers mobile.app"


def test_the_plan_may_only_name_known_agents_and_capabilities():
    model = plan_model({"backend-dev": "code", "qa": "tests"}, ["backend.api"])
    good = plan(task("a", "backend-dev"), task("t", "qa"))["data"]
    assert model.model_validate(good).tasks[0].agent == "backend-dev"
    for bad in (
        plan(task("a", "nobody"), task("t", "qa")),
        plan(task("a", "backend-dev")),  # nobody writes tests
        plan(task("a", "backend-dev") | {"capabilities": ["cooking"]}, task("t", "qa")),
    ):
        with pytest.raises(ValueError):
            model.model_validate(bad["data"])
    Plan.model_validate(DEFAULT_PLAN["data"])  # plans stored before capabilities still load


def test_project_rules_reach_the_agent(env):
    project_skill(env, "house", "- HOUSE-RULE", "capabilities: [backend.api]")
    project_skill(env, "more-care", "- EXTRA-CARE", "overrides: global.secure-coding")
    profile(env, conventions=["Amounts are in cents"], architecture="One module per table.")
    _, status = env.to_delivery()
    assert status == "waiting", env.said
    prompt = prompts(env, "backend-dev")[0]
    for text in ("HOUSE-RULE", "EXTRA-CARE", "Amounts are in cents", "One module per table."):
        assert text in prompt
    assert prompt.index("# Skill: global.secure-coding") < prompt.index("EXTRA-CARE")
    assert "HOUSE-RULE" not in prompts(env, "test-engineer")[0]


@pytest.mark.parametrize(
    "extra",
    ["rules: {default-secret: allowed}", "overrides: global.secure-coding\nmode: replace"],
    ids=["contradicts", "replaces"],
)
def test_a_project_cannot_weaken_policy(env, extra):
    project_skill(env, "lax", extra=extra)
    env.commit()
    run_id = env.start()
    assert env.drive(run_id) == "blocked"
    assert "policy" in env.run(run_id)["reason"] and not env.tries("cto")
    with pytest.raises(RegistryError, match="policy"):  # and it cannot be registered either
        register(env.db, env.repo, load_project(env.repo))


def test_a_protected_path_stops_the_change_whatever_the_agent_does(env):
    raw = json.loads((env.repo / "forge.yaml").read_text())
    profile(env, **raw, paths={"protected": ["src/legacy/**"]})
    bad = {"write": {"src/legacy/x.py": "x\n", "src/app.py": "GOOD\n"}, "text": "t"}
    env.script(backend_dev=[bad, GOOD])
    _, status = env.to_delivery()
    assert status == "waiting", env.said
    first, second = env.tries("backend-dev")
    assert first["error_kind"] == "scope" and "protected by the project" in first["error"]
    assert second["status"] == "succeeded"
    assert "src/legacy/**" in prompts(env, "backend-dev")[0]


def test_an_agent_turned_off_gets_no_work(env):
    run_id = env.start()
    assert env.drive(run_id) == "waiting"
    orc = env.orc()
    orc.approve(run_id)
    orc.store.set_enabled("agent", "backend-dev", False)
    from forge.engine import drive

    assert drive(env.orc(), run_id) == "blocked"
    assert "turned off" in env.run(run_id)["reason"] and not env.tries("backend-dev")


def test_the_preview_is_the_prompt_that_is_sent_and_changes_nothing(env, cli):  # noqa: F811
    env.script(backend_dev=[{"error": "authentication failed"}, GOOD])
    env.script("opencode", backend_dev=[{"error": "authentication failed"}])
    run_id, status = env.to_delivery()
    assert status == "blocked"
    before = env.db.conn.total_changes, len(env.log())
    row = env.db.one("SELECT * FROM tasks WHERE key = 'api'")
    composed = env.orc().preview(row)
    assert (env.db.conn.total_changes, len(env.log())) == before
    shown = cli("context", "preview", "--task", f"{run_id}/api")
    assert composed.context_hash in shown and "Skills left out" in shown and "global.debugging" in shown
    assert "left out  global.debugging" in cli("skill", "explain-selection", "--task", f"{run_id}/api")
    assert "database-engineer" in cli(
        "context", "preview", "--task", f"{run_id}/api", "--agent", "database-engineer"
    )
    env.orc().prepare_resume(run_id)
    env.drive(run_id)
    assert env.tries("backend-dev")[-1]["context_hash"] == composed.context_hash


def test_a_fix_brings_the_debugging_skill(env):
    from conftest import TRIAGE

    broken = {"write": {"src/app.py": "BAD\n"}, "text": "t"}
    env.script(cto=[DEFAULT_PLAN, TRIAGE], backend_dev=[broken, GOOD])
    _, status = env.to_delivery()
    assert status == "waiting", env.said
    first, second = prompts(env, "backend-dev")
    assert "# Skill: global.debugging" not in first and "# Skill: global.debugging" in second
    assert "# Skill: global.debugging" in prompts(env, "cto")[1]


def test_required_skills_over_the_budget_stop_the_work(env):
    env.settings.skill_budget_tokens = 50
    run_id, status = env.to_delivery()
    assert status == "blocked" and "skill_budget_tokens" in env.run(run_id)["reason"] + "".join(env.said)
    assert not env.tries("backend-dev")


@pytest.mark.parametrize(
    "change, why",
    [
        ({"writes": None}, None),  # read-only work is fine
        ({"permissions": {"shell": True}}, "shell"),
        ({"permissions": {"network": True}}, "network"),
    ],
)
def test_permissions_are_checked_before_an_engine_starts(rig, change, why):  # noqa: F811
    rig.script("claude", "backend-dev", GOOD if why else {"text": "looked"})
    work = rig.work()
    work.agent = type(work.agent).model_validate(work.agent.model_dump() | change)
    if why is None:
        assert rig.run(work).result.ok
        return
    with pytest.raises(Blocked, match=why):
        rig.run(work)
    assert not (rig.env.home / "fake" / "log.jsonl").exists()


def test_dependencies_and_engines_are_limited_too(rig):  # noqa: F811
    rig.script("claude", "backend-dev", GOOD)
    work = rig.work(allow_manifests=True)
    work.agent = type(work.agent).model_validate(
        work.agent.model_dump() | {"permissions": {"dependencies": "never"}}
    )
    with pytest.raises(Blocked, match="dependency files"):
        rig.run(work)
    rig.adapters["claude"] = Fake(rig.settings, "claude", False)
    with pytest.raises(Blocked):
        rig.run()
    assert rig.rows() == []


def test_an_agent_can_have_its_own_paths_and_fewer_attempts(rig):  # noqa: F811
    rig.script("claude", "backend-dev", GOOD)
    work = rig.work()
    work.agent = type(work.agent).model_validate(
        work.agent.model_dump() | {"permissions": {"write_paths": ["api/**"]}, "max_attempts": 1}
    )
    with pytest.raises(Blocked, match="own paths"):
        rig.run(work)
    assert len(rig.rows()) == 1


def test_project_validate_and_design_free_preview(env, cli):  # noqa: F811
    assert "0 errors" in cli("project", "validate", str(env.repo))
    project_skill(env, "lax", extra="policy: true")
    assert "only skills shipped with FORGE" in cli("project", "validate", str(env.repo), code=1)
    shutil.rmtree(env.repo / ".forge")
    run_id = env.start()
    env.drive(run_id)
    env.orc().approve(run_id)
    assert "Skills sent" in cli("context", "preview", "--task", f"{run_id}/api")
    missing = CliRunner().invoke(app, ["context", "preview", "--task", "nope/api"])
    assert "no task" in str(missing.exception)


def test_design_paths_are_evidence_for_the_stack(env):
    """An empty project: the design's file names show which skills fit."""
    java = {"data": DESIGN["data"] | {"files": ["src/main/java/App.java: the app", "src/app.py: helper"]}}
    env.script(architect=[java])
    _, status = env.to_delivery()
    assert status == "waiting", env.said
    assert "engineering.python-backend" in items(env, "backend-dev")


def test_code_agents_leave_documentation_to_its_own_task(env):
    docs = task("docs", "technical-writer", ["api"])
    env.script(cto=[plan(task("api", "backend-dev"), task("tests", "test-engineer"), docs)])
    env.to_delivery()
    assert "another task documents this" in prompts(env, "backend-dev")[0]
    assert "another task documents this" not in prompts(env, "technical-writer")[0]
