import json

from conftest import GOOD, REVIEW_OK, TESTS, TRIAGE, finding, plan, task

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
