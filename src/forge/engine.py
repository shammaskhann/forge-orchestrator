"""The workflow state machine: plan, design, build, check, review, report, delivery.

Stage and status live in SQLite, so a run continues from its last stage after a crash.
"""

import asyncio
import json
import os
import re
import secrets
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

import psutil
from pydantic import BaseModel

from . import prompts, report
from .adapters import Adapter, all_adapters
from .adapters.antigravity import write_context
from .checks import CheckResult, run_checks
from .compose import compose
from .config import ProjectConfig, Settings, home
from .context import ContextPackager, manifest, references, repo_map
from .contract import ContextPack, Handoff, SkillReference
from .db import DB, now
from .definitions import Agent, Composed, Work
from .envelope import handoff_from
from .execution import Assignment, Blocked, Cancelled, ExecutionService, ForgeError, Outcome
from .models import (
    Design,
    Finding,
    Plan,
    PlanTask,
    Review,
    Revision,
    Stage,
    Status,
    TaskStatus,
    Triage,
    plan_model,
)
from .process import is_alive, kill_tree
from .projects import project_stack, with_usual_tests
from .registry import Registry, RegistryError
from .registry_store import RegistryStore
from .router import Router
from .scheduler import MemoryGate, ResourceGuard, run_graph
from .select import match_agents, pick_agent, select_skills
from .validate import check_acceptance, check_tests, proven_by_checks
from .workspace import GitError, MergeConflict, Workspace, git, head

# What each stage needs, and who does it when an agent file from before capabilities names none.
STAGES = {
    "plan": (["requirements.analysis", "planning.delivery"], "cto"),
    "design": (["architecture.design"], "architect"),
    "triage": (["qa.failure_analysis"], "cto"),
    "revise": (["planning.delivery", "qa.failure_analysis"], "cto"),
    "review": (["review.change", "security.review"], "code-reviewer"),
}
FIXERS = {  # what each kind of fix needs
    "code": (["backend.api"], "backend-dev"),
    "tests": (["qa.test_design"], "test-engineer"),
    "docs": (["docs.authoring"], "technical-writer"),
}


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
        self.store = RegistryStore(db)
        self.registry = Registry.load(settings, off=self.store.off())
        self.router = Router(db, adapters or all_adapters(settings), settings.quota_cooldown_minutes)
        self.guard = ResourceGuard(settings, gate)
        self.service = ExecutionService(db, settings, self.router, self.guard)

    @property
    def agents(self) -> dict[str, Agent]:
        return self.registry.agents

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

    def note(self, run_id: str, kind: str, message: str) -> None:
        self.db.event(run_id, kind, message)
        self.say(message)

    def artifact(self, run_id: str, kind: str, name: str, text: str) -> Path:
        path = self.run_dir(run_id) / name
        path.write_text(text, "utf-8")
        self.db.run("DELETE FROM artifacts WHERE run_id = ? AND path = ?", run_id, str(path))
        self.db.insert("artifacts", run_id=run_id, kind=kind, path=str(path), created_at=now())
        return path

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

    def create_run(self, project, request: str, files: list[tuple[str, bytes]] = ()) -> str:
        repo = Path(project["path"])
        cfg = with_usual_tests(ProjectConfig.model_validate_json(project["config"]), repo)
        if git(repo, "status", "--porcelain").strip():
            raise ForgeError(
                f"{repo} has uncommitted changes. Commit or stash them, because agents start from a commit."
            )
        run_id = f"{datetime.now():%y%m%d}-{secrets.token_hex(2)}"
        self.db.insert(
            "workflow_runs", id=run_id, project_id=project["id"], request=request, stage=Stage.PLAN,
            status=Status.RUNNING, base_sha=head(repo, cfg.base_branch), config=cfg.model_dump_json(),
            created_at=now(), updated_at=now(),
        )  # fmt: skip
        self.attach(run_id, files)
        self.note(run_id, "run", f"run {run_id} created")
        return run_id

    def active(self) -> str | None:
        """The run a FORGE process is working on now, if any."""
        for r in self.db.all("SELECT * FROM workflow_runs WHERE owner_pid IS NOT NULL"):
            if is_alive(r["owner_pid"], r["owner_started"]):
                return r["id"]
        return None

    # ---- decisions by the user ---------------------------------------------------------------

    def pending(self, run_id: str):
        return self.db.one("SELECT * FROM approvals WHERE run_id = ? AND status = 'pending'", run_id)

    def _ask(self, run_id: str, kind: str, message: str) -> None:
        with self.db.tx():
            self.db.insert("approvals", run_id=run_id, kind=kind, created_at=now())
            self.db.update("workflow_runs", run_id, status=Status.WAITING, reason=message)
        self.note(run_id, "approval", message)

    def approve(self, run_id: str, comment: str = "", merge: bool = False) -> bool:
        """Apply an approval. Returns True if the workflow should continue."""
        run, asked = self.row(run_id), self.pending(run_id)
        if asked is None:
            raise ForgeError(f"run {run_id} is not waiting for approval (status: {run['status']})")
        kind = asked["kind"]
        if kind == "questions" and not comment:
            raise ForgeError('the plan has open questions; answer them with --answer "..."')
        if merge and kind != "delivery":
            raise ForgeError("--merge only applies to the final delivery")
        if merge:
            self.workspace(run).merge_to_base(self.config(run).base_branch)
        notes = run["notes"] + (f"\n{comment}" if comment else "")
        with self.db.tx():
            self.db.update("approvals", asked["id"], status="approved", comment=comment, decided_at=now())
            state = {"status": Status.RUNNING, "reason": "", "notes": notes}
            if kind == "questions":
                state["stage"] = Stage.PLAN
            elif kind == "plan":
                self._create_tasks(run_id, Plan.model_validate_json(run["plan"]))
                state["stage"] = Stage.DESIGN
            else:
                state |= {"status": Status.DELIVERED, "reason": "merged" if merge else "approved"}
            self.db.update("workflow_runs", run_id, **state)
        if kind == "delivery":
            self.workspace(run).close()
            target = f"merged into {self.config(run).base_branch}" if merge else f"ready on forge/{run_id}"
            self.note(run_id, "run", f"delivered: {target}")
        return kind != "delivery"

    def reject(self, run_id: str, reason: str) -> None:
        run, asked = self.row(run_id), self.pending(run_id)
        if asked is None:
            raise ForgeError(f"run {run_id} is not waiting for approval (status: {run['status']})")
        with self.db.tx():
            self.db.update("approvals", asked["id"], status="rejected", comment=reason, decided_at=now())
            if asked["kind"] == "delivery":
                # Later agents, the reviewer included, must see the decision. It also earns new fix rounds.
                notes = f"{run['notes']}\nDelivery rejected: {reason}"
                state = {"stage": Stage.REVISE, "notes": notes, "fix_round": 0}
            else:
                state = {"stage": Stage.PLAN, "notes": f"{run['notes']}\nPlan feedback: {reason}"}
            self.db.update("workflow_runs", run_id, status=Status.RUNNING, reason="", **state)

    def cancel(self, run_id: str) -> str:
        run = self.row(run_id)
        if run["status"] in (Status.DELIVERED, Status.CANCELLED):
            raise ForgeError(f"run {run_id} is already {run['status']}")
        self.db.update("workflow_runs", run_id, cancel_requested=1)
        if is_alive(run["owner_pid"], run["owner_started"]):
            return "cancel requested; the running agent is being stopped"
        self._recover(run)
        self._finish_cancel(run)
        return "cancelled"

    def _finish_cancel(self, run) -> None:
        with self.db.tx():
            self.db.run(
                "UPDATE approvals SET status = 'cancelled' WHERE run_id = ? AND status = 'pending'", run["id"]
            )
            self.db.update("workflow_runs", run["id"], status=Status.CANCELLED, reason="cancelled by user")
        ws = self.workspace(run)
        for t in self.db.all("SELECT key FROM tasks WHERE run_id = ?", run["id"]):
            ws.drop_task(t["key"])
        ws.close()
        self.note(run["id"], "run", f"run {run['id']} cancelled; finished work stays on {ws.branch}")

    def prepare_resume(self, run_id: str, more_fixes: bool = False) -> None:
        run = self.row(run_id)
        if run["status"] in (Status.DELIVERED, Status.CANCELLED):
            raise ForgeError(f"run {run_id} is already {run['status']}")
        if run["status"] == Status.WAITING:
            raise ForgeError(f"run {run_id} is waiting for you: {run['reason']}")
        if is_alive(run["owner_pid"], run["owner_started"]):
            raise ForgeError(f"run {run_id} is already running (pid {run['owner_pid']})")
        # The commands may have been corrected since. Only the user can register them, never an agent.
        current = ProjectConfig.model_validate_json(self.project(run)["config"])
        cfg = self.config(run).model_copy(
            update={k: getattr(current, k) for k in ("setup", "checks", "skills", "resolutions")}
        )
        extra = {"config": with_usual_tests(cfg, Path(self.project(run)["path"])).model_dump_json()}
        failed_fix = self.db.one(
            "SELECT 1 FROM tasks WHERE run_id = ? AND kind = 'fix' AND status = 'failed'", run_id
        )
        if failed_fix and any(not r.passed for r in self.checks(run_id)):
            # The fix answered an old check result, and its cause may be gone. Look again instead of repeating it.
            self.db.run(
                """UPDATE tasks SET status = 'superseded'
                   WHERE run_id = ? AND kind = 'fix' AND status IN ('failed', 'pending')""",
                run_id,
            )
            extra |= {"stage": Stage.CHECK, "fix_round": max(0, run["fix_round"] - 1)}
        self.db.run("UPDATE tasks SET status = 'pending' WHERE run_id = ? AND status = 'failed'", run_id)
        if more_fixes:
            extra["fix_round"] = 0
        self.db.update("workflow_runs", run_id, status=Status.RUNNING, reason="", **extra)

    # ---- main loop ---------------------------------------------------------------------------

    async def drive(self, run_id: str) -> str:
        """Advance a run until it needs the user or ends. Returns the final status."""
        self._claim(run_id)
        try:
            self._recover(self.row(run_id))
            while (run := self.row(run_id))["status"] == Status.RUNNING:
                self._stop_if_cancelled(run_id)
                await getattr(self, f"_stage_{run['stage']}")(run)
        except Cancelled:
            self._finish_cancel(self.row(run_id))
        except (Blocked, GitError) as e:
            self.db.update("workflow_runs", run_id, status=Status.BLOCKED, reason=str(e))
            self.note(run_id, "blocked", f"stopped: {e}")
        finally:
            self.db.update("workflow_runs", run_id, owner_pid=None, owner_started=None)
        return self.row(run_id)["status"]

    def _claim(self, run_id: str) -> None:
        with self.db.tx():
            # One active run per machine, so the memory and agent limits hold.
            if other := self.active():
                raise ForgeError(f"run {other} is active; wait for it or cancel it")
            me = psutil.Process(os.getpid())
            self.db.update("workflow_runs", run_id, owner_pid=me.pid, owner_started=me.create_time())

    def _recover(self, run) -> None:
        """Clean up after a crash: stop leftover agents, keep committed work, retry the rest."""
        run_id, ws = run["id"], self.workspace(run)
        for r in self.db.all("SELECT * FROM agent_runs WHERE run_id = ? AND status = 'running'", run_id):
            if r["pid"]:
                kill_tree(r["pid"], r["pid_started"])
            self.db.update(
                "agent_runs",
                r["id"],
                status="interrupted",
                state="cancelled",
                error_kind="cancelled",
                error="FORGE stopped while this was running",
                ended_at=now(),
            )
        for t in self.db.all("SELECT * FROM tasks WHERE run_id = ? AND status = 'running'", run_id):
            ws.ensure_main(run["base_sha"])
            if ws.committed(t["key"], t["base_sha"]):
                ws.merge_task(t["key"])  # a no-op if it was merged already
                self.db.update("tasks", t["id"], status=TaskStatus.DONE)
                ws.drop_task(t["key"])
                self.note(run_id, "recover", f"kept finished task {t['key']}")
            else:
                self._save_partial(run_id, ws, t["key"], "interrupted")
                self.db.update("tasks", t["id"], status=TaskStatus.PENDING)
                self.note(run_id, "recover", f"task {t['key']} was interrupted and will be retried")

    def _save_partial(self, run_id: str, ws: Workspace, key: str, why: str) -> None:
        dest = self.run_dir(run_id) / f"{key}-{why}-{secrets.token_hex(2)}.patch"
        if ws.save_patch(ws.task_dir(key), dest):
            self.db.insert("artifacts", run_id=run_id, kind="partial-diff", path=str(dest), created_at=now())

    def _cancelled(self, run_id: str) -> bool:
        return bool(self.row(run_id)["cancel_requested"])

    def _stop_if_cancelled(self, run_id: str) -> None:
        if self._cancelled(run_id):
            raise Cancelled

    def _go(self, run_id: str, stage: Stage, **values) -> None:
        self.db.update("workflow_runs", run_id, stage=stage, **values)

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

    def _agent_for(self, registry: Registry, needs: list[str], usual: str, writes=None, stack=()) -> Agent:
        """The best agent for the needs, one whose engines are ready if possible."""

        def no_engine(agent: Agent) -> str | None:
            return None if self.router.candidates(agent)[0] else "none of its engines is ready"

        for usable in (no_engine, None):
            try:
                return pick_agent(registry, needs, writes=writes, stack=stack, usable=usable)[0]
            except RegistryError as e:
                problem = e
        if (agent := registry.agents.get(usual)) and agent.writes == writes and not agent.capabilities:
            return agent
        raise Blocked(f"no agent can do this work. {problem}")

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
            task_row_id=task["id"] if task else None, schema=schema, avoid=avoid,
            allow_manifests=bool(plan and plan.new_dependencies and prompts.may_add_packages(agent)),
            context_refs=references(pack) if pack else [], context_tokens=pack.estimated_tokens if pack else None,
            skill_refs=[SkillReference(name=s.item_id, version=s.version, content_hash=s.content_hash) for s in skills],
        )  # fmt: skip
        if pack:
            self.artifact(run_id, "context", f"context-{task_id}.json", manifest(pack))
        return await self.service.run(
            assignment,
            cancelled=lambda: self._cancelled(run_id),
            note=lambda kind, message: self.note(run_id, kind, message),
            save_partial=save_partial,
        )

    async def _ask_stage(self, run, name: str, prompt: str, cwd: Path, **kw) -> Outcome:
        """Have the agent for a planning, design, triage or review step answer."""
        needs, usual = STAGES[name]
        registry, stack = self.registry_for(run), project_stack(self.config(run), cwd)
        agent = self._agent_for(registry, needs, usual, stack=stack)
        pack = kw.get("pack")
        files = [i.path for i in pack.relevant_files] if pack else []
        work = Work(
            kind=name, capabilities=needs, text=f"{run['request']}\n{run['notes']}", files=files, stack=stack
        )
        return await self.call(run, registry, agent, prompt, cwd, work, **kw)

    def _context(self, run, cwd: Path, summary: str, text: str = "", hints=(), acceptance=()) -> ContextPack:
        packager = ContextPackager(cwd, self.settings.context_budget_tokens, self.config(run).paths)
        return packager.pack(
            task_summary=summary, acceptance=list(acceptance), hints=list(hints), text=text or summary
        )

    async def _checks(self, run, cwd: Path, log_dir: Path) -> list[CheckResult]:
        def cancelled() -> bool:
            return self._cancelled(run["id"])

        async with self.guard.slot(
            "heavy", None, lambda m: self.note(run["id"], "queue", m), cancelled
        ) as granted:
            if not granted:
                raise Cancelled
            return await run_checks(self.config(run), cwd, log_dir, cancelled)

    # ---- stages ------------------------------------------------------------------------------

    async def _stage_plan(self, run) -> None:
        ws = self.workspace(run)
        cwd = ws.ensure_main(run["base_sha"])
        already_failing = await self._baseline(run, ws)
        pack = self._context(run, cwd, run["request"])
        registry, stack = self.registry_for(run), project_stack(self.config(run), cwd)
        writers = [
            a for a in registry.agents.values()
            if a.writes and not (a.project_types and stack and not set(a.project_types) & set(stack))
        ]  # fmt: skip
        prompt = prompts.plan(run, self.config(run), already_failing, pack, repo_map(cwd), writers)
        offered = sorted({c for a in writers for c in a.capabilities})
        schema = plan_model({a.id: a.writes for a in writers}, offered)
        plan: Plan = (await self._ask_stage(run, "plan", prompt, cwd, schema=schema, pack=pack)).data
        plan = self._assign(run, plan, registry, stack)
        self.db.update("workflow_runs", run["id"], plan=plan.model_dump_json())
        path = self.artifact(run["id"], "plan", "plan.md", report.plan_markdown(plan))
        if plan.open_questions:
            questions = "\n".join(f"  {i}. {q}" for i, q in enumerate(plan.open_questions, 1))
            self._ask(run["id"], "questions", f"the plan has open questions:\n{questions}")
        else:
            self._ask(run["id"], "plan", f"plan ready with {len(plan.tasks)} tasks: {path}")

    async def _baseline(self, run, ws: Workspace) -> list[CheckResult]:
        """Run the checks once before any work, so old failures are not blamed on agents."""
        path = self.run_dir(run["id"]) / "baseline.json"
        if not path.exists():
            self.note(run["id"], "check", "running checks before any change")
            log_dir = self.run_dir(run["id"]) / "baseline"
            results = await self._checks(run, ws.main, log_dir)
            ws.reset(ws.main)
            self._stop_if_cancelled(run["id"])
            self._need_programs(results)  # before any agent spends time on work that cannot be checked
            self.artifact(run["id"], "checks", path.name, json.dumps([asdict(r) for r in results], indent=2))
            if failed := [r.name for r in results if not r.passed]:
                self.note(
                    run["id"], "check", f"WARNING: already failing before any change: {', '.join(failed)}"
                )
        return [r for r in self.checks(run["id"], path.name) if not r.passed]

    def _need_programs(self, results: list[CheckResult]) -> None:
        if missing := [r for r in results if r.missing]:
            names = "; ".join(f"{r.name}: {r.detail}" for r in missing)
            raise Blocked(
                f"a check cannot start on this PC ({names}). Install the program, or correct the command in the "
                "project settings, then resume"
            )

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

    def _create_tasks(self, run_id: str, plan: Plan) -> None:
        ids = {}
        for t in plan.tasks:
            needs = [c for c in t.capabilities if c in self.registry.capabilities]
            match = next((m for m in match_agents(self.registry, needs) if m.agent == t.agent), None)
            ids[t.key] = self.db.insert(
                "tasks", run_id=run_id, key=t.key, kind="build", title=t.title, description=t.description,
                agent=t.agent, acceptance=json.dumps(t.acceptance), status=TaskStatus.PENDING,
                capabilities=json.dumps(t.capabilities), agent_reason=match.reason if match else "",
            )  # fmt: skip
        for t in plan.tasks:
            for dep in set(t.depends_on):
                self.db.insert("task_dependencies", task_id=ids[t.key], depends_on=ids[dep])

    async def _stage_design(self, run) -> None:
        cwd = self.workspace(run).ensure_main(run["base_sha"])
        plan = Plan.model_validate_json(run["plan"])
        text = "\n".join([*plan.requirements, *(t.description for t in plan.tasks)])
        pack = self._context(run, cwd, plan.summary, text)
        prompt = prompts.design(run, pack, repo_map(cwd))
        design: Design = (await self._ask_stage(run, "design", prompt, cwd, schema=Design, pack=pack)).data
        self.artifact(run["id"], "design", "design.md", report.design_markdown(design))
        self._go(run["id"], Stage.BUILD, design=design.model_dump_json())

    async def _stage_build(self, run) -> None:
        run_id = run["id"]
        self.workspace(run).ensure_main(run["base_sha"])

        def ready() -> list[int]:
            rows = self.db.all(
                """SELECT id FROM tasks t WHERE run_id = ? AND status = 'pending' AND NOT EXISTS (
                     SELECT 1 FROM task_dependencies d JOIN tasks p ON p.id = d.depends_on
                     WHERE d.task_id = t.id AND p.status != 'done') ORDER BY id""",
                run_id,
            )
            return [r["id"] for r in rows]

        if not await run_graph(ready, lambda i: self._task(run, i), self.settings.max_coding_agents):
            failed = self.db.all(
                "SELECT key, summary FROM tasks WHERE run_id = ? AND status = 'failed'", run_id
            )
            raise Blocked("; ".join(f"task {t['key']} failed: {t['summary']}" for t in failed))
        self._go(run_id, Stage.CHECK)

    async def _task(self, run, task_id: int) -> bool:
        run_id, ws = run["id"], self.workspace(run)
        task = self.db.one("SELECT * FROM tasks WHERE id = ?", task_id)
        cwd, sha = ws.create_task(task["key"])
        self.db.update("tasks", task_id, status=TaskStatus.RUNNING, base_sha=sha)
        try:
            registry = self.registry_for(run)
            agent, prompt, work, pack = self.task_work(run, task, cwd, registry)
            done = await self.call(
                run, registry, agent, prompt, cwd, work, task=task, pack=pack,
                save_partial=lambda: self._save_partial(run_id, ws, task["key"], "rejected"),
            )  # fmt: skip
            result, engine = done.result, done.engine
            ws.commit(
                cwd,
                task["agent"],
                f"{task['title']}\n\nFORGE run {run_id}, task {task['key']}, engine {engine}",
            )
            ws.merge_task(task["key"])
        except (Blocked, MergeConflict) as e:
            if isinstance(e, MergeConflict):
                patch = git(ws.repo, "diff", "--binary", sha, ws.task_branch(task["key"]))
                self.artifact(run_id, "conflict", f"{task['key']}-conflict.patch", patch)
            ws.drop_task(task["key"])
            self.db.update("tasks", task_id, status=TaskStatus.FAILED, summary=str(e))
            return False
        self.db.update("tasks", task_id, status=TaskStatus.DONE, summary=result.summary)
        ws.drop_task(task["key"])
        self.note(run_id, "task", f"{task['key']} done ({engine})")
        return True

    def task_work(
        self, run, task, cwd: Path, registry: Registry, agent_id: str | None = None
    ) -> tuple[Agent, str, Work, ContextPack]:
        """Everything about a task that goes into its prompt. It starts nothing."""
        cfg, name = self.config(run), agent_id or task["agent"]
        if (agent := registry.agents.get(name)) is None:
            gone = "is turned off" if name in registry.all_agents else "does not exist"
            raise Blocked(f"{name} {gone}. Turn it on with `forge agent enable {name}`, or add its file")
        design = Design.model_validate_json(run["design"])
        text = task["description"] + "\n" + design.interfaces
        pack = self._context(run, cwd, task["title"], text, design.files, json.loads(task["acceptance"]))
        writers = {a.id for a in registry.all_agents.values() if a.writes == "docs"}
        docs_task = agent.writes == "code" and task["kind"] == "build" and any(
            t.agent in writers for t in Plan.model_validate_json(run["plan"]).tasks
        )  # fmt: skip
        prompt = prompts.task(
            run, task, cfg, pack, self._handoffs(run, task, agent), repo_map(cwd), agent, docs_task
        )
        needs = json.loads(task["capabilities"]) or list(agent.capabilities)
        if task["kind"] == "fix" and agent.writes != "docs":
            needs = list(dict.fromkeys([*needs, "qa.failure_analysis"]))
        files = [i.path for i in pack.relevant_files] + [_path_in(f) for f in design.files]
        said = "\n".join([task["title"], text, run["request"], run["notes"]])
        work = Work(
            kind=task["kind"], capabilities=needs, text=said, files=list(dict.fromkeys(filter(None, files))),
            stack=project_stack(cfg, cwd),
        )  # fmt: skip
        return agent, prompt, work, pack

    def preview(self, task, agent_id: str | None = None) -> Composed:
        """What the task's next prompt would be. No engine starts, and nothing is recorded or changed."""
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
        agent, body, work, pack = self.task_work(run, task, cwd, registry, agent_id)
        return self.compose(run, registry, agent, body, work, pack)

    def _handoffs(self, run, task, agent: Agent) -> list[Handoff]:
        """What finished tasks this one builds on left behind.

        Whoever writes tests gets none: tests come from the requirements, not from what the developer says.
        """
        if agent.writes == "tests":
            return []
        rows = self.db.all(
            """SELECT t.*, (SELECT changed_files FROM agent_runs a WHERE a.task_id = t.id AND a.status = 'succeeded'
                            ORDER BY a.id DESC LIMIT 1) AS files
               FROM task_dependencies d JOIN tasks t ON t.id = d.depends_on
               WHERE d.task_id = ? AND t.status = 'done' ORDER BY t.id""",
            task["id"],
        )
        return [
            handoff_from(
                objective=t["title"], changed_files=json.loads(t["files"] or "[]"), summary=t["summary"], checks=[]
            )
            for t in rows
        ]  # fmt: skip

    async def _stage_check(self, run) -> None:
        run_id, ws, cfg = run["id"], self.workspace(run), self.config(run)
        cwd = ws.ensure_main(run["base_sha"])
        self.note(run_id, "check", "running checks: " + ", ".join(c.name for c in cfg.checks))
        log_dir = self.run_dir(run_id) / f"checks-{secrets.token_hex(2)}"
        results = await self._checks(run, cwd, log_dir)
        ws.reset(cwd)  # a check must not change what gets delivered
        self._stop_if_cancelled(run_id)
        self.artifact(run_id, "checks", "checks.json", json.dumps([asdict(r) for r in results], indent=2))
        failed = [r for r in results if not r.passed]
        self.note(
            run_id, "check", "; ".join(f"{r.name} {'passed' if r.passed else 'FAILED'}" for r in results)
        )
        if not failed:
            return self._go(run_id, Stage.REVIEW)
        self._need_programs(failed)
        self._check_fix_budget(run, f"checks still failing: {', '.join(r.name for r in failed)}")
        pack = self._context(run, cwd, "Failed checks", "\n".join(r.detail for r in failed))
        prompt = prompts.triage(run, cfg, failed, pack)
        t: Triage = (await self._ask_stage(run, "triage", prompt, cwd, schema=Triage, pack=pack)).data
        if t.environment_problem:
            raise Blocked(f"checks fail because of the environment, not the code: {t.cause}")
        fixes = {
            self._fixer(run, "code"): t.code_instructions, self._fixer(run, "tests"): t.test_instructions,
        }  # fmt: skip
        output = "\n\n".join(f"## {r.name}\n{r.detail[-3000:]}" for r in failed)
        fixes = {
            a: f"Cause: {t.cause}\n\n{text}\n\nCheck output:\n{output}"
            for a, text in fixes.items()
            if text.strip()
        }
        if not fixes:
            raise Blocked(f"checks fail and no fix was identified: {t.cause}")
        self._start_fixes(run, fixes)

    async def _stage_review(self, run) -> None:
        run_id, ws = run["id"], self.workspace(run)
        cwd = ws.ensure_main(run["base_sha"])
        coders = [a.id for a in self.registry.all_agents.values() if a.writes == "code"]
        authors = {
            r["engine"]
            for r in self.db.all(
                f"""SELECT DISTINCT engine FROM agent_runs WHERE run_id = ? AND task_id IS NOT NULL
                    AND status = 'succeeded' AND agent IN ({",".join("?" * len(coders))})""",
                run_id, *coders,
            )
        }  # fmt: skip
        write_context(cwd, "changes.diff", ws.diff(run["base_sha"]))
        checks = self.checks(run_id)
        done = await self._ask_stage(
            run, "review", prompts.review(run, checks), cwd, schema=Review, avoid=authors
        )
        review, engine = done.data, done.engine
        criteria = Plan.model_validate_json(run["plan"]).acceptance_criteria
        cfg = self.config(run)
        passed = {c.name for c in checks if c.passed}
        commands = [" ".join(c.command) for c in cfg.setup + cfg.checks if c.name in passed]
        proven = [c for c in review.criteria_not_met if proven_by_checks(c, criteria, commands)]
        review.criteria_met += proven
        review.criteria_not_met = [c for c in review.criteria_not_met if c not in proven]
        gates = [
            check_tests(checks),
            check_acceptance(criteria, review.criteria_met, review.criteria_not_met),
        ]
        record = review.model_dump() | {
            "engine": engine, "independent": engine not in authors,
            "gates": [g.model_dump(mode="json") for g in gates],
        }  # fmt: skip
        self.db.update("workflow_runs", run_id, review=json.dumps(record))
        serious = [f for f in review.findings if f.severity != "minor"]
        serious += [
            Finding(
                severity="major",
                area="code",
                file="-",
                issue=f"Not met: {c}",
                suggestion="Meet this criterion",
            )
            for c in review.criteria_not_met
        ]
        self.note(
            run_id,
            "review",
            f"review by {engine}: {len(serious)} serious, {len(review.findings)} findings in all",
        )
        if not serious:
            return self._go(run_id, Stage.REPORT)
        self._check_fix_budget(
            run, f"review still reports {len(serious)} serious problems: {serious[0].issue}"
        )
        owner = {area: self._fixer(run, area) for area in {f.area for f in serious}}
        fixes: dict[str, str] = {}
        for f in serious:
            line = f"- [{f.severity}] {f.file}: {f.issue}\n  Suggestion: {f.suggestion}\n"
            fixes[owner[f.area]] = fixes.get(owner[f.area], "An independent reviewer found:\n") + line
        self._start_fixes(run, fixes)

    async def _stage_revise(self, run) -> None:
        cwd = self.workspace(run).ensure_main(run["base_sha"])
        prompt = prompts.revise(run, self.config(run))
        r: Revision = (await self._ask_stage(run, "revise", prompt, cwd, schema=Revision)).data
        fixes = {
            "code": r.code_instructions,
            "tests": r.test_instructions,
            "docs": r.docs_instructions,
        }
        fixes = {self._fixer(run, area): text for area, text in fixes.items() if text.strip()}
        if not fixes:
            raise Blocked("no change was identified for your feedback; cancel this run or start a new one")
        self._start_fixes(run, fixes)

    async def _stage_report(self, run) -> None:
        text = report.final_markdown(self.db, run, self.workspace(run), self.checks(run["id"]))
        path = self.artifact(run["id"], "report", "report.md", text)
        self._go(run["id"], Stage.DELIVERY)
        self._ask(run["id"], "delivery", f"work is ready on branch forge/{run['id']}; report: {path}")

    async def _stage_delivery(self, run) -> None:
        # Only reached if FORGE stopped between saving the stage and asking for approval.
        self._go(run["id"], Stage.REPORT)

    # ---- fix rounds --------------------------------------------------------------------------

    def checks(self, run_id: str, name: str = "checks.json") -> list[CheckResult]:
        path = self.run_dir(run_id) / name
        return [CheckResult(**r) for r in json.loads(path.read_text("utf-8"))] if path.exists() else []

    def _fixer(self, run, area: str) -> str:
        """Who repairs code, tests or docs: the agent that wrote them, if only one did."""
        rows = self.db.all("SELECT DISTINCT agent FROM tasks WHERE run_id = ? AND kind = 'build'", run["id"])
        writers = {a.id for a in self.registry.agents.values() if a.writes == area}
        used = {r["agent"] for r in rows} & writers
        if len(used) == 1:
            return used.pop()
        needs, usual = FIXERS[area]
        stack = project_stack(self.config(run), self.workspace(run).main)
        return self._agent_for(self.registry, needs, usual, writes=area, stack=stack).id

    def _check_fix_budget(self, run, problem: str) -> None:
        if run["fix_round"] >= self.settings.max_fix_rounds:
            raise Blocked(
                f"{problem} after {run['fix_round']} fix rounds. `forge resume --more-fixes` allows more"
            )

    def _start_fixes(self, run, fixes: dict[str, str]) -> None:
        with self.db.tx():
            self._add_fixes(run, fixes)
            self._go(run["id"], Stage.BUILD, fix_round=run["fix_round"] + 1)
        self.note(run["id"], "fix", f"fix round {run['fix_round'] + 1}: {', '.join(fixes)}")

    def _add_fixes(self, run, fixes: dict[str, str]) -> None:
        n = self.db.one("SELECT COUNT(*) FROM tasks WHERE run_id = ? AND kind = 'fix'", run["id"])[0]
        for i, (agent, text) in enumerate(fixes.items(), n + 1):
            self.db.insert(
                "tasks", run_id=run["id"], key=f"fix-{i}", kind="fix", title=f"Fix {i} ({agent})", description=text,
                agent=agent, acceptance="[]", status=TaskStatus.PENDING,
            )  # fmt: skip


def _path_in(text: str) -> str:
    """The path at the start of a design's file entry, such as "src/app.py: the routes"."""
    found = re.match(r"[\s`*-]*([\w./\\@+\[\]-]*[\w\]])", text)
    return found[1].replace("\\", "/") if found and re.search(r"[./\\]", found[1]) else ""


def drive(orc: Orchestrator, run_id: str) -> str:
    return asyncio.run(orc.drive(run_id))
