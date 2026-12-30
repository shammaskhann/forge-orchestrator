"""The coding CLIs as agent runtimes: the existing engine adapters, held to FORGE's own worktrees."""

import asyncio
from collections.abc import Iterable
from pathlib import Path
from uuid import UUID

from ..config import home
from ..contract import (
    AgentAdapter,
    CancelResult,
    ErrorCategory,
    EventCallback,
    EventType,
    ExecutionError,
    ExecutionEvent,
    ExecutionRequest,
    ExecutionResult,
    HealthCheckResult,
    ResultStatus,
    Timing,
    utcnow,
)
from .contract import RuntimeCapabilities, RuntimeSession

_STATES = {ResultStatus.SUCCEEDED: "finished", ResultStatus.CANCELLED: "cancelled"}


class CliRuntime:
    """One engine adapter. A session is one execution, named by the request's run_id."""

    def __init__(self, adapter: AgentAdapter, roots: Iterable[Path] | None = None):
        self.adapter = adapter
        self.runtime_id = adapter.name
        self.roots = None if roots is None else [Path(r) for r in roots]  # None: FORGE's worktrees
        self._sessions: dict[str, RuntimeSession] = {}
        self._closed = False

    async def capabilities(self) -> RuntimeCapabilities:
        engine = await self.adapter.capabilities()
        return RuntimeCapabilities(
            engine=engine,
            workspace_write=engine.file_editing,
            command_execution=False,  # no FORGE profile grants a shell
            mcp=getattr(self.adapter, "tool_servers", False),
            session_persistence=engine.session_continuation,
            workspace_mode="isolated_worktree",
        )

    async def health(self) -> HealthCheckResult:
        return await self.adapter.health_check()

    async def start(
        self, request: ExecutionRequest, on_event: EventCallback | None = None
    ) -> ExecutionResult:
        session_id = str(request.run_id)
        if session_id in self._sessions:
            return _refused(request, f"session {session_id} already exists")
        if self._closed:
            return _refused(request, f"the {self.runtime_id} runtime is closed")
        if request.engine != self.runtime_id:
            return _refused(request, f"the request is for {request.engine}, not {self.runtime_id}")
        folder = self._workspace(request.working_directory)
        if folder is None:
            return _refused(request, f"{request.working_directory} is not a folder inside FORGE's worktrees")
        session = self._sessions[session_id] = RuntimeSession(
            id=session_id, runtime_id=self.runtime_id, state="starting", started_at=utcnow()
        )

        def watch(event: ExecutionEvent) -> None:
            if event.type == EventType.PROCESS_STARTED:
                session.state = "running"
                session.pid = event.data.get("pid")
                session.log_dir = event.data.get("log_dir")
            if on_event:
                on_event(event)

        try:
            # The resolved folder is passed on, so a junction changed after the check has no effect.
            result = await self.adapter.execute(
                request.model_copy(update={"working_directory": folder}), watch
            )
        except asyncio.CancelledError:
            session.state = "cancelled"
            raise
        except BaseException:
            session.state = "failed"
            raise
        session.state = _STATES.get(result.status, "failed")
        return result

    def inspect(self, session_id: str) -> RuntimeSession | None:
        session = self._sessions.get(session_id)
        return session.model_copy() if session else None

    async def cancel(self, session_id: str) -> CancelResult:
        session = self._sessions.get(session_id)
        if session and session.state in ("starting", "running"):
            return await self.adapter.cancel(UUID(session_id))
        try:
            run_id = UUID(session_id)
        except ValueError:
            run_id = UUID(int=0)
        return CancelResult(run_id=run_id, acknowledged=False)

    async def close(self) -> None:
        self._closed = True
        await self.adapter.close()

    def _workspace(self, path: Path) -> Path | None:
        """The real folder, if it exists and lies under an allowed root once every link is followed."""
        try:
            real = path.resolve(strict=True)
            roots = [r.resolve() for r in (self.roots if self.roots is not None else [home() / "wt"])]
        except OSError:
            return None
        inside = any(real != root and real.is_relative_to(root) for root in roots)
        return real if path.is_absolute() and real.is_dir() and inside else None


def runtimes(adapters: dict[str, AgentAdapter], roots: Iterable[Path] | None = None) -> dict[str, CliRuntime]:
    roots = None if roots is None else list(roots)
    return {name: CliRuntime(adapter, roots) for name, adapter in adapters.items()}


def _refused(request: ExecutionRequest, message: str) -> ExecutionResult:
    at = utcnow()
    return ExecutionResult(
        run_id=request.run_id,
        status=ResultStatus.FAILED,
        summary=message,
        timing=Timing(queued_at=at, started_at=at, finished_at=at, duration_ms=0),
        error=ExecutionError(category=ErrorCategory.PERMISSION, message=message),
    )
