"""Run one piece of agent work: pick an engine, launch it, check the result, and recover from failure.

This is the only place that joins routing, limits, adapters, gates, retry policy and telemetry.
Workflow code says what it wants done; it never sees how a particular engine was called.
"""

import asyncio
import json
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from .adapters import Adapter
from .adapters.base import inline_schema, log_dir_for
from .config import Paths, Settings
from .context import redact
from .contract import (
    ContextReference,
    ErrorCategory,
    EventType,
    ExecutionError,
    ExecutionEvent,
    ExecutionRequest,
    ExecutionResult,
    Gate,
    GateResult,
    OutputContract,
    RequestMetadata,
    ResultStatus,
    SkillReference,
    Timing,
    ToolServer,
    sha256,
    utcnow,
)
from .db import DB
from .definitions import Composed
from .envelope import repair_prompt
from .models import TaskStatus
from .policy import Action, Decision, decide, retryable
from .registry import Agent
from .router import Router
from .scheduler import ResourceGuard
from .telemetry import RunRepository
from .validate import changed_files, check_format, run_gates
from .workspace import Workspace, snapshot


class ForgeError(RuntimeError):
    """A problem to show to the user as is."""


class Blocked(ForgeError):
    """The run cannot continue without the user."""

    def __init__(self, message: str, failure: str = "blocked"):
        super().__init__(message)
        self.failure = failure  # the kind of failure, for the record


class Cancelled(Exception):
    pass


@dataclass
class Assignment:
    """One piece of work for one agent, whichever engine ends up doing it."""

    workflow_run_id: str
    project_id: str
    stage: str
    task_id: str
    agent: Agent
    prompt: str
    workspace: Workspace
    cwd: Path
    paths: Paths = field(default_factory=Paths)
    task_row_id: int | None = None
    schema: type[BaseModel] | None = None
    allow_manifests: bool = False
    avoid: set[str] = frozenset()
    context_refs: list[ContextReference] = field(default_factory=list)
    skill_refs: list[SkillReference] = field(default_factory=list)
    context_tokens: int | None = None
    composed: Composed | None = None  # what the prompt was made of
    context_id: str | None = None  # where that is recorded
    requires_changes: bool = True  # of an agent that writes: whether changing nothing is a failure
    timeout_minutes: int | None = None  # both can only lower the agent's own limits
    max_attempts: int | None = None

    @property
    def must_change(self) -> bool:
        return self.agent.writes is not None and self.requires_changes


# Told when an attempt moves its task on: the new state, the attempt's id and the reason.
Phase = Callable[[TaskStatus, str, str], None]


@dataclass
class Outcome:
    result: ExecutionResult
    engine: str
    data: Any = None  # the validated answer when the assignment has a schema


class ExecutionService:
    def __init__(
        self,
        db: DB,
        settings: Settings,
        router: Router,
        guard: ResourceGuard,
        tools: Callable[[Assignment, str], ToolServer | None] = lambda work, attempt: None,
    ):
        """`tools` says which tool server an attempt gets, if any."""
        self.settings, self.router, self.guard, self.tools = settings, router, guard, tools
        self.runs = RunRepository(db)

    async def run(
        self,
        work: Assignment,
        *,
        cancelled: Callable[[], bool],
        note: Callable[[str, str], None],
        save_partial: Callable[[], None] = lambda: None,
        phase: Phase = lambda state, attempt, reason: None,
    ) -> Outcome:
        """`note(kind, message)` tells the user; `save_partial` keeps a rejected diff before it is reset.

        The caller has queued the task. On success it is left in `validating`, for the caller to accept.
        """
        project = int(work.project_id) if work.project_id.isdigit() else None
        choices = self.router.explain(work.agent, work.avoid, project)
        engines, problems = self.router.usable(choices)
        settings = self._limits(work)
        waiting, tried = False, []
        for place, engine in enumerate(engines):
            first, history = work.prompt + self._schema_text(engine, work), []
            self.router.record(
                choices, work.agent, work.workflow_run_id, work.task_row_id, engine.name, tried
            )
            prompt = first
            while True:
                if waiting:
                    phase(TaskStatus.QUEUED, "", "")
                result, gates, request = await self._attempt(
                    work, engine, prompt, len(history) + 1, cancelled, note, save_partial, phase
                )
                error = _error(result, gates)
                if error is None:
                    self._finish(work, request, result, gates)
                    data = check_format(result, work.schema)[1] if work.schema else None
                    return Outcome(result, engine.name, data)
                decision = decide(
                    error, attempts_on_engine=len(history) + 1, history=history, settings=settings,
                    has_fallback=place + 1 < len(engines), wrote_files=bool(result.changed_files),
                )  # fmt: skip
                self._finish(work, request, result, gates, f"{decision.action}: {decision.reason}")
                if decision.reconcile:
                    # A failed attempt may have left half an edit. Keep it for the user, never build on it.
                    save_partial()
                    work.workspace.reset(work.cwd)
                if error.category == ErrorCategory.CANCELLED or cancelled():
                    raise Cancelled
                problems.append(f"{engine.name}: {error.message[:300] or error.category}")
                note("retry", f"{work.agent.id} on {engine.name}: {error.message[:200]} {decision.reason}")
                if decision.action == Action.STOP:
                    raise Blocked(self._failure(work, problems, decision.reason), error.category)
                phase(TaskStatus.RETRY_WAIT, str(request.run_id), f"{error.category}: {decision.reason}")
                waiting = True
                if decision.action == Action.FALLBACK:
                    tried.append((engine.name, str(error.category)))
                    break
                history.append(error.category)
                prompt = _next_prompt(decision, first, prompt, error, result)
                # A little longer each time by chance, so that retries do not all arrive together.
                await _sleep(decision.delay_seconds * random.uniform(1, 1.2), cancelled)
                if cancelled():
                    raise Cancelled
        raise Blocked(self._failure(work, problems, "No engine is available for this work."), "no_engine")

    def _limits(self, work: Assignment) -> Settings:
        """The limit on attempts of the agent or the task can lower the setting, never raise it."""
        most = self.settings.retry.max_attempts
        least = min(most, work.agent.max_attempts or most, work.max_attempts or most)
        if least == most:
            return self.settings
        retry = self.settings.retry.model_copy(update={"max_attempts": least})
        return self.settings.model_copy(update={"retry": retry})

    def _failure(self, work: Assignment, problems: list[str], advice: str) -> str:
        return f"{work.agent.id} could not finish. {' | '.join(problems[-4:])}. {advice}"

    def _schema_text(self, engine: Adapter, work: Assignment) -> str:
        """Engines without native structured output are told the schema in words."""
        if work.schema is None or engine.native_schema:
            return ""
        return (
            "\n\n# OUTPUT\nAnswer with one JSON object that matches this schema, and nothing else.\n"
            + json.dumps(inline_schema(work.schema))
        )

    def _request(self, work: Assignment, engine: Adapter, prompt: str, attempt: int) -> ExecutionRequest:
        writes = work.agent.writes
        allowed = {"code": ["**"], "tests": work.paths.tests, "docs": work.paths.docs}.get(writes or "", [])
        allowed = work.agent.permissions.write_paths or allowed
        contract = OutputContract(requires_changes=work.must_change)
        if work.schema:
            contract = OutputContract(
                name=work.schema.__name__, json_schema=inline_schema(work.schema), requires_changes=False
            )
        return ExecutionRequest(
            task_id=work.task_id, project_id=work.project_id, agent_id=work.agent.id, engine=engine.name,
            working_directory=work.cwd.resolve(), prompt=prompt, context_refs=work.context_refs,
            skill_refs=work.skill_refs, allowed_paths=allowed,
            allowed_commands_profile="edit-files" if writes else "read-only",
            timeout_seconds=min(work.agent.timeout_minutes, work.timeout_minutes or work.agent.timeout_minutes) * 60, output_contract=contract,
            metadata=RequestMetadata(
                attempt=attempt, correlation_id=work.workflow_run_id,
                idempotency_key=f"{work.stage}:{work.task_id}:{sha256(work.prompt)[:12]}",
            ),
        )  # fmt: skip

    async def _attempt(self, work, engine: Adapter, prompt, number, cancelled, note, save_partial, phase):
        """Launch once and judge the outcome. Engine failures come back as data."""
        request = self._request(work, engine, prompt, number)
        if engine.tool_servers:
            server = self.tools(work, str(request.run_id))
            request = request.model_copy(update={"tool_server": server})
        authorize(work, engine, request)
        queued = utcnow()
        self.runs.create(
            request, stage=work.stage, task_row_id=work.task_row_id, model=engine.model,
            log_dir=str(log_dir_for(request)), context_tokens=work.context_tokens,
            workflow_run_id=work.workflow_run_id, context_id=work.context_id,
            context_hash=work.composed and work.composed.context_hash,
            agent_version=work.agent.version, agent_hash=work.agent.content_hash, writes=work.agent.writes,
        )  # fmt: skip
        try:
            return await self._judge(work, engine, request, queued, cancelled, note, save_partial, phase)
        except BaseException as e:
            # Whatever went wrong (git, the disk, a stopped task), the row must not stay "running".
            if self.runs.get(request.run_id) is None:
                self._finish(work, request, _aborted(request, queued, e), [])
            raise

    async def _judge(self, work, engine: Adapter, request, queued, cancelled, note, save_partial, phase):
        for kind in (EventType.RUN_CREATED, EventType.RUN_VALIDATED, EventType.RUN_QUEUED):
            self._event(request, kind)
        slot = "light" if work.agent.writes in ("tests", "docs") else "agent"
        async with self.guard.slot(slot, engine.name, lambda m: note("queue", m), cancelled) as granted:
            if not granted:
                return _cancelled(request, queued), [], request
            phase(TaskStatus.RUNNING, str(request.run_id), f"{work.agent.id} on {engine.name}")
            note("agent", f"{work.agent.id} started on {engine.name}: {work.task_id}")
            before = snapshot(work.workspace.repo)
            result = _clean_result(await self._launch(engine, request, cancelled))
        phase(TaskStatus.VALIDATING, str(request.run_id), "")
        result = result.model_copy(update={"timing": result.timing.model_copy(update={"queued_at": queued})})
        work.workspace.changed(work.cwd)  # stages the diff and applies requested deletions
        result = result.model_copy(update={"changed_files": changed_files(work.cwd)})
        if snapshot(work.workspace.repo) != before:
            save_partial()
            work.workspace.reset(work.cwd)
            moved = GateResult(
                gate=Gate.SCOPE, passed=False, category=ErrorCategory.SCOPE,
                detail="the main checkout changed while the agent was working",
            )  # fmt: skip
            self._finish(work, request, result, [moved])
            raise Blocked(
                f"your checkout at {work.workspace.repo} changed while {work.agent.id} was working. Look at "
                "`git status` there; if the changes are yours, commit them and run `forge resume`",
                ErrorCategory.SCOPE,
            )
        gates = run_gates(
            result, schema=work.schema, writes=work.agent.writes, paths=work.paths, root=work.cwd,
            allow_manifests=work.allow_manifests, write_paths=work.agent.permissions.write_paths, requires_changes=work.must_change,
        )  # fmt: skip
        return result, gates, request

    async def _launch(self, engine: Adapter, request, cancelled) -> ExecutionResult:
        """Run the engine while watching for a cancel that may come from another process."""

        async def watch():
            while not cancelled():
                await asyncio.sleep(0.2)
            self._event(request, EventType.RUN_CANCEL_REQUESTED)
            await engine.cancel(request.run_id)

        watcher = asyncio.create_task(watch())
        try:
            return await engine.execute(request, self.runs.record)
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    def _event(self, request: ExecutionRequest, event: EventType, **data) -> None:
        self.runs.record(
            ExecutionEvent(
                run_id=request.run_id, task_id=request.task_id, engine=request.engine, type=event,
                correlation_id=request.metadata.correlation_id, data=data,
            )
        )  # fmt: skip

    def _finish(self, work, request, result, gates, decision: str = "") -> None:
        for a in result.artifacts:
            self._event(request, EventType.ARTIFACT_DISCOVERED, kind=a.kind, path=a.path)
        failed = next((g for g in gates if g.passed is False), None)
        if failed and result.ok:
            self._event(request, EventType.RESULT_VALIDATION_FAILED, gate=failed.gate)
        end = {
            ResultStatus.TIMED_OUT: EventType.RUN_TIMED_OUT,
            ResultStatus.CANCELLED: EventType.RUN_CANCELLED,
        }
        good = result.ok and not failed
        self._event(
            request, EventType.RUN_SUCCEEDED if good else end.get(result.status, EventType.RUN_FAILED)
        )
        self.runs.finish(result, gates, decision)


def authorize(work: Assignment, engine: Adapter, request: ExecutionRequest) -> None:
    """The last check before an engine starts. A prompt can ask for anything; only this and the gates decide."""
    agent, problem = work.agent, None
    if agent.permissions.shell or agent.permissions.network:
        problem = "it asks for a shell or the network, which FORGE never gives"
    elif request.writes and (agent.writes is None or not engine.can_write):
        problem = f"it may not write files on {engine.name}"
    elif work.allow_manifests and not (
        agent.writes == "code" and agent.permissions.dependencies == "with_approval"
    ):
        problem = "it may not change dependency files"
    elif work.composed and sha256(work.prompt) != work.composed.context_hash:
        problem = "its prompt is not the one that was recorded"
    if problem:
        raise Blocked(f"{agent.id} was not started: {problem}", ErrorCategory.PERMISSION)


def _error(result: ExecutionResult, gates) -> ExecutionError | None:
    if result.status == ResultStatus.CANCELLED:
        return ExecutionError(category=ErrorCategory.CANCELLED, message="cancelled")
    if not result.ok and result.error:
        error = result.error
    else:
        failed = next((g for g in gates if g.passed is False), None)
        if failed is None:
            return None
        error = ExecutionError(category=failed.category or ErrorCategory.ENGINE, message=failed.detail)
    return error.model_copy(update={"retryable": retryable(error.category)})


def _cancelled(
    request: ExecutionRequest, queued, why: str = "cancelled before it started"
) -> ExecutionResult:
    now = utcnow()
    return ExecutionResult(
        run_id=request.run_id, status=ResultStatus.CANCELLED,
        timing=Timing(queued_at=queued, started_at=now, finished_at=now, duration_ms=0),
        error=ExecutionError(category=ErrorCategory.CANCELLED, message=why),
    )  # fmt: skip


def _clean(value: Any) -> Any:
    """Mask secrets, and replace characters that cannot be written (half an emoji, say)."""
    if isinstance(value, str):
        return redact(value.encode("utf-8", "replace").decode("utf-8"))
    if isinstance(value, dict):
        return {_clean(k): _clean(v) for k, v in value.items()}
    return [_clean(v) for v in value] if isinstance(value, list) else value


def _clean_result(result: ExecutionResult) -> ExecutionResult:
    """What an engine said is reported, stored and reused in prompts, so it is cleaned once, here."""
    error = result.error and result.error.model_copy(update={"message": _clean(result.error.message)})
    said = ("summary", "assistant_output", "structured_output")
    update = {"error": error} | {k: _clean(getattr(result, k)) for k in said}
    if result.summary and result.assistant_output.endswith(result.summary):
        # Adapters cut the summary before this point, which can halve a secret so it is not recognised.
        update["summary"] = update["assistant_output"][-len(result.summary) :]
    return result.model_copy(update=update)


def _aborted(request: ExecutionRequest, queued, cause: BaseException) -> ExecutionResult:
    """The record of an attempt that FORGE itself could not complete."""
    if isinstance(cause, asyncio.CancelledError | KeyboardInterrupt):
        return _cancelled(request, queued, "stopped before it finished")
    now = utcnow()
    message = _clean(f"{type(cause).__name__}: {cause}")
    return ExecutionResult(
        run_id=request.run_id, status=ResultStatus.FAILED,
        timing=Timing(queued_at=queued, started_at=now, finished_at=now, duration_ms=0),
        error=ExecutionError(category=ErrorCategory.ENGINE, message=message),
    )  # fmt: skip


def _next_prompt(
    decision: Decision, first: str, prompt: str, error: ExecutionError, result: ExecutionResult
) -> str:
    """`first` is the whole task; `prompt` is what was just sent, which may be a repair request."""
    action = decision.action
    # Repair only corrects an answer. Once the files were undone, the work has to be done again.
    if action == Action.REPAIR and not decision.reconcile:
        data = result.structured_output
        previous = json.dumps(data, ensure_ascii=False) if data is not None else result.assistant_output
        return repair_prompt(first, error.message, previous)
    if action in (Action.REPAIR, Action.FEEDBACK):
        return (
            f"{first}\n\n# Your previous attempt was rejected\n{error.message}\n"
            "Its changes were undone. Correct this and do the task again."
        )
    return prompt


async def _sleep(seconds: float, cancelled: Callable[[], bool]) -> None:
    end = asyncio.get_running_loop().time() + seconds
    while (left := end - asyncio.get_running_loop().time()) > 0 and not cancelled():
        await asyncio.sleep(min(left, 0.5))
