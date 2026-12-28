import sys
import types

import pytest
from typer.testing import CliRunner

from forge.adapters.fake import Fake
from forge.cli import app

SECRET = "sk-ant-api03-" + "a1B2c3D4e5" * 4


@pytest.fixture
def cli(env, monkeypatch):
    writers = {"claude": True, "opencode": True, "antigravity": False}
    fakes = {name: Fake(env.settings, name, can_write) for name, can_write in writers.items()}
    for module in ("forge.cli", "forge.engine"):
        monkeypatch.setattr(f"{module}.all_adapters", lambda settings: fakes)

    def invoke(*args, code=0, **kw):
        result = CliRunner().invoke(app, list(args), **kw)
        assert result.exit_code == code, (result.output, result.exception)
        return result.output

    return invoke


def limited_run(env):
    """A run whose first coder hits its usage limit, so the fallback engine does the work."""
    env.script(backend_dev=[{"error": f"usage limit reached, token {SECRET}"}])
    env.script("opencode")
    env.script("antigravity")  # reviews, while claude waits out its limit
    run_id, status = env.to_delivery()
    assert status == "waiting", env.said
    return run_id


def old_row(env, run_id):
    """An attempt as stored before milestone 2: no uuid, result, gates or decision, flat usage keys."""
    env.db.insert(
        "agent_runs", run_id=run_id, stage="plan", agent="cto", engine="claude", status="succeeded",
        log_dir="", started_at="2026-01-01T00:00:00+00:00", ended_at="2026-01-01T00:00:05+00:00",
        usage='{"input_tokens": 7, "cache_read_input_tokens": 3, "plan_five_hour": 0.5}',
    )  # fmt: skip


def test_engines_shows_health_and_routing(env, cli):
    out = cli("engines")
    assert "claude (model default)" in out and "installed: yes" in out and "edits files" in out
    assert "backend-dev [code_implementation]: claude (preferred)" in out
    assert "antigravity skipped: not installed" in out  # it has no script


def test_metrics_never_shows_unknown_tokens_as_zero(env, cli):
    assert "No agent has run yet" in cli("metrics")
    run_id, _ = env.to_delivery()
    out = cli("metrics", run_id)
    assert "not reported" in out and "accepted first try" in out and "tokens cached" in out
    assert "overall" in cli("metrics")


def test_metrics_and_events_of_a_run_that_fell_back(env, cli):
    run_id = limited_run(env)
    out = cli("metrics", run_id)
    assert "opencode" in out and "lost: usage" in out and "rate_limit" not in out
    out = cli("events", run_id)
    assert "backend-dev on claude: usage limit reached" in out and "run.succeeded" in out
    assert "next: The usage limit was reached. Switching to another engine." in out
    assert "gate process: FAILED" in out and SECRET not in out


def test_old_rows_still_show(env, cli):
    run_id = env.start()
    old_row(env, run_id)
    assert "no events were recorded" in cli("events", run_id)
    assert "7" in cli("metrics", run_id)


def test_unknown_run_is_an_error(env, cli):
    for command in ("events", "metrics"):
        cli(command, "nope", code=1)


def test_bench_asks_first(env, cli, monkeypatch):
    calls = []
    stub = types.ModuleType("forge.bench")
    stub.run_bench = lambda settings, **kw: calls.append(kw)
    monkeypatch.setitem(sys.modules, "forge.bench", stub)
    assert "quota" in cli("bench", input="n\n", code=1) and calls == []
    cli("bench", "--yes", "--only", "a,b", "--only", "c", "--engine", "claude")
    assert calls[0]["only"] == ["a", "b", "c"] and calls[0]["engine"] == "claude"


def test_clean_logs_removes_only_logs_of_finished_runs(env, cli):
    assert "No log files" in cli("clean-logs")
    run_id, _ = env.to_delivery()
    logs = list((env.home / "runs" / run_id).glob("*/agent.out"))
    assert logs
    cli("clean-logs", "--days", "0")
    assert logs[0].exists()  # still waiting for the user
    env.db.run("UPDATE workflow_runs SET status = 'delivered' WHERE id = ?", run_id)
    assert f"from 1 runs: {run_id}" in cli("clean-logs", "--days", "0")
    assert not logs[0].exists() and (env.home / "runs" / run_id / "report.md").exists()
