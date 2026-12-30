"""What the Command Center shows, built from the database and FORGE's own files.

Every function returns a shape from api.py. Nothing here contacts a service or starts an engine; only the page of
one project asks git about its folder. What FORGE does not know stays None or empty.
"""

import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from functools import wraps
from pathlib import Path

import psutil
import yaml

from . import api, view
from .activity import read_activity
from .config import ProjectConfig, Settings, home
from .definitions import RegistryError
from .engine import ForgeError, Orchestrator
from .graph_store import REFUSED
from .integrations import permissions, usage
from .integrations.contract import Caller, IntegrationFailure, RiskClass, ToolCall
from .integrations.hub import AGENT_NATIVE, TOOL_KINDS
from .integrations.repository import RepositoryError, changed_entries, inspect, strip_credentials
from .integrations.toolchain import detect_quality_reports
from .models import TASK_FINAL, TASK_LIVE, Status, TaskStatus
from .process import program
from .projects import project_stack
from .registry import PROJECT_SKILLS, _skill
from .report import GATES, PROBLEMS
from .router import RouteChoice
from .scheduler import free_disk_mb, free_mb

RUNS = 200  # the most rows one list holds
OVERVIEW_RUNS = 30
EVENTS = 500
LIVE_STATES = ("running", "waiting", "paused", "draft", "ready")
STOPPED = ("blocked", "failed", "interrupted")
OVER = (Status.DELIVERED, Status.CANCELLED)

APPROVAL_TITLES = {
    "plan": "Start building this plan",
    "questions": "Answer the plan's questions",
    "delivery": "Accept the finished work",
    "budget": "Allow more work",
}

psutil.cpu_percent(interval=None)  # the first reading only starts the count
_processes: dict[tuple[int, float], psutil.Process] = {}
_remembered: dict[tuple, tuple[float, object]] = {}


def _remember(key: tuple, seconds: float, make):
    """Keep a slow answer for a while: the page asks again every few seconds."""
    kept = _remembered.get(key)
    if kept is None or time.monotonic() - kept[0] >= seconds:
        if len(_remembered) > 200:
            _remembered.clear()
        kept = _remembered[key] = (time.monotonic(), make())
    return kept[1]


def _still(build):
    """Read the integration files once for the whole answer, however often they are asked about."""

    @wraps(build)
    def answer(orc: Orchestrator, *args):
        with orc.integrations.registry.still():
            return build(orc, *args)

    return answer


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _marks(values) -> str:
    return ", ".join("?" * len(values))


def _json(text, default=None):
    if not text:
        return default
    try:
        return json.loads(text)
    except ValueError:
        return text


class _Clean:
    """Masks secrets. Looking at many texts at once is far cheaper than one at a time."""

    def __init__(self, orc: Orchestrator):
        self.store = orc.integrations.secrets
        self.seen: dict[str, str] = {}

    def __call__(self, text: str | None) -> str:
        if not text or len(text) < 6:  # too short to hold a secret
            return text or ""
        if text not in self.seen:
            self.seen[text] = self.store.redact(text)
        return self.seen[text]

    def warm(self, texts) -> None:
        new = [t for t in dict.fromkeys(texts) if isinstance(t, str) and len(t) >= 6 and t not in self.seen]
        joined = "\n".join(new)
        if new and self.store.redact(joined) == joined:
            self.seen.update(zip(new, new, strict=True))

    def data(self, value):
        """The same for parsed JSON."""
        self.warm(_strings(value))
        return self._data(value)

    def _data(self, value):
        if isinstance(value, str):
            return self(value)
        if isinstance(value, dict):
            return {self(k): self._data(v) for k, v in value.items()}
        return [self._data(v) for v in value] if isinstance(value, list) else value


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


# ---- workflows


def _run_rows(orc: Orchestrator, limit: int = RUNS, run_id: str | None = None) -> list:
    where, args = ("WHERE w.id = ?", (run_id,)) if run_id else ("", ())
    return orc.db.all(
        f"SELECT w.*, p.name AS project FROM workflow_runs w JOIN projects p ON p.id = w.project_id {where} "
        "ORDER BY w.created_at DESC, w.id DESC LIMIT ?",
        *args,
        limit,
    )


def _title(request: str) -> str:
    first = next((line.strip() for line in request.splitlines() if line.strip()), "")
    sentence = first.split(". ")[0].rstrip(".")
    return sentence if len(sentence) <= 90 else sentence[:87].rstrip() + "..."


def _cards(orc: Orchestrator, rows: list, clean: _Clean) -> list[api.WorkflowCard]:
    if not rows:
        return []
    ids = [r["id"] for r in rows]
    marks = _marks(ids)
    tasks: dict[str, list] = {}
    for t in orc.db.all(
        f"SELECT run_id, key, title, agent, status FROM tasks WHERE run_id IN ({marks}) ORDER BY id", *ids
    ):
        tasks.setdefault(t["run_id"], []).append(t)
    tried: dict[str, list] = {}
    for a in orc.db.all(
        "SELECT run_id, agent, COUNT(*) AS n, SUM(attempt > 1) AS retries FROM agent_runs "
        f"WHERE run_id IN ({marks}) GROUP BY run_id, agent",
        *ids,
    ):
        tried.setdefault(a["run_id"], []).append(a)
    asked: dict[str, str] = {}
    for a in orc.db.all(
        "SELECT a.run_id, a.kind, t.title FROM approvals a LEFT JOIN tasks t ON t.id = a.task_id "
        f"WHERE a.status = 'pending' AND a.run_id IN ({marks}) ORDER BY a.id DESC",
        *ids,
    ):
        asked[a["run_id"]] = _approval_title(a["kind"], a["title"])  # the oldest wins
    for a in orc.db.all(
        "SELECT run_id, integration_id, operation FROM tool_approvals WHERE status = 'pending' "
        f"AND expires_at > ? AND run_id IN ({marks}) ORDER BY id",
        _now(),
        *ids,
    ):
        asked.setdefault(a["run_id"], f"Use {a['operation']} of {a['integration_id']}")

    clean.warm([r["request"] for r in rows] + [r["reason"] for r in rows])
    cards = []
    for r in rows:
        status = view._status(r)
        mine = tasks.get(r["id"], [])
        titles = {t["key"]: t["title"] for t in mine}
        attempts = tried.get(r["id"], [])
        agents = {a["agent"] for a in attempts}
        agents |= {t["agent"] for t in mine if t["status"] in TASK_LIVE and t["agent"]}
        request = clean(r["request"])
        needs_you = status not in OVER and (status == Status.WAITING or r["id"] in asked)
        counted = [t for t in mine if t["status"] != "skipped"]
        cards.append(
            api.WorkflowCard(
                id=r["id"],
                title=_title(request),
                request=request,
                project_id=r["project_id"],
                project=r["project"],
                status=status,
                stage=r["stage"],
                template=r["template"].split("@")[0] or None,
                done=sum(t["status"] == "succeeded" for t in counted),
                total=len(counted),
                current=clean(_current(status, mine, asked.get(r["id"]))),
                agents=sorted(agents),
                needs_you=needs_you,
                reason=clean(view._plain(r["reason"] or "", titles)),
                revision=r["graph_version"],
                attempts=sum(a["n"] for a in attempts),
                retries=sum(a["retries"] or 0 for a in attempts),
                created_at=r["created_at"],
                updated_at=r["updated_at"],
            )
        )
    return cards


def _current(status: str, tasks: list, asks: str | None) -> str:
    if asks and status not in OVER:
        return asks
    if status == Status.RUNNING:
        live = [t["title"] for t in tasks if t["status"] in TASK_LIVE]
        if live:
            return ", ".join(live[:2]) + (f" and {len(live) - 2} more" if len(live) > 2 else "")
        return "Between tasks" if tasks else "Planning"
    if status in ("blocked", "failed"):
        stuck = next((t["title"] for t in tasks if t["status"] in ("failed", "blocked")), None)
        return f"Stopped at: {stuck}" if stuck else "Stopped"
    return {
        "waiting": "Waiting for you",
        "paused": "Paused",
        "interrupted": "Interrupted",
        "delivered": "Delivered",
        "cancelled": "Cancelled",
        "draft": "Not started",
        "ready": "Ready to start",
    }.get(status, "")


def workflows(orc: Orchestrator) -> list[api.WorkflowCard]:
    return _cards(orc, _run_rows(orc), _Clean(orc))


# ---- attempts


def _tokens(figures: dict) -> api.Tokens:
    cached = figures.get("cached_tokens", figures.get("cache_read_input_tokens"))
    read, made = figures.get("input_tokens"), figures.get("output_tokens")
    if read is None and made is None and cached is None:
        return api.Tokens()
    source = figures.get("usage_source")
    if source in (None, "unavailable"):
        source = "cli_report"
    return api.Tokens(input=read, output=made, cached=cached, source=source)


def _total(each: list[api.Tokens]) -> api.Tokens:
    def add(values):
        known = [v for v in values if v is not None]
        return sum(known) if known else None

    sources = {t.source for t in each if t.source != "unavailable"}
    return api.Tokens(
        input=add(t.input for t in each),
        output=add(t.output for t in each),
        cached=add(t.cached for t in each),
        source=sources.pop() if len(sources) == 1 else "cli_report" if sources else "unavailable",
    )


def _gate_name(gate: str) -> str:
    return GATES.get(gate, gate).capitalize()


def _contexts(orc: Orchestrator, rows: list, clean: _Clean) -> dict[str, api.ContextView]:
    ids = sorted({r["context_id"] for r in rows if r["context_id"]})
    if not ids:
        return {}
    runs = sorted({r["run_id"] for r in rows})
    items = orc.db.all(
        f"SELECT * FROM run_context_items WHERE run_id IN ({_marks(runs)}) "
        f"AND context_id IN ({_marks(ids)}) AND item_type IN ('skill', 'file') ORDER BY id",
        *runs,
        *ids,
    )
    clean.warm(i["selection_reason"] for i in items)
    hashes = {r["context_id"]: r["context_hash"] for r in rows}
    found: dict[str, dict] = {}
    for i in items:
        lists = found.setdefault(i["context_id"], {"skills": [], "files": [], "left_out": [], "tokens": 0})
        choice = api.SkillChoice(
            id=i["item_id"],
            version=i["version"],
            why=clean(i["selection_reason"]),
            tokens=i["estimated_tokens"],
            hash=i["content_hash"],
        )
        if not i["included"]:
            lists["left_out"].append(choice)
        else:
            lists["skills" if i["item_type"] == "skill" else "files"].append(choice)
            lists["tokens"] += i["estimated_tokens"]
    return {key: api.ContextView(hash=hashes[key] or "", **lists) for key, lists in found.items()}


def _attempts(orc: Orchestrator, rows: list, clean: _Clean, *, context: bool = True) -> list[api.AttemptView]:
    """`rows` are agent_runs with their task's time limit as `task_minutes`."""
    contexts = _contexts(orc, rows, clean) if context else {}
    clean.warm([r["error"] for r in rows] + [r["decision"] for r in rows])
    made = []
    for r in rows:
        figures = _json(r["usage"], {})
        running = r["status"] == "running"
        now = None
        if running and (steps := read_activity(r["engine"], r["log_dir"], 1)):
            now = api.Step(kind=steps[0]["kind"], text=clean(steps[0]["text"]))
        agent = orc.registry.all_agents.get(r["agent"])
        limits = [m for m in (agent and agent.timeout_minutes, r["task_minutes"]) if m]
        gates = _json(r["gates"], [])
        clean.warm(g["detail"] for g in gates)
        made.append(
            api.AttemptView(
                id=r["id"],
                uuid=r["uuid"],
                run_id=r["run_id"],
                task_id=r["task_id"],
                stage=r["stage"],
                agent=r["agent"],
                engine=r["engine"],
                model=r["model"],
                status=r["status"],
                outcome=view.outcome(r["status"], r["error_kind"]),
                error=clean(r["error"])[:600],
                next=view.next_step(clean(r["decision"]))[:300],
                attempt=r["attempt"],
                previous=r["previous_uuid"],
                started_at=r["started_at"],
                ended_at=r["ended_at"],
                exit_code=r["exit_code"],
                pid=r["pid"] if running else None,
                timeout_minutes=min(limits) if limits else None,
                tokens=_tokens(figures),
                usd=figures.get("estimated_usd"),
                peak_mb=r["peak_mb"],
                files=_json(r["changed_files"], []),
                context=contexts.get(r["context_id"]),
                gates=[
                    api.GateView(
                        gate=g["gate"],
                        name=_gate_name(g["gate"]),
                        passed=g["passed"],
                        detail=clean(g["detail"]),
                        task_id=r["task_id"],
                        run_uuid=r["uuid"],
                        at=r["ended_at"],
                    )
                    for g in gates
                ],
                now=now,
            )
        )
    return made


_ATTEMPTS = (
    "SELECT a.*, t.timeout_minutes AS task_minutes FROM agent_runs a LEFT JOIN tasks t ON t.id = a.task_id"
)


def _working(orc: Orchestrator, clean: _Clean) -> list[api.AttemptView]:
    """Attempts that are running in a run a process is working on."""
    rows = orc.db.all(f"{_ATTEMPTS} WHERE a.status = 'running' ORDER BY a.id DESC LIMIT 20")
    if not rows:
        return []
    ids = sorted({r["run_id"] for r in rows})
    runs = orc.db.all(f"SELECT * FROM workflow_runs WHERE id IN ({_marks(ids)})", *ids)
    alive = {r["id"] for r in runs if view._status(r) == Status.RUNNING}
    return _attempts(orc, [r for r in rows if r["run_id"] in alive], clean, context=False)


def runs(orc: Orchestrator) -> list[api.AttemptView]:
    return _attempts(orc, orc.db.all(f"{_ATTEMPTS} ORDER BY a.id DESC LIMIT ?", RUNS), _Clean(orc))


def log(orc: Orchestrator, attempt_id: int) -> list[dict]:
    row = orc.db.one("SELECT engine, log_dir FROM agent_runs WHERE id = ?", attempt_id)
    if row is None:
        raise ForgeError(f"no attempt {attempt_id}")
    steps = read_activity(row["engine"], row["log_dir"])
    clean = _Clean(orc)
    clean.warm(s["text"] for s in steps)
    return [{"kind": s["kind"], "text": clean(s["text"])} for s in steps]


# ---- tasks


def _tasks(orc: Orchestrator, run_ids: list[str], clean: _Clean, limit: int = RUNS) -> list[api.TaskView]:
    if not run_ids:
        return []
    marks = _marks(run_ids)
    rows = orc.db.all(
        f"SELECT * FROM tasks WHERE run_id IN ({marks}) ORDER BY run_id DESC, id LIMIT ?", *run_ids, limit
    )
    keys = {t["id"]: t["key"] for t in rows}
    titles: dict[str, dict] = {}
    for t in rows:
        titles.setdefault(t["run_id"], {})[t["key"]] = t["title"]
    needs: dict[int, list] = {}
    for d in orc.db.all(
        "SELECT d.* FROM task_dependencies d JOIN tasks t ON t.id = d.task_id "
        f"WHERE t.run_id IN ({marks}) ORDER BY d.depends_on",
        *run_ids,
    ):
        if d["depends_on"] in keys:
            needs.setdefault(d["task_id"], []).append(
                api.DependsOn(task=keys[d["depends_on"]], condition=d["condition"])
            )
    tries = {
        r["task_id"]: r["n"]
        for r in orc.db.all(
            f"SELECT task_id, COUNT(*) AS n FROM agent_runs WHERE run_id IN ({marks}) GROUP BY task_id",
            *run_ids,
        )
    }
    results = {t["id"]: _json(t["result"], {}) for t in rows}
    summaries = {t["id"]: results[t["id"]].get("summary") or t["summary"] for t in rows}
    clean.warm(
        [t[c] for t in rows for c in ("title", "description", "reason", "agent_reason")]
        + list(summaries.values())
    )
    made = []
    for t in rows:
        agent = orc.registry.all_agents.get(t["agent"])
        attempts = limit_minutes = None
        if agent:
            most = orc.settings.retry.max_attempts
            attempts = min(most, agent.max_attempts or most, t["max_attempts"] or most)
            limit_minutes = min(agent.timeout_minutes, t["timeout_minutes"] or agent.timeout_minutes)
        made.append(
            api.TaskView(
                id=t["id"],
                run_id=t["run_id"],
                key=t["key"],
                kind=t["kind"],
                title=clean(t["title"]),
                description=clean(t["description"]),
                agent=t["agent"],
                agent_reason=clean(t["agent_reason"]),
                capabilities=_json(t["capabilities"], []),
                status=t["status"],
                reason=clean(view._plain(t["reason"], titles[t["run_id"]])),
                failure=t["failure"],
                depends_on=needs.get(t["id"], []),
                acceptance=clean.data(_json(t["acceptance"], [])),
                files=clean.data(_json(t["files"], [])),
                risk=t["risk"],
                approval=clean(t["approval"]),
                optional=bool(t["optional"]),
                priority=t["priority"],
                resource=t["resource"],
                revision=t["revision"],
                attempts=tries.get(t["id"], 0),
                max_attempts=attempts,
                timeout_minutes=limit_minutes,
                summary=clean(summaries[t["id"]]),
            )
        )
    return made


def tasks(orc: Orchestrator) -> list[api.TaskView]:
    """The tasks of the latest workflows."""
    ids = [
        r["id"] for r in orc.db.all("SELECT id FROM workflow_runs ORDER BY created_at DESC, id DESC LIMIT 10")
    ]
    return _tasks(orc, ids, _Clean(orc))


# ---- events


def _events(rows: list, clean: _Clean) -> list[api.EventView]:
    facts = [_json(e["payload"], {}) for e in rows]
    clean.warm(_strings(facts))
    clean.warm(e["title"] for e in rows)
    made = []
    for e, data in zip(rows, facts, strict=True):
        data = clean.data(data)
        kind = e["type"]
        if isinstance(data.get("files"), list):
            data["files"] = len(data["files"])
        if kind.startswith("gate_"):
            message = data.get("name", "")
        elif kind == "approval_requested":
            message = data.get("action") or APPROVAL_TITLES.get(data.get("kind"), "")
        elif kind == "approval_decided":
            message = f"{data.get('kind', '')} {data.get('decision', '')}".strip().capitalize()
        else:
            message = clean(e["title"])
        made.append(
            api.EventView(
                id=e["id"],
                at=e["at"],
                run_id=e["run_id"],
                type=kind,
                message=str(message),
                actor=e["actor"],
                task_id=e["task_id"],
                run_uuid=e["run_uuid"],
                data=data,
            )
        )
    return made


_EVENTS = "SELECT e.*, t.title FROM events e LEFT JOIN tasks t ON t.id = e.task_id WHERE e.type IS NOT NULL"


def activity(orc: Orchestrator) -> list[api.EventView]:
    """Newest first."""
    return _events(orc.db.all(f"{_EVENTS} ORDER BY e.id DESC LIMIT ?", RUNS), _Clean(orc))


# ---- approvals


def _approval_title(kind: str, task: str | None) -> str:
    if kind == "task":
        return f"Let this task go on: {task}" if task else "Let this task go on"
    return APPROVAL_TITLES.get(kind, kind.capitalize())


_APPROVALS = """SELECT a.*, t.title AS task_title, t.agent AS task_agent, p.name AS project, w.plan,
    (SELECT agent FROM agent_runs r WHERE r.run_id = a.run_id AND r.stage = 'plan' ORDER BY r.id DESC LIMIT 1)
    AS planner
    FROM approvals a JOIN workflow_runs w ON w.id = a.run_id JOIN projects p ON p.id = w.project_id
    LEFT JOIN tasks t ON t.id = a.task_id"""


def _workflow_approval(a, clean: _Clean) -> api.ApprovalView:
    asked = _json(a["payload"], {})
    kind = a["kind"]
    preview = {k: v for k, v in asked.items() if k not in ("action", "reason", "risk", "choices", "revision")}
    if kind == "questions" and a["status"] == "pending":
        preview["questions"] = _json(a["plan"], {}).get("open_questions", [])
    preview = {k: v for k, v in preview.items() if v}
    target = a["project"]
    if kind == "delivery":
        target = f"forge/{a['run_id']}"
    elif kind == "task":
        target = a["task_title"] or ""
    agent = a["task_agent"] if kind == "task" else a["planner"] if kind in ("plan", "questions") else ""
    return api.ApprovalView(
        id=f"workflow:{a['id']}",
        kind=kind,
        status=a["status"],
        title=clean(_approval_title(kind, a["task_title"])),
        target=clean(target),
        risk="read_only" if kind == "questions" else "write_local",  # what a yes leads to
        agent=agent or "",
        run_id=a["run_id"],
        task_id=a["task_id"],
        project=a["project"],
        reason=clean(asked.get("reason", "")),
        preview=clean.data(preview) or None,
        comment=clean(a["comment"]),
        created_at=a["created_at"],
        decided_at=a["decided_at"],
    )


def _tool_approval(a: dict, projects: dict, clean: _Clean) -> api.ApprovalView:
    target = clean(a["target"])
    return api.ApprovalView(
        id=f"tool:{a['id']}",
        kind="tool",
        status=a.get("status", "pending"),
        title=f"Use {a['operation']} of {a['integration_id']}",
        target=target,
        risk=a["risk"],
        agent=a["agent_id"],
        run_id=a["run_id"],
        task_id=a["task_id"],
        project=projects.get(a["run_id"], ""),
        reason=clean(a["reason"]),
        preview=clean.data(a["arguments"]),
        comment=clean(a.get("comment", "")),
        confirm=a["target"] if a.get("confirm_target") else "",
        created_at=a["created_at"],
        decided_at=a.get("decided_at"),
        expires_at=a["expires_at"],
    )


def _stored_tool_approval(orc: Orchestrator, row) -> dict:
    """A row as gateway.pending() would describe it, for those it does not list."""
    pending = row["status"] == "pending"
    return dict(row) | {
        "arguments": orc.integrations.secrets.redact_data(_json(row["arguments"], {})),
        "agent_id": _json(row["caller"], {}).get("agent_id", ""),
        "confirm_target": pending and RiskClass(row["risk"]).always_asks,
    }


def _projects_of(orc: Orchestrator, run_ids) -> dict[str, str]:
    ids = sorted({i for i in run_ids if i})
    if not ids:
        return {}
    rows = orc.db.all(
        "SELECT w.id, p.name FROM workflow_runs w JOIN projects p ON p.id = w.project_id "
        f"WHERE w.id IN ({_marks(ids)})",
        *ids,
    )
    return {r["id"]: r["name"] for r in rows}


def _approvals(orc: Orchestrator, clean: _Clean, run_id: str | None = None) -> list[api.ApprovalView]:
    """Every approval of one run, oldest first; or those that wait and then the newest decided ones."""
    pending = orc.integrations.gateway.pending()
    if run_id:
        asked = orc.db.all(f"{_APPROVALS} WHERE a.run_id = ? ORDER BY a.id LIMIT ?", run_id, RUNS)
        decided = orc.db.all(
            "SELECT * FROM tool_approvals WHERE run_id = ? AND status != 'pending' ORDER BY id LIMIT ?",
            run_id,
            RUNS,
        )
        pending = [a for a in pending if a["run_id"] == run_id]
    else:
        asked = orc.db.all(f"{_APPROVALS} WHERE a.status = 'pending' ORDER BY a.id LIMIT 100")
        asked += orc.db.all(
            f"{_APPROVALS} WHERE a.status != 'pending' ORDER BY a.decided_at DESC, a.id DESC LIMIT 100"
        )
        decided = orc.db.all(
            "SELECT * FROM tool_approvals WHERE status != 'pending' "
            "ORDER BY COALESCE(decided_at, expires_at) DESC, id DESC LIMIT 100"
        )
    tools = pending + [_stored_tool_approval(orc, r) for r in decided]
    projects = _projects_of(orc, (a["run_id"] for a in tools))
    made = [_workflow_approval(a, clean) for a in asked]
    made += [_tool_approval(a, projects, clean) for a in tools]
    if run_id:
        return sorted(made, key=lambda a: a.created_at)
    waiting = sorted((a for a in made if a.status == "pending"), key=lambda a: a.created_at)
    past = [a for a in made if a.status != "pending"]
    past.sort(key=lambda a: a.decided_at or a.expires_at or a.created_at, reverse=True)
    return waiting + past[:100]


def approvals(orc: Orchestrator) -> list[api.ApprovalView]:
    return _approvals(orc, _Clean(orc))


def _waiting(orc: Orchestrator, clean: _Clean) -> list[api.ApprovalView]:
    """What waits for the user, without writing anything."""
    asked = orc.db.all(f"{_APPROVALS} WHERE a.status = 'pending' ORDER BY a.id LIMIT 100")
    rows = orc.db.all(
        "SELECT * FROM tool_approvals WHERE status = 'pending' AND expires_at > ? ORDER BY id LIMIT 100",
        _now(),
    )
    tools = [_stored_tool_approval(orc, r) for r in rows]
    projects = _projects_of(orc, (a["run_id"] for a in tools))
    made = [_workflow_approval(a, clean) for a in asked]
    made += [_tool_approval(a, projects, clean) for a in tools]
    return sorted(made, key=lambda a: a.created_at)


# ---- tool calls


def _call(row, clean: _Clean) -> api.CallView:
    arguments = _json(row["arguments"])
    return api.CallView(
        id=row["id"],
        at=row["started_at"],
        finished_at=row["finished_at"],
        integration_id=row["integration_id"],
        operation=row["operation"],
        risk=row["risk"],
        decision=row["decision"],
        reason=clean(row["reason"]),
        status=row["status"],
        error_code=row["error_code"],
        error=clean(row["error"]) or None,
        actor=row["actor"],
        agent_id=row["agent_id"],
        project_id=row["project_id"],
        run_id=row["run_id"],
        task_id=row["task_id"],
        run_uuid=row["run_uuid"],
        target=clean(row["target"]),
        arguments=clean.data(arguments),
        attempts=row["attempts"],
        latency_ms=row["latency_ms"],
        provider_request_id=row["provider_request_id"],
        correlation_id=row["correlation_id"],
        approval_id=row["approval_id"],
        artifact=row["artifact"],
        config_hash=row["config_hash"],
    )


def _calls(orc: Orchestrator, clean: _Clean, where: str = "", *args) -> list[api.CallView]:
    """Newest first."""
    rows = orc.db.all(f"SELECT * FROM tool_invocations {where} ORDER BY id DESC LIMIT ?", *args, RUNS)
    clean.warm(row[c] for row in rows for c in ("reason", "error", "target", "arguments"))
    return [_call(r, clean) for r in rows]


def calls(orc: Orchestrator) -> list[api.CallView]:
    return _calls(orc, _Clean(orc))


def audit_export(orc: Orchestrator) -> dict:
    """Oldest first, already redacted by the gateway."""
    return {"rows": orc.integrations.gateway.audit(limit=10_000)[::-1]}


# ---- one workflow


def can_retry(task, stuck: set[int], checked: bool) -> bool:
    """What Orchestrator.retry_task accepts, as far as the task itself goes."""
    if task["status"] == TaskStatus.BLOCKED:
        return task["failure"] == REFUSED
    if task["status"] != TaskStatus.FAILED:
        return False
    return not checked if task["optional"] else task["id"] in stuck  # checked: too late to add it


def _retries(orc: Orchestrator, run_id: str) -> list[str]:
    rows = orc.db.all("SELECT * FROM tasks WHERE run_id = ? ORDER BY id", run_id)
    stuck = {t["id"] for t in orc.graphs.stuck(run_id)}
    checked = any(t["kind"] == "check" and t["status"] in TASK_FINAL - {TaskStatus.SKIPPED} for t in rows)
    return [f"retry:{t['key']}" for t in rows if can_retry(t, stuck, checked)]


def _can(orc: Orchestrator, run, asks: str | None) -> list[str]:
    """The actions engine.py would accept now."""
    status, working = run["status"], orc._working(run)
    if status in OVER:
        return []
    can = []
    if asks and not run["cancel_requested"]:
        if asks in ("plan", "questions"):
            can += ["approve", "reject"]
        elif asks == "delivery":
            can += ["accept", "merge", "reject"]
    if status == Status.RUNNING and not run["pause_requested"]:
        can.append("pause")
    stopped = status in (Status.PAUSED, Status.BLOCKED, Status.FAILED)
    if not working and (stopped or view._status(run) == "interrupted"):
        can += ["resume", *_retries(orc, run["id"])]  # retry_task needs a run that may go on
    return [*can, "cancel"]


def workflow(orc: Orchestrator, run_id: str) -> api.WorkflowDetail:
    run = orc.row(run_id)
    clean = _Clean(orc)
    card = _cards(orc, _run_rows(orc, 1, run_id), clean)[0]
    pending = orc.pending(run_id)
    asks = pending["kind"] if pending else None

    asked = view._approvals(orc.db, run_id)
    created = {
        a["id"]: a["created_at"]
        for a in orc.db.all("SELECT id, created_at FROM approvals WHERE run_id = ?", run_id)
    }
    titles = {
        t["key"]: t["title"] for t in orc.db.all("SELECT key, title FROM tasks WHERE run_id = ?", run_id)
    }
    timeline = view._timeline(orc.db, run_id, asked)[-EVENTS:]
    clean.warm(m["message"] for m in timeline)
    conversation = [
        api.Message(
            id=m["id"],
            at=created.get(m.get("approval"), m["at"]),
            kind=m["kind"],
            message=clean(view._plain(m["message"], titles)),
            ask=m.get("ask"),
            decision=m.get("decision"),
            comment=clean(m.get("comment")),
        )
        for m in timeline
    ]

    events = orc.db.all(f"{_EVENTS} AND e.run_id = ? ORDER BY e.id DESC LIMIT ?", run_id, EVENTS)[::-1]
    attempts = orc.db.all(f"{_ATTEMPTS} WHERE a.run_id = ? ORDER BY a.id DESC LIMIT ?", run_id, RUNS)[::-1]
    gates = orc.db.all("SELECT * FROM gate_results WHERE run_id = ? ORDER BY id DESC LIMIT ?", run_id, RUNS)[
        ::-1
    ]
    clean.warm(g["detail"] for g in gates)
    folder = orc.run_dir(run_id)
    report = folder / "report.md"
    shown = (asks == "delivery" or run["status"] == Status.DELIVERED) and report.exists()
    checks = orc.checks(run_id)
    return api.WorkflowDetail(
        card=card,
        waiting_for=asks,
        fix_round=run["fix_round"],
        attachments=_json(run["attachments"], []),
        plan=clean.data(_json(run["plan"])),
        design=clean.data(_json(run["design"])),
        review=clean.data(_json(run["review"])),
        checks=[_check(c, clean) for c in checks],
        tasks=_tasks(orc, [run_id], clean, limit=RUNS),
        attempts=_attempts(orc, attempts, clean),
        events=_events(events, clean),
        approvals=_approvals(orc, clean, run_id),
        calls=_calls(orc, clean, "WHERE run_id = ?", run_id)[::-1],
        gates=[_gate(g, clean) for g in gates],
        artifacts=[
            api.ArtifactView(
                id=a["id"],
                kind=a["kind"],
                name=Path(a["path"]).name,
                task_id=a["task_id"],
                created_at=a["created_at"],
            )
            for a in orc.db.all(
                "SELECT * FROM artifacts WHERE run_id = ? ORDER BY id DESC LIMIT ?", run_id, RUNS
            )[::-1]
        ],
        revisions=_revisions(orc, run_id, clean),
        conversation=conversation,
        report=clean(report.read_text("utf-8", errors="replace")) if shown else None,
        can=_can(orc, run, asks),
        server_time=_now(),
    )


def _check(c, clean: _Clean) -> api.CheckView:
    return api.CheckView(name=c.name, passed=c.passed, detail=clean(c.detail)[-3000:])


def _gate(g, clean: _Clean) -> api.GateView:
    return api.GateView(
        gate=g["gate_type"],
        name=g["name"],
        passed=None if g["passed"] is None else bool(g["passed"]),
        detail=clean(g["detail"]),
        evidence=g["evidence"],
        task_id=g["task_id"],
        run_uuid=g["run_uuid"],
        at=g["at"],
    )


def _revisions(orc: Orchestrator, run_id: str, clean: _Clean) -> list[api.RevisionView]:
    rows = orc.db.all(
        "SELECT * FROM workflow_revisions WHERE run_id = ? ORDER BY revision DESC LIMIT 20", run_id
    )[::-1]
    return [
        api.RevisionView(
            revision=r["revision"],
            reason=clean(r["reason"]),
            author=r["author"],
            plan_hash=r["plan_hash"],
            created_at=r["created_at"],
            approved_at=r["approved_at"],
            tasks=clean.data(
                [
                    {
                        "key": t["key"],
                        "title": t["title"],
                        "agent": t["agent"],
                        "depends_on": [d["task"] for d in t["depends_on"]],
                    }
                    for t in _json(r["graph_json"], {}).get("tasks", [])
                ]
            ),
        )
        for r in rows
    ]


# ---- overview


def _database(orc: Orchestrator) -> str:
    def look() -> str:
        found = orc.db.one("PRAGMA quick_check(1)")[0]
        return "ok" if found == "ok" else str(found)[:200]

    return _remember(("database", str(home())), 60, look)


def _pulse(orc: Orchestrator) -> api.SystemPulse:
    memory = psutil.virtual_memory()
    cpu = psutil.cpu_percent(interval=None)
    plan = view._plan_usage(orc.db)
    return api.SystemPulse(
        memory_free_mb=free_mb(),
        memory_total_mb=memory.total // 2**20,
        memory_needed_mb=orc.settings.min_free_mb,
        cpu_percent=cpu or None,  # 0.0 is what an unmeasured reading looks like
        disk_free_mb=free_disk_mb(),
        database=_database(orc),
        plan_usage=plan if plan and any(v is not None for v in plan.values()) else None,
    )


def _troubled(orc: Orchestrator) -> list:
    """Integrations that are switched on and did not answer well last time. It reads no definition file."""
    return orc.db.all(
        """SELECT i.id, i.name, c.state, c.detail FROM integration_connections c
           JOIN integrations i ON i.id = c.integration_id
           WHERE c.project_id = 0 AND i.present = 1
           AND c.state IN ('degraded', 'disconnected', 'auth_required')
           AND ((i.enabled = 1 AND i.enabled_hash = i.config_hash)
                OR (i.enabled_hash IS NULL AND json_extract(i.definition, '$.enabled') = 1))
           ORDER BY i.id LIMIT 10"""
    )


def overview(orc: Orchestrator) -> api.Overview:
    clean = _Clean(orc)
    cards = _cards(orc, _run_rows(orc, OVERVIEW_RUNS), clean)
    by_status = {
        r["status"]: r["n"]
        for r in orc.db.all("SELECT status, COUNT(*) AS n FROM workflow_runs GROUP BY status")
    }
    for r in orc.db.all("SELECT * FROM workflow_runs WHERE status = 'running'"):
        if view._status(r) == "interrupted":
            by_status["running"] -= 1
            by_status["interrupted"] = by_status.get("interrupted", 0) + 1
    counts = {
        "active": sum(by_status.get(s, 0) for s in LIVE_STATES),
        "waiting": by_status.get("waiting", 0),
        "failed": sum(by_status.get(s, 0) for s in STOPPED),
        "delivered": by_status.get("delivered", 0),
    }
    active = orc.active()
    featured = active or next((c.id for c in cards if c.needs_you), cards[0].id if cards else None)

    waiting = _waiting(orc, clean)
    pulse = _pulse(orc)
    attention = [
        api.Attention(severity="ask", title=a.title, detail=a.target, link="/approvals") for a in waiting[:8]
    ]
    attention += [
        api.Attention(severity="bad", title=f"{c.title} stopped", detail=c.reason, link=f"/workflows/{c.id}")
        for c in [c for c in cards if c.status in STOPPED][:3]
    ]
    if pulse.database != "ok":
        attention.append(
            api.Attention(
                severity="bad", title="The database has a problem", detail=pulse.database, link="/system"
            )
        )
    attention += [
        api.Attention(
            severity="warn",
            title=f"{t['name']}: {t['state'].replace('_', ' ')}",
            detail=clean(t["detail"]),
            link=f"/integrations/{t['id']}",
        )
        for t in _troubled(orc)
    ]

    spent = []
    silent = 0
    if featured:
        for a in orc.db.all("SELECT status, usage FROM agent_runs WHERE run_id = ?", featured):
            tokens = _tokens(_json(a["usage"], {}))
            spent.append(tokens)
            silent += a["status"] != "running" and tokens.input is None and tokens.output is None
    return api.Overview(
        server_time=_now(),
        active=active,
        featured=featured,
        workflows=cards,
        counts=counts,
        agents_working=_working(orc, clean),
        approvals_pending=len(waiting),
        attention=attention,
        tokens=_total(spent),
        tokens_unreported=silent,
        pulse=pulse,
    )


# ---- definitions and permissions


def _definitions(orc: Orchestrator):
    """Every integration definition, read once. `effective` then asks only the database."""
    registry = orc.integrations.registry
    loaded = registry._load()
    return loaded, {id: registry._effective(id, loaded) for id in loaded.definitions}


def _operations(orc: Orchestrator) -> dict[str, list]:
    """integration -> (operation, whether the user reviewed what it says now)."""
    found: dict[str, list] = {}
    for row in orc.db.all(
        "SELECT * FROM integration_operations WHERE present = 1 ORDER BY integration_id, name"
    ):
        operation = orc.integrations.registry._operation(row)
        found.setdefault(row["integration_id"], []).append(
            (operation, row["reviewed_hash"] == row["schema_hash"])
        )
    return found


def _decide(on, operation, reviewed: bool, agent) -> permissions.Decision:
    """What the rules say for one agent, or for the user when there is none."""
    definition = on.definition
    projects = definition.scope.projects
    call = ToolCall(
        integration_id=definition.id,
        operation=operation.name,
        caller=Caller(agent_id=agent.id) if agent else Caller(actor="user"),
    )
    decision = permissions.decide(
        definition,
        operation,
        call,
        enabled=on.enabled,
        reviewed=definition.kind != "mcp_server" or reviewed,
        project_name=None if "*" in projects else next(iter(projects), None),
    )
    writes = decision.risk == RiskClass.WRITE_LOCAL
    if agent and writes and not agent.writes and decision.outcome != "denied":
        return permissions.Decision("denied", decision.risk, "This agent may not write files.", "read_only")
    return decision


@_still
def integrations(orc: Orchestrator) -> list[api.IntegrationView]:
    loaded, effective = _definitions(orc)
    operations = _operations(orc)
    clean = _Clean(orc)
    connections = {
        r["integration_id"]: r
        for r in orc.db.all("SELECT * FROM integration_connections WHERE project_id = 0")
    }
    counts: dict[str, tuple[int, int]] = {}
    for r in orc.db.all(
        "SELECT integration_id AS id, COUNT(*) AS n, SUM(status IN ('failed', 'timed_out')) AS bad "
        "FROM tool_invocations WHERE decision != 'preview' GROUP BY 1 "
        "UNION ALL SELECT provider_id, COUNT(*), SUM(status = 'failed') FROM model_calls GROUP BY 1 "
        "UNION ALL SELECT engine, COUNT(*), SUM(status = 'failed') FROM agent_runs GROUP BY 1"
    ):
        calls, bad = counts.get(r["id"], (0, 0))
        counts[r["id"]] = calls + r["n"], bad + (r["bad"] or 0)
    affects: dict[str, list[str]] = {}
    for r in orc.db.all(
        "SELECT x.id, x.run_id FROM (SELECT integration_id AS id, run_id FROM tool_invocations "
        "UNION SELECT integration_id, run_id FROM tool_approvals WHERE status = 'pending' "
        "UNION SELECT provider_id, run_id FROM model_calls) x JOIN workflow_runs w ON w.id = x.run_id "
        "WHERE w.status NOT IN ('delivered', 'failed', 'cancelled') ORDER BY x.id, x.run_id"
    ):
        affects.setdefault(r["id"], []).append(r["run_id"])
    problems: dict[str, list[str]] = {}
    for p in loaded.problems:
        if p.level == "error":
            problems.setdefault(p.id, []).append(p.message)

    agents = list(orc.registry.agents.values())
    made = []
    for id, on in sorted(effective.items()):
        d = on.definition
        last = connections.get(id)
        state = last["state"] if last else "unknown"
        detail = last["detail"] if last else ""
        if not on.enabled:
            state, detail = "disabled", on.why
        allowed = [a for a in agents if "*" in d.scope.agents or a.id in d.scope.agents]
        shown = []
        for operation, reviewed in operations.get(id, []):
            reviewed = d.kind != "mcp_server" or reviewed
            # The most any agent in scope may do with it.
            found = [_decide(on, operation, reviewed, a) for a in allowed]
            rank = {"allowed": 0, "approval_required": 1, "denied": 2}
            decision = min(found, key=lambda x: rank[x.outcome], default=None)
            if decision is None:
                decision = permissions.Decision("denied", None, "No agent may use it.", "agent_scope")
            shown.append(
                api.OperationView(
                    name=operation.name,
                    description=clean(operation.description),
                    input_schema=clean.data(operation.input_schema),
                    output_schema=clean.data(operation.output_schema),
                    risk=permissions.effective_risk(d, operation),
                    idempotent=operation.idempotent,
                    access=decision.outcome,
                    why=decision.reason,
                    reviewed=reviewed,
                )
            )
        auth = None
        if d.auth_ref:
            auth = orc.integrations.secrets.info(d.auth_ref).status
        target = " ".join(d.command) if d.command else strip_credentials(d.endpoint) if d.endpoint else ""
        calls, failures = counts.get(id, (0, 0))
        made.append(
            api.IntegrationView(
                id=id,
                kind=d.kind,
                name=d.name or id,
                description=d.description,
                adapter=d.adapter,
                version=d.version,
                enabled=on.enabled,
                trust=d.trust,
                source=on.source,
                state=state,
                detail=clean(detail),
                checked_at=last["checked_at"] if last else None,
                latency_ms=last["latency_ms"] if last else None,
                server_version=last["version"] if last else None,
                protocol_version=last["protocol_version"] if last else None,
                transport=d.transport,
                target=clean(target),
                auth_ref=d.auth_ref,
                auth_status=auth,
                receives_code=d.receives_code,
                projects=d.scope.projects,
                agents=[a.id for a in allowed],
                operations=shown,
                models=[m.model_dump(mode="json") for m in d.models],
                capabilities=_abilities(orc, id) if d.kind == "agent_runtime" else {},
                config_hash=d.config_hash,
                problem=clean("; ".join(problems.get(id, []))),
                calls=calls,
                failures=failures,
                affects=affects.get(id, []),
            )
        )
    for id, messages in sorted(problems.items()):
        if id not in effective:
            made.append(
                api.IntegrationView(
                    id=id,
                    kind="unknown",
                    name=id,
                    version="",
                    enabled=False,
                    trust="untrusted",
                    source="global",
                    state="disabled",
                    problem=clean("; ".join(messages)),
                )
            )
    return made


def _abilities(orc: Orchestrator, id: str) -> dict[str, str]:
    adapter = orc.integrations.adapters.get(id)
    if adapter is None:
        return {}

    def word(yes: bool) -> str:
        return "supported" if yes else "unsupported"

    return {
        "Edits files": word(adapter.can_write),
        "Runs commands": "unsupported",  # no FORGE profile grants a shell
        "Uses FORGE's tools": word(getattr(adapter, "tool_servers", False)),
        "Structured answers": word(getattr(adapter, "native_schema", False)),
    }


@_still
def agents(orc: Orchestrator) -> list[api.AgentView]:
    registry = orc.registry
    _, effective = _definitions(orc)
    operations = _operations(orc)
    clean = _Clean(orc)
    done = {
        r["agent"]: r
        for r in orc.db.all(
            "SELECT agent, COUNT(*) AS n, SUM(status = 'succeeded') AS ok FROM agent_runs "
            "WHERE status != 'running' GROUP BY agent"
        )
    }
    current = {a.agent: a for a in _working(orc, clean)}
    made = []
    for a in registry.all_agents.values():
        on = registry.is_on(a)
        tools = []
        for id, found in sorted(effective.items()):
            if found.definition.kind not in TOOL_KINDS:
                continue
            for operation, reviewed in operations.get(id, []):
                # Engines read and search by themselves; FORGE offers only what adds to that.
                if found.definition.kind == "native" and operation.name not in AGENT_NATIVE:
                    continue
                if on and _decide(found, operation, reviewed, a).outcome != "denied":
                    tools.append(f"{id}/{operation.name}")
        path = Path(a.definition_path)
        made.append(
            api.AgentView(
                id=a.id,
                name=a.name,
                version=a.version,
                department=a.department,
                purpose=a.purpose,
                enabled=on,
                status="off" if not on else "working" if a.id in current else "idle",
                engines=a.engines,
                profile=a.profile,
                capabilities=a.capabilities,
                writes=a.writes,
                write_paths=a.permissions.write_paths,
                required_skills=a.required_skills,
                skills=a.skills,
                timeout_minutes=a.timeout_minutes,
                max_attempts=min(
                    a.max_attempts or orc.settings.retry.max_attempts, orc.settings.retry.max_attempts
                ),
                hash=a.content_hash,
                yaml=path.read_text("utf-8-sig") if path.is_file() else "",
                tools=tools,
                attempts=done[a.id]["n"] if a.id in done else 0,
                accepted=(done[a.id]["ok"] or 0) if a.id in done else 0,
                current=current.get(a.id),
            )
        )
    return made


def _project_skills(folder: Path) -> list:
    found = []
    for path in sorted((folder / PROJECT_SKILLS).glob("*/SKILL.md"))[:50]:
        try:
            found.append(_skill(path, "project"))
        except (ValueError, OSError, RegistryError):
            continue
    return found


def skills(orc: Orchestrator) -> list[api.SkillView]:
    registry = orc.registry
    sent: dict[str, int] = {}
    users: dict[str, set[str]] = {}
    for r in orc.db.all(
        "SELECT item_id, agent_id, COUNT(*) AS n FROM run_context_items "
        "WHERE item_type = 'skill' AND included = 1 GROUP BY item_id, agent_id"
    ):
        sent[r["item_id"]] = sent.get(r["item_id"], 0) + r["n"]
        users.setdefault(r["item_id"], set()).add(r["agent_id"])
    for agent in registry.all_agents.values():
        for ref in (*agent.required_skills, *agent.skills):
            try:
                users.setdefault(registry.skill(ref).id, set()).add(agent.id)
            except RegistryError:
                continue
    every = dict(registry.skills)
    for p in orc.db.all("SELECT path FROM projects ORDER BY id LIMIT 20"):
        every |= {s.id: s for s in _project_skills(Path(p["path"]))}
    made = []
    for id, s in sorted(every.items()):
        try:
            text = registry.body(s)
        except (ValueError, OSError, RegistryError):
            text = ""
        made.append(
            api.SkillView(
                id=id,
                version=s.version,
                scope=id.split(".")[0],
                description=s.description,
                capabilities=s.capabilities,
                dependencies=s.dependencies,
                tags=s.tags,
                stacks=s.project_types,
                policy=s.policy,
                overrides=s.overrides,
                enabled=registry.is_on(s),
                hash=s.content_hash,
                used=sent.get(id, 0),
                used_by=sorted(users.get(id, ())),
                text=text,
            )
        )
    return made


def capabilities(orc: Orchestrator) -> list[api.CapabilityView]:
    registry = orc.registry
    made = []
    for id, c in sorted(registry.capabilities.items()):
        offered = []
        for agent in registry.agents.values():
            if how := registry.meets(agent.capabilities, id):
                why = "offers it directly" if how == "exact" else f"offers {how}, which is close enough"
                offered.append({"id": agent.id, "why": why})
        made.append(
            api.CapabilityView(
                id=id,
                description=c.description,
                compatible=c.compatible,
                agents=offered,
                skills=sorted(s.id for s in registry.skills.values() if id in s.capabilities),
            )
        )
    return made


# ---- projects


def _git_facts(repo: Path) -> dict:
    """Branch, commit and remotes read from git's own files, so that no program is started."""
    found = {"branch": None, "head": None, "remotes": []}
    git = repo / ".git"
    try:
        if git.is_file():  # a linked worktree
            git = repo / git.read_text("utf-8").removeprefix("gitdir:").strip()
        common = git
        if (git / "commondir").is_file():
            common = git / (git / "commondir").read_text("utf-8").strip()
        head = (git / "HEAD").read_text("utf-8").strip()
        if head.startswith("ref: "):
            ref = head[5:]
            found["branch"] = ref.removeprefix("refs/heads/")
            head = ""
            if (common / ref).is_file():
                head = (common / ref).read_text("utf-8").strip()
            elif (common / "packed-refs").is_file():
                for line in (common / "packed-refs").read_text("utf-8").splitlines():
                    if line.endswith(f" {ref}"):
                        head = line.split()[0]
        found["head"] = head[:7] or None
        remote = False
        for line in (common / "config").read_text("utf-8", errors="replace").splitlines():
            line = line.strip()
            if line.startswith("["):
                remote = line.startswith('[remote "')
            elif remote and line.split("=")[0].strip() == "url":
                found["remotes"].append(strip_credentials(line.split("=", 1)[1].strip()))
    except (OSError, ValueError, IndexError):
        pass
    return found


def _project(row, workflows: int, **known) -> api.ProjectView:
    path = Path(row["path"])
    exists = path.is_dir()
    stack = _json(row["stack_json"], [])
    if not stack and exists:
        try:
            config = ProjectConfig.model_validate_json(row["config"])
            stack = _remember(("stack", str(path)), 60, lambda: project_stack(config, path))
        except (ValueError, OSError):
            stack = []
    facts = (_git_facts(path) if exists else {"branch": None, "head": None, "remotes": []}) | {
        k: v for k, v in known.items() if k in ("branch", "head", "remotes")
    }
    changed = known.get("changed")
    health, problem = "ok", ""
    if not exists:
        health, problem = "missing", "The folder is gone"
    elif not (path / ".git").exists():
        health, problem = "warn", "It is not a git repository"
    elif known.get("problem"):
        health, problem = "warn", known["problem"]
    elif changed:
        health, problem = "warn", f"{changed} file(s) are not committed"
    elif facts["head"] is None:
        health, problem = "unknown", "No commit could be read"
    wt = home() / "wt"
    copies = sum(1 for run in known.get("run_ids", ()) if (wt / run).is_dir() for _ in (wt / run).iterdir())
    return api.ProjectView(
        id=row["id"],
        name=row["name"],
        path=row["path"],
        exists=exists,
        stack=stack,
        changed=changed,
        worktrees=copies,
        workflows=workflows,
        health=health,
        problem=problem,
        **facts,
    )


def _runs_by_project(orc: Orchestrator) -> dict[int, list[str]]:
    found: dict[int, list[str]] = {}
    for r in orc.db.all("SELECT id, project_id FROM workflow_runs"):
        found.setdefault(r["project_id"], []).append(r["id"])
    return found


def projects(orc: Orchestrator) -> list[api.ProjectView]:
    """Uncommitted files are counted by git, so they are known only just after a project's page was open."""
    by_project = _runs_by_project(orc)
    made = []
    for p in orc.db.all("SELECT * FROM projects ORDER BY name LIMIT ?", RUNS):
        ids = by_project.get(p["id"], [])
        kept = _remembered.get(("changed", p["path"]))
        changed = kept[1] if kept and time.monotonic() - kept[0] < 30 else None
        made.append(_project(p, len(ids), run_ids=ids, changed=changed))
    return made


def _look_at(path: Path, wt: Path):
    """What git says about a project and its working copies. Local commands only."""
    info = inspect(path)
    copies = []
    for w in info.worktrees:
        folder = Path(w.path)
        if not folder.resolve().is_relative_to(wt):
            continue
        try:
            changed = len(changed_entries(folder)) if len(copies) < 20 else None
        except (RepositoryError, OSError, RuntimeError):
            changed = None
        copies.append((folder, w.branch or "", changed))
    return info, copies


def repository(orc: Orchestrator, project_id: int) -> api.RepositoryView:
    row = orc.db.one("SELECT * FROM projects WHERE id = ?", project_id)
    if row is None:
        raise ForgeError("that project is not registered")
    path = Path(row["path"])
    config = orc.config(row)
    clean = _Clean(orc)
    wt = (home() / "wt").resolve()
    info, copies, problem = None, [], ""
    try:
        info, copies = _remember(("repository", str(path)), 15, lambda: _look_at(path, wt))
    except (RuntimeError, OSError) as e:
        problem = clean(str(e))[:300]
    states = {
        r["id"]: view._status(r)
        for r in orc.db.all("SELECT * FROM workflow_runs WHERE project_id = ?", project_id)
    }
    worktrees = []
    for folder, branch, changed in copies:
        run_id = folder.parent.name
        status = states.get(run_id)
        removable = status in OVER
        why = "" if removable else "This run is not finished."
        if status == Status.WAITING:
            why = "This run waits for your decision."
        elif run_id == "manual":
            why = "You made this copy with `forge repo worktree create`; remove it with `forge repo worktree remove`."
        elif status is None:
            why = "FORGE has no record of this run."
        worktrees.append(
            api.WorktreeView(
                task=folder.name,
                run_id=run_id if status else None,
                branch=branch,
                path=str(folder),
                state="waiting for you"
                if status == Status.WAITING
                else status or ("made by hand" if run_id == "manual" else "unknown"),
                changed=changed,
                removable=removable,
                why=why,
            )
        )
    known = {"run_ids": list(states), "problem": problem}
    if info:
        _remembered[("changed", row["path"])] = (time.monotonic(), info.changed_files)
        known |= {
            "branch": info.branch,
            "head": info.head and info.head[:7],
            "remotes": list(info.remotes.values()),
            "changed": info.changed_files,
            "problem": clean(info.config_error or ""),
        }
    return api.RepositoryView(
        project=_project(row, len(states), **known),
        commits=[
            {"sha": c.sha[:7], "subject": clean(c.subject), "at": c.date}
            for c in (info.recent_commits if info else [])
        ],
        protected=info.protected_paths if info else config.paths.protected,
        setup=[{"name": c.name, "command": c.command} for c in config.setup],
        checks=[{"name": c.name, "command": c.command} for c in config.checks],
        architecture=config.architecture,
        conventions=config.conventions,
        skills=[s.id for s in _project_skills(path)],
        worktrees=worktrees,
    )


# ---- quality


def _reports(run_id: str):
    """Test and coverage counts, while the run's working copy still holds its reports."""
    folder = home() / "wt" / run_id / "main"
    if not folder.is_dir():
        return None
    return _remember(("reports", str(folder)), 60, lambda: detect_quality_reports(folder))


def quality(orc: Orchestrator) -> api.Quality:
    rows = orc.db.all(
        "SELECT w.*, p.name AS project FROM workflow_runs w JOIN projects p ON p.id = w.project_id "
        "WHERE EXISTS (SELECT 1 FROM gate_results g WHERE g.run_id = w.id) "
        "ORDER BY w.created_at DESC, w.id DESC LIMIT 30"
    )
    clean = _Clean(orc)
    gates: dict[str, list] = {}
    if rows:
        ids = [r["id"] for r in rows]
        for g in orc.db.all(f"SELECT * FROM gate_results WHERE run_id IN ({_marks(ids)}) ORDER BY id", *ids):
            gates.setdefault(g["run_id"], []).append(g)
    clean.warm([g["detail"] for found in gates.values() for g in found])
    made, totals = [], {"passed": 0, "failed": 0, "undecided": 0}
    for place, r in enumerate(rows):
        mine = gates[r["id"]][-50:]
        latest = {(g["gate_type"], g["name"]): g["passed"] for g in gates[r["id"]]}
        verdict = "failed" if 0 in latest.values() else "undecided" if None in latest.values() else "passed"
        totals[verdict] += 1
        found = _reports(r["id"]) if place < 10 else None
        coverage = tests = None
        if found and found.coverage and found.coverage.lines_total:
            coverage = found.coverage.lines_covered / found.coverage.lines_total
        if found and found.tests:
            t = found.tests
            failed = t.failures + t.errors
            tests = {"passed": t.tests - failed - t.skipped, "failed": failed, "skipped": t.skipped}
        review = _json(r["review"], {})
        made.append(
            api.QualityRun(
                run_id=r["id"],
                title=_title(clean(r["request"])),
                project=r["project"],
                checks=[_check(c, clean) for c in orc.checks(r["id"])],
                gates=[_gate(g, clean) for g in mine],
                findings=clean.data(review.get("findings", [])),
                coverage=coverage,
                tests=tests,
                at=mine[-1]["at"],
            )
        )
    return api.Quality(runs=made, **totals)


# ---- routing and analytics


@_still
def routing(orc: Orchestrator) -> list[api.RouteView]:
    work: dict[str, list] = {}
    for agent in orc.registry.agents.values():
        work.setdefault(agent.profile, []).append(agent)
    loaded, effective = _definitions(orc)
    states = {
        r["integration_id"]: r["state"]
        for r in orc.db.all("SELECT integration_id, state FROM integration_connections WHERE project_id = 0")
    }
    models = []
    for id, d in sorted(loaded.definitions.items()):
        if d.kind != "model_provider":
            continue
        why = "it cannot read or edit files in a workspace, which this work needs"
        if not effective[id].enabled:
            why = "it is switched off"
        elif states.get(id) in ("disabled", "disconnected", "auth_required"):
            why = f"its connection state is {states[id].replace('_', ' ')}"
        models += [
            api.Candidate(id=id, kind="model_provider", model=m.id, eligible=False, reason=why)
            for m in d.models
        ]
    order = list(view.PROFILES)
    made = []
    for profile, found in sorted(work.items(), key=lambda item: order.index(item[0])):
        writer = next((a for a in found if a.writes), None)
        choices: list[RouteChoice] = orc.router.explain(writer or found[0])
        engines = []
        for c in choices:
            adapter = orc.integrations.adapters.get(c.engine)
            engines.append(
                api.Candidate(
                    id=c.engine,
                    kind="agent_runtime",
                    model=adapter.model if adapter else None,
                    eligible=c.eligible,
                    reason=c.reason,
                )
            )
        made.append(
            api.RouteView(
                work=view.PROFILES.get(profile, profile),
                agents=[a.id for a in found],
                needs=["edit files" if writer else "read the project"],
                candidates=engines + models,
                chosen=next((c.id for c in engines if c.eligible), None),
            )
        )
    return made


def analytics(orc: Orchestrator, days: int = 7) -> api.Analytics:
    """`days` counts today; 0 means everything on record."""
    since = None
    if days > 0:
        today = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
        since = today - timedelta(days=min(days, 3650) - 1)
    found = usage.analytics(orc.db, since)
    lost: dict[str, float] = {}
    for kind, seconds in found.lost_seconds.items():
        words = PROBLEMS.get(kind, "failed")
        lost[words] = lost.get(words, 0) + seconds
    return found.model_copy(update={"lost_seconds": lost})


# ---- security

POLICIES = [
    ("Use something nobody listed", "refuses it", "integration definitions, permissions"),
    ("Use a tool nobody has classified or reviewed", "refuses it", "integrations/permissions.py"),
    ("Only read", "allows it inside the integration's scope", "integration definitions"),
    ("Change files", "allows it only in the task's own copy", "gate G3, workspace.py"),
    (
        "Change something others can see",
        "does what the definition says, usually asks you",
        "approval_required",
    ),
    ("Delete or overwrite", "asks you every time", "integrations/permissions.py"),
    ("Touch production", "refuses unless the definition names it, then asks every time", "permissions.py"),
    ("Run a shell or reach the network itself", "never allows it", "execution.py"),
    ("Change secrets, CI or check settings", "refuses the change", "workspace.py"),
    ("Start work on a plan", "asks you first", "engine.py"),
    ("Deliver finished work", "asks you first; it never pushes", "engine.py"),
]


@_still
def security(orc: Orchestrator) -> api.Security:
    loaded, effective = _definitions(orc)
    operations = _operations(orc)
    clean = _Clean(orc)
    staff = list(orc.registry.agents.values())
    rows, endpoints = [], []
    used_by: dict[str, list[str]] = {}
    for id, on in sorted(effective.items()):
        d = on.definition
        for operation, reviewed in operations.get(id, []):
            risk = permissions.effective_risk(d, operation)
            access = {a.id: _decide(on, operation, reviewed, a).outcome for a in staff}
            if d.kind == "native" and operation.name not in AGENT_NATIVE:
                access = dict.fromkeys(access, "not_offered")
            rows.append(
                {
                    "integration": id,
                    "operation": operation.name,
                    "risk": risk and risk.value,
                    "access": access,
                }
            )
        if d.endpoint:
            endpoints.append({"integration": id, "address": clean(strip_credentials(d.endpoint))})
        refs = [d.auth_ref, *d.environment.values(), *d.headers.values()]
        for ref in dict.fromkeys(r for r in refs if r and r.startswith("secretref://")):
            used_by.setdefault(ref, []).append(id)
    stored = [r["ref"] for r in orc.db.all("SELECT ref FROM credential_refs ORDER BY ref LIMIT ?", RUNS)]
    secrets = []
    for ref in sorted({*used_by, *stored}):
        try:
            info = orc.integrations.secrets.info(ref)
        except (IntegrationFailure, ValueError):
            continue
        secrets.append(
            api.SecretView(
                ref=ref,
                status=info.status,
                kind=info.kind,
                scopes=info.scopes,
                expires_at=info.expires_at and info.expires_at.isoformat(),
                used_at=info.used_at and info.used_at.isoformat(),
                used_by=used_by.get(ref, []),
                command=f"forge secret set {ref.removeprefix('secretref://')}",
            )
        )
    return api.Security(
        agents=[a.id for a in staff],
        rows=rows,
        secrets=secrets,
        endpoints=endpoints,
        blocked=_calls(orc, clean, "WHERE decision = 'denied'"),
        # The page reads `rule` and `effect`.
        policies=[
            {"name": name, "text": text, "where": where, "rule": name, "effect": text}
            for name, text, where in POLICIES
        ],
    )


# ---- this PC

SETTINGS = {
    "max_coding_agents": ("Execution", "Agents that write code at the same time"),
    "max_light_workers": ("Execution", "Agents that only write docs or tests, at the same time"),
    "max_heavy_checks": ("Execution", "Builds and test runs at the same time"),
    "max_parallel_tasks": ("Execution", "Tasks of any kind at once; not set means the coding agents"),
    "max_graph_tasks": ("Execution", "The most tasks one plan may have, fixes included"),
    "max_graph_depth": ("Execution", "The longest chain of tasks a plan may have"),
    "max_fix_rounds": ("Execution", "How often FORGE repairs failed checks by itself"),
    "max_turns": ("Execution", "Steps one engine run may take"),
    "lease_seconds": ("Execution", "How long a task stays claimed without a sign of life"),
    "max_cpu_percent": ("Resources", "Start nothing more while the processor is busier than this; 0 is off"),
    "max_processes": ("Resources", "Start nothing more while this many programs run; 0 is off"),
    "min_free_disk_mb": ("Resources", "Disk space that must be free before anything starts"),
    "min_free_mb": ("Resources", "Memory that must be free before an agent starts"),
    "memory_reserve_mb": ("Resources", "Memory kept free on top of what an engine uses"),
    "memory_poll_seconds": ("Resources", "How often FORGE looks again while it waits for memory"),
    "engine_memory_mb": ("Resources", "Expected memory of each engine"),
    "context_budget_tokens": ("Context", "Repository text put in one prompt, estimated"),
    "skill_budget_tokens": ("Context", "Skills put in one prompt, estimated"),
    "routing": ("Engines", "Which engines do each kind of work"),
    "engines": ("Engines", "Settings of single engines"),
    "retry": ("Engines", "When a failed try is repeated"),
    "quota_cooldown_minutes": ("Engines", "Minutes to leave an engine alone after a usage limit"),
    "opencode_model_allowlist": ("Engines", "Free models OpenCode may use"),
}


def _settings(orc: Orchestrator) -> list[api.Setting]:
    path = home() / "config.yaml"
    try:
        written = set(yaml.safe_load(path.read_text("utf-8")) or {}) if path.exists() else set()
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        written = set()
    now, default = orc.settings.model_dump(mode="json"), Settings().model_dump(mode="json")
    return [
        api.Setting(
            group=group,
            key=key,
            value=now[key],
            default=default[key],
            source="global" if key in written else "default",
            help=text,
        )
        for key, (group, text) in SETTINGS.items()
    ]


def _diagnostics(orc: Orchestrator, pulse: api.SystemPulse) -> list[api.Diagnostic]:
    def found(name, ok, detail, fix="", bad="bad"):
        return api.Diagnostic(name=name, state="ok" if ok else bad, detail=detail, fix="" if ok else fix)

    git = program("git")
    version = ".".join(map(str, sys.version_info[:3]))
    checks = [
        found("Git", git, git or "not found", "Install Git for Windows."),
        found("Python", True, version),
        found("Database", pulse.database == "ok", pulse.database, "Restore it from a copy."),
        found(
            "Memory",
            pulse.memory_free_mb >= pulse.memory_needed_mb,
            f"{pulse.memory_free_mb} MB free, {pulse.memory_needed_mb} MB needed to start an agent",
            "Close other programs.",
            "warn",
        ),
        found(
            "Disk",
            pulse.disk_free_mb >= orc.settings.min_free_disk_mb,
            f"{pulse.disk_free_mb} MB free",
            "Free some space.",
        ),
    ]
    loaded, effective = _definitions(orc)
    last = {
        r["integration_id"]: r
        for r in orc.db.all("SELECT * FROM integration_connections WHERE project_id = 0")
    }
    clean = _Clean(orc)
    for name, adapter in orc.integrations.adapters.items():
        label = getattr(effective.get(name) and effective[name].definition, "name", "") or name
        off = name in effective and not effective[name].enabled
        if not adapter.config.enabled or off:
            checks.append(api.Diagnostic(name=label, state="unknown", detail="switched off"))
        elif not adapter.executable():
            checks.append(found(label, False, "not installed", "Install it, or set its path.", "warn"))
        elif row := last.get(name):
            state = {"healthy": "ok", "degraded": "warn", "unknown": "unknown"}.get(row["state"], "bad")
            detail = clean(row["detail"]) or row["version"] or row["state"]
            checks.append(api.Diagnostic(name=label, state=state, detail=detail))
        else:
            checks.append(api.Diagnostic(name=label, state="unknown", detail="installed, not tested"))
    for title, problems in (
        ("Agents and skills", orc.registry.problems),
        ("Integration files", loaded.problems),
    ):
        errors = [p for p in problems if p.level == "error"]
        checks.append(
            found(
                title,
                not problems,
                clean("; ".join(str(p) for p in (errors or problems)[:3])) or "no problems found",
                "Correct the file named here.",
                "bad" if errors else "warn",
            )
        )
    return checks


def _process(pid: int | None, started: float | None, name: str, role: str) -> api.ProcessView | None:
    """A process FORGE recorded, if it is still the same one."""
    if pid is None:
        return None
    try:
        process = psutil.Process(pid)
        created = process.create_time()
        if started is not None and abs(created - started) > 1:
            return None
        kept = _processes.get((pid, created))
        cpu = None
        if kept:
            cpu = kept.cpu_percent()
        else:
            kept = _processes[pid, created] = process
            kept.cpu_percent()
        children = kept.children(recursive=True)
        memory = kept.memory_info().rss
        for child in children:
            try:
                memory += child.memory_info().rss
            except psutil.Error:
                continue
    except psutil.Error:
        return None
    return api.ProcessView(
        pid=pid,
        name=name,
        role=role,
        memory_mb=memory // 2**20,
        cpu_percent=cpu,
        seconds=max(0, round(time.time() - created)),
        children=len(children),
    )


def _size(label: str, folder: Path) -> api.Meter:
    """The size of one of FORGE's folders. A very large one is only counted so far."""

    def count() -> tuple[int, bool]:
        total, seen, left = 0, 0, [folder]
        while left:
            try:
                entries = list(os.scandir(left.pop()))
            except OSError:
                continue
            for entry in entries:
                seen += 1
                if seen > 5000:
                    return total, False
                try:
                    if entry.is_dir(follow_symlinks=False) and not entry.is_junction():
                        left.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
        return total, True

    total, whole = _remember(("size", str(folder)), 60, count)
    return api.Meter(label=label if whole else f"{label}, at least", value=round(total / 2**20, 1), unit="MB")


def system(orc: Orchestrator) -> api.System:
    pulse = _pulse(orc)
    processes = [_process(os.getpid(), None, "python", "This window's server")]
    owned = orc.db.all("SELECT * FROM workflow_runs WHERE owner_pid IS NOT NULL")
    for r in owned:
        if r["owner_pid"] != os.getpid():
            processes.append(
                _process(r["owner_pid"], r["owner_started"], "forge worker", f"Works on run {r['id']}")
            )
    alive = {r["id"] for r in owned if orc._working(r)}
    attempts = orc.db.all("SELECT * FROM agent_runs WHERE status = 'running' ORDER BY id DESC LIMIT 20")
    attempts = [a for a in attempts if a["run_id"] in alive]
    for a in attempts:
        if a["pid"] and a["pid_started"]:
            processes.append(_process(a["pid"], a["pid_started"], a["engine"], a["agent"]))
    light = sum(a["writes"] in ("tests", "docs") for a in attempts)
    heavy = 0
    if alive:
        heavy = orc.db.one(
            "SELECT COUNT(*) FROM tasks WHERE resource = 'heavy' AND status IN ('running', 'validating') "
            f"AND run_id IN ({_marks(alive)})",
            *alive,
        )[0]
    database = home() / "forge.db"
    size = sum(p.stat().st_size for p in (database, database.with_name("forge.db-wal")) if p.exists())
    settings = orc.settings
    return api.System(
        pulse=pulse,
        diagnostics=_diagnostics(orc, pulse),
        processes=[p for p in processes if p],
        storage=[
            api.Meter(label="Database", value=round(size / 2**20, 1), unit="MB"),
            _size("Run records", home() / "runs"),
            _size("Working copies", home() / "wt"),
        ],
        slots=[
            api.Meter(label="Coding agents", value=len(attempts) - light, limit=settings.max_coding_agents),
            api.Meter(label="Light workers", value=light, limit=settings.max_light_workers),
            api.Meter(label="Builds and tests", value=heavy, limit=settings.max_heavy_checks),
        ],
        settings=_settings(orc),
        config_path=str(home() / "config.yaml"),
    )


BUILDERS = {
    f.__name__: f
    for f in (
        overview,
        workflows,
        tasks,
        approvals,
        activity,
        agents,
        skills,
        capabilities,
        runs,
        projects,
        quality,
        integrations,
        calls,
        routing,
        security,
        system,
        audit_export,
    )
}
