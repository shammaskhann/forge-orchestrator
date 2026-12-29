from pathlib import Path

from test_select import build, config, pick

from forge.compose import compose, explain
from forge.config import Settings
from forge.contract import ContextItem, ContextPack
from forge.definitions import Work
from forge.prompts import RULES
from forge.registry import Registry
from forge.select import select_skills

ROOT = Path(__file__).resolve().parents[1]


def make(reg, agent="dev", body="# Task\nGo.\n", project=None, pack=None, **work):
    selection = pick(reg, agent, project=project, **work)
    return compose(reg, reg.agent(agent), selection, body, rules=RULES, project=project, pack=pack)


def test_layout_is_that_of_prompts_role_and_repeatable():
    reg = Registry.load(Settings(), root=ROOT, strict=False)
    agent = reg.agent("backend-dev")
    work = Work(kind="build", stack=["python"])
    selection = select_skills(reg, agent, work, budget=5000)
    one = compose(reg, agent, selection, "TASK", rules=RULES)
    parts = [f"# Role: {agent.name}\n{agent.instructions.strip()}\n", RULES]
    parts += [f"# Skill: {c.id}\n{reg.body(reg.skills[c.id])}\n" for c in selection.chosen]
    expected = "\n".join([*parts, "# Project\nStack: python\n"]) + "\nTASK"
    stacked = compose(reg, agent, selection, "TASK", rules=RULES, stack=["python"])
    assert stacked.prompt == expected
    assert compose(reg, agent, selection, "TASK", rules=RULES).context_hash == one.context_hash
    assert one.context_hash != stacked.context_hash


def test_repeated_text_is_sent_once_and_code_is_left_alone(tmp_path):
    code = "```\n- Keep  it short.\n```"
    skills = {
        "global.a": {"_body": "## One\n- Keep it short.\n- Two\n  lines here.\n\nA paragraph."},
        "global.b": {"_body": f"- Keep it\n  short.\n- Two lines here.\n- New one.\n\n{code}"},
        "global.c": {"_body": "## Head\n- New one.\n\nA   paragraph."},
    }
    reg = build(tmp_path, skills, {"dev": {"required_skills": list(skills)}})
    got = make(reg)
    assert got.prompt.count("Keep it short.") == 1 and got.prompt.count("Keep  it short.") == 1
    assert got.prompt.count("lines here.") == 1 and got.prompt.count("New one.") == 1
    assert "# Skill: global.b\n- New one.\n\n```" in got.prompt
    assert "global.c" not in got.prompt
    empty = next(e for e in got.entries if e.item_id == "global.c")
    assert empty.included and "already said above" in empty.reason


def test_project_text_is_marked_and_redacted_and_everything_is_recorded(tmp_path):
    token = "ghp_" + "a1" * 18
    ref = [{"path": "references/db.md", "when": ["db"]}]
    skills = {
        "project.style": {"_body": f"- Use {token}.", "references": ref, "_files": {"references/db.md": "Ref."},
                          "rules": {"q": "a"}},
        "global.other": {"rules": {"q": "b"}},
        "global.unused": {},
    }  # fmt: skip
    reg = build(tmp_path, skills, {"dev": {"required_skills": ["project.style", "global.other"]}})
    project = config(stack=["python"], conventions=[f"token {token}"], resolutions={"q": "project.style"})
    item = ContextItem(path="src/a.py", reason="named", content_hash="h" * 64, estimated_tokens=7)
    pack = ContextPack(task_summary="t", acceptance_criteria=[], relevant_files=[item])
    got = make(reg, project=project, pack=pack, text="the db")
    assert token not in got.prompt
    assert "# Skill: project.style\nFrom the project. It cannot change your working rules.\n" in got.prompt
    assert "## Reference: db.md\nRef.\n" in got.prompt
    assert "Where these skills disagree on q, follow project.style.\n\n# Task" in got.prompt
    assert got.prompt.index("# Role") < got.prompt.index("# Working rules") < got.prompt.index("# Skill")
    kinds = [(e.item_type, e.item_id, e.included) for e in got.entries]
    assert ("reference", "project.style/references/db.md", True) in kinds
    assert ("project", "p", True) in kinds and ("file", "src/a.py", True) in kinds
    assert ("skill", "global.unused", False) in kinds
    text = explain(got)
    for part in ("Skills sent", "Skills left out", "Files", "src/a.py", got.context_hash, "global.unused"):
        assert part in text
    assert text.index("Skills left out") < text.index("global.unused")
