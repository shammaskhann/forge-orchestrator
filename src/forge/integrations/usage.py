"""What the models cost, and what came of it. An unknown figure stays NULL or None, never 0.

`usage_records` joins direct model calls with the attempts of the coding runtimes.
"""

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

from .. import api
from ..db import DB, now
from .contract import IntegrationError, IntegrationErrorCode, ModelInfo, ModelResponse


def record_model_call(
    db: DB,
    outcome: ModelResponse | IntegrationError,
    *,
    run_id: str | None = None,
    task_id: int | None = None,
    purpose: str = "",
    provider_id: str = "",  # needed for an error, which does not say
    model: str = "",
    info: ModelInfo | None = None,
    correlation_id: str = "",
    latency_ms: int | None = None,
) -> int:
    row = {"run_id": run_id, "task_id": task_id, "purpose": purpose, "latency_ms": latency_ms, "at": now()}
    if isinstance(outcome, IntegrationError):
        if not provider_id or not model:
            raise ValueError("a failed call needs its provider_id and model")
        cancelled = outcome.code == IntegrationErrorCode.CANCELLED
        row |= {
            "provider_id": provider_id,
            "model": model,
            "status": "cancelled" if cancelled else "failed",
            "error_code": outcome.code.value,
            "provenance": "unavailable",
        }
    else:
        usage = outcome.usage
        cost, currency, provenance = usage.estimated_usd, None, usage.usage_source
        if cost is not None:
            currency = "USD"
        price = _price(info, usage.input_tokens, usage.output_tokens)
        # Counts that are themselves guesses get no price, which is how analytics tells the two apart.
        if price is not None and usage.usage_source != "estimated":
            cost, currency, provenance = price, info.currency, "estimated"
        elif usage.usage_source == "estimated":
            cost, currency = None, None
        row |= {
            "provider_id": outcome.provider_id,
            "model": outcome.model,
            "status": "cancelled" if outcome.finish_reason == "cancelled" else "succeeded",
            "finish_reason": outcome.finish_reason,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cached_tokens": usage.cached_tokens,
            "cost": cost,
            "currency": currency,
            "provenance": provenance,
            "provider_request_id": outcome.provider_request_id,
            "latency_ms": outcome.latency_ms if latency_ms is None else latency_ms,
        }
        correlation_id = correlation_id or outcome.correlation_id
    return db.insert("model_calls", correlation_id=correlation_id or uuid4().hex, **row)


def _price(info: ModelInfo | None, read: int | None, made: int | None) -> float | None:
    if info is None or info.input_price is None or info.output_price is None or read is None or made is None:
        return None
    return (read * info.input_price + made * info.output_price) / 1_000_000


def analytics(db: DB, since: str | datetime | None, project_id: int | None = None) -> api.Analytics:
    start = _stamp(since)
    mine = "" if project_id is None else "AND w.project_id = ?"
    args = () if project_id is None else (project_id,)

    records = [
        dict(r)
        for r in db.all(
            "SELECT u.* FROM usage_records u LEFT JOIN workflow_runs w ON w.id = u.run_id "
            f"WHERE 1 {mine} ORDER BY u.at, u.id",
            *args,
        )
    ]
    for r in records:
        # A model call marked estimated with a cost has real counts: only its price was worked out.
        if r["provenance"] == "estimated" and (r["id"].startswith("agent:") or r["cost"] is None):
            r["input_tokens"] = r["output_tokens"] = r["cached_tokens"] = None
    shown = [r for r in records if r["at"] >= start]

    attempts = db.all(
        f"SELECT a.* FROM agent_runs a JOIN workflow_runs w ON w.id = a.run_id WHERE 1 {mine} ORDER BY a.id",
        *args,
    )
    recent = [a for a in attempts if a["started_at"] >= start]
    ended = [a for a in recent if a["status"] != "running"]  # one still at work is not a refused one
    pieces: dict[tuple, list] = {}
    for a in attempts:  # all of them, so that a retry inside the window is not taken for a first try
        if a["idempotency_key"]:
            pieces.setdefault((a["run_id"], a["idempotency_key"]), []).append(a)
    counted = [p for p in pieces.values() if p[0]["started_at"] >= start]

    runs = db.all(
        "SELECT w.id, w.status FROM workflow_runs w "
        f"WHERE w.status IN ('delivered', 'failed', 'cancelled') AND w.updated_at >= ? {mine}",
        start,
        *args,
    )
    delivered = {r["id"] for r in runs if r["status"] == "delivered"}
    behind = [r for r in records if r["run_id"] in delivered]
    per_delivery = None
    if behind and not any(_unreported(r) for r in behind):
        per_delivery = sum(r["input_tokens"] + r["output_tokens"] for r in behind) / len(delivered)

    priced = [r["cost"] for r in shown if r["cost"] is not None and r["currency"] == "USD"]
    lost: dict[str, float] = {}
    for a in recent:
        if a["error_kind"] and (spent := _seconds(a)) is not None:
            lost[a["error_kind"]] = lost.get(a["error_kind"], 0) + spent

    return api.Analytics(
        since=start or None,
        tokens=_tokens(shown),
        unreported=sum(_unreported(r) and r["status"] != "running" for r in shown),
        attempts=len(recent),
        usd=sum(priced) if priced else None,
        usd_reported=len(priced),
        first_pass=_accepted([p[0] for p in counted]),
        accepted=_accepted(recent),
        retry_rate=sum(len(p) > 1 for p in counted) / len(counted) if counted else None,
        delivered=len(delivered),
        finished=len(runs),
        tokens_per_delivery=per_delivery,
        by_day=_by_day(shown),
        by_engine=_by_engine(db, shown, ended),
        by_agent=[
            {
                "id": name,
                "attempts": sum(a["agent"] == name for a in ended),
                "accepted": sum(a["agent"] == name and a["status"] == "succeeded" for a in ended),
            }
            for name in sorted({a["agent"] for a in ended})
        ],
        by_integration=_by_integration(db, start, project_id),
        lost_seconds=lost,
    )


def _stamp(since: str | datetime | None) -> str:
    """The form `db.now` writes, so that stored times compare as text. Empty: everything."""
    if not since:
        return ""
    at = datetime.fromisoformat(since) if isinstance(since, str) else since
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(UTC).isoformat(timespec="seconds")


def _unreported(record: dict) -> bool:
    return record["input_tokens"] is None or record["output_tokens"] is None


def _known(values) -> int | None:
    found = [v for v in values if v is not None]
    return sum(found) if found else None


def _tokens(records: list[dict]) -> api.Tokens:
    sources = {
        # A priced model call still has the provider's own counts.
        "provider" if r["provenance"] == "estimated" else r["provenance"]
        for r in records
        if r["input_tokens"] is not None or r["output_tokens"] is not None
    }
    return api.Tokens(
        input=_known(r["input_tokens"] for r in records),
        output=_known(r["output_tokens"] for r in records),
        cached=_known(r["cached_tokens"] for r in records),
        source=sources.pop() if len(sources) == 1 else "cli_report" if sources else "unavailable",
    )


def _accepted(attempts: list) -> float | None:
    done = [a for a in attempts if a["status"] in ("succeeded", "failed")]
    return sum(a["status"] == "succeeded" for a in done) / len(done) if done else None


def _seconds(attempt) -> float | None:
    if not attempt["ended_at"]:
        return None
    began, ended = attempt["started_at"], attempt["ended_at"]
    return (datetime.fromisoformat(ended) - datetime.fromisoformat(began)).total_seconds()


def _by_day(records: list[dict]) -> list[api.SeriesPoint]:
    """Input and output tokens per source. A day without work is 0; work that reported nothing is None."""
    if not records:
        return []
    sources = sorted({r["source"] for r in records})
    days = [date.fromisoformat(r["at"][:10]) for r in records]
    points = []
    for offset in range((max(days) - min(days)).days + 1):
        label = (min(days) + timedelta(days=offset)).isoformat()
        values = {}
        for source in sources:
            mine = [r for r in records if r["source"] == source and r["at"].startswith(label)]
            total = _known(r[name] for r in mine for name in ("input_tokens", "output_tokens"))
            values[source] = total if mine else 0
        points.append(api.SeriesPoint(label=label, values=values))
    return points


def _by_engine(db: DB, records: list[dict], attempts: list) -> list[dict]:
    """Runtimes count attempts and model providers count calls."""
    spent = {f"agent:{a['id']}": _seconds(a) for a in attempts}
    for c in db.all("SELECT id, latency_ms FROM model_calls"):
        spent[f"model:{c['id']}"] = None if c["latency_ms"] is None else c["latency_ms"] / 1000
    rows = []
    for source in sorted({r["source"] for r in records}):
        ended = [r for r in records if r["source"] == source and r["status"] != "running"]
        mine = [r for r in records if r["source"] == source]
        rows.append(
            {
                "id": source,
                "attempts": len(ended),
                "accepted": sum(r["status"] == "succeeded" for r in mine),
                "input": _known(r["input_tokens"] for r in mine),
                "output": _known(r["output_tokens"] for r in mine),
                "unreported": sum(_unreported(r) and r["status"] != "running" for r in mine),
                "seconds": _known(spent.get(r["id"]) for r in mine),
            }
        )
    return rows


def _by_integration(db: DB, start: str, project_id: int | None) -> list[dict]:
    mine = "" if project_id is None else "AND COALESCE(t.project_id, w.project_id) = ?"
    rows = db.all(
        "SELECT t.integration_id AS id, COUNT(*) AS calls, "
        "SUM(t.status IN ('failed', 'timed_out')) AS failures, SUM(t.decision = 'denied') AS denied, "
        "AVG(t.latency_ms) AS latency_ms "
        "FROM tool_invocations t LEFT JOIN workflow_runs w ON w.id = t.run_id "
        f"WHERE t.decision != 'preview' AND t.started_at >= ? {mine} "
        "GROUP BY t.integration_id ORDER BY t.integration_id",
        start,
        *(() if project_id is None else (project_id,)),
    )
    return [
        dict(r) | {"latency_ms": None if r["latency_ms"] is None else round(r["latency_ms"])} for r in rows
    ]
