"""The versioned boundary between FORGE and every engine adapter.

Nothing engine-specific may appear here, and workflow code may not look behind it.
"""

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

SCHEMA_VERSION = "1.0"


def utcnow() -> datetime:
    return datetime.now(UTC)


def sha256(data: str | bytes) -> str:
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---- errors


class ErrorCategory(StrEnum):
    MISSING_BINARY = "missing_binary"
    AUTH = "auth"
    RATE_LIMIT = "rate_limit"
    NETWORK = "network"
    PERMISSION = "permission"  # the engine refused, or was refused, an action
    TIMEOUT = "timeout"
    STALLED = "stalled"  # the engine went silent
    CANCELLED = "cancelled"
    INVALID_OUTPUT = "invalid_output"  # G2: not the required schema
    SCOPE = "scope"  # G3: changed files outside the allowed paths
    EVIDENCE = "evidence"  # G4: claims without the artifacts to show for them
    ENGINE = "engine"  # anything else the engine reported


class ExecutionError(Contract):
    category: ErrorCategory
    message: str = ""
    retryable: bool = False  # set by the retry policy, not by adapters
    retry_after_seconds: float | None = None  # only when the provider said so


# ---- request


class ContextReference(Contract):
    path: str
    content_hash: str
    reason: str


class SkillReference(Contract):
    name: str
    content_hash: str
    version: str = ""


class OutputContract(Contract):
    """What the answer must look like. `json_schema` is None for free text."""

    name: str = "text"
    json_schema: dict[str, Any] | None = None
    requires_changes: bool = False  # the run must leave at least one changed file


class RequestMetadata(Contract):
    attempt: int = Field(1, ge=1)
    correlation_id: str = ""  # the workflow run this execution belongs to
    idempotency_key: str = ""  # the same for every attempt at the same work


class ToolServer(Contract):
    """FORGE's own MCP server for one attempt. An engine that supports it starts it and may use only its tools."""

    name: str
    command: list[str]
    environment: dict[str, str] = {}
    tools: list[str]


class ExecutionRequest(Contract):
    schema_version: Literal["1.0"] = SCHEMA_VERSION
    run_id: UUID = Field(default_factory=uuid4)  # one attempt on one engine
    task_id: str
    project_id: str
    agent_id: str
    engine: str
    working_directory: Path
    prompt: str = Field(min_length=1)
    context_refs: list[ContextReference] = []
    skill_refs: list[SkillReference] = []
    allowed_paths: list[str] = []  # informative for the engine; FORGE checks the real diff itself
    allowed_commands_profile: Literal["read-only", "edit-files"] = "read-only"  # no profile grants a shell
    timeout_seconds: int = Field(1800, gt=0)
    output_contract: OutputContract = OutputContract()
    metadata: RequestMetadata = RequestMetadata()
    tool_server: ToolServer | None = None

    @field_validator("working_directory")
    @classmethod
    def _absolute(cls, path: Path) -> Path:
        if not path.is_absolute():
            raise ValueError("working_directory must be absolute")
        return path

    @property
    def writes(self) -> bool:
        return self.allowed_commands_profile == "edit-files"


# ---- result


class ResultStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


class ArtifactReference(Contract):
    kind: str
    path: str
    content_hash: str | None = None


class ChangedFile(Contract):
    path: str
    change: Literal["added", "modified", "deleted"]


class Usage(Contract):
    """None means unknown. Never fill a gap with a guess unless usage_source says `estimated`."""

    input_tokens: int | None = None  # tokens the model read that were not served from a cache
    output_tokens: int | None = None
    cached_tokens: int | None = None
    usage_source: Literal["provider", "cli_report", "estimated", "unavailable"] = "unavailable"
    estimated_usd: float | None = None  # the engine's own list-price figure; not a bill
    quota: dict[str, float] = {}  # share of a plan window used, 0 to 1, if the engine reports it


class Timing(Contract):
    queued_at: datetime
    started_at: datetime
    finished_at: datetime
    duration_ms: int = Field(ge=0)


class ExecutionResult(Contract):
    schema_version: Literal["1.0"] = SCHEMA_VERSION
    run_id: UUID
    status: ResultStatus
    exit_code: int | None = None
    summary: str = ""
    assistant_output: str = ""
    structured_output: Any = None  # parsed JSON when the output contract has a schema
    artifacts: list[ArtifactReference] = []
    changed_files: list[ChangedFile] = []  # from the real diff, never from the engine's claim
    usage: Usage = Usage()
    timing: Timing
    peak_mb: int = 0
    error: ExecutionError | None = None

    @property
    def ok(self) -> bool:
        return self.status == ResultStatus.SUCCEEDED


# ---- events


class RunState(StrEnum):
    CREATED = "created"
    VALIDATING = "validating"
    QUEUED = "queued"
    STARTING = "starting"
    RUNNING = "running"
    COLLECTING = "collecting"
    VALIDATING_RESULT = "validating_result"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


class EventType(StrEnum):
    RUN_CREATED = "run.created"
    RUN_VALIDATED = "run.validated"
    RUN_QUEUED = "run.queued"
    PROCESS_STARTED = "process.started"
    PROCESS_OUTPUT = "process.output"
    PROCESS_COMPLETED = "process.completed"
    RUN_TIMED_OUT = "run.timed_out"
    RUN_CANCEL_REQUESTED = "run.cancel_requested"
    RUN_CANCELLED = "run.cancelled"
    ARTIFACT_DISCOVERED = "artifact.discovered"
    RESULT_VALIDATION_FAILED = "result.validation_failed"
    RUN_SUCCEEDED = "run.succeeded"
    RUN_FAILED = "run.failed"


class ExecutionEvent(Contract):
    timestamp: datetime = Field(default_factory=utcnow)
    run_id: UUID
    task_id: str
    engine: str
    type: EventType
    correlation_id: str = ""
    data: dict[str, Any] = {}  # small facts only: a pid, a byte count, a path. Never output text.


EventCallback = Callable[[ExecutionEvent], None]


# ---- adapters


class AdapterCapabilities(Contract):
    engine: str
    structured_output: bool
    streaming: bool
    tool_approval_controls: bool
    usage_reporting: bool
    session_continuation: bool
    cancellation: bool
    file_editing: bool
    shell: bool = False
    authentication_modes: list[str]
    notes: list[str] = []  # known limits, in plain words


class HealthCheckResult(Contract):
    engine: str
    healthy: bool
    installed: bool
    authenticated: bool | None = None  # None: could not be determined, or no sign-in is needed
    version: str | None = None
    error: ExecutionError | None = None
    checked_at: datetime = Field(default_factory=utcnow)


class CancelResult(Contract):
    run_id: UUID
    acknowledged: bool  # False: this adapter is not running that execution


class AgentAdapter(Protocol):
    name: str

    async def capabilities(self) -> AdapterCapabilities: ...

    async def health_check(self) -> HealthCheckResult: ...

    async def execute(
        self, request: ExecutionRequest, on_event: EventCallback | None = None
    ) -> ExecutionResult: ...

    async def cancel(self, run_id: UUID) -> CancelResult: ...

    async def close(self) -> None: ...


# ---- context


class ContextItem(Contract):
    path: str  # relative, with forward slashes
    reason: str
    content_hash: str
    estimated_tokens: int
    sensitivity: Literal["normal", "restricted"] = "normal"  # restricted items are listed, never sent
    content: str | None = None  # None: the agent is pointed to the file instead of being sent it
    excerpt: bool = False


class ContextPack(Contract):
    task_summary: str
    acceptance_criteria: list[str]
    project_rules: list[ContextItem] = []
    relevant_files: list[ContextItem] = []
    interfaces: list[ContextItem] = []
    tests: list[ContextItem] = []
    decisions: list[ContextItem] = []
    excluded_items_count: int = 0
    estimated_tokens: int = 0  # always an estimate
    pack_hash: str = ""


class HandoffTests(Contract):
    passed: list[str] = []
    failed: list[str] = []
    not_run: list[str] = []


class Handoff(Contract):
    """What the next agent needs from the last one: decisions and evidence, not narration."""

    objective_completed: str
    files_changed: list[str] = []
    design_decisions: list[str] = []
    commands_run: list[str] = []
    tests: HandoffTests = HandoffTests()
    open_questions: list[str] = []
    risks: list[str] = []
    next_action: str = ""


class TaskCheck(Contract):
    name: str
    status: Literal["passed", "failed", "undecided"]


class TaskResult(Contract):
    """What a finished task leaves behind. FORGE writes it from what it saw, not from what the agent says it did."""

    status: Literal["completed", "failed"] = "completed"
    summary: str = ""
    artifacts: list[str] = []  # "artifact:<id>", rows of the artifacts table
    changed_files: list[str] = []
    validation: list[TaskCheck] = []
    risks: list[str] = []
    unresolved_questions: list[str] = []
    engine: str = ""
    run_id: str = ""  # the attempt that was accepted
    correlation_id: str = ""  # the workflow run


# ---- validation


class Gate(StrEnum):
    PROCESS = "G1"
    FORMAT = "G2"
    SCOPE = "G3"
    EVIDENCE = "G4"
    TESTS = "G5"
    ACCEPTANCE = "G6"


class GateResult(Contract):
    gate: Gate
    passed: bool | None  # None: not decided by this run, e.g. tests that run later
    detail: str = ""
    category: ErrorCategory | None = None  # set when passed is False
