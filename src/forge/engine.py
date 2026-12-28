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
from pydantic import BaseModel, ValidationError

from . import prompts, report
from .adapters import Adapter, all_adapters
from .adapters.antigravity import write_context
from .adapters.base import ENGINE_FAULTS, Request, Result, find_json
from .checks import CheckResult, run_checks
from .config import ProjectConfig, Settings, home
from .db import DB, now
from .models import Design, Finding, Plan, Review, Revision, Stage, Status, TaskStatus, Triage
from .process import is_alive, kill_tree, run_process
from .projects import with_usual_tests
from .registry import load_agents, load_skills
from .router import Router
from .scheduler import MemoryGate, run_graph
from .workspace import GitError, MergeConflict, Workspace, git, head, snapshot, violations

CODE_AGENTS = ("backend-dev", "frontend-dev", "database-engineer")


class ForgeError(RuntimeError):
    """A problem to show to the user as is."""


class Blocked(ForgeError):
    """The run cannot continue without the user."""


class Cancelled(Exception):
    pass


class Rejected(Exception):
    """An answer FORGE does not accept; the message is feedback for the next attempt."""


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
        self.agents, self.skills = load_agents(), load_skills()
        self.router = Router(db, adapters or all_adapters(settings), settings.quota_cooldown_minutes)
        self.gate = gate or MemoryGate(settings.min_free_mb, settings.memory_poll_seconds)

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
        cfg = self.config(run).model_copy(update={"setup": current.setup, "checks": current.checks})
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
            self.db.update("agent_runs", r["id"], status="interrupted", ended_at=now())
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

    # ---- calling an agent --------------------------------------------------------------------

    async def call(
        self,
        run,
        agent_id: str,
        prompt: str,
        cwd: Path,
        *,
        schema: type[BaseModel] | None = None,
        task=None,
        avoid: set[str] = frozenset(),
        accept: Callable[[Result], list[str] | None] = lambda r: None,
        undo: Callable[[], None] = lambda: None,
    ) -> tuple[Result, str]:
        """Try each usable engine, twice when feedback could help. Every try is its own agent_run."""
        agent, run_id = self.agents[agent_id], run["id"]
        engines, skipped = self.router.candidates(agent, avoid)
        problems, base = list(skipped), prompts.role(agent, self.skills) + prompt
        for name in json.loads(run["attachments"]):
            write_context(
                cwd, f"attachments/{name}", (self.run_dir(run_id) / "attachments" / name).read_bytes()
            )
        repo = Path(self.project(run)["path"])
        for engine in engines:
            feedback = ""
            for _ in range(2):
                self._stop_if_cancelled(run_id)
                await self.gate.wait(lambda m: self.note(run_id, "queue", m), lambda: self._cancelled(run_id))
                self._stop_if_cancelled(run_id)
                before = snapshot(repo)
                req = Request(
                    agent_id,
                    base + feedback,
                    cwd,
                    agent.writes is not None,
                    schema,
                    agent.timeout_minutes * 60,
                )
                attempt, result = await self._attempt(run, engine, req, task, accept)
                if snapshot(repo) != before:
                    undo()
                    raise Blocked(
                        f"your checkout at {repo} changed while {agent_id} was working. Look at `git status` there; "
                        "if the changes are yours, commit them and run `forge resume`"
                    )
                if result.error_kind is None:
                    return result, engine.name
                undo()
                if result.error_kind == "cancelled":
                    raise Cancelled
                problems.append(f"{engine.name}: {result.error_kind}: {result.error[:300]}")
                self.note(
                    run_id,
                    "retry",
                    f"{agent_id} on {engine.name} failed ({result.error_kind}): {result.error[:200]}",
                )
                if result.error_kind in ENGINE_FAULTS:
                    break
                if result.error_kind in ("malformed", "rejected"):
                    feedback = f"\n\n# Your previous attempt was rejected\n{result.error}\nCorrect this and do the task again."
        raise Blocked(f"{agent_id} could not finish. " + " | ".join(problems[-4:]))

    async def _attempt(self, run, engine: Adapter, req: Request, task, accept) -> tuple[int, Result]:
        run_id = run["id"]
        attempt = self.db.insert(
            "agent_runs", run_id=run_id, task_id=task["id"] if task else None, stage=run["stage"], agent=req.agent,
            engine=engine.name, model=engine.model, status="running", log_dir="", started_at=now(),
        )  # fmt: skip
        log_dir = self.run_dir(run_id) / f"{attempt:04d}-{req.agent}-{engine.name}"
        log_dir.mkdir(parents=True, exist_ok=True)
        self.db.update("agent_runs", attempt, log_dir=str(log_dir))
        self.note(
            run_id, "agent", f"{req.agent} started on {engine.name}" + (f": {task['title']}" if task else "")
        )
        files, peak = None, 0
        try:
            cmd = engine.command(engine.executable(), req, log_dir)
            proc = await run_process(
                cmd.argv, req.cwd, log_dir, name="agent", stdin=cmd.stdin, env=cmd.env, timeout=req.timeout,
                cancelled=lambda: self._cancelled(run_id),
                watch=engine.watch,
                on_start=lambda pid, t: self.db.update("agent_runs", attempt, pid=pid, pid_started=t),
            )  # fmt: skip
            peak = proc.peak_mb
            if proc.cancelled:
                result = Result(error_kind="cancelled")
            elif proc.timed_out:
                result = Result(
                    error_kind="timeout", error=f"no answer within {req.timeout / 60:.0f} minutes"
                )
            elif proc.ended == "stalled":
                result = Result(error_kind="stalled", error="the engine went silent and was stopped")
            else:
                result = engine.parse(proc)
        except (OSError, ValueError) as e:
            result = Result(error_kind="missing", error=str(e))
        if result.error_kind is None:
            try:
                if req.schema:
                    data = result.data if result.data is not None else find_json(result.text)
                    result.data = req.schema.model_validate(data)
                files = accept(result)
            except ValidationError as e:
                lines = [f"{'.'.join(map(str, x['loc'])) or 'answer'}: {x['msg']}" for x in e.errors()[:8]]
                result = Result(error_kind="malformed", error="; ".join(lines), usage=result.usage)
            except Rejected as e:
                result = Result(error_kind="rejected", error=str(e), usage=result.usage)
        self.db.update(
            "agent_runs", attempt, status="failed" if result.error_kind else "succeeded", error_kind=result.error_kind,
            error=result.error, peak_mb=peak, usage=json.dumps(result.usage),
            changed_files=json.dumps(files) if files is not None else None, ended_at=now(),
        )  # fmt: skip
        return attempt, result

    # ---- stages ------------------------------------------------------------------------------

    async def _stage_plan(self, run) -> None:
        ws = self.workspace(run)
        cwd = ws.ensure_main(run["base_sha"])
        already_failing = await self._baseline(run, ws)
        prompt = prompts.plan(run, self.config(run), already_failing)
        result, _ = await self.call(run, "cto", prompt, cwd, schema=Plan)
        plan: Plan = result.data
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
            results = await run_checks(self.config(run), ws.main, log_dir, lambda: self._cancelled(run["id"]))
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

    def _create_tasks(self, run_id: str, plan: Plan) -> None:
        ids = {}
        for t in plan.tasks:
            ids[t.key] = self.db.insert(
                "tasks", run_id=run_id, key=t.key, kind="build", title=t.title, description=t.description,
                agent=t.agent, acceptance=json.dumps(t.acceptance), status=TaskStatus.PENDING,
            )  # fmt: skip
        for t in plan.tasks:
            for dep in set(t.depends_on):
                self.db.insert("task_dependencies", task_id=ids[t.key], depends_on=ids[dep])

    async def _stage_design(self, run) -> None:
        cwd = self.workspace(run).ensure_main(run["base_sha"])
        result, _ = await self.call(run, "architect", prompts.design(run), cwd, schema=Design)
        self.artifact(run["id"], "design", "design.md", report.design_markdown(result.data))
        self._go(run["id"], Stage.BUILD, design=result.data.model_dump_json())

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
        run_id, ws, cfg = run["id"], self.workspace(run), self.config(run)
        task = self.db.one("SELECT * FROM tasks WHERE id = ?", task_id)
        agent = self.agents[task["agent"]]
        cwd, sha = ws.create_task(task["key"])
        self.db.update("tasks", task_id, status=TaskStatus.RUNNING, base_sha=sha)
        plan = Plan.model_validate_json(run["plan"])

        def accept(_: Result) -> list[str]:
            files = ws.changed(cwd)
            if not files:
                raise Rejected(
                    "No files were changed. Use your edit tools to make the change in the workspace."
                )
            if bad := violations(files, agent.writes, cfg.paths, bool(plan.new_dependencies)):
                raise Rejected("You changed files outside your role: " + ", ".join(bad))
            return files

        def undo() -> None:
            self._save_partial(run_id, ws, task["key"], "rejected")
            ws.reset(cwd)

        try:
            prompt = prompts.task(run, task, cfg)
            result, engine = await self.call(
                run, task["agent"], prompt, cwd, task=task, accept=accept, undo=undo
            )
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
        self.db.update("tasks", task_id, status=TaskStatus.DONE, summary=result.text[-2000:])
        ws.drop_task(task["key"])
        self.note(run_id, "task", f"{task['key']} done ({engine})")
        return True

    async def _stage_check(self, run) -> None:
        run_id, ws, cfg = run["id"], self.workspace(run), self.config(run)
        cwd = ws.ensure_main(run["base_sha"])
        self.note(run_id, "check", "running checks: " + ", ".join(c.name for c in cfg.checks))
        log_dir = self.run_dir(run_id) / f"checks-{secrets.token_hex(2)}"
        results = await run_checks(cfg, cwd, log_dir, lambda: self._cancelled(run_id))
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
        result, _ = await self.call(run, "cto", prompts.triage(run, cfg, failed), cwd, schema=Triage)
        t: Triage = result.data
        if t.environment_problem:
            raise Blocked(f"checks fail because of the environment, not the code: {t.cause}")
        fixes = {self._coder(run): t.code_instructions, "test-engineer": t.test_instructions}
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
        authors = {
            r["engine"]
            for r in self.db.all(
                f"""SELECT DISTINCT engine FROM agent_runs WHERE run_id = ? AND task_id IS NOT NULL
                    AND status = 'succeeded' AND agent IN ({",".join("?" * len(CODE_AGENTS))})""",
                run_id, *CODE_AGENTS,
            )
        }  # fmt: skip
        write_context(cwd, "changes.diff", ws.diff(run["base_sha"]))
        checks = self.checks(run_id)
        result, engine = await self.call(
            run, "code-reviewer", prompts.review(run, checks), cwd, schema=Review, avoid=authors
        )
        review: Review = result.data
        record = review.model_dump() | {"engine": engine, "independent": engine not in authors}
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
        owner = {"code": self._coder(run), "tests": "test-engineer", "docs": "technical-writer"}
        fixes: dict[str, str] = {}
        for f in serious:
            line = f"- [{f.severity}] {f.file}: {f.issue}\n  Suggestion: {f.suggestion}\n"
            fixes[owner[f.area]] = fixes.get(owner[f.area], "An independent reviewer found:\n") + line
        self._start_fixes(run, fixes)

    async def _stage_revise(self, run) -> None:
        cwd = self.workspace(run).ensure_main(run["base_sha"])
        result, _ = await self.call(run, "cto", prompts.revise(run, self.config(run)), cwd, schema=Revision)
        r: Revision = result.data
        fixes = {
            self._coder(run): r.code_instructions,
            "test-engineer": r.test_instructions,
            "technical-writer": r.docs_instructions,
        }
        fixes = {agent: text for agent, text in fixes.items() if text.strip()}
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

    def _coder(self, run) -> str:
        used = {t.agent for t in Plan.model_validate_json(run["plan"]).tasks} & set(CODE_AGENTS)
        return used.pop() if len(used) == 1 else "backend-dev"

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


def drive(orc: Orchestrator, run_id: str) -> str:
    return asyncio.run(orc.drive(run_id))
