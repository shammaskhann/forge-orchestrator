"""One run as plain data: progress, what blocks it, what it asks, and what it cost. It only reads."""

import json
import time
from datetime import UTC, datetime

from .db import DB
from .models import TASK_FINAL, TASK_LIVE, Status, TaskStatus
from .report import PROBLEMS, next_step
from .telemetry import RunRepository

# No work goes on in these: the run is waiting for the user, or was stopped until they act.
IDLE = {Status.DRAFT, Status.READY, Status.WAITING, Status.PAUSED, Status.BLOCKED}
OVER = {Status.DELIVERED, Status.CANCELLED, Status.FAILED}


def summary(db: DB, run_id: str) -> dict:
    """Everything worth knowing about a run. None means unknown, which is not zero."""
    run = db.one("SELECT * FROM workflow_runs WHERE id = ?", run_id)
    if run is None:
        raise ValueError(f"no run called {run_id}")
    tasks = db.all("SELECT * FROM tasks WHERE run_id = ? ORDER BY id", run_id)
    attempts = db.all("SELECT * FROM agent_runs WHERE run_id = ? ORDER BY id", run_id)
    keys = {t["id"]: t["key"] for t in tasks}
    tries = {t["id"]: sum(a["task_id"] == t["id"] for a in attempts) for t in tasks}
    return {
        "id": run_id, "request": run["request"], "status": run["status"], "stage": run["stage"],
        "reason": run["reason"], "graph_version": run["graph_version"],
        "tasks": [
            {"key": t["key"], "title": t["title"], "agent": t["agent"], "status": t["status"],
             "attempts": tries[t["id"]]}
            for t in tasks
        ],
        "progress": _progress(tasks),
        "blockers": _blockers(db, run_id, tasks),
        "active": _active(db, tasks, attempts),
        "failed_attempts": [_failed(a, keys) for a in attempts if a["status"] in ("failed", "interrupted")],
        "approvals": _approvals(db, run_id, tasks),
        "artifacts": [
            {"id": a["id"], "kind": a["kind"], "path": a["path"], "task": keys.get(a["task_id"])}
            for a in db.all("SELECT * FROM artifacts WHERE run_id = ? ORDER BY id", run_id)
        ],
        "gates": _gates(db, run_id, keys),
        "tokens": _tokens(db, run_id, attempts),
        "retries": {t["key"]: tries[t["id"]] - 1 for t in tasks if tries[t["id"]] > 1},
        "times": _times(db, run),
    }  # fmt: skip


def _progress(tasks: list) -> dict:
    states: dict[str, int] = {}
    for t in tasks:
        states[t["status"]] = states.get(t["status"], 0) + 1
    counted = [t for t in tasks if t["status"] != TaskStatus.SKIPPED]
    return {
        "states": states,
        "finished": sum(t["status"] in TASK_FINAL for t in counted),
        "total": len(counted),
    }


def _blockers(db: DB, run_id: str, tasks: list) -> list[dict]:
    """Blocked tasks, and failed ones that no later task answers."""
    answered = {
        r["depends_on"]
        for r in db.all(
            """SELECT d.depends_on FROM task_dependencies d JOIN tasks t ON t.id = d.task_id
               WHERE t.run_id = ? AND d.condition = 'finished' AND t.status != 'skipped'""",
            run_id,
        )
    }
    return [
        {"task": t["key"], "reason": t["reason"] or t["summary"] or t["status"]}
        for t in tasks
        if t["status"] == TaskStatus.BLOCKED
        or (t["status"] == TaskStatus.FAILED and not t["optional"] and t["id"] not in answered)
    ]


def _since(stamp: str, until: datetime | None = None) -> int:
    end = until or datetime.now(UTC)
    return max(0, round((end - datetime.fromisoformat(stamp)).total_seconds()))


def _active(db: DB, tasks: list, attempts: list) -> list[dict]:
    found = []
    for t in tasks:
        if t["status"] not in TASK_LIVE:
            continue
        running = [a for a in attempts if a["task_id"] == t["id"] and a["status"] == "running"]
        lease = db.one("SELECT expires_at FROM task_leases WHERE task_id = ?", t["id"])
        found.append(
            {
                "task": t["key"],
                "status": t["status"],
                "agent": t["agent"],
                "engine": running[-1]["engine"] if running else None,
                "seconds": _since(running[-1]["started_at"]) if running else None,
                "lease_seconds_left": max(0, round(lease["expires_at"] - time.time())) if lease else None,
            }
        )
    return found


def _failed(a, keys: dict) -> dict:
    reason = "interrupted" if a["status"] == "interrupted" else PROBLEMS.get(a["error_kind"], "failed")
    return {
        "task": keys.get(a["task_id"]) or a["stage"],
        "attempt": a["attempt"],
        "engine": a["engine"],
        "reason": reason,
        "decision": next_step(a["decision"]),
    }


def _approvals(db: DB, run_id: str, tasks: list) -> list[dict]:
    by_id = {t["id"]: t for t in tasks}
    found = []
    for a in db.all("SELECT * FROM approvals WHERE run_id = ? AND status = 'pending' ORDER BY id", run_id):
        asked, task = json.loads(a["payload"]), by_id.get(a["task_id"])
        found.append(
            {
                "id": a["id"],
                "kind": a["kind"],
                "task": task["key"] if task else None,
                "optional": bool(task and task["optional"]),
                "action": asked.get("action", ""),
                "reason": asked.get("reason", ""),
                "files": asked.get("files", []),
                "risk": asked.get("risk"),
                "choices": asked.get("choices", []),
            }
        )
    return found


def _gates(db: DB, run_id: str, keys: dict) -> dict:
    rows = db.all("SELECT * FROM quality_gate_results WHERE run_id = ?", run_id)
    return {
        "passed": sum(r["passed"] == 1 for r in rows),
        "failed": sum(r["passed"] == 0 for r in rows),
        "undecided": sum(r["passed"] is None for r in rows),
        "failures": [
            {"type": r["gate_type"], "name": r["name"], "task": keys.get(r["task_id"]), "detail": r["detail"]}
            for r in rows
            if r["passed"] == 0
        ],
    }


def _tokens(db: DB, run_id: str, attempts: list) -> dict:
    """Known totals. `silent` counts the attempts that reported no token count at all."""
    repo = RunRepository(db)
    totals = repo.metrics(run_id)["overall"]["tokens"]
    names = ("input_tokens", "output_tokens", "cached_tokens", "cache_read_input_tokens")
    silent = 0
    for a in attempts:
        usage = json.loads(a["usage"] or "{}")
        estimated = usage.get("usage_source") == "estimated"
        silent += estimated or all(usage.get(n) is None for n in names)
    return {
        **{name.removesuffix("_tokens"): totals[name] for name in totals},
        "attempts": len(attempts),
        "silent": silent,
    }


def _times(db: DB, run) -> dict:
    """Seconds in all, those in which nobody worked (it waited, was paused or FORGE was off), the rest. The split needs the audit trail."""
    events = db.all(
        "SELECT * FROM events WHERE run_id = ? AND type LIKE 'workflow!_%' ESCAPE '!' ORDER BY id", run["id"]
    )
    end = datetime.now(UTC)
    if run["status"] in OVER:
        end = datetime.fromisoformat(events[-1]["at"] if events else run["updated_at"])
    elapsed = _since(run["created_at"], end)
    if not events or events[0]["type"] != "workflow_created":  # a run from before the audit trail
        return {"elapsed": elapsed, "waiting": None, "working": None}
    waiting, state, at = 0, Status.DRAFT, events[0]["at"]
    for e in events[1:]:
        facts = json.loads(e["payload"])
        if stopped := facts.get("stopped"):  # FORGE was not running from then until this event
            waiting += _since(stopped, datetime.fromisoformat(e["at"]))
        after = facts.get("after")
        if after not in set(Status):
            continue
        if state in IDLE:
            waiting += _since(at, datetime.fromisoformat(e["at"]))
        state, at = after, e["at"]
    if state in IDLE:
        waiting += _since(at, end)
    return {"elapsed": elapsed, "waiting": waiting, "working": max(0, elapsed - waiting)}
