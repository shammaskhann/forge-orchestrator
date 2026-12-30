import json

import pytest

from forge.contract import Usage
from forge.db import DB
from forge.integrations.contract import (
    IntegrationError,
    IntegrationErrorCode,
    ModelInfo,
    ModelResponse,
)
from forge.integrations.usage import analytics, record_model_call

DAY1, DAY3 = "2026-12-01T10:00:00+00:00", "2026-12-03T10:00:00+00:00"
PRICED = ModelInfo(id="m", input_price=2, output_price=10)


@pytest.fixture
def db(tmp_path):
    db = DB(tmp_path / "forge.db")
    for n in (1, 2):
        db.insert("projects", id=n, name=f"p{n}", path=f"C:/p{n}", config="{}", created_at=DAY1)
    yield db
    db.close()


def workflow(db, run_id, status="delivered", project=1):
    db.insert(
        "workflow_runs", id=run_id, project_id=project, request="r", stage="report", status=status,
        base_sha="x", config="{}", created_at=DAY1, updated_at=DAY3,
    )  # fmt: skip


def attempt(db, run_id, status, tokens=None, *, key="k", engine="claude", at=DAY1, **kw):
    usage = {"usage_source": "unavailable"}
    if tokens:
        usage = {"input_tokens": tokens[0], "output_tokens": tokens[1], "usage_source": "cli_report"}
    db.insert(
        "agent_runs", run_id=run_id, stage="build", agent="dev", engine=engine, status=status,
        usage=json.dumps(usage), log_dir="l", started_at=at, idempotency_key=key,
        ended_at=at.replace(":00+", ":30+"), **kw,
    )  # fmt: skip


def response(**usage):
    return ModelResponse(provider_id="api", model="m", finish_reason="stop", usage=Usage(**usage))


def call(db, outcome, **kw):
    row = record_model_call(db, outcome, **kw)
    return db.one("SELECT * FROM model_calls WHERE id = ?", row)


def test_cost_from_the_users_price(db):
    used = response(input_tokens=1_000_000, output_tokens=100_000, usage_source="provider")
    row = call(db, used, info=PRICED)
    assert (row["cost"], row["currency"], row["provenance"]) == (3.0, "USD", "estimated")
    reported = response(input_tokens=5, output_tokens=5, estimated_usd=0.5, usage_source="provider")
    row = call(db, reported)
    assert (row["cost"], row["provenance"]) == (0.5, "provider")


def test_unknown_usage_stays_null(db):
    row = call(db, response(input_tokens=10, usage_source="provider"), info=PRICED)
    assert row["output_tokens"] is None and row["cost"] is None and row["provenance"] == "provider"
    failed = IntegrationError(code=IntegrationErrorCode.RATE_LIMIT, message="slow down")
    row = call(db, failed, provider_id="api", model="m")
    assert row["status"] == "failed" and row["input_tokens"] is None and row["cost"] is None
    assert row["provenance"] == "unavailable" and row["correlation_id"]
    with pytest.raises(ValueError):
        record_model_call(db, failed)


def test_nothing_recorded(db):
    empty = analytics(db, None)
    assert empty.tokens.input is None and empty.usd is None and empty.first_pass is None
    assert empty.tokens_per_delivery is None and empty.by_day == [] and empty.attempts == 0


def test_analytics(db):
    workflow(db, "a")
    workflow(db, "b", status="failed")
    workflow(db, "other", project=2)
    attempt(db, "a", "failed", (100, 10), error_kind="timeout")
    attempt(db, "a", "succeeded", (200, 20), at=DAY3)
    attempt(db, "b", "succeeded", None, engine="opencode")
    attempt(db, "other", "succeeded", (7, 7))
    call(db, response(input_tokens=1000, output_tokens=100, usage_source="provider"), run_id="a", info=PRICED)
    for decision, status, latency in (
        ("allowed", "succeeded", 10), ("allowed", "failed", 30), ("denied", "denied", None),
        ("preview", "preview", None),
    ):  # fmt: skip
        db.insert(
            "tool_invocations", correlation_id="c", integration_id="github", operation="o",
            decision=decision, status=status, actor="agent", project_id=1, run_id="a",
            arguments_hash="h", latency_ms=latency, started_at=DAY1,
        )  # fmt: skip

    got = analytics(db, "2026-11-30T00:00:00Z", project_id=1)
    assert (got.tokens.input, got.tokens.output, got.tokens.cached) == (1300, 130, None)
    assert got.unreported == 1 and got.attempts == 3
    assert got.usd == pytest.approx(0.003) and got.usd_reported == 1
    assert (got.first_pass, got.retry_rate) == (0.5, 0.5)
    assert got.accepted == pytest.approx(2 / 3)
    assert (got.delivered, got.finished) == (1, 2)
    assert got.tokens_per_delivery == 1430
    assert got.lost_seconds == {"timeout": 30}
    assert got.by_integration == [{"id": "github", "calls": 3, "failures": 1, "denied": 1, "latency_ms": 20}]
    engines = {e["id"]: e for e in got.by_engine}
    assert engines["opencode"]["input"] is None and engines["opencode"]["unreported"] == 1
    assert engines["claude"]["attempts"] == 2 and engines["claude"]["seconds"] == 60
    assert got.by_agent == [{"id": "dev", "attempts": 3, "accepted": 2}]
    days = {p.label: p.values for p in got.by_day}
    assert days["2026-12-01"]["opencode"] is None and days["2026-12-02"]["claude"] == 0
    assert days["2026-12-01"]["claude"] == 110

    attempt(db, "a", "running", None, key="k3")  # still at work: neither accepted nor refused
    got = analytics(db, "2026-11-30T00:00:00Z", project_id=1)
    assert got.by_agent == [{"id": "dev", "attempts": 3, "accepted": 2}]
    assert {e["id"]: e["attempts"] for e in got.by_engine}["claude"] == 2
    db.run("DELETE FROM agent_runs WHERE idempotency_key = 'k3'")

    attempt(db, "a", "succeeded", None, key="k2")
    assert analytics(db, None, project_id=1).tokens_per_delivery is None
    later = analytics(db, "2026-12-02T00:00:00+00:00", project_id=1)
    assert later.attempts == 1 and later.first_pass is None  # the retry is not a first try


def test_estimated_counts_are_not_added_up(db):
    workflow(db, "a")
    call(db, response(input_tokens=9, output_tokens=9, usage_source="estimated"), run_id="a", info=PRICED)
    got = analytics(db, None)
    assert got.tokens.input is None and got.unreported == 1 and got.usd is None
