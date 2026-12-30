"""Run workflows: plan, ask, then work through the task graph until it needs the user or is done.

Everything lives in SQLite, so a run continues where it was after a crash. `state.py` makes every change of state,
`graph.py` says which tasks can start, `scheduler.py` which of those start now, and `steps.py` what each one does.
"""

import asyncio
import json
import os
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import psutil
from pydantic import BaseModel

from . import prompts, report, templates
from .adapters import Adapter, all_adapters
from .adapters.antigravity import write_context
from .checks import CheckResult, run_checks
from .compose import compose
from .config import ProjectConfig, Settings, home
from .context import ContextPackager, manifest, references, repo_map
from .contract import ContextPack, ErrorCategory, ExecutionResult, SkillReference, ToolServer
from .db import DB, now
from .definitions import Agent, Composed, Work
from .execution import Assignment, Blocked, Cancelled, ExecutionService, ForgeError, Outcome
from .graph import Dependency, TaskGraph, path_lengths, resolve, validate_graph
from .graph_store import REFUSED, GraphStore
from .integrations.contract import Caller
from .integrations.hub import Integrations, grants_of, server_for
from .models import (
    TASK_FINAL,
    TASK_LEASED,
    TASK_LIVE,
    ApprovalStatus,
    AskedTask,
    Condition,
    Design,
    Plan,
    PlanTask,
    Resource,
    Stage,
    Status,
    TaskStatus,
    plan_model,
)
from .plans import WORK, build_graph, follow_up, plan_problems
from .process import is_alive, kill_leftovers, kill_tree
from .projects import project_stack, with_usual_tests
from .registry import Registry, RegistryError
from .registry_store import RegistryStore
from .router import Router
from .scheduler import Candidate, Limits, MemoryGate, ResourceGuard, run_graph
from .select import pick_agent, select_skills
from .state import IllegalTransition, LeaseLost, StateService
from .steps import Done, Steps
from .workspace import GitError, MergeConflict, Workspace, git, head

STAGE_OF = {
    "design": Stage.DESIGN, "build": Stage.BUILD, "fix": Stage.BUILD, "check": Stage.CHECK, "triage": Stage.CHECK,
    "review": Stage.REVIEW, "report": Stage.REPORT, "revise": Stage.REVISE,
}  # fmt: skip
PAUSED = "paused by you; `forge resume` continues"
EXTRA = set(PlanTask.model_fields) - set(AskedTask.model_fields)  # what only a user can set on a task


class Orchestrator:
    def __init__(
        self,
        db: DB,
        settings: Settings,
        adapters: dict[str, Adapter] | None = None,
        say: Callable[[str], None] = print,
        gate: MemoryGate | None = None,
    ):
        self.db, self.settings, self.say = db, settings, say
        self.state = StateService(db, settings.lease_seconds)
        self.store = RegistryStore(db)
        self.registry = Registry.load(settings, off=self.store.off())
        self.integrations = Integrations(db, settings, adapters or all_adapters(settings))
        self.router = Router(
            db, self.integrations.adapters, settings.quota_cooldown_minutes, self.integrations.runtimes_off
        )
        self.guard = ResourceGuard(settings, gate)
        self.service = ExecutionService(db, settings, self.router, self.guard, self._tools)
        self.graphs = GraphStore(db, self.state, settings, self.registry)
        self.steps = Steps(self)

    @property
    def agents(self) -> dict[str, Agent]:
        return self.registry.agents

    def _tools(self, work: Assignment, attempt: str) -> ToolServer | None:
        """The tool server for one attempt, if the user has switched on a tool that its agent may use."""
        run = self.row(work.workflow_run_id)
        caller = Caller(
            agent_id=work.agent.id, project_id=run["project_id"], run_id=run["id"], task_id=work.task_row_id,
            run_uuid=attempt, grants=grants_of(run["tools"]),
        )  # fmt: skip
        tools = self.integrations.wants_tools(caller, work.agent.writes is not None)
        return server_for(attempt, tools) if tools else None

    # ---- run records -------------------------------------------------------------------------

    def row(self, run_id: str):
        row = self.db.one("SELECT * FROM workflow_runs WHERE id = ?", run_id)
        if row is None:
            raise ForgeError(f"no run called {run_id}")
        return row

    def project(self, run):
        return self.db.one("SELECT * FROM projects WHERE id = ?", run["project_id"])

    def config(self, run) -> ProjectConfig:
        return ProjectConfig.model_validate_json(run["config"])

    def workspace(self, run) -> Workspace:
        return Workspace(Path(self.project(run)["path"]), home() / "wt", run["id"])

    def run_dir(self, run_id: str) -> Path:
        path = home() / "runs" / run_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def files(self, cwd: Path) -> str:
        return repo_map(cwd)

    def note(self, run_id: str, kind: str, message: str) -> None:
        self.db.event(run_id, kind, message)
        self.say(message)

    def artifact(self, run_id: str, kind: str, name: str, text: str, task=None) -> Path:
        """Store a file with the run. An earlier version under the same name is kept beside it."""
        path = self.run_dir(run_id) / name
        old = self.db.one("SELECT id FROM artifacts WHERE run_id = ? AND path = ?", run_id, str(path))
        if old and path.exists():
            n = 1
            while (kept := path.with_name(f"{path.stem}.{n}{path.suffix}")).exists():
                n += 1
            path.replace(kept)
            self.db.update("artifacts", old["id"], path=str(kept))
        path.write_text(text, "utf-8", newline="\n")
        if not old or path != Path(self.db.one("SELECT path FROM artifacts WHERE id = ?", old["id"])["path"]):
            self._link(run_id, kind, path, task)
        return path

    def _link(self, run_id: str, kind: str, path: Path, task=None) -> None:
        lease = task and self.db.one("SELECT run_uuid FROM task_leases WHERE task_id = ?", task["id"])
        self.db.insert(
            "artifacts", run_id=run_id, kind=kind, path=str(path), created_at=now(),
            task_id=task["id"] if task else None, run_uuid=lease["run_uuid"] if lease else None,
        )  # fmt: skip

    def attach(self, run_id: str, files: list[tuple[str, bytes]]) -> None:
        """Store files from the user. Agents get copies inside their own worktree."""
        folder = self.run_dir(run_id) / "attachments"
        names = json.loads(self.row(run_id)["attachments"])
        for raw, content in files:
            clean = re.sub(r"[^\w. ()-]", "_", re.split(r"[\\/]", raw)[-1]).strip(". ")[-80:] or "file"
            # The prefix keeps names unique and clear of reserved Windows names such as CON.
            name = f"{len(names) + 1}-{clean}"
            folder.mkdir(exist_ok=True)
            (folder / name).write_bytes(content)
            names.append(name)
        self.db.update("workflow_runs", run_id, attachments=json.dumps(names))

    def create_run(
        self,
        project,
        request: str,
        files: list[tuple[str, bytes]] = (),
        *,
        draft: bool = False,
        template: str | None = None,
    ) -> str:
        """Record a request. Unless it is a draft, it is ready to be driven.

        Without a template, one is chosen before the work is planned.
        """
        chosen = templates.get(template) if template else None
        repo = Path(project["path"])
        cfg = with_usual_tests(ProjectConfig.model_validate_json(project["config"]), repo)
        if git(repo, "status", "--porcelain").strip():
            raise ForgeError(
                f"{repo} has uncommitted changes. Commit or stash them, because agents start from a commit."
            )
        run_id = f"{datetime.now():%y%m%d}-{secrets.token_hex(2)}"
        with self.db.tx():
            self.db.insert(
                "workflow_runs", id=run_id, project_id=project["id"], request=request, stage=Stage.PLAN,
                status=Status.DRAFT, base_sha=head(repo, cfg.base_branch), config=cfg.model_dump_json(),
                created_at=now(), updated_at=now(), **_template_values(chosen),
            )  # fmt: skip
            self.state.event(run_id, "workflow_created", actor="user", project=project["name"])
            if chosen:
                self.state.event(run_id, "template_chosen", actor="user", template=chosen.stamp)
            if not draft:
                self.state.workflow(run_id, Status.RUNNING, actor="user")
        self.attach(run_id, files)
        self.note(run_id, "run", f"run {run_id} created")
        return run_id

    def active(self) -> str | None:
        """The run a FORGE process is working on now, if any."""
        for r in self.db.all("SELECT * FROM workflow_runs WHERE owner_pid IS NOT NULL"):
            if self._working(r):
                return r["id"]
        return None

    def _working(self, run) -> bool:
        return is_alive(run["owner_pid"], run["owner_started"])

    # ---- decisions by the user ---------------------------------------------------------------

    def pending(self, run_id: str, task: str | None = None):
        """The oldest open question to the user, or the one about a certain task."""
        return self.db.one(
            """SELECT a.* FROM approvals a LEFT JOIN tasks t ON t.id = a.task_id
               WHERE a.run_id = ? AND a.status = 'pending' AND (? IS NULL OR t.key = ?) ORDER BY a.id""",
            run_id, task, task,
        )  # fmt: skip

    def _ask(self, run_id: str, kind: str, message: str, **payload) -> None:
        with self.db.tx():
            if self.row(run_id)["status"] == Status.RUNNING:
                self.state.workflow(run_id, Status.WAITING, reason=message, pause_requested=0)
            self.state.ask(run_id, kind, **payload)
        self.note(run_id, "approval", message)

    def _asked(self, run_id: str, task: str | None):
        if (asked := self.pending(run_id, task)) is None:
            about = f"about task {task}" if task else f"(status: {self.row(run_id)['status']})"
            raise ForgeError(f"run {run_id} is not waiting for approval {about}")
        if asked["kind"] == "task" and not task:  # an answer meant for something else must not let it run
            key = self.db.one("SELECT key FROM tasks WHERE id = ?", asked["task_id"])["key"]
            raise ForgeError(f"run {run_id} asks about task {key}; name it with --task {key}")
        return asked

    def _decide(self, asked, status: ApprovalStatus, comment: str):
        """Record the answer. Returns the run as it is now, which may have changed since the user looked."""
        run = self.row(asked["run_id"])
        if run["cancel_requested"]:
            raise ForgeError(f"run {run['id']} is being cancelled")
        try:
            self.state.decide(asked["id"], status, comment)
        except IllegalTransition as e:
            raise ForgeError(f"run {asked['run_id']} was answered from somewhere else just now") from e
        return run

    def approve(
        self,
        run_id: str,
        comment: str = "",
        merge: bool = False,
        *,
        task: str | None = None,
        start: bool = True,
    ) -> bool:
        """Apply an approval. Returns True if the workflow should continue."""
        asked = self._asked(run_id, task)
        kind = asked["kind"]
        if kind == "questions" and not comment:
            raise ForgeError('the plan has open questions; answer them with --answer "..."')
        if merge and kind != "delivery":
            raise ForgeError("--merge only applies to the final delivery")
        with self.db.tx():
            run = self._decide(asked, ApprovalStatus.APPROVED, comment)
            notes = {"notes": run["notes"] + (f"\n{comment}" if comment else "")}
            if merge:  # only once the answer is ours; if it fails, the question stays open
                self.workspace(run).merge_to_base(self.config(run).base_branch)
            if kind == "task":
                self.state.task(
                    asked["task_id"], TaskStatus.READY, expect=TaskStatus.WAITING_APPROVAL, actor="user"
                )
                self.db.update("workflow_runs", run_id, **notes)
                if run["status"] == Status.WAITING:
                    self.state.workflow(run_id, Status.RUNNING, actor="user")
            elif kind == "delivery":
                how = "merged" if merge else "approved"
                self.state.workflow(run_id, Status.DELIVERED, reason=how, actor="user", **notes)
            else:
                if kind == "plan":
                    self.graphs.start(run)
                go_on = Status.RUNNING if start or kind == "questions" else Status.READY
                self.state.workflow(run_id, go_on, actor="user", **notes)
        if kind == "delivery":
            self.workspace(run).close()
            target = f"merged into {self.config(run).base_branch}" if merge else f"ready on forge/{run_id}"
            self.note(run_id, "run", f"delivered: {target}")
        return kind != "delivery" and not self._working(self.row(run_id))

    def reject(self, run_id: str, reason: str, task: str | None = None) -> bool:
        """Refuse what was asked. Returns True if the workflow should continue."""
        asked = self._asked(run_id, task)
        with self.db.tx():
            run = self._decide(asked, ApprovalStatus.REJECTED, reason)
            state = {}
            if asked["kind"] == "task":
                self._refuse(asked["task_id"], reason)
            elif asked["kind"] == "delivery":
                # Later agents, the reviewer included, must see the decision. It also earns new fix rounds.
                state = {"notes": f"{run['notes']}\nDelivery rejected: {reason}", "fix_round": 0}
                self.graphs.adopt(run)
                node = follow_up("revise", self.graphs.next_number(run_id, "revise"))
                self.graphs.extend(run_id, [node], "the user rejected the delivery", author="user")
                state["stage"] = Stage.REVISE
            else:
                state = {"stage": Stage.PLAN, "notes": f"{run['notes']}\nPlan feedback: {reason}"}
            if run["status"] == Status.WAITING:
                self.state.workflow(run_id, Status.RUNNING, actor="user", **state)
        return not self._working(self.row(run_id))

    def _refuse(self, task_id: int, reason: str) -> None:
        """A refused task never runs. Work that can do without it goes on; the rest stays blocked."""
        row = self.db.one("SELECT * FROM tasks WHERE id = ?", task_id)
        to = TaskStatus.SKIPPED if row["optional"] else TaskStatus.BLOCKED
        why = f"you refused it: {reason}"
        self.state.task(task_id, to, reason=why, actor="user", failure=REFUSED, summary=why)

    def pause(self, run_id: str) -> str:
        """Start nothing more. Work in progress is allowed to finish, so none of it is lost."""
        with self.db.tx():
            run = self.row(run_id)
            if run["status"] != Status.RUNNING:
                raise ForgeError(f"run {run_id} is {run['status']}, so there is nothing to pause")
            if self._working(run):
                self.db.update("workflow_runs", run_id, pause_requested=1)
                self.state.event(run_id, "pause_requested", actor="user")
                return "pausing; tasks that are running will finish first"
        self._recover(run)
        self.state.workflow(run_id, Status.PAUSED, reason=PAUSED, actor="user", pause_requested=0)
        return "paused"

    def cancel(self, run_id: str) -> str:
        with self.db.tx():
            run = self.row(run_id)
            if run["status"] in (Status.DELIVERED, Status.CANCELLED):
                raise ForgeError(f"run {run_id} is already {run['status']}")
            if self._working(run):
                self.db.update("workflow_runs", run_id, cancel_requested=1)
                return "cancel requested; the running agent is being stopped"
        self._recover(run)
        self._finish_cancel(run)
        return "cancelled"

    def _finish_cancel(self, run) -> None:
        run_id, ws = run["id"], self.workspace(run)
        for t in self.graphs.tasks(run_id):
            if t["kind"] in WORK and t["status"] in TASK_LIVE:
                self.save_partial(run_id, ws, t, "cancelled")
        with self.db.tx():
            for a in self.db.all("SELECT id FROM approvals WHERE run_id = ? AND status = 'pending'", run_id):
                self.state.decide(a["id"], ApprovalStatus.CANCELLED)
            self.integrations.cancel_approvals(run_id)
            for t in self.graphs.tasks(run_id):
                if t["status"] not in TASK_FINAL:
                    self.state.task(
                        t["id"], TaskStatus.CANCELLED, reason="the run was cancelled", actor="user"
                    )
            self.state.workflow(
                run_id,
                Status.CANCELLED,
                reason="cancelled by user",
                actor="user",
                recover=True,
                pause_requested=0,
            )
        for t in self.graphs.tasks(run_id):
            if t["kind"] in WORK:
                ws.drop_task(t["key"])
        ws.close()
        self.note(run_id, "run", f"run {run_id} cancelled; finished work stays on {ws.branch}")

    def start(self, run_id: str) -> None:
        """Begin a draft, or work whose plan was approved to start later."""
        run = self.row(run_id)
        if run["status"] not in (Status.DRAFT, Status.READY):
            raise ForgeError(f"run {run_id} is {run['status']}; only a draft or a ready run can be started")
        self.state.workflow(run_id, Status.RUNNING, actor="user")

    def prepare_resume(self, run_id: str, more_fixes: bool = False) -> None:
        run = self.row(run_id)
        self._may_continue(run)
        # The commands may have been corrected since. Only the user can register them, never an agent.
        current = ProjectConfig.model_validate_json(self.project(run)["config"])
        cfg = self.config(run).model_copy(
            update={k: getattr(current, k) for k in ("setup", "checks", "skills", "resolutions")}
        )
        values = {"config": with_usual_tests(cfg, Path(self.project(run)["path"])).model_dump_json()}
        with self.db.tx():
            self.graphs.adopt(run)
            values |= self._retry_failed(run)
            if more_fixes:
                values["fix_round"] = 0
            self._continue(run, **values, pause_requested=0)

    def _may_continue(self, run) -> None:
        run_id, status = run["id"], run["status"]
        if status in (Status.DELIVERED, Status.CANCELLED):
            raise ForgeError(f"run {run_id} is already {status}")
        if status == Status.WAITING:
            raise ForgeError(f"run {run_id} is waiting for you: {run['reason']}")
        if status in (Status.DRAFT, Status.READY):
            raise ForgeError(f"run {run_id} has not started; use `forge workflow start {run_id}`")
        if self._working(run):
            raise ForgeError(f"run {run_id} is already running (pid {run['owner_pid']})")

    def _continue(self, run, **values) -> None:
        if run["status"] == Status.RUNNING:  # its process has gone, so there is no change of state to make
            self.db.update("workflow_runs", run["id"], reason="", **values)
            self.state.event(run["id"], "workflow_resumed", actor="user", cause="an interruption")
        else:
            self.state.workflow(run["id"], Status.RUNNING, actor="user", recover=True, **values)

    def _retry_failed(self, run) -> dict:
        """Put failed tasks back in line. Returns changes to the run's row."""
        run_id = run["id"]
        failed = self.graphs.stuck(run_id)
        again = [t for t in failed if t["kind"] in ("fix", "triage")]
        if again and any(not r.passed for r in self.checks(run_id)):
            # These answered an old check result, and its cause may be gone. Look again instead of repeating them.
            for t in failed:
                self.state.task(
                    t["id"],
                    TaskStatus.SKIPPED,
                    reason="the checks run again first",
                    actor="user",
                    recover=True,
                )
            nodes = self.graphs.finish(run_id, [])
            # The new check answers whatever is still open, such as the check whose triage failed.
            nodes[0].depends_on = [
                Dependency(task=t["key"], condition=Condition.FINISHED) for t in self.graphs.stuck(run_id)
            ]
            self.graphs.extend(run_id, nodes, "resumed: the checks run again", author="user")
            # The round that failed does not count.
            fixes = any(t["kind"] == "fix" for t in again)
            return {"fix_round": max(0, run["fix_round"] - fixes)}
        for t in failed:
            self.state.task(t["id"], TaskStatus.PENDING, reason="retried", actor="user", recover=True)
        return {}

    def retry_task(self, run_id: str, key: str) -> None:
        """Try one failed task again, or ask again about one the user refused."""
        run = self.row(run_id)
        task = self.db.one("SELECT * FROM tasks WHERE run_id = ? AND key = ?", run_id, key)
        if task is None:
            raise ForgeError(f"run {run_id} has no task {key}")
        self._may_continue(run)
        refused = task["status"] == TaskStatus.BLOCKED and task["failure"] == REFUSED
        if not refused and task["status"] != TaskStatus.FAILED:
            raise ForgeError(
                f"task {key} is {task['status']}; only a failed or refused task can be tried again"
            )
        if (
            not refused
            and task["id"] not in {t["id"] for t in self.graphs.stuck(run_id)}
            and not task["optional"]
        ):
            raise ForgeError(f"a later step already dealt with the failure of task {key}")
        if task["optional"] and any(
            t["kind"] == "check" and t["status"] in TASK_FINAL - {TaskStatus.SKIPPED}
            for t in self.graphs.tasks(run_id)
        ):
            raise ForgeError(
                f"the checks already ran without task {key}; ask for it when you review the delivery"
            )
        with self.db.tx():
            self.state.task(
                task["id"], TaskStatus.PENDING, reason="retried", actor="user", recover=True, failure=None
            )
            self._continue(run, pause_requested=0)

    # ---- the plan and the graph ---------------------------------------------------------------

    def plan(self, run_id: str) -> Plan:
        if not (text := self.row(run_id)["plan"]):
            raise ForgeError(f"run {run_id} has no plan yet")
        return Plan.model_validate_json(text)

    def edit_plan(self, run_id: str, data: dict) -> None:
        """Replace the plan that waits for approval with the user's version, checked like the planner's."""
        run, asked = self.row(run_id), self.pending(run_id)
        if asked is None or asked["kind"] != "plan":
            raise ForgeError(f"run {run_id} has no plan waiting for approval, so it cannot be edited")
        writers = self._writers(self.registry_for(run), template=templates.of(run))
        schema = self._plan_model(writers, PlanTask)
        plan = schema.model_validate(data)
        if plan.open_questions:
            raise ForgeError("remove open_questions, or answer them in the requirements")
        self._propose(run, Plan(**plan.model_dump()), writers, author="user")

    def graph(self, run_id: str, revision: int | None = None) -> TaskGraph:
        """A stored version of the graph; the newest one by default."""
        return self.graphs.get(run_id, revision)

    def problems(self, run_id: str) -> list[str]:
        """What would stop the newest graph from running, checked against today's agents."""
        registry = self.registry_for(self.row(run_id))
        return validate_graph(
            self.graphs.get(run_id), max_tasks=self.settings.max_graph_tasks,
            max_depth=self.settings.max_graph_tasks,  # planned depth was checked; fix rounds add to it
            capabilities=registry.capabilities, agents=registry.agents,
        )  # fmt: skip

    def _writers(self, registry: Registry, stack=(), template=None) -> list[Agent]:
        return [
            a for a in registry.agents.values()
            if a.writes and (template is None or a.writes in template.writes) and not (a.project_types and stack and not set(a.project_types) & set(stack))
        ]  # fmt: skip

    def _plan_model(self, writers: list[Agent], base: type = AskedTask) -> type[Plan]:
        roles = {a.id: a.writes for a in writers}
        offered = sorted({c for a in writers for c in a.capabilities})
        return plan_model(roles, offered, plan_problems(self.settings, roles), base)

    def _propose(self, run, plan: Plan, writers: list[Agent], author: str) -> None:
        """Save a plan as a new version of the graph and ask the user about it."""
        run_id = run["id"]
        graph = build_graph(plan, {a.id: a.writes for a in writers})
        path = self.artifact(run_id, "plan", "plan.md", report.plan_markdown(plan))
        with self.db.tx():
            self.db.update("workflow_runs", run_id, plan=plan.model_dump_json())
            if plan.open_questions:
                questions = "\n".join(f"  {i}. {q}" for i, q in enumerate(plan.open_questions, 1))
                return self._ask(
                    run_id, "questions", f"the plan has open questions:\n{questions}",
                    action="Answer the planner's questions", reason="a wrong guess would waste the work",
                    choices=["answer", "reject"],
                )  # fmt: skip
            revision = self.graphs.save(
                run_id, graph, "edited by the user" if author == "user" else "planned", author
            )
            self.state.event(
                run_id, "plan_validated", revision=revision, tasks=len(graph.tasks), hash=graph.plan_hash
            )
            risks = [t.risk for t in plan.tasks]
            self._ask(
                run_id, "plan", f"plan ready with {len(plan.tasks)} tasks: {path}", revision=revision,
                action="Start the work in this plan", reason=plan.summary,
                files=sorted({f for t in graph.tasks for f in t.files}),
                risk=next((r for r in ("high", "medium") if r in risks), "low"), choices=["approve", "edit", "reject"],
                new_dependencies=plan.new_dependencies,
            )  # fmt: skip

    # ---- main loop ---------------------------------------------------------------------------

    async def drive(self, run_id: str) -> str:
        """Advance a run until it needs the user or ends. Returns the final status."""
        self._claim(run_id)
        alive = asyncio.create_task(self._stay_alive(run_id))
        try:
            self.integrations.refresh()
            self._recover(self.row(run_id))
            with self.db.tx():
                self.graphs.adopt(self.row(run_id))
            while not self._released(run_id):
                run = self.row(run_id)
                self.stop_if_cancelled(run_id)
                await (self._advance(run_id) if run["graph_version"] else self._plan(run))
        except Cancelled:
            self._finish_cancel(self.row(run_id))
        except LeaseLost as e:  # someone else has the work now, so this process must not touch it
            raise ForgeError(f"stopped, because the work was taken over: {e}") from e
        except (Blocked, GitError) as e:
            self._recover(self.row(run_id))
            if self._cancelled(run_id):
                self._finish_cancel(self.row(run_id))
            else:
                self._block(run_id, str(e))
        except Exception as e:
            if self.row(run_id)["status"] == Status.RUNNING:
                why = f"FORGE hit an error: {type(e).__name__}: {e}"
                self.state.workflow(run_id, Status.FAILED, reason=why)
                self.note(run_id, "failed", why)
            raise
        finally:
            alive.cancel()
            await self.integrations.close()
            self._release(run_id)
        return self.row(run_id)["status"]

    def _block(self, run_id: str, reason: str) -> None:
        self.state.workflow(run_id, Status.BLOCKED, reason=reason, pause_requested=0)
        self.note(run_id, "blocked", f"stopped: {reason}")

    async def _stay_alive(self, run_id: str) -> None:
        while True:
            await asyncio.sleep(self.settings.lease_seconds / 3)
            self.state.renew(run_id)

    def _claim(self, run_id: str) -> None:
        with self.db.tx():
            # One active run per machine, so the memory and agent limits hold.
            if other := self.active():
                raise ForgeError(f"run {other} is active; wait for it or cancel it")
            me = psutil.Process(os.getpid())
            self.db.update("workflow_runs", run_id, owner_pid=me.pid, owner_started=me.create_time())

    def _release(self, run_id: str) -> None:
        self.db.run(
            "UPDATE workflow_runs SET owner_pid = NULL, owner_started = NULL WHERE id = ? AND owner_pid = ?",
            run_id, os.getpid(),
        )  # fmt: skip

    def _released(self, run_id: str) -> bool:
        """Let go of a run that needs the user, unless an answer or a cancel came in just now."""
        with self.db.tx():
            run = self.row(run_id)
            if run["status"] == Status.RUNNING or (
                run["cancel_requested"] and run["status"] != Status.CANCELLED
            ):
                return False
            self._release(run_id)
        return True

    def _recover(self, run) -> None:
        """Clean up after a crash: stop leftover agents, keep committed work, retry the rest.

        Only called when no other process works on the run. A live lease of another process is an error.
        """
        run_id, ws = run["id"], self.workspace(run)
        rows = self.graphs.tasks(run_id)
        left = [t for t in rows if t["status"] in TASK_LIVE]
        stopped = self._stopped_at(run_id)
        for t in left:
            if t["status"] in TASK_LEASED:
                self.state.recover_lease(t["id"])
        for r in self.db.all("SELECT * FROM agent_runs WHERE run_id = ? AND status = 'running'", run_id):
            if r["pid"]:
                kill_tree(r["pid"], r["pid_started"])
            self.db.update(
                "agent_runs", r["id"], status="interrupted", state="cancelled", error_kind="cancelled",
                error="FORGE stopped while this was running", ended_at=stopped or now(),
            )  # fmt: skip
            self.state.event(
                run_id, "attempt_interrupted", task_id=r["task_id"], run_uuid=r["uuid"], agent=r["agent"]
            )
        kill_leftovers(self.run_dir(run_id))  # checks have no row of their own
        for t in rows:
            if t["kind"] in WORK and t["status"] == TaskStatus.SUCCEEDED and ws.task_dir(t["key"]).exists():
                ws.drop_task(t["key"])
        for t in left:
            if t["kind"] in WORK and t["status"] in TASK_LEASED:
                ws.ensure_main(run["base_sha"])
                if not ws.committed(t["key"], t["base_sha"]):
                    self.save_partial(run_id, ws, t, "interrupted")
                elif self._merge_recovered(run_id, ws, t):
                    self._accept_recovered(run, t)
                    ws.drop_task(t["key"])
                    self.note(run_id, "recover", f"kept finished task {t['key']}")
                    continue
            self.db.run(  # its answer was lost with FORGE, so the attempt did not succeed after all
                """UPDATE agent_runs SET status = 'interrupted', error = 'FORGE stopped before using its result'
                   WHERE status = 'succeeded' AND uuid = (SELECT run_uuid FROM task_leases WHERE task_id = ?)""",
                t["id"],
            )
            self.state.task(t["id"], TaskStatus.PENDING, reason="interrupted")
            self.note(run_id, "recover", f"task {t['key']} was interrupted and will be retried")

    def _stopped_at(self, run_id: str) -> str | None:
        """When a FORGE that died last showed a sign of life, so the time since does not count as work."""
        last = self.db.one(
            "SELECT MAX(expires_at) AS at FROM task_leases WHERE task_id IN (SELECT id FROM tasks WHERE run_id = ?)",
            run_id,
        )["at"]
        if last is None or time.time() < last:  # it stopped a moment ago
            return None
        at = datetime.fromtimestamp(last - self.settings.lease_seconds, UTC).isoformat(timespec="seconds")
        self.state.event(run_id, "workflow_interrupted", stopped=at)
        return at

    def _merge_recovered(self, run_id: str, ws: Workspace, task) -> bool:
        try:
            ws.merge_task(task["key"])  # a no-op if it was merged already
            return True
        except MergeConflict:
            self._drop_conflict(run_id, ws, task, task["base_sha"])
            return False

    def _drop_conflict(self, run_id: str, ws: Workspace, task, base: str) -> None:
        """Keep work that does not fit the branch as a patch, for the next attempt starts afresh."""
        patch = git(ws.repo, "diff", "--binary", base, ws.task_branch(task["key"]))
        self.artifact(run_id, "conflict", f"{task['key']}-conflict.patch", patch, task)
        ws.drop_task(task["key"])

    def _accept_recovered(self, run, task) -> None:
        """Work that was committed had passed its gates; only the last note about it is missing."""
        lease = self.db.one("SELECT run_uuid FROM task_leases WHERE task_id = ?", task["id"])["run_uuid"]
        last = self.db.one("SELECT * FROM agent_runs WHERE uuid = ? AND result IS NOT NULL", lease)
        said = ExecutionResult.model_validate_json(last["result"]) if last else None
        done = Done(
            attempt=lease, engine=last["engine"] if last else "",
            summary=said.summary if said else "finished before FORGE stopped",
            files=[f.path for f in said.changed_files] if said else [],
        )  # fmt: skip
        if last:  # its attempt did succeed, even if it was marked as interrupted just now
            self.db.update("agent_runs", last["id"], status="succeeded", error_kind=None, error=None)
        with self.db.tx():
            if task["status"] == TaskStatus.RUNNING:
                self.state.task(task["id"], TaskStatus.VALIDATING, run_uuid=lease)
            self._save(run["id"], task, done)

    def save_partial(self, run_id: str, ws: Workspace, task, why: str) -> None:
        dest = self.run_dir(run_id) / f"{task['key']}-{why}-{secrets.token_hex(2)}.patch"
        if ws.save_patch(ws.task_dir(task["key"]), dest):
            self._link(run_id, "partial-diff", dest, task)

    def _cancelled(self, run_id: str) -> bool:
        return bool(self.row(run_id)["cancel_requested"])

    def stop_if_cancelled(self, run_id: str) -> None:
        if self._cancelled(run_id):
            raise Cancelled

    # ---- running the graph ---------------------------------------------------------------------

    async def _advance(self, run_id: str) -> None:
        """Run every task that can run, then say why nothing more can."""
        await run_graph(
            lambda: self._ready(run_id),
            lambda c: self._task(run_id, c.id),
            self._limits,
            stop=lambda: bool(self.row(run_id)["pause_requested"] or self.row(run_id)["cancel_requested"]),
            waiting=self._passed_over,
        )
        self.stop_if_cancelled(run_id)
        self._settle(run_id)

    def _limits(self) -> Limits:
        s = self.settings
        own = {a.id: a.max_parallel_runs for a in self.registry.agents.values() if a.max_parallel_runs}
        return Limits(total=s.max_parallel_tasks or s.max_coding_agents, heavy=s.max_heavy_checks, agents=own)

    def _passed_over(self, reasons: dict[int, str], overtaken: list[int]) -> None:
        for task_id, why in reasons.items():
            self.db.run(
                "UPDATE tasks SET reason = ?, passed_over = passed_over + ? WHERE id = ?",
                why, task_id in overtaken, task_id,
            )  # fmt: skip

    def _ready(self, run_id: str) -> list[Candidate]:
        """Work out which tasks can start now, and ask the user about those that need an approval."""
        self._refresh(run_id)
        states, roles = self.graphs.states(run_id), self.graphs.roles()
        lengths = path_lengths(list(states.values()))
        return [
            Candidate(
                id=t["id"], key=t["key"], agent=t["agent"], resource=Resource(t["resource"]),
                writes=roles.get(t["agent"]) if t["kind"] in WORK else None, files=tuple(json.loads(t["files"])),
                exclusive=t["kind"] not in WORK, path_length=lengths[t["key"]], priority=t["priority"],
                passed_over=t["passed_over"],
            )
            for t in self.graphs.tasks(run_id) if t["status"] == TaskStatus.READY
        ]  # fmt: skip

    def _refresh(self, run_id: str) -> None:
        with self.db.tx():
            found = resolve(list(self.graphs.states(run_id).values()))
            for t in self.graphs.tasks(run_id):
                if (new := found.get(t["key"])) is None:
                    continue
                old, to = t["status"], new.status
                if old != to:
                    if old == TaskStatus.BLOCKED and to == TaskStatus.READY:
                        self.state.task(t["id"], TaskStatus.PENDING)
                    self.state.task(t["id"], to, reason=new.reason)
                elif t["reason"] != new.reason and to != TaskStatus.READY and t["failure"] != REFUSED:
                    self.db.update("tasks", t["id"], reason=new.reason)
                if to == TaskStatus.READY and t["approval"] and not self._allowed(t["id"]):
                    self._ask_about(run_id, t)

    def _allowed(self, task_id: int) -> bool:
        """Whether the user's last word on the task was yes."""
        last = self.db.one("SELECT status FROM approvals WHERE task_id = ? ORDER BY id DESC", task_id)
        return bool(last and last["status"] == ApprovalStatus.APPROVED)

    def _ask_about(self, run_id: str, t) -> None:
        self.state.task(t["id"], TaskStatus.WAITING_APPROVAL, reason=t["approval"])
        self.state.ask(
            run_id, "task", task_id=t["id"], action=t["title"], details=t["description"], reason=t["approval"],
            files=json.loads(t["files"]), risk=t["risk"], choices=["approve", "reject"],
        )  # fmt: skip
        self.note(
            run_id, "approval", f"task {t['key']} needs your approval before it starts: {t['approval']}"
        )

    async def _task(self, run_id: str, task_id: int) -> bool:
        """Run one task to its end. Returns False if nothing new should start after it."""
        run, task = self.row(run_id), self.db.one("SELECT * FROM tasks WHERE id = ?", task_id)
        if task["approval"] and not self._allowed(task_id):  # the last word, whatever was scheduled
            raise Blocked(f"task {task['key']} was not started: it needs an approval it does not have")
        ws = self.workspace(run)
        self.state.task(task_id, TaskStatus.QUEUED, expect=TaskStatus.READY, passed_over=0)
        self.db.update("workflow_runs", run_id, stage=STAGE_OF[task["kind"]])
        try:
            done = await self.steps.do(self.row(run_id), task)
            with self.db.tx():
                self._save(run_id, task, done)
        except (Blocked, MergeConflict) as e:
            if isinstance(e, MergeConflict):
                base = self.db.one("SELECT base_sha FROM tasks WHERE id = ?", task_id)["base_sha"]
                self._drop_conflict(run_id, ws, task, base)
            elif task["kind"] in WORK:
                ws.drop_task(task["key"])
            failure = getattr(e, "failure", "merge_conflict")
            self.state.task(task_id, TaskStatus.FAILED, reason=str(e), failure=str(failure), summary=str(e))
            if task["optional"]:
                self.note(
                    run_id, "task", f"{task['key']} failed, but the work can be delivered without it: {e}"
                )
            return bool(task["optional"])
        if task["kind"] in WORK:
            ws.drop_task(task["key"])
            self.note(run_id, "task", f"{task['key']} done ({done.engine})")
        return done.passed or bool(done.then)

    def _save(self, run_id: str, task, done: Done) -> None:
        """Everything a step produced, in one transaction, so a crash leaves all of it or none."""
        if done.values:
            self.db.update("workflow_runs", run_id, **done.values)
        made = self.db.all(
            "SELECT id FROM artifacts WHERE task_id = ? AND run_uuid = ?", task["id"], done.attempt
        )
        result = done.result(run_id, [a["id"] for a in made])
        self.state.task(
            task["id"], TaskStatus.SUCCEEDED if done.passed else TaskStatus.FAILED, run_uuid=done.attempt,
            reason="" if done.passed else done.summary, summary=done.summary, failure=done.failure or None,
            result=result.model_dump_json(),
        )  # fmt: skip
        if done.then:
            self.graphs.extend(run_id, done.then, done.why, keep=task["id"])

    def _settle(self, run_id: str) -> None:
        """Nothing is running and nothing can start. Say what the run waits for."""
        run, rows = self.row(run_id), self.graphs.tasks(run_id)
        if failed := self.graphs.stuck(run_id):
            return self._block(run_id, "; ".join(f"{_name(t)} failed: {t['summary']}" for t in failed))
        if asked := [t for t in rows if t["status"] == TaskStatus.WAITING_APPROVAL]:
            why = "; ".join(f"task {t['key']} needs your approval: {t['approval']}" for t in asked)
            return self.state.workflow(run_id, Status.WAITING, reason=why, pause_requested=0)
        if all(t["status"] in TASK_FINAL for t in rows):
            self.db.update("workflow_runs", run_id, stage=Stage.DELIVERY)
            path = self.run_dir(run_id) / "report.md"
            changed = git(
                self.workspace(run).ensure_main(run["base_sha"]),
                "diff",
                "--name-only",
                run["base_sha"],
                "HEAD",
            )
            return self._ask(
                run_id, "delivery", f"work is ready on branch forge/{run_id}; report: {path}",
                revision=run["graph_version"], action="Accept the finished work",
                reason="the checks passed and the review left no serious finding", files=changed.splitlines(),
                risk="low", choices=["approve", "approve and merge", "reject"],
            )  # fmt: skip
        if run["pause_requested"]:
            self.state.workflow(run_id, Status.PAUSED, reason=PAUSED, actor="user", pause_requested=0)
            return self.note(run_id, "run", "paused")
        blocked = [t for t in rows if t["status"] == TaskStatus.BLOCKED]
        if refused := [t for t in blocked if t["failure"] == REFUSED]:
            why = "; ".join(f"task {t['key']} cannot run, {t['summary']}" for t in refused)
            keys = " or ".join(f"`forge task retry {run_id}/{t['key']}`" for t in refused)
            return self._block(run_id, f"{why}. To be asked again use {keys}, or cancel the run")
        if blocked:
            return self._block(run_id, "; ".join(f"{t['key']} {t['reason']}" for t in blocked))

    # ---- choosing and calling an agent -------------------------------------------------------

    def registry_for(self, run) -> Registry:
        """The definitions as they are on disk now, with this project's own skills, checked and indexed."""
        project = run["project_id"]
        try:
            found = Registry.load(
                self.settings, project=Path(self.project(run)["path"]), off=self.store.off(project)
            )
        except RegistryError as e:
            raise Blocked(f"the agent or skill definitions have errors. Fix them, then resume:\n{e}") from e
        self.store.sync(found, project)
        return found

    def agent_for(
        self, registry: Registry, needs: list[str], profile: str, writes=None, stack=()
    ) -> tuple[Agent, str]:
        """The best agent for the needs and why, one whose engines are ready if possible."""

        def no_engine(agent: Agent) -> str | None:
            return None if self.router.candidates(agent)[0] else "none of its engines is ready"

        for usable in (no_engine, None):
            try:
                agent, match = pick_agent(registry, needs, writes=writes, stack=stack, usable=usable)
                return agent, match.reason
            except RegistryError as e:
                problem = e
        # Agent files from before capabilities can only be told apart by the kind of work they are for.
        for agent in registry.agents.values():
            if not agent.capabilities and agent.writes == writes and agent.profile == profile:
                return agent, f"names no capabilities, but does {profile} work"
        raise Blocked(f"no agent can do this work. {problem}", "no_agent")

    def compose(self, run, registry: Registry, agent: Agent, body: str, work: Work, pack=None) -> Composed:
        """The exact prompt for this work. It changes nothing, so a preview shows what would be sent."""
        cfg = self.config(run)
        try:
            chosen = select_skills(
                registry, agent, work, project=cfg, budget=self.settings.skill_budget_tokens
            )
            return compose(
                registry, agent, chosen, body, rules=prompts.RULES, project=cfg, stack=work.stack, pack=pack
            )
        except RegistryError as e:
            raise Blocked(
                f"the skills for {agent.id} could not be chosen. Fix this, then resume:\n{e}"
            ) from e

    async def call(
        self,
        run,
        registry: Registry,
        agent: Agent,
        prompt: str,
        cwd: Path,
        work: Work,
        *,
        schema: type[BaseModel] | None = None,
        task=None,
        avoid: set[str] = frozenset(),
        pack: ContextPack | None = None,
        requires_changes: bool = True,
        save_partial: Callable[[], None] = lambda: None,
    ) -> Outcome:
        run_id, ws = run["id"], self.workspace(run)
        for name in json.loads(run["attachments"]):
            write_context(
                cwd, f"attachments/{name}", (self.run_dir(run_id) / "attachments" / name).read_bytes()
            )
        plan = Plan.model_validate_json(run["plan"]) if run["plan"] else None
        composed = self.compose(run, registry, agent, prompt, work, pack)
        task_id = task["key"] if task else run["stage"]
        context_id = self.store.record_context(composed, run_id=run_id, stage=run["stage"], task_id=task_id)
        skills = [e for e in composed.entries if e.item_type == "skill" and e.included]
        self.note(
            run_id,
            "skills",
            f"{agent.id} gets {', '.join(s.item_id for s in skills) or 'no skills'} for {task_id}",
        )
        assignment = Assignment(
            workflow_run_id=run_id, project_id=str(run["project_id"]), stage=run["stage"],
            task_id=task_id, agent=agent, workspace=ws, cwd=cwd,
            prompt=composed.prompt, composed=composed, context_id=context_id, paths=self.config(run).paths,
            task_row_id=task["id"] if task else None, schema=schema, avoid=avoid, requires_changes=requires_changes,
            timeout_minutes=task["timeout_minutes"] if task else None,
            max_attempts=task["max_attempts"] if task else None,
            allow_manifests=bool(plan and plan.new_dependencies and prompts.may_add_packages(agent)),
            context_refs=references(pack) if pack else [], context_tokens=pack.estimated_tokens if pack else None,
            skill_refs=[SkillReference(name=s.item_id, version=s.version, content_hash=s.content_hash) for s in skills],
        )  # fmt: skip
        if pack:
            self.artifact(run_id, "context", f"context-{task_id}.json", manifest(pack), task)

        def phase(state: TaskStatus, attempt: str, reason: str) -> None:
            if task:
                self.state.task(task["id"], state, run_uuid=attempt or None, reason=reason)

        return await self.service.run(
            assignment,
            cancelled=lambda: self._cancelled(run_id),
            note=lambda kind, message: self.note(run_id, kind, message),
            save_partial=save_partial,
            phase=phase,
        )

    def context(self, run, cwd: Path, summary: str, text: str = "", hints=(), acceptance=()) -> ContextPack:
        packager = ContextPackager(cwd, self.settings.context_budget_tokens, self.config(run).paths)
        return packager.pack(
            task_summary=summary, acceptance=list(acceptance), hints=list(hints), text=text or summary
        )

    def preview(self, task, agent_id: str | None = None) -> Composed:
        """What the task's next prompt would be. No engine starts, and nothing is recorded or changed."""
        if task["kind"] not in WORK:
            raise ForgeError(
                f"{task['key']} is a step of FORGE's own; only planned work and fixes have a preview"
            )
        run = dict(self.row(task["run_id"]))
        if not run["design"]:
            empty = Design(overview="(not designed yet)", files=[], interfaces="", decisions=[])
            run["design"] = empty.model_dump_json()
        main = self.workspace(run).main
        cwd = main if (main / ".git").exists() else Path(self.project(run)["path"])
        project = run["project_id"]
        registry = Registry.load(
            self.settings, project=Path(self.project(run)["path"]), off=self.store.off(project)
        )
        agent, body, work, pack = self.steps.task_work(run, task, cwd, registry, agent_id)
        return self.compose(run, registry, agent, body, work, pack)

    # ---- planning ----------------------------------------------------------------------------

    async def _plan(self, run) -> None:
        ws = self.workspace(run)
        cwd = ws.ensure_main(run["base_sha"])
        already_failing = await self._baseline(run, ws)
        registry, stack = self.registry_for(run), project_stack(self.config(run), cwd)
        template = await self._template(run)
        writers = self._writers(registry, stack, template)
        schema = self._plan_model(writers)
        if plan := self._earlier_plan(run, schema):
            return self._propose(run, plan, writers, "forge")
        pack = self.context(run, cwd, run["request"])
        prompt = prompts.plan(run, self.config(run), already_failing, pack, repo_map(cwd), writers, template)
        done = await self.steps.ask(run, None, "plan", prompt, cwd, schema=schema, pack=pack)
        self._propose(run, self._assign(run, done.data, registry, stack), writers, "planner")

    async def _template(self, run) -> templates.Template | None:
        """The kind of work this is. A run that named none gets one now, and keeps it."""
        if run["template"]:
            return templates.of(run)
        chosen, why = await templates.choose(run["request"], self.integrations, self.db, run["id"])
        with self.db.tx():
            self.db.update("workflow_runs", run["id"], **_template_values(chosen))
            self.state.event(run["id"], "template_chosen", template=chosen.stamp, why=why)
        self.note(run["id"], "plan", f"workflow: {chosen.name} ({why})")
        return chosen

    def _earlier_plan(self, run, schema: type[Plan]) -> Plan | None:
        """A plan the user approved before for the same request, code and settings. It costs no tokens."""
        if run["plan"] or run["notes"].strip() or run["attachments"] != "[]":
            return None
        row = self.db.one(
            """SELECT id, plan FROM workflow_runs WHERE project_id = ? AND request = ? AND base_sha = ? AND config = ?
               AND template = ? AND trim(notes) = '' AND attachments = '[]' AND graph_version > 0 AND id != ? ORDER BY created_at DESC""",
            run["project_id"], run["request"], run["base_sha"], run["config"], self.row(run["id"])["template"], run["id"],
        )  # fmt: skip
        if row is None:
            return None
        plan = Plan.model_validate_json(row["plan"])
        try:  # the agents may have changed since
            schema.model_validate(
                plan.model_dump(include=set(Plan.model_fields), exclude={"tasks": {"__all__": EXTRA}})
            )
        except ValueError:
            return None
        self.note(
            run["id"], "plan", f"reusing the plan you approved for run {row['id']}: same request, same code"
        )
        return plan

    async def _baseline(self, run, ws: Workspace) -> list[CheckResult]:
        """Run the checks once before any work, so old failures are not blamed on agents."""
        path = self.run_dir(run["id"]) / "baseline.json"
        if not path.exists():
            self.note(run["id"], "check", "running checks before any change")
            log_dir = self.run_dir(run["id"]) / "baseline"
            results = await self.run_checks(run, ws.main, log_dir)
            ws.reset(ws.main)
            self.stop_if_cancelled(run["id"])
            self.need_programs(results)  # before any agent spends time on work that cannot be checked
            self.artifact(run["id"], "checks", path.name, json.dumps([asdict(r) for r in results], indent=2))
            if failed := [r.name for r in results if not r.passed]:
                self.note(
                    run["id"], "check", f"WARNING: already failing before any change: {', '.join(failed)}"
                )
        return [r for r in self.checks(run["id"], path.name) if not r.passed]

    def _assign(self, run, plan: Plan, registry: Registry, stack: list[str]) -> Plan:
        """Give each task to an agent that offers what it needs, if the planner named one that does not."""
        tasks = []
        for t in plan.tasks:
            agent = registry.agent(t.agent)
            if any(registry.meets(agent.capabilities, need) is None for need in t.capabilities):
                try:
                    found, match = pick_agent(registry, t.capabilities, writes=agent.writes, stack=stack)
                    self.note(
                        run["id"], "plan", f"task {t.key} goes to {found.id}, not {t.agent}: {match.reason}"
                    )
                    t = t.model_copy(update={"agent": found.id})
                except RegistryError:
                    needs = ", ".join(t.capabilities)
                    self.note(
                        run["id"], "plan", f"no single agent offers {needs}; {t.agent} keeps task {t.key}"
                    )
            tasks.append(PlanTask(**t.model_dump()))
        return Plan(**plan.model_dump(exclude={"tasks"}), tasks=tasks)

    # ---- checks ------------------------------------------------------------------------------

    async def run_checks(
        self, run, cwd: Path, log_dir: Path, begin: Callable[[], None] = lambda: None
    ) -> list[CheckResult]:
        """`begin` is called once the checks have a place to run in."""

        def cancelled() -> bool:
            return self._cancelled(run["id"])

        async with self.guard.slot(
            "heavy", None, lambda m: self.note(run["id"], "queue", m), cancelled
        ) as granted:
            if not granted:
                raise Cancelled
            begin()
            return await run_checks(self.config(run), cwd, log_dir, cancelled)

    def checks(self, run_id: str, name: str = "checks.json") -> list[CheckResult]:
        path = self.run_dir(run_id) / name
        return [CheckResult(**r) for r in json.loads(path.read_text("utf-8"))] if path.exists() else []

    def need_programs(self, results: list[CheckResult]) -> None:
        if missing := [r for r in results if r.missing]:
            names = "; ".join(f"{r.name}: {r.detail}" for r in missing)
            raise Blocked(
                f"a check cannot start on this PC ({names}). Install the program, or correct the command in the "
                "project settings, then resume", ErrorCategory.MISSING_BINARY
            )  # fmt: skip

    def over_fix_budget(self, run, problem: str) -> str:
        """Why no further fix round may start, or nothing if one may."""
        if run["fix_round"] < self.settings.max_fix_rounds:
            return ""
        return f"{problem} after {run['fix_round']} fix rounds. `forge resume --more-fixes` allows more"


def _template_values(template: templates.Template | None) -> dict:
    if template is None:
        return {}
    return {
        "template": template.stamp,
        "tools": None if template.tools is None else json.dumps(template.tools),
    }


def _name(task) -> str:
    return f"task {task['key']}" if task["kind"] in WORK else f'the step "{task["title"]}"'


def drive(orc: Orchestrator, run_id: str) -> str:
    return asyncio.run(orc.drive(run_id))
