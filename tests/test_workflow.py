import asyncio
import json
import sys

import pytest
from conftest import DEFAULT_PLAN, GOOD, REVIEW_OK, TESTS, TRIAGE, finding, plan, task

from forge.checks import run_checks
from forge.config import Check, ProjectConfig, load_project
from forge.validate import proven_by_checks
from forge.workspace import DELETE

BAD = {"write": {"src/app.py": "BAD\n"}, "text": "x"}


def test_request_to_merged_delivery(env):
    env.script("antigravity")
    run_id, status = env.to_delivery()
    assert status == "waiting" and env.run(run_id)["stage"] == "delivery"
    assert env.branch_file(run_id, "src/app.py") == "GOOD\n"
    assert not (env.repo / "src").exists()  # main untouched until --merge
    text = (env.home / "runs" / run_id / "report.md").read_text("utf-8")
    assert "independent of the author" in text and "c: passed" in text
    assert env.approve(run_id, merge=True) == "delivered"
    assert (env.repo / "src/app.py").read_text() == "GOOD\n"
    assert env.git("worktree", "list").count("\n") == 1


def test_tester_and_reviewer_do_not_see_the_developers_summary(env):
    env.script("antigravity")
    env.script(cto=[plan(task("api", "backend-dev"), task("tests", "test-engineer", ["api"]))])
    env.to_delivery()
    prompts = {x["agent"]: x["prompt"] for x in env.log()}
    assert "DEV-SUMMARY" not in prompts["test-engineer"] + prompts["code-reviewer"]
    assert "r1" in prompts["test-engineer"]


def test_review_by_the_authors_engine_is_reported(env):
    run_id, _ = env.to_delivery()  # only one engine is installed
    assert "NOT independent" in (env.home / "runs" / run_id / "report.md").read_text("utf-8")


def test_failed_checks_are_fixed(env):
    env.script(
        backend_dev=[BAD, GOOD], cto=[plan(task("api", "backend-dev"), task("t", "test-engineer")), TRIAGE]
    )
    run_id, status = env.to_delivery()
    assert status == "waiting" and env.run(run_id)["fix_round"] == 1
    assert env.branch_file(run_id, "src/app.py") == "GOOD\n"


def test_failing_checks_stop_after_two_fix_rounds(env):
    bad = [{"write": {"src/app.py": f"BAD{i}\n"}, "text": "x"} for i in range(5)]
    env.script(backend_dev=bad, cto=[plan(task("api", "backend-dev"), task("t", "test-engineer")), TRIAGE])
    run_id, status = env.to_delivery()
    assert status == "blocked" and env.run(run_id)["fix_round"] == 2
    assert len(env.tries("backend-dev")) == 3
    assert not (env.home / "runs" / run_id / "report.md").exists()


def test_serious_findings_are_fixed_and_minor_ones_reported(env):
    env.script(
        code_reviewer=[finding("major", "tests"), finding("minor")],
        test_engineer=[TESTS, {"write": {"tests/test_app.py": "def test_more(): pass\n"}, "text": "x"}],
    )
    run_id, status = env.to_delivery()
    assert status == "waiting"
    assert "test_more" in env.branch_file(run_id, "tests/test_app.py")
    assert "bug" in (env.home / "runs" / run_id / "report.md").read_text("utf-8")


def test_unmet_criterion_counts_as_serious(env):
    unmet = json.loads(json.dumps(REVIEW_OK))
    unmet["data"]["criteria_not_met"] = ["c1"]
    again = {"write": {"src/app.py": "GOOD v2\n"}, "text": "x"}
    env.script(code_reviewer=[unmet, REVIEW_OK], backend_dev=[GOOD, again])
    run_id, _ = env.to_delivery()
    assert env.run(run_id)["fix_round"] == 1


def test_a_check_that_passed_is_not_unmet_because_the_reviewer_could_not_run_it(env):
    command = " ".join(load_project(env.repo).checks[0].command)
    planned, unmet = json.loads(json.dumps(DEFAULT_PLAN)), json.loads(json.dumps(REVIEW_OK))
    planned["data"]["acceptance_criteria"] = ["c1", f"`{command}` passes."]
    unmet["data"]["criteria_not_met"] = [f"{command} passes - not run by this reviewer"]
    env.script(cto=[planned], code_reviewer=[unmet])
    run_id, status = env.to_delivery()
    assert status == "waiting" and env.run(run_id)["fix_round"] == 0


def test_only_a_plain_command_criterion_is_settled_by_a_check():
    command, note = "uv run pytest -q", "uv run pytest -q passes - not run by this reviewer"
    wider = "`uv run pytest -q` passes and covers logins"
    assert proven_by_checks(note, ["`uv run pytest -q` passes."], [command])
    assert not proven_by_checks(note, ["`uv run pytest -q` passes."], [])  # the check did not pass
    assert not proven_by_checks(wider, [wider], [command])
    assert not proven_by_checks("titles are escaped", ["titles are escaped"], [command])


def test_open_questions_pause_until_answered(env):
    parts = task("api", "backend-dev"), task("t", "test-engineer")
    env.script(cto=[plan(*parts, questions=["which db?"]), plan(*parts)])
    run_id = env.start()
    assert env.drive(run_id) == "waiting"
    assert env.orc().pending(run_id)["kind"] == "questions"
    assert env.approve(run_id, "sqlite") == "waiting"
    assert env.orc().pending(run_id)["kind"] == "plan"
    assert "sqlite" in env.log()[-1]["prompt"]


def test_rejected_plan_is_redone_with_feedback(env):
    run_id = env.start()
    env.drive(run_id)
    env.orc().reject(run_id, "simpler please")
    assert env.drive(run_id) == "waiting"
    assert "simpler please" in env.log()[-1]["prompt"]


def test_rejected_delivery_updates_code_and_tests_and_reaches_the_reviewer(env):
    revision = {"code_instructions": "rename", "test_instructions": "cover it", "docs_instructions": ""}
    env.script(
        cto=[plan(task("api", "backend-dev"), task("t", "test-engineer")), {"data": revision}],
        backend_dev=[GOOD, {"write": {"src/app.py": "GOOD v2\n"}, "text": "x"}],
        test_engineer=[TESTS, {"write": {"tests/test_app.py": "def test_renamed(): pass\n"}, "text": "x"}],
    )
    run_id, _ = env.to_delivery()
    env.db.update("workflow_runs", run_id, fix_round=2)
    env.orc().reject(run_id, "rename it")
    assert env.drive(run_id) == "waiting"
    assert env.branch_file(run_id, "src/app.py") == "GOOD v2\n"
    assert "test_renamed" in env.branch_file(run_id, "tests/test_app.py")
    assert env.run(run_id)["fix_round"] == 1
    assert "Delivery rejected: rename it" in (env.home / "runs" / run_id / "report.md").read_text("utf-8")
    last_review = [x for x in env.log() if x["agent"] == "code-reviewer"][-1]["prompt"]
    assert "rename it" in last_review and "override the requirements" in last_review


def test_checks_failing_before_any_change_are_reported_to_user_and_planner(env):
    run_id = env.start()
    env.drive(run_id)
    assert any("already failing before any change: c" in s for s in env.said)
    assert "app.py is not GOOD" in env.log()[0]["prompt"]


ABSENT = {"name": "maven", "command": ["no-such-build-tool", "verify"]}


def test_missing_program_stops_before_any_agent_and_resume_uses_corrected_settings(env):
    good = load_project(env.repo)
    env.write_config(ABSENT)
    env.commit()
    run_id = env.start()
    assert env.drive(run_id) == "blocked"
    assert "no-such-build-tool" in env.run(run_id)["reason"] and not env.tries("cto")
    env.db.run("UPDATE projects SET config = ?", good.model_dump_json())
    env.orc().prepare_resume(run_id)
    assert env.drive(run_id) == "waiting" and env.approve(run_id) == "waiting"


def test_program_that_disappears_later_is_never_given_to_a_developer(env):
    run_id = env.start()
    env.drive(run_id)
    cfg = load_project(env.repo).model_copy(update={"checks": [Check(**ABSENT)]})
    env.db.update("workflow_runs", run_id, config=cfg.model_dump_json())
    assert env.approve(run_id) == "blocked"
    assert len(env.tries("cto")) == 1 and len(env.tries("backend-dev")) == 1


def test_resume_checks_again_instead_of_repeating_an_impossible_fix(env):
    """A real run: the only fix was in forge.yaml, so every attempt was rejected, also after Resume."""
    nothing = {"write": {}, "text": "the fix is in forge.yaml"}
    env.script(
        cto=[plan(task("api", "backend-dev"), task("t", "test-engineer")), TRIAGE],
        backend_dev=[BAD, {"write": {"forge.yaml": "x"}, "text": "x"}, nothing],
    )
    env.script("opencode", backend_dev=[nothing])
    run_id, status = env.to_delivery()
    assert status == "blocked"
    assert {r["error_kind"] for r in env.tries("backend-dev")[1:]} == {"scope", "evidence"}
    passing = Check(name="c", command=[sys.executable, "-c", ""])
    cfg = load_project(env.repo).model_copy(update={"checks": [passing]})
    env.db.run("UPDATE projects SET config = ?", cfg.model_dump_json())
    tries = len(env.tries("backend-dev"))
    env.orc().prepare_resume(run_id)
    assert env.drive(run_id) == "waiting" and len(env.tries("backend-dev")) == tries
    assert env.db.one("SELECT status FROM tasks WHERE kind = 'fix'")["status"] == "skipped"


@pytest.mark.parametrize("tool", ["mvn", "./mvnw"])
def test_the_projects_own_wrapper_is_used(tmp_path, monkeypatch, tool):
    monkeypatch.setattr("forge.checks.program", lambda name: None)  # not installed on this PC
    (tmp_path / "mvnw").write_text("#!/bin/sh\nexit 0\n")
    (tmp_path / "mvnw").chmod(0o755)
    (tmp_path / "mvnw.cmd").write_text("@exit /b 0\n")
    cfg = ProjectConfig(name="p", checks=[Check(name="m", command=[tool, "-q", "verify"])])
    [result] = asyncio.run(run_checks(cfg, tmp_path, tmp_path / "log", lambda: False))
    assert result.passed, result.detail


def test_standard_test_folders_count_even_if_the_project_lists_only_tests(env):
    (env.repo / "pom.xml").write_text("<project/>")
    env.commit()
    env.script(test_engineer=[{"write": {"src/test/java/AppTests.java": "class A {}\n"}, "text": "t"}])
    run_id, status = env.to_delivery()
    assert status == "waiting" and len(env.tries("test-engineer")) == 1
    assert env.branch_file(run_id, "src/test/java/AppTests.java")


def test_agents_can_delete_files_only_inside_their_role(env):
    (env.repo / "tests").mkdir()
    (env.repo / "tests/test_old.py").write_text("def test(): pass\n")
    env.commit()
    gone = DELETE + "\n"
    env.script(
        test_engineer=[
            {"write": {"tests/test_old.py": gone, "README.md": gone}, "text": "t"},
            {"write": {"tests/test_old.py": gone}, "text": "t"},
        ]
    )
    run_id, status = env.to_delivery()
    assert status == "waiting"
    assert [r["status"] for r in env.tries("test-engineer")] == ["failed", "succeeded"]
    files = env.git("ls-tree", "-r", "--name-only", f"forge/{run_id}").split()
    assert "README.md" in files and "tests/test_old.py" not in files
