"""Read-only JSON views of the database for the app window."""

import json
import re
from datetime import UTC, datetime
from pathlib import Path

from .db import DB
from .engine import Orchestrator
from .models import Status
from .process import is_alive
from .report import PROBLEMS
from .telemetry import RunRepository
from .workspace import GitError, git

STARTING_SECONDS = 20  # a new worker needs a moment before it claims its run

PROFILES = {
    "planning": "Planning and design",
    "code_implementation": "Writing code",
    "repository_analysis": "Reading the repository",
    "review": "Review",
    "documentation": "Documentation",
    "test_writing": "Writing tests",
}


def outcome(status: str, error_kind: str | None) -> str:
    """How one attempt ended, in plain words."""
    if status == "running":
        return "working"
    if status in ("succeeded", "interrupted"):
        return status
    return PROBLEMS.get(error_kind, "failed")


def next_step(decision: str | None) -> str:
    """The stored decision without its leading action word, which means nothing to a reader."""
    return re.sub(r"^(retry|repair|feedback|fallback|stop):\s*", "", decision or "")


def _tokens(usage: dict) -> dict | None:
    """None when nothing was reported: unknown is not zero. Old rows used the provider's names."""
    cached = usage.get("cached_tokens", usage.get("cache_read_input_tokens"))
    counts = {"in": usage.get("input_tokens"), "out": usage.get("output_tokens"), "cached": cached}
    if all(v is None for v in counts.values()):
        return None
    return counts | {"estimated": usage.get("usage_source") == "estimated"}


def metrics(db: DB, run_id: str | None) -> dict:
    """RunRepository.metrics with the time lost listed under plain words."""
    data = RunRepository(db).metrics(run_id)
    for summary in (data["overall"], *data["engines"].values()):
        lost = summary.pop("seconds_by_error")
        summary["lost"] = {PROBLEMS.get(kind, "failed"): seconds for kind, seconds in lost.items()}
    return data


def _age(stamp: str) -> float:
    return (datetime.now(UTC) - datetime.fromisoformat(stamp)).total_seconds()


def _status(r) -> str:
    """The stored status, or `interrupted` when no process is working on a running run."""
    if r["status"] != Status.RUNNING or is_alive(r["owner_pid"], r["owner_started"]):
        return r["status"]
    return "running" if _age(r["updated_at"]) < STARTING_SECONDS else "interrupted"


def _plan_usage(db: DB) -> dict | None:
    row = db.one("SELECT usage FROM agent_runs WHERE usage LIKE '%five_hour%' ORDER BY id DESC LIMIT 1")
    if row is None:
        return None
    usage = json.loads(row["usage"])
    quota = usage.get("quota") or {}  # rows from before the shared contract have flat keys
    return {k: quota.get(k, usage.get(f"plan_{k}")) for k in ("five_hour", "seven_day")}


def _approvals(db: DB, run_id: str) -> dict[int, dict]:
    """Every question of this run by id, with the task it is about."""
    rows = db.all(
        """SELECT a.*, t.key, t.title FROM approvals a LEFT JOIN tasks t ON t.id = a.task_id
           WHERE a.run_id = ? ORDER BY a.id""",
        run_id,
    )
    return {
        a["id"]: {
            "approval": a["id"], "ask": a["kind"], "decision": a["status"], "comment": a["comment"],
            "decided_at": a["decided_at"], "task": a["key"], "title": a["title"],
            "request": json.loads(a["payload"] or "{}"),
        }
        for a in rows
    }  # fmt: skip


def _timeline(db: DB, run_id: str, approvals: dict[int, dict]) -> list[dict]:
    """Messages in order, with each approval request carrying what the user decided.

    The audit row written just before a request's message names its approval. Runs from before the audit
    trail have no such rows: their messages take the other approvals in order.
    """
    events = db.all(
        "SELECT * FROM events WHERE run_id = ? AND (type IS NULL OR type = 'approval_requested') ORDER BY id",
        run_id,
    )
    named = {e["id"]: json.loads(e["payload"]).get("approval") for e in events if e["type"]}
    unnamed = iter([a for key, a in approvals.items() if key not in named.values()])
    items, asked = [], None
    for e in events:
        if e["type"]:
            asked = named[e["id"]]
            continue
        item = {"id": e["id"], "at": e["at"], "kind": e["kind"], "message": e["message"]}
        if e["kind"] == "approval":
            item |= approvals.get(asked) or next(unnamed, {})
            asked = None
        items.append(item)
    return items


def _plain(text: str, titles: dict[str, str]) -> str:
    """FORGE's own steps have keys such as `_check-1`, which a reader should see by name."""
    return re.sub(
        r"(?<![\w-])_(?:design|[a-z]+-\d+)(?![\w-])",
        lambda m: f'"{titles[m[0]]}"' if m[0] in titles else m[0],
        text,
    )


def diff(orc: Orchestrator, run_id: str) -> str:
    r = orc.row(run_id)
    try:
        text = git(Path(orc.project(r)["path"]), "diff", f"{r['base_sha']}...forge/{run_id}")
    except GitError:
        return ""
    return text[:400_000]
