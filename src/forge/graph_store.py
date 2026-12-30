"""The task graph of a run as it is stored: its versions, its tasks and what they depend on.

A version is never changed, and tasks are never deleted. Work that has to be redone becomes a new version.
"""

import json

from .config import Settings
from .db import DB, now
from .execution import Blocked, ForgeError
from .graph import Dependency, TaskGraph, TaskNode, TaskState
from .models import TASK_FINAL, Condition, Plan, Stage, TaskStatus
from .plans import WORK, build_graph, finish_steps, follow_up, step_key
from .registry import Registry
from .select import match_agents
from .state import StateService

REFUSED = "approval_rejected"  # tasks.failure of a task the user said no to


class GraphStore:
    def __init__(self, db: DB, state: StateService, settings: Settings, registry: Registry):
        self.db, self.state, self.settings, self.registry = db, state, settings, registry

    def tasks(self, run_id: str) -> list:
        return self.db.all("SELECT * FROM tasks WHERE run_id = ? ORDER BY id", run_id)

    def get(self, run_id: str, revision: int | None = None) -> TaskGraph:
        """A stored version of the graph; the newest one by default."""
        row = self.db.one(
            "SELECT * FROM workflow_revisions WHERE run_id = ? AND (? IS NULL OR revision = ?) ORDER BY revision DESC",
            run_id, revision, revision,
        )  # fmt: skip
        if row is None:
            raise ForgeError(f"run {run_id} has no such plan yet")
        return TaskGraph.model_validate_json(row["graph_json"])

    def save(
        self, run_id: str, graph: TaskGraph, reason: str, author: str, approved_by: str | None = None
    ) -> int:
        last = self.db.one("SELECT MAX(revision) FROM workflow_revisions WHERE run_id = ?", run_id)[0] or 0
        self.db.insert(
            "workflow_revisions", run_id=run_id, revision=last + 1, graph_json=graph.model_dump_json(),
            plan_hash=graph.plan_hash, reason=reason, author=author, created_at=now(),
            approved_at=now() if approved_by else None, approved_by=approved_by,
        )  # fmt: skip
        self.state.event(
            run_id, "graph_revised", actor=author, revision=last + 1, reason=reason, hash=graph.plan_hash
        )
        return last + 1

    def start(self, run) -> None:
        """Make the approved version of the graph the one that runs."""
        run_id = run["id"]
        row = self.db.one("SELECT * FROM workflow_revisions WHERE run_id = ? ORDER BY revision DESC", run_id)
        if row is None:  # planned by a version of FORGE that kept only the plan
            graph = build_graph(
                Plan.model_validate_json(run["plan"]),
                {a.id: a.writes for a in self.registry.all_agents.values()},
            )
            self.save(run_id, graph, "planned", "forge")
            return self.start(run)
        self.db.update("workflow_revisions", row["id"], approved_at=now(), approved_by="user")
        self.db.update("workflow_runs", run_id, graph_version=row["revision"], stage=Stage.DESIGN)
        self.insert(run_id, TaskGraph.model_validate_json(row["graph_json"]).tasks, row["revision"])

    def insert(self, run_id: str, nodes: list[TaskNode], revision: int, status=TaskStatus.PENDING) -> None:
        for n in nodes:
            needs = [c for c in n.capabilities if c in self.registry.capabilities]
            match = next((m for m in match_agents(self.registry, needs) if m.agent == n.agent), None)
            self.db.insert(
                "tasks", run_id=run_id, key=n.key, kind=n.kind, title=n.title, description=n.description,
                agent=n.agent, acceptance=json.dumps(n.acceptance), status=status,
                capabilities=json.dumps(n.capabilities), agent_reason=match.reason if match else "",
                revision=revision, priority=n.priority, resource=n.resource, risk=n.risk, approval=n.approval,
                optional=n.optional, files=json.dumps(n.files), timeout_minutes=n.timeout_minutes,
                max_attempts=n.max_attempts,
            )  # fmt: skip
        ids = {t["key"]: t["id"] for t in self.tasks(run_id)}
        for n in nodes:
            for d in n.depends_on:
                self.db.insert(
                    "task_dependencies", task_id=ids[n.key], depends_on=ids[d.task], condition=d.condition
                )

    def extend(
        self, run_id: str, nodes: list[TaskNode], why: str, *, author="forge", keep: int | None = None
    ) -> None:
        """A new version of the graph: what has not started is replaced by `nodes`. Nothing is deleted.

        FORGE may do this on its own only within the fix rounds the settings allow.
        """
        with self.db.tx():
            for t in self.tasks(run_id):
                if t["id"] != keep and t["status"] not in TASK_FINAL:
                    self.state.task(t["id"], TaskStatus.SKIPPED, reason=f"replaced: {why}")
            if len(self.tasks(run_id)) + len(nodes) > self.settings.max_graph_tasks:
                raise Blocked(
                    f"this run already has {len(self.tasks(run_id))} tasks and may not grow past "
                    f"{self.settings.max_graph_tasks} (max_graph_tasks in the settings)", "too_many_tasks"
                )  # fmt: skip
            graph = TaskGraph(tasks=[*self.nodes(run_id), *nodes])
            revision = self.save(
                run_id, graph, why, author, approved_by="user" if author == "user" else "policy"
            )
            self.insert(run_id, nodes, revision)
            self.db.update("workflow_runs", run_id, graph_version=revision)

    def nodes(self, run_id: str) -> list[TaskNode]:
        """The tasks of a run as nodes again."""
        states, writes = self.states(run_id), self.roles()
        return [
            TaskNode(
                key=t["key"], kind=t["kind"], title=t["title"], description=t["description"], agent=t["agent"],
                capabilities=json.loads(t["capabilities"]), depends_on=states[t["key"]].depends_on,
                acceptance=json.loads(t["acceptance"]), files=json.loads(t["files"]), risk=t["risk"],
                writes=writes.get(t["agent"]) if t["kind"] in WORK else None, approval=t["approval"],
                optional=bool(t["optional"]), priority=t["priority"], resource=t["resource"],
                timeout_minutes=t["timeout_minutes"], max_attempts=t["max_attempts"],
            )
            for t in self.tasks(run_id)
        ]  # fmt: skip

    def roles(self) -> dict[str, str | None]:
        return {a.id: a.writes for a in self.registry.all_agents.values()}

    def states(self, run_id: str) -> dict[str, TaskState]:
        needs: dict[int, list[Dependency]] = {}
        for d in self.db.all(
            """SELECT d.*, p.key FROM task_dependencies d JOIN tasks p ON p.id = d.depends_on
               WHERE p.run_id = ? ORDER BY p.id""",
            run_id,
        ):
            needs.setdefault(d["task_id"], []).append(Dependency(task=d["key"], condition=d["condition"]))
        return {
            t["key"]: TaskState(
                t["key"], TaskStatus(t["status"]), needs.get(t["id"], []), held=t["failure"] == REFUSED
            )
            for t in self.tasks(run_id)
        }

    def stuck(self, run_id: str) -> list:
        """Failed tasks that nothing has dealt with: the work needs them, and no later task answers them."""
        states = self.states(run_id)
        answered = {
            d.task for s in states.values() for d in s.depends_on
            if d.condition == Condition.FINISHED and s.status != TaskStatus.SKIPPED
        }  # fmt: skip
        return [
            t for t in self.tasks(run_id)
            if t["status"] == TaskStatus.FAILED and not t["optional"] and t["key"] not in answered
        ]  # fmt: skip

    def next_number(self, run_id: str, kind: str) -> int:
        """The next free number for a task FORGE adds. A planned task may already be called fix-1."""
        taken = {t["key"] for t in self.tasks(run_id)}
        n = 1
        while {f"{kind}-{n}", step_key(kind, n)} & taken:
            n += 1
        return n

    def finish(self, run_id: str, after: list[TaskNode]) -> list[TaskNode]:
        """Fresh check, review and report tasks behind `after`."""
        number = max(self.next_number(run_id, k) for k in ("check", "review", "report"))
        return finish_steps([Dependency(task=n.key) for n in after], number)

    def adopt(self, run) -> None:
        """Give a run from before milestone 4 the graph it never had, at the point it had reached."""
        run_id = run["id"]
        if run["graph_version"] or run["stage"] == Stage.PLAN or not run["plan"]:
            return
        order = [*(Stage(x) for x in "design build check review report delivery revise".split())]
        reached = order.index(run["stage"])
        old = self.tasks(run_id)
        nodes = build_graph(Plan.model_validate_json(run["plan"]), self.roles()).tasks
        design = nodes[0]
        ends = finish_steps([Dependency(task=t["key"]) for t in old if t["status"] != TaskStatus.SKIPPED], 1)
        graph = TaskGraph(tasks=[design, *self.nodes(run_id), *ends])
        revision = self.save(run_id, graph, "taken over from an earlier version of FORGE", "forge", "user")
        for node, stage in zip(
            [design, *ends], [Stage.DESIGN, Stage.CHECK, Stage.REVIEW, Stage.REPORT], strict=True
        ):
            past = order.index(stage) < reached
            self.insert(run_id, [node], revision, TaskStatus.SUCCEEDED if past else TaskStatus.PENDING)
        if run["stage"] == Stage.DESIGN:
            ids = {t["key"]: t["id"] for t in self.tasks(run_id)}
            for t in old:
                self.db.insert("task_dependencies", task_id=t["id"], depends_on=ids[design.key])
        self.db.update("workflow_runs", run_id, graph_version=revision)
        if run["stage"] == Stage.REVISE:
            self.extend(run_id, [follow_up("revise", 1)], "the user rejected the delivery", author="user")
