import json
import os

import pytest

from forge.bench_workflow import Result, kpis, markdown, measure, run
from forge.db import DB


def test_kpi_arithmetic(tmp_path):
    db = DB(tmp_path / "forge.db")
    at = "2026-01-01T00:00:{:02}+00:00"
    db.insert("projects", id=1, name="p", path="p", config="{}", created_at=at.format(0))
    for run_id in ("r1", "r2"):
        db.insert(
            "workflow_runs", id=run_id, project_id=1, request="x", stage="delivery", status="delivered",
            base_sha="s", config="{}", created_at=at.format(0), updated_at=at.format(0),
        )  # fmt: skip

    def task(run_id, key, status, kind="build"):
        return db.insert(
            "tasks", run_id=run_id, key=key, kind=kind, title=key, description="", agent="a",
            acceptance="[]", status=status,
        )  # fmt: skip

    def attempt(run_id, task_id, status, tokens=(10, 1), error=None):
        usage = tokens and json.dumps({"input_tokens": tokens[0], "output_tokens": tokens[1]})
        db.insert(
            "agent_runs", run_id=run_id, task_id=task_id, stage="build", agent="a", engine="claude",
            status=status, error_kind=error, usage=usage, log_dir="", started_at=at.format(0),
        )  # fmt: skip

    def moved(run_id, second, before, after):
        db.insert(
            "events", run_id=run_id, at=at.format(second), kind="audit", message="",
            type=f"workflow_{after}", payload=json.dumps({"before": before, "after": after}),
        )  # fmt: skip

    good, retried = task("r1", "good", "succeeded"), task("r1", "retried", "succeeded")
    task("r1", "never", "skipped")
    attempt("r1", None, "succeeded")  # planning has no task, but its tokens count
    attempt("r1", good, "succeeded")
    attempt("r1", retried, "failed", error="quota")
    attempt("r1", retried, "succeeded")
    crashed = task("r2", "crashed", "succeeded")
    attempt("r2", crashed, "interrupted", tokens=None)
    attempt("r2", crashed, "succeeded")
    moved("r1", 0, "draft", "running")
    moved("r1", 5, "running", "waiting")
    moved("r1", 50, "waiting", "running")  # the wait for the user is left out
    moved("r1", 52, "running", "waiting")

    counts = measure(db)
    db.close()
    k = kpis([Result("x", "x", "delivered", "delivered", [], counts)])
    assert k["task_first_pass_success"] == 1 / 3 and k["final_acceptance_rate"] == 3 / 4
    assert k["retry_rate"] == 2 / 3 and k["retries_by_failure"] == {"interrupted": 1, "quota": 1}
    assert k["known_tokens"] == 55 and k["unknown_usage_attempts"] == 1
    assert k["tokens_per_accepted_task"] == 22  # r2 has a gap, so only r1: 44 tokens over 2 tasks
    assert counts["seconds"] == [7.0, 0.0]
    assert k["recovery_correctness"] == 1 and k["human_intervention_rate"] == 0


def test_two_scenarios(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_HOME", str(tmp_path / "home"))
    report = run(only=["success", "parallel"], say=lambda message: None)
    success, parallel = report.scenarios
    assert report.ok, [r.problems for r in report.scenarios]
    assert os.environ["FORGE_HOME"] == str(tmp_path / "home")
    assert not list((tmp_path / "home").iterdir())  # the throwaway folders are gone
    assert success.counts["unknown_attempts"] == 0
    assert all(h["sent"] <= h["full"] for h in success.handoffs)
    # An engine that reports nothing gives no figure, never a zero or an estimate.
    k = kpis([parallel])
    assert k["unknown_usage_attempts"] == k["attempts"] and k["tokens_per_accepted_task"] is None
    assert "| Tokens per accepted task (scripted, runs with no unknown) | unknown |" in markdown(
        report.__class__([parallel], 1.0)
    )


def test_unknown_scenario_is_refused():
    with pytest.raises(ValueError, match="no scenario"):
        run(only=["nope"])
