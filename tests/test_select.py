from pathlib import Path

import pytest
import yaml

from forge.config import ProjectConfig, Settings
from forge.definitions import RegistryError, Work
from forge.registry import Registry
from forge.select import match_agents, pick_agent, select_skills

CAPS = [
    {"id": "backend.api", "description": "a"},
    {"id": "backend.integration", "description": "b", "compatible": ["backend.api"]},
    {"id": "qa.failure_analysis", "description": "c"},
    {"id": "docs.authoring", "description": "d"},
]


def build(tmp_path, skills=None, agents=None, off=()):
    """skills: {id: front matter extras}; agents: {id: fields}."""
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "capabilities.yaml").write_text(yaml.safe_dump({"capabilities": CAPS}))
    (tmp_path / "agents").mkdir(exist_ok=True)
    for agent_id, extra in (agents or {"dev": {}}).items():
        raw = {"id": agent_id, "name": agent_id, "department": "engineering", "instructions": "Do it.",
               "profile": "review", "capabilities": ["backend.api"]} | extra  # fmt: skip
        (tmp_path / "agents" / f"{agent_id}.yaml").write_text(yaml.safe_dump(raw))
    project = tmp_path / "repo"
    for skill_id, extra in (skills or {}).items():
        scope, name = skill_id.split(".")
        base = project / ".forge" / "skills" if scope == "project" else tmp_path / "skills" / scope
        (base / name).mkdir(parents=True, exist_ok=True)
        files = extra.pop("_files", {})
        body = extra.pop("_body", f"- Do {name}.")
        front = {"id": skill_id, "name": name, "description": "x"} | extra
        (base / name / "SKILL.md").write_text(f"---\n{yaml.safe_dump(front)}---\n{body}\n")
        for file, text in files.items():
            (base / name / file).parent.mkdir(exist_ok=True)
            (base / name / file).write_text(text)
    return Registry.load(Settings(), root=tmp_path, project=project, off=off, strict=False)


def pick(registry, agent="dev", budget=5000, project=None, **work):
    return select_skills(
        registry, registry.agent(agent), Work(kind="build", **work), project=project, budget=budget
    )


def ids(choices):
    return [c.id for c in choices]


def reason(selection, skill_id):
    return next(c.reason for c in [*selection.chosen, *selection.omitted] if c.id == skill_id)


def config(**extra):
    return ProjectConfig(name="p", checks=[{"name": "t", "command": ["x"]}], **extra)


API = {"capabilities": ["backend.api"]}


def test_matching_ranks_exact_then_position_and_says_why(tmp_path):
    reg = build(
        tmp_path,
        agents={
            "a-generalist": {"capabilities": ["docs.authoring", "backend.api", "backend.integration"]},
            "specialist": {"capabilities": ["backend.api"], "writes": "code"},
            "java": {"project_types": ["java"], "writes": "code"},
            "gone": {"enabled": False, "writes": "code"},
            "tester": {"writes": "tests", "capabilities": ["qa.failure_analysis"]},
        },
    )
    found = match_agents(reg, ["backend.integration"])
    assert [m.agent for m in found][:2] == ["a-generalist", "java"]  # exact first, then the compatible
    by = {m.agent: m for m in found}
    assert by["specialist"].reason == "offers backend.api, which also covers backend.integration"
    assert (by["specialist"].exact, by["specialist"].compatible) == (0, 1)
    assert by["gone"].reason == "turned off"
    assert (
        by["tester"].reason == "does not offer backend.integration; writes tests, not code"
        or not by["tester"].eligible
    )
    coded = {m.agent: m for m in match_agents(reg, ["backend.api"], writes="code", stack=["python"])}
    assert [i for i, m in coded.items() if m.eligible] == ["specialist"]
    assert coded["java"].reason == "made for java projects only"
    assert coded["tester"].reason == "does not offer backend.api; writes tests, not code"
    assert [m.agent for m in match_agents(reg, ["backend.api"])][:2] == ["java", "specialist"]
    assert {m.agent for m in match_agents(reg, [], writes=None) if m.eligible} == {"a-generalist"}
    agent, match = pick_agent(reg, ["backend.api"], usable=lambda a: "no engine" if a.id == "java" else None)
    assert (agent.id, match.reason) == ("specialist", "offers backend.api")
    with pytest.raises(RegistryError, match="specialist: no engine"):
        pick_agent(reg, ["backend.api"], usable=lambda a: "no engine")
    with pytest.raises(RegistryError, match="unknown capability nope.x"):
        match_agents(reg, ["nope.x"])


def test_dependencies_come_first_and_off_ones_stop_or_drop(tmp_path):
    skills = {
        "global.base": {},
        "engineering.mid": {"dependencies": ["global.base"]},
        "engineering.top": {"dependencies": ["engineering.mid"], **API},
    }
    reg = build(tmp_path, skills)
    got = pick(reg)
    assert ids(got.chosen) == ["global.base", "engineering.mid", "engineering.top"]
    assert [c.relation for c in got.chosen] == ["required", "required", "optional"]
    assert reason(got, "global.base") == "needed by engineering.mid"
    reg = build(tmp_path, {}, off=["global.base"])
    reg.skills = build(tmp_path, skills).skills
    got = pick(reg)
    assert not got.chosen and reason(got, "engineering.top") == "needs global.base, which is turned off"
    with pytest.raises(RegistryError, match="turn global.base on"):
        pick(reg, text="use engineering.top please")


def test_project_type_and_named_skills(tmp_path):
    py = {"project_types": ["python"], "paths": ["*.py"], **API}
    reg = build(tmp_path, {"engineering.py": dict(py), "engineering.opt": dict(py)},
                agents={"dev": {"skills": ["engineering.py"]}})  # fmt: skip
    unknown = pick(reg)
    assert ids(unknown.chosen) == ["engineering.py"] and "not known yet" in unknown.chosen[0].reason
    assert "not known yet" in reason(unknown, "engineering.opt")
    assert ids(pick(reg, files=["A/B.PY"], stack=["java"]).chosen) == ["engineering.py", "engineering.opt"]
    java = pick(reg, stack=["java", "maven"])
    assert not java.chosen
    assert reason(java, "engineering.py") == "for python projects; this one is java, maven"
    named = pick(reg, stack=["java"], text="Follow engineering.opt.")
    assert ids(named.chosen) == ["engineering.opt"] and named.chosen[0].reason == "named in the task"
    assert not pick(reg, stack=["java"], text="xengineering.opt engineering.opt-2").chosen


def test_overrides_refine_replace_and_stay_with_their_base(tmp_path):
    skills = {
        "global.debug": {"capabilities": ["qa.failure_analysis"], "rules": {"order": "first"}},
        "engineering.debug": {"overrides": "global.debug"},
        "project.debug": {"overrides": "global.debug", "rules": {"order": "last"}},
    }
    reg = build(tmp_path, skills)
    needs = ["qa.failure_analysis"]
    got = pick(reg, capabilities=needs)
    assert ids(got.chosen) == ["global.debug", "engineering.debug", "project.debug"]
    assert reason(got, "project.debug").startswith("adds to global.debug")
    assert got.settled == {"order": "project.debug"}
    assert "which is not used here" in reason(pick(reg), "project.debug")
    named = pick(reg, text="see project.debug")
    assert ids(named.chosen)[0] == "global.debug" and "project.debug" in ids(named.chosen)
    reg = build(tmp_path, {"project.debug": {"overrides": "global.debug", "mode": "replace"}})
    got = pick(reg, capabilities=needs)
    assert ids(got.chosen) == [
        "project.debug",
    ] or ids(got.chosen) == ["project.debug", "engineering.debug"]
    assert reason(got, "global.debug") == "replaced by project.debug"


def test_conflicts_need_a_resolution_unless_optional(tmp_path):
    skills = {
        "global.tabs": {"rules": {"indent": "tabs"}, **API},
        "global.spaces": {"rules": {"indent": "spaces"}, **API},
    }
    reg = build(tmp_path, skills, agents={"dev": {"skills": ["global.tabs", "global.spaces"]}})
    with pytest.raises(RegistryError, match=r"global.tabs.*global.spaces|global.spaces.*global.tabs"):
        pick(reg)
    with pytest.raises(RegistryError, match="resolutions: {indent: skill}"):
        pick(reg)
    got = pick(reg, project=config(resolutions={"indent": "global.spaces"}))
    assert got.settled == {"indent": "global.spaces"} and len(got.chosen) == 2
    got = pick(build(tmp_path, skills))  # both optional: the second is left out
    assert ids(got.chosen) == ["global.spaces"]
    assert "disagree on rule `indent`" in reason(got, "global.tabs")


def test_a_policy_is_never_settled_away(tmp_path):
    skills = {
        "global.safe": {"policy": True, "rules": {"secrets": "never"}},
        "global.loose": {"rules": {"secrets": "fine"}, **API},
    }
    reg = build(tmp_path, skills, agents={"dev": {"skills": ["global.safe"]}})
    got = pick(reg)
    assert ids(got.chosen) == ["global.safe"] and "contradicts the policy" in reason(got, "global.loose")
    with pytest.raises(RegistryError, match="contradicts the policy skill global.safe"):
        pick(reg, text="global.loose", project=config(resolutions={"secrets": "global.loose"}))
    reg = build(
        tmp_path,
        {"project.safe": {"overrides": "global.safe", "mode": "replace"}},
        {"dev": {"skills": ["global.safe"]}},
    )
    with pytest.raises(RegistryError, match="would replace the policy"):
        pick(reg)


def test_budget_keeps_required_then_fills_and_adds_references(tmp_path):
    ref = {"references": [{"path": "references/sql.md", "when": ["SQL", "*.sql"]}]}
    skills = {
        "global.must": {"_body": "- " + "m" * 200},
        "global.big": {"_body": "- " + "b" * 800, **API},
        "global.small": {"_files": {"references/sql.md": "s" * 40}, **ref, **API},
    }
    agents = {"dev": {"required_skills": ["global.must"], "skills": ["global.big"]}}
    reg = build(tmp_path, skills, agents)
    got = pick(reg, budget=100, text="write sql")
    assert ids(got.chosen) == ["global.must", "global.small"]
    assert "over the skill budget (" in reason(got, "global.big")
    assert got.chosen[1].references == ["references/sql.md"]
    assert got.estimated_tokens == sum(c.estimated_tokens for c in got.chosen) <= 100
    assert not pick(reg, budget=100, text="mysqlx").chosen[1].references
    assert pick(reg, budget=100, files=["db/a.SQL"]).chosen[1].references
    with pytest.raises(RegistryError, match="raise skill_budget_tokens"):
        pick(reg, budget=10)


# ---- the shipped definitions


@pytest.fixture(scope="module")
def shipped():
    return Registry.load(Settings(), root=Path(__file__).resolve().parents[1], strict=False)


def test_shipped_python_and_java_work(shipped):
    work = {"capabilities": ["backend.api"], "stack": ["python"], "text": "Add a login endpoint"}
    got = pick(shipped, "backend-dev", **work)
    assert ids(got.chosen) == ["global.secure-coding", "engineering.python-backend", "engineering.api-design"]
    assert sorted(ids(got.chosen) + ids(got.omitted)) == sorted(shipped.skills)
    assert "does not need" in reason(got, "global.debugging")
    java = pick(shipped, "backend-dev", **work | {"stack": ["java", "maven"]})
    assert ids(java.chosen) == ["global.secure-coding", "engineering.api-design"]
    assert reason(java, "engineering.python-backend") == "for python projects; this one is java, maven"


def test_shipped_planning_gets_nothing_and_triage_gets_debugging(shipped):
    plan = pick(shipped, "cto", capabilities=["requirements.analysis", "planning.delivery"])
    assert not plan.chosen and len(plan.omitted) == len(shipped.skills)
    assert ids(pick(shipped, "cto", capabilities=["qa.failure_analysis"]).chosen) == ["global.debugging"]


def test_shipped_choice_is_stable(shipped):
    first = pick(shipped, "backend-dev", stack=["python"], text="one")
    shipped.skills = dict(reversed(shipped.skills.items()))
    assert pick(shipped, "backend-dev", stack=["python"], text="two") == first
