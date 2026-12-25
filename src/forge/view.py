"""Read-only JSON views of the database for the app window."""

import json
import time
from datetime import UTC, datetime
from pathlib import Path

from .activity import read_activity
from .db import DB
from .engine import Orchestrator
from .models import Status
from .process import is_alive
from .scheduler import free_mb
from .workspace import GitError, git

STARTING_SECONDS = 20  # a new worker needs a moment before it claims its run


def _age(stamp: str) -> float:
    return (datetime.now(UTC) - datetime.fromisoformat(stamp)).total_seconds()


def _status(r) -> str:
    """The stored status, or `interrupted` when no process is working on a running run."""
    if r["status"] != Status.RUNNING or is_alive(r["owner_pid"], r["owner_started"]):
        return r["status"]
    return "running" if _age(r["updated_at"]) < STARTING_SECONDS else "interrupted"


def _plan_usage(db: DB) -> dict | None:
    row = db.one("SELECT usage FROM agent_runs WHERE usage LIKE '%plan_five_hour%' ORDER BY id DESC LIMIT 1")
    if row is None:
        return None
    usage = json.loads(row["usage"])
    return {"five_hour": usage.get("plan_five_hour"), "seven_day": usage.get("plan_seven_day")}


def state(db: DB, orc: Orchestrator) -> dict:
    runs = db.all("SELECT * FROM workflow_runs ORDER BY created_at DESC, id DESC LIMIT 100")
    return {
        "projects": [
            {"id": p["id"], "name": p["name"], "path": p["path"], "exists": Path(p["path"]).exists()}
            for p in db.all("SELECT * FROM projects ORDER BY name")
        ],
        "runs": [
            {"id": r["id"], "project": r["project_id"], "request": r["request"][:200], "stage": r["stage"],
             "status": _status(r), "created_at": r["created_at"]}
            for r in runs
        ],
        "agents": [
            {"id": a.id, "name": a.name, "department": a.department, "engines": a.engines, "skills": a.skills,
             "writes": a.writes}
            for a in orc.agents.values()
        ],
        "active": orc.active(),
        "free_mb": free_mb(), "need_mb": orc.settings.min_free_mb, "plan_usage": _plan_usage(db),
    }  # fmt: skip


def _attempt(r) -> dict:
    end = datetime.fromisoformat(r["ended_at"]) if r["ended_at"] else datetime.now(UTC)
    usage = json.loads(r["usage"] or "{}")
    steps = read_activity(r["engine"], r["log_dir"], 1) if r["status"] == "running" else []
    return {
        "id": r["id"], "task": r["task_id"], "stage": r["stage"], "agent": r["agent"], "engine": r["engine"],
        "status": r["status"], "error_kind": r["error_kind"], "error": (r["error"] or "")[:600],
        "seconds": round((end - datetime.fromisoformat(r["started_at"])).total_seconds()),
        "peak_mb": r["peak_mb"], "usd": usage.get("estimated_usd"),
        "files": json.loads(r["changed_files"] or "[]"), "now": steps[0] if steps else None,
    }  # fmt: skip


def _timeline(db: DB, run_id: str) -> list[dict]:
    """Events in order, with each approval request carrying what the user decided."""
    approvals = iter(db.all("SELECT * FROM approvals WHERE run_id = ? ORDER BY id", run_id))
    items = []
    for e in db.all("SELECT * FROM events WHERE run_id = ? ORDER BY id", run_id):
        item = {"id": e["id"], "at": e["at"], "kind": e["kind"], "message": e["message"]}
        if e["kind"] == "approval" and (a := next(approvals, None)):
            item |= {
                "ask": a["kind"],
                "decision": a["status"],
                "comment": a["comment"],
                "decided_at": a["decided_at"],
            }
        items.append(item)
    return items


def run_detail(db: DB, orc: Orchestrator, run_id: str) -> dict:
    r = orc.row(run_id)
    folder = orc.run_dir(run_id)
    pending = orc.pending(run_id)
    deps: dict[int, list[int]] = {}
    for d in db.all(
        "SELECT d.* FROM task_dependencies d JOIN tasks t ON t.id = d.task_id WHERE t.run_id = ?", run_id
    ):
        deps.setdefault(d["task_id"], []).append(d["depends_on"])
    report = folder / "report.md"
    tasks = db.all("SELECT * FROM tasks WHERE run_id = ? ORDER BY id", run_id)
    attempts = db.all("SELECT * FROM agent_runs WHERE run_id = ? ORDER BY id", run_id)
    return {
        "id": run_id, "project": r["project_id"], "request": r["request"], "stage": r["stage"],
        "status": _status(r), "reason": r["reason"], "created_at": r["created_at"],
        "fix_round": r["fix_round"], "attachments": json.loads(r["attachments"]),
        "waiting_for": pending["kind"] if pending else None,
        "plan": json.loads(r["plan"]) if r["plan"] else None,
        "design": json.loads(r["design"]) if r["design"] else None,
        "review": json.loads(r["review"]) if r["review"] else None,
        "checks": [{"name": c.name, "passed": c.passed, "detail": c.detail[-3000:]} for c in orc.checks(run_id)],
        "tasks": [
            {"id": t["id"], "key": t["key"], "kind": t["kind"], "title": t["title"], "agent": t["agent"],
             "status": t["status"], "after": deps.get(t["id"], [])}
            for t in tasks
        ],
        "attempts": [_attempt(a) for a in attempts], "timeline": _timeline(db, run_id),
        "report": report.read_text("utf-8") if report.exists() and pending and pending["kind"] == "delivery"
        or r["status"] == Status.DELIVERED and report.exists() else None,
        "server_time": time.time(),
    }  # fmt: skip


def activity(db: DB, run_id: str) -> list[dict]:
    """Every step of every attempt, oldest first."""
    steps = []
    for r in db.all("SELECT * FROM agent_runs WHERE run_id = ? ORDER BY id", run_id):
        head = {"attempt": r["id"], "agent": r["agent"], "engine": r["engine"]}
        steps += [head | s for s in read_activity(r["engine"], r["log_dir"])]
    return steps[-600:]


def diff(orc: Orchestrator, run_id: str) -> str:
    r = orc.row(run_id)
    try:
        text = git(Path(orc.project(r)["path"]), "diff", f"{r['base_sha']}...forge/{run_id}")
    except GitError:
        return ""
    return text[:400_000]
