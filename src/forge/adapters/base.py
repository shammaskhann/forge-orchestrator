"""The flow every engine adapter shares. Engines add hooks to build a command and read its output."""

import asyncio
import json
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import BaseModel

from ..config import EngineSettings, Settings, home
from ..context import redact
from ..contract import (
    AdapterCapabilities,
    ArtifactReference,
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
    Usage,
    utcnow,
)
from ..process import OUTPUT_LIMIT, ProcResult, run_process

SUMMARY_CHARS = 2000


@dataclass
class Command:
    argv: list[str]
    stdin: str = ""
    env: dict[str, str] = field(default_factory=dict)


@dataclass
class Parsed:
    """What an engine's output said, before the shared checks."""

    text: str = ""
    data: Any = None
    usage: Usage = field(default_factory=Usage)
    error: ExecutionError | None = None


@dataclass
class _Running:
    done: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: bool = False


class Adapter:
    name = ""
    can_write = False
    exe_names: tuple[str, ...] = ()
    auth_modes: tuple[str, ...] = ("cli sign-in",)
    native_schema = True  # the CLI itself enforces a JSON schema
    tool_servers = False  # can be handed FORGE's own tool server
    notes: tuple[str, ...] = ()

    def __init__(self, settings: Settings):
        self.settings = settings
        self.config: EngineSettings = settings.engine(self.name)
        self._running: dict[UUID, _Running] = {}

    @property
    def model(self) -> str | None:
        return self.config.model

    def executable(self) -> str | None:
        if self.config.path:
            return self.config.path if Path(self.config.path).exists() else None
        local = Path.home() / ".local"
        for name in self.exe_names:
            for folder in (local / "bin", local / "opencode/node_modules/opencode-ai/bin"):
                if (folder / f"{name}.exe").exists():
                    return str(folder / f"{name}.exe")
            found = shutil.which(name)
            # .cmd shims mangle arguments, so only real executables count.
            if found and not found.lower().endswith((".cmd", ".bat", ".ps1")):
                return found
        return None

    # ---- engine hooks ------------------------------------------------------------------------

    def command(self, exe: str, request: ExecutionRequest, log_dir: Path) -> Command:
        """Raise ValueError for work this engine must refuse."""
        raise NotImplementedError

    def parse(self, proc: ProcResult, request: ExecutionRequest) -> Parsed:
        raise NotImplementedError

    def watch(self, output: Path, idle: float) -> str | None:
        """Called every second. Return "done" or "stalled" to stop a process that will not exit."""
        return None

    def status_command(self) -> list[str] | None:
        """Arguments that report sign-in state, or None if no sign-in is needed."""
        return None

    def signed_in(self, proc: ProcResult) -> bool:
        return proc.exit_code == 0

    # ---- the contract ------------------------------------------------------------------------

    async def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            engine=self.name,
            structured_output=self.native_schema,
            streaming=True,
            tool_approval_controls=True,
            usage_reporting=True,
            session_continuation=False,  # every run starts fresh
            cancellation=True,
            file_editing=self.can_write,
            authentication_modes=list(self.auth_modes),
            notes=list(self.notes),
        )

    async def health_check(self) -> HealthCheckResult:
        """Ask once for the version and the sign-in state. A failure is reported, never retried."""
        exe = self.executable()
        if not exe:
            error = _error(ErrorCategory.MISSING_BINARY, f"{self.name} is not installed")
            return HealthCheckResult(engine=self.name, healthy=False, installed=False, error=error)
        authenticated, version, error = None, None, None
        try:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                asked = await run_process([exe, "--version"], Path(tmp), Path(tmp) / "v", timeout=45)
                if asked.exit_code == 0 and not asked.timed_out:
                    version = next(iter(asked.stdout.strip().splitlines()), None)
                args = self.status_command()
                if args:
                    p = await run_process([exe, *args], Path(tmp), Path(tmp) / "s", timeout=45)
                    if p.timed_out:
                        error = _error(ErrorCategory.TIMEOUT, "the sign-in check did not answer")
                    else:
                        authenticated = self.signed_in(p)
                        if not authenticated:
                            error = _error(ErrorCategory.AUTH, "not signed in")
                elif version is None:  # nothing else shows that the program runs at all
                    category = ErrorCategory.TIMEOUT if asked.timed_out else ErrorCategory.ENGINE
                    error = _error(category, "`--version` did not work")
        except OSError as e:
            error = _error(_start_failure(e), str(e))
        return HealthCheckResult(
            engine=self.name,
            healthy=error is None,
            installed=True,
            authenticated=authenticated,
            version=version,
            error=error,
        )

    async def execute(
        self, request: ExecutionRequest, on_event: EventCallback | None = None
    ) -> ExecutionResult:
        queued = utcnow()
        running = self._running[request.run_id] = _Running()
        try:
            return await self._execute(request, on_event or (lambda event: None), running, queued)
        finally:
            running.done.set()
            self._running.pop(request.run_id, None)

    async def cancel(self, run_id: UUID) -> CancelResult:
        running = self._running.get(run_id)
        if running:
            running.cancelled = True
        return CancelResult(run_id=run_id, acknowledged=running is not None)

    async def close(self) -> None:
        running = list(self._running.values())
        for r in running:
            r.cancelled = True
        for r in running:
            await r.done.wait()

    # ---- one execution -----------------------------------------------------------------------

    async def _execute(self, request, on_event, running: _Running, queued) -> ExecutionResult:
        def emit(type_: EventType, **data) -> None:
            on_event(
                ExecutionEvent(
                    run_id=request.run_id,
                    task_id=request.task_id,
                    engine=self.name,
                    type=type_,
                    correlation_id=request.metadata.correlation_id,
                    data=data,
                )
            )

        def refuse(category: ErrorCategory, message: str) -> ExecutionResult:
            return _result(request, queued, queued, Parsed(error=_error(category, message)))

        exe = self.executable()
        if not exe:
            return refuse(ErrorCategory.MISSING_BINARY, f"{self.name} is not installed")
        if request.writes and not self.can_write:
            return refuse(ErrorCategory.PERMISSION, f"{self.name} is limited to read-only work")
        if not request.working_directory.is_dir():
            return refuse(ErrorCategory.ENGINE, f"no such working directory: {request.working_directory}")
        log_dir = log_dir_for(request)
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            cmd = self.command(exe, request, log_dir)
        except ValueError as e:
            return refuse(ErrorCategory.PERMISSION, str(e))
        except OSError as e:
            return refuse(ErrorCategory.ENGINE, str(e))

        def started(pid: int, created: float) -> None:
            emit(EventType.PROCESS_STARTED, pid=pid, started=created, log_dir=str(log_dir))

        last_output = 0.0

        def output(total: int) -> None:
            nonlocal last_output
            if time.monotonic() - last_output >= 1:
                last_output = time.monotonic()
                emit(EventType.PROCESS_OUTPUT, bytes=total)

        if running.cancelled:
            return refuse(ErrorCategory.CANCELLED, "cancelled before it started")
        began = utcnow()
        try:
            proc = await run_process(
                cmd.argv,
                request.working_directory,
                log_dir,
                name="agent",
                stdin=cmd.stdin,
                env=cmd.env,
                timeout=request.timeout_seconds,
                cancelled=lambda: running.cancelled,
                on_start=started,
                on_output=output,
                watch=self.watch,
            )
        except OSError as e:
            return refuse(_start_failure(e), str(e))
        emit(EventType.PROCESS_COMPLETED, exit_code=proc.exit_code, peak_mb=proc.peak_mb)
        return _result(request, queued, began, self._read(proc, request), proc, log_dir)

    def _read(self, proc: ProcResult, request: ExecutionRequest) -> Parsed:
        """Parse the output, then let what happened to the process overrule what it said."""
        try:
            parsed = self.parse(proc, request)
        except Exception as e:  # output in a shape no parser expects must not end the workflow
            message = f"unreadable output: {type(e).__name__}: {e}"
            parsed = Parsed(error=_error(ErrorCategory.INVALID_OUTPUT, message))
        if proc.cancelled:
            parsed.error = _error(ErrorCategory.CANCELLED, "cancelled")
        elif proc.timed_out:
            message = f"no answer within {request.timeout_seconds} seconds"
            parsed.error = _error(ErrorCategory.TIMEOUT, message)
        elif proc.ended == "stalled":
            parsed.error = _error(ErrorCategory.STALLED, "the engine went silent and was stopped")
        elif proc.ended == OUTPUT_LIMIT:
            parsed.error = _error(ErrorCategory.ENGINE, proc.stderr.strip().splitlines()[-1])
        elif not parsed.error and proc.exit_code and proc.ended != "done":
            parsed.error = failure(error_text(proc) or f"exit code {proc.exit_code}")
        if not parsed.error and request.output_contract.json_schema is not None:
            data = parsed.data if parsed.data is not None else find_json(parsed.text)
            if isinstance(data, dict):
                parsed.data = data
            else:
                message = "the answer holds no JSON object"
                parsed.error = _error(ErrorCategory.INVALID_OUTPUT, message)
        return parsed


def _error(category: ErrorCategory, message: str) -> ExecutionError:
    return ExecutionError(category=category, message=message)


def _start_failure(e: OSError) -> ErrorCategory:
    """Whether the program itself is the problem. 193 and 216: not a program this PC can run."""
    unusable = getattr(e, "winerror", None) in (193, 216)
    gone = unusable or isinstance(e, FileNotFoundError | PermissionError)
    return ErrorCategory.MISSING_BINARY if gone else ErrorCategory.ENGINE


def _result(
    request: ExecutionRequest,
    queued,
    began,
    parsed: Parsed,
    proc: ProcResult | None = None,
    log_dir: Path | None = None,
) -> ExecutionResult:
    finished, error = utcnow(), parsed.error
    status = ResultStatus.SUCCEEDED
    if error:
        status = {
            ErrorCategory.CANCELLED: ResultStatus.CANCELLED,
            ErrorCategory.TIMEOUT: ResultStatus.TIMED_OUT,
        }.get(error.category, ResultStatus.FAILED)
    wanted = request.output_contract.json_schema is not None and not error
    logs = [p for n in ("agent.in", "agent.out", "agent.err", "agy.log") if log_dir and (p := log_dir / n)]
    return ExecutionResult(
        run_id=request.run_id,
        status=status,
        exit_code=proc.exit_code if proc else None,
        summary=(parsed.text or (error.message if error else ""))[-SUMMARY_CHARS:],
        assistant_output=parsed.text,
        structured_output=parsed.data if wanted else None,
        artifacts=[ArtifactReference(kind="log", path=str(p)) for p in logs if p.exists()],
        usage=parsed.usage,
        timing=Timing(
            queued_at=queued,
            started_at=began,
            finished_at=finished,
            duration_ms=max(0, int((finished - began).total_seconds() * 1000)),
        ),
        peak_mb=proc.peak_mb if proc else 0,
        error=error,
    )


def _safe(name: str, length: int) -> str:
    """A short folder name Windows accepts, whatever the id held."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name)[:length].strip(".-") or "x"


def log_dir_for(request: ExecutionRequest) -> Path:
    """Where one execution's prompt and output are kept."""
    group = _safe(request.metadata.correlation_id or "adhoc", 40)
    leaf = "-".join([_safe(request.task_id, 24), _safe(request.agent_id, 20), _safe(request.engine, 12)])
    return home() / "runs" / group / f"{leaf}-{request.run_id.hex[:8]}"


# ---- reading output ----------------------------------------------------------------------------

_CATEGORIES = [
    (
        ErrorCategory.RATE_LIMIT,
        r"rate.?limit|quota|usage limit|limit reached|hit your .*limit|\b429\b|resource.?exhausted",
    ),
    (
        ErrorCategory.AUTH,
        r"not logged in|not signed in|please run /login|authentication|unauthorized|\b401\b|sign in"
        r"|invalid (api key|x-api-key)|(token|session) (has )?expired",
    ),
    (
        ErrorCategory.NETWORK,
        r"econn(refused|reset|aborted)|etimedout|enotfound|eai_again|getaddrinfo|fetch failed|socket hang up"
        r"|network (error|is unreachable)|connection (error|refused|reset|timed out|closed)"
        r"|could not resolve|unable to connect|service unavailable|overloaded|\b50[234]\b|\b529\b",
    ),
    (
        ErrorCategory.PERMISSION,
        r"permission (was )?(denied|rejected)|access (is )?denied|not permitted|forbidden|\b403\b|\b(eacces|eperm)\b",
    ),
]
_WAIT_PHRASE = re.compile(r"(retry[- ]?after|retry in|try again in|resets? in)\s*:?\s*")
_WAIT_PART = re.compile(
    r"(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)?(?![a-z])[\s,]*(?:and\s+)?"
)


def classify(text: str) -> ErrorCategory:
    """Sort an engine's error message. Give it error text only, never an answer."""
    t = text.lower()
    return next((c for c, pattern in _CATEGORIES if re.search(pattern, t)), ErrorCategory.ENGINE)


def retry_after(text: str) -> float | None:
    """The wait in seconds the provider plainly stated, or None."""
    t = text.lower()
    found = _WAIT_PHRASE.search(t)
    if not found:
        return None
    total, pos = None, found.end()
    while part := _WAIT_PART.match(t, pos):
        number, unit = part.groups()
        # Only a Retry-After value may leave out the unit: it is defined in seconds.
        if not unit and (total is not None or "after" not in found[1]):
            break
        total = (total or 0) + float(number) * {"h": 3600, "m": 60, "s": 1}[(unit or "s")[0]]
        pos = part.end()
    return total


def failure(text: str, category: ErrorCategory | None = None) -> ExecutionError:
    """An error from an engine's own message."""
    category = category or classify(text)
    return ExecutionError(
        category=category, message=redact(text)[-800:], retry_after_seconds=retry_after(text)
    )


def error_text(proc: ProcResult) -> str:
    """stderr, or else the plain lines of stdout. JSON lines may hold the answer, so they are left out."""
    if text := proc.stderr.strip():
        return redact(text)[-800:]  # before cutting, or half a token could slip through
    plain = [x for x in proc.stdout.splitlines() if x.strip() and not x.lstrip().startswith("{")]
    return redact("\n".join(plain))[-800:]


def no_result(proc: ProcResult) -> ExecutionError:
    """The output had no final answer: an engine error, or plain garbage if it exited normally."""
    text = error_text(proc)
    category = classify(text)
    if category == ErrorCategory.ENGINE and proc.exit_code == 0:
        category = ErrorCategory.INVALID_OUTPUT
    return failure(text or f"no result, exit code {proc.exit_code}", category)


def find_json(text: str) -> Any:
    """Return the last complete JSON object in free text, or None."""
    decoder, found, pos = json.JSONDecoder(), None, 0
    while (pos := text.find("{", pos)) != -1:
        try:
            found, pos = decoder.raw_decode(text, pos)
        except ValueError:
            pos += 1
    return found


def json_lines(text: str) -> list[dict]:
    """The JSON objects in line-by-line output, ignoring anything else."""
    found = []
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            found.append(item)
    return found


def inline_schema(model: type[BaseModel] | dict) -> dict:
    """JSON schema with $refs expanded, since engines differ in $ref support."""
    schema = dict(model) if isinstance(model, dict) else model.model_json_schema()
    defs = schema.pop("$defs", {})

    def walk(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(defs[node["$ref"].split("/")[-1]])
            return {k: walk(v) for k, v in node.items()}
        return [walk(v) for v in node] if isinstance(node, list) else node

    return walk(schema)
