"""Read-only JSON views of the database for the app window."""

import json
import re
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from .activity import read_activity
from .db import DB
from .engine import Orchestrator
from .graph_store import REFUSED
from .models import TASK_FINAL, ApprovalStatus, Status, TaskStatus
from .plans import WORK
from .process import is_alive
from .report import PROBLEMS
from .scheduler import free_mb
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


def routing(orc: Orchestrator) -> list[dict]:
    """Which engines would do each kind of work now, and why any would be skipped."""
    work: dict[tuple, list] = {}
    for agent in orc.agents.values():
        work.setdefault((agent.profile, agent.writes), []).append(agent)
    order = list(PROFILES)
    return [
        {
            "work": PROFILES.get(profile, profile),
            "agents": [a.name for a in agents],
            "engines": [vars(c) for c in orc.router.explain(agents[0])],
        }
        for (profile, _), agents in sorted(work.items(), key=lambda item: order.index(item[0][0]))
    ]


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
            {"id": a.id, "name": a.name, "department": a.department, "engines": a.engines,
             "skills": [*a.required_skills, *a.skills], "purpose": a.purpose, "capabilities": a.capabilities,
             "writes": a.writes}
            for a in orc.agents.values()
        ],
        "active": orc.active(),
        "free_mb": free_mb(), "need_mb": orc.settings.min_free_mb, "plan_usage": _plan_usage(db),
    }  # fmt: skip


def _skills(db: DB, run_id: str) -> dict[str, dict]:
    """context id -> the skills sent, and those left out, each with the reason."""
    found: dict[str, dict] = {}
    for i in db.all(
        "SELECT * FROM run_context_items WHERE run_id = ? AND item_type = 'skill' ORDER BY id", run_id
    ):
        lists = found.setdefault(i["context_id"], {"sent": [], "left_out": []})
        lists["sent" if i["included"] else "left_out"].append(
            {"id": i["item_id"], "version": i["version"], "why": i["selection_reason"]}
        )
    return found


def _attempt(r, skills: dict) -> dict:
    end = datetime.fromisoformat(r["ended_at"]) if r["ended_at"] else datetime.now(UTC)
    usage = json.loads(r["usage"] or "{}")
    steps = read_activity(r["engine"], r["log_dir"], 1) if r["status"] == "running" else []
    return {
        "id": r["id"], "task": r["task_id"], "attempt": r["attempt"], "stage": r["stage"], "agent": r["agent"], "engine": r["engine"],
        "status": r["status"], "outcome": outcome(r["status"], r["error_kind"]),
        "error": (r["error"] or "")[:600], "next": next_step(r["decision"])[:300], "tokens": _tokens(usage),
        "seconds": round((end - datetime.fromisoformat(r["started_at"])).total_seconds()),
        "peak_mb": r["peak_mb"], "usd": usage.get("estimated_usd"),
        "files": json.loads(r["changed_files"] or "[]"), "now": steps[0] if steps else None,
        "skills": skills.get(r["context_id"]),
    }  # fmt: skip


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


def _tasks(db: DB, orc: Orchestrator, run_id: str, attempts: list) -> list[dict]:
    rows = db.all("SELECT * FROM tasks WHERE run_id = ? ORDER BY id", run_id)
    titles = {t["key"]: t["title"] for t in rows}
    needs: dict[int, list[dict]] = {}
    for d in db.all(
        "SELECT d.* FROM task_dependencies d JOIN tasks t ON t.id = d.task_id WHERE t.run_id = ?", run_id
    ):
        needs.setdefault(d["task_id"], []).append({"id": d["depends_on"], "condition": d["condition"]})
    tries = Counter(a["task_id"] for a in attempts)
    stuck = {t["id"] for t in orc.graphs.stuck(run_id)}
    checked = any(t["kind"] == "check" and t["status"] in TASK_FINAL - {TaskStatus.SKIPPED} for t in rows)

    def can_retry(t) -> bool:
        """What Orchestrator.retry_task accepts, as far as the task itself goes."""
        if t["status"] == TaskStatus.BLOCKED:
            return t["failure"] == REFUSED
        if t["status"] != TaskStatus.FAILED:
            return False
        return not checked if t["optional"] else t["id"] in stuck  # checked: too late to add it

    return [
        {"id": t["id"], "key": t["key"], "kind": t["kind"], "title": t["title"], "agent": t["agent"],
         "status": t["status"], "why_agent": t["agent_reason"], "needs": needs.get(t["id"], []),
         "step": t["kind"] not in WORK, "reason": _plain(t["reason"], titles),
         "summary": json.loads(t["result"])["summary"] if t["result"] else "", "optional": bool(t["optional"]),
         "risk": t["risk"], "files": json.loads(t["files"]), "tries": tries[t["id"]], "can_retry": can_retry(t)}
        for t in rows
    ]  # fmt: skip


def run_detail(db: DB, orc: Orchestrator, run_id: str) -> dict:
    r = orc.row(run_id)
    folder = orc.run_dir(run_id)
    pending = orc.pending(run_id)
    approvals = _approvals(db, run_id)
    ask = None
    if pending:
        a = approvals[pending["id"]]
        ask = a["request"] | {"kind": a["ask"], "task": a["task"], "title": a["title"]}
    report = folder / "report.md"
    attempts = db.all("SELECT * FROM agent_runs WHERE run_id = ? ORDER BY id", run_id)
    skills = _skills(db, run_id)
    tasks = _tasks(db, orc, run_id, attempts)
    return {
        "id": run_id, "project": r["project_id"], "request": r["request"], "stage": r["stage"],
        "status": _status(r), "reason": _plain(r["reason"] or "", {t["key"]: t["title"] for t in tasks}),
        "created_at": r["created_at"], "pausing": bool(r["pause_requested"]),
        "fix_round": r["fix_round"], "attachments": json.loads(r["attachments"]),
        "waiting_for": pending["kind"] if pending else None, "ask": ask,
        "approvals_waiting": sum(a["decision"] == ApprovalStatus.PENDING for a in approvals.values()),
        "plan": json.loads(r["plan"]) if r["plan"] else None,
        "design": json.loads(r["design"]) if r["design"] else None,
        "review": json.loads(r["review"]) if r["review"] else None,
        "checks": [{"name": c.name, "passed": c.passed, "detail": c.detail[-3000:]} for c in orc.checks(run_id)],
        "tasks": tasks,
        "attempts": [_attempt(a, skills) for a in attempts], "timeline": _timeline(db, run_id, approvals),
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
