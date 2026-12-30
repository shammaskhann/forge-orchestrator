"""Workflow templates: who may do what in each kind of work, and how one is chosen."""

import asyncio
import sys

import pytest
import yaml
from conftest import REVIEW_OK, TESTS, TRIAGE, finding, plan, task
from fake_models import chat, serve

from forge import templates
from forge.integrations.hub import Integrations

DOCS = {"write": {"docs/ONBOARDING.md": "# How it works\n"}, "text": "docs"}


def start(env, request="build it", template=None):
    env.db.run("DELETE FROM projects WHERE id = 1 AND NOT EXISTS (SELECT 1 FROM workflow_runs)")
    run_id = env.start()
    if request != "build it" or template:
        env.db.run("UPDATE workflow_runs SET status = 'cancelled' WHERE id = ?", run_id)
        project = env.db.one("SELECT * FROM projects")
        run_id = env.orc().create_run(project, request, template=template)
    return run_id


def test_every_template_loads_and_all_nine_are_there():
    found = templates.load()
    assert set(found) == {
        "feature", "bug-fix", "refactor", "dependency-upgrade", "tests", "documentation", "onboarding", "review",
        "release-readiness",
    }  # fmt: skip
    assert {t.id for t in found.values() if t.open} == {
        "feature",
        "bug-fix",
        "refactor",
        "dependency-upgrade",
    }


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Fix the crash when the list is empty", "bug-fix"),
        ("Add a search box", "feature"),
        ("Upgrade the packages to their newest version", "dependency-upgrade"),
        ("Refactor and simplify the parser", "refactor"),
        ("Please review the code", None),  # only the user may choose work that changes no code
        ("مرحبا", None),
    ],
)
def test_the_words_of_a_request_choose_only_open_templates(text, expected):
    assert templates.by_words(text, templates.load())[0] == expected


def test_a_run_gets_a_template_and_remembers_its_version(env):
    run_id = start(env, "Fix the crash")
    assert env.drive(run_id) == "waiting", env.said
    assert env.run(run_id)["template"] == templates.get("bug-fix").stamp
    prompt = next(r for r in env.log() if r["agent"] == "cto")["prompt"]
    assert "Correct the cause, not its symptom" in prompt


def test_a_docs_only_workflow_gives_no_task_to_a_developer(env):
    env.script(
        cto=[plan(task("guide", "backend-dev")), plan(task("guide", "technical-writer"))],
        technical_writer=[DOCS],
    )
    env.write_config({"name": "c", "command": [sys.executable, "-c", "pass"]})
    env.commit()
    run_id = start(env, template="onboarding")
    assert env.drive(run_id) == "waiting", env.said  # the first plan was refused, the second is fine
    assert env.approve(run_id) == "waiting", env.said
    assert {
        t["agent"] for t in env.db.all("SELECT agent FROM tasks WHERE run_id = ? AND kind = 'build'", run_id)
    } == {"technical-writer"}
    assert "How it works" in env.branch_file(run_id, "docs/ONBOARDING.md")
    planner = [r for r in env.log() if r["agent"] == "cto"][0]["prompt"]
    assert (
        "Test tasks" not in planner
        and "backend-dev" not in planner.split("Agents that can be given a task")[1]
    )


def test_findings_about_code_go_to_the_writer_when_code_may_not_change(env):
    env.script(
        cto=[plan(task("guide", "technical-writer"))], technical_writer=[DOCS, DOCS | {"write": {"docs/x.md": "y"}}],
        code_reviewer=[finding(area="code"), REVIEW_OK],
    )  # fmt: skip
    env.write_config({"name": "c", "command": [sys.executable, "-c", "pass"]})
    env.commit()
    run_id = start(env, template="review")
    env.drive(run_id)
    assert env.approve(run_id) == "waiting", env.said
    assert [t["agent"] for t in env.db.all("SELECT agent FROM tasks WHERE kind = 'fix'")] == [
        "technical-writer"
    ]


def test_a_tests_only_workflow_stops_when_the_code_is_wrong(env):
    env.script(cto=[plan(task("cover", "test-engineer")), TRIAGE], test_engineer=[TESTS])
    run_id = start(env, template="tests")  # the project's check fails until src/app.py is GOOD
    env.drive(run_id)
    assert env.approve(run_id) == "blocked"
    assert "may not change" in env.run(run_id)["reason"]


def test_an_unknown_template_starts_nothing(env):
    env.start()
    with pytest.raises(templates.TemplateError, match="no workflow template"):
        env.orc().create_run(env.db.one("SELECT * FROM projects"), "x", template="deploy")
    assert env.db.one("SELECT COUNT(*) n FROM workflow_runs")["n"] == 1


def test_a_template_of_the_user_can_limit_the_tools(env):
    folder = env.home / "workflows"
    folder.mkdir()
    (folder / "quiet.yaml").write_text(
        yaml.safe_dump({"id": "quiet", "name": "Quiet", "description": "d", "tools": []})
    )
    run_id = start(env, template="quiet")
    assert env.run(run_id)["tools"] == "[]"
    (folder / "quiet.yaml").write_text("id: other\nname: x\ndescription: y\n")
    with pytest.raises(templates.TemplateError, match="must match the file name"):
        templates.load()


# ---- asking a model


@pytest.fixture
def models(env):
    server = serve()
    folder = env.home / "integrations"
    folder.mkdir()
    definition = {
        "id": "small", "kind": "model_provider", "adapter": "openai_compatible", "endpoint": server.url,
        "settings": {"local": True}, "enabled": True, "models": [{"id": "tiny", "quality": "economy"}],
    }  # fmt: skip
    (folder / "small.yaml").write_text(yaml.safe_dump(definition))
    yield server
    server.release.set()
    server.shutdown()
    server.server_close()


def choose(env, text):
    run_id = env.start()
    hub = Integrations(env.db, env.settings)
    hub.refresh()

    async def go():
        try:
            return await templates.choose(text, hub, env.db, run_id)
        finally:
            await hub.close()

    return asyncio.run(go())


def test_a_small_model_sorts_a_request_whose_words_say_nothing(env, models):
    models.answers = [(200, chat("refactor", usage={"prompt_tokens": 40, "completion_tokens": 2}), {})]
    chosen, why = choose(env, "password=hunter2hunter2 مرحبا")
    assert (chosen.id, why) == ("refactor", "small/tiny sorted the request")
    call = env.db.one("SELECT * FROM model_calls")
    assert (call["provider_id"], call["status"], call["input_tokens"]) == ("small", "succeeded", 40)
    assert env.db.one("SELECT chosen FROM routing_decisions")["chosen"] == "small/tiny"
    assert "hunter2" not in str(models.requests)


def test_clear_words_cost_no_model_call(env, models):
    assert choose(env, "Fix the crash")[0].id == "bug-fix"
    assert models.requests == []


@pytest.mark.parametrize("answer", [(500, {"error": {"message": "down"}}, {}), (200, chat("review"), {})])
def test_a_failing_or_disobedient_model_leaves_the_usual_workflow(env, models, answer):
    models.answers = [answer]
    chosen, why = choose(env, "مرحبا")
    assert chosen.id == "feature" and "usual" in why
