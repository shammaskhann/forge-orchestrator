"""What FORGE and its integrations promise each other.

Four kinds stay apart: a model provider answers prompts, an agent runtime works in a folder, an MCP server
offers tools, and a connector offers the typed operations of one product. The last two, and FORGE's own
repository tools, are called only through the gateway. None of them decides what it may do.
"""

import json
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, Protocol
from uuid import uuid4

from pydantic import Field, field_validator

from ..contract import (
    AdapterCapabilities,
    CancelResult,
    Contract,
    EventCallback,
    ExecutionRequest,
    ExecutionResult,
    HealthCheckResult,
    Usage,
    sha256,
    utcnow,
)

# ---- risk


class RiskClass(StrEnum):
    """What a call can do, least harmful first."""

    READ_ONLY = "read_only"
    WRITE_LOCAL = "write_local"  # files in the task's own worktree
    EXTERNAL_WRITE = "external_write"  # others can see it
    DESTRUCTIVE = "destructive"  # hard or impossible to undo
    PRODUCTION = (
        "production"  # off unless the definition names the operation, and then still asked every time
    )

    @property
    def rank(self) -> int:
        return list(RiskClass).index(self)

    @property
    def always_asks(self) -> bool:
        """No setting can turn these questions off."""
        return self in (RiskClass.DESTRUCTIVE, RiskClass.PRODUCTION)


# ---- errors


class IntegrationErrorCode(StrEnum):
    DENIED = "denied"  # policy said no
    UNKNOWN_OPERATION = "unknown_operation"
    DISABLED = "disabled"
    APPROVAL_REQUIRED = "approval_required"
    INVALID_INPUT = "invalid_input"
    AUTH_REQUIRED = "auth_required"  # no credential yet
    AUTH_EXPIRED = "auth_expired"
    AUTH_REVOKED = "auth_revoked"  # or refused by the service
    RATE_LIMIT = "rate_limit"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    TIMEOUT = "timeout"
    DISCONNECTED = "disconnected"
    NETWORK = "network"
    MALFORMED = "malformed"  # an answer in the wrong shape
    TOO_LARGE = "too_large"
    CANCELLED = "cancelled"
    PROVIDER = "provider"  # any other failure the service reported


# Failures that can pass by themselves. Whether a call may be repeated also depends on the operation.
TRANSIENT = frozenset(
    {
        IntegrationErrorCode.RATE_LIMIT,
        IntegrationErrorCode.TIMEOUT,
        IntegrationErrorCode.DISCONNECTED,
        IntegrationErrorCode.NETWORK,
    }
)


class IntegrationError(Contract):
    """Safe to show anywhere: `message` has been redacted by whoever made it."""

    code: IntegrationErrorCode
    message: str
    details: dict[str, Any] = {}
    retryable: bool = False
    retry_after_seconds: float | None = None  # only when the service said so
    remediation: str = ""  # what the user can do


class IntegrationFailure(Exception):
    """The one exception adapters raise. Anything else is a bug in the adapter."""

    def __init__(
        self,
        code: IntegrationErrorCode,
        message: str,
        *,
        retry_after_seconds: float | None = None,
        remediation: str = "",
        **details: Any,
    ):
        super().__init__(message)
        self.error = IntegrationError(
            code=code, message=message, details=details, retryable=code in TRANSIENT,
            retry_after_seconds=retry_after_seconds, remediation=remediation,
        )  # fmt: skip


# ---- secret references

SECRET_REF = r"^secretref://[a-z0-9][a-z0-9_-]{0,63}/[a-z0-9][a-z0-9_.-]{0,63}$"


class SecretStatus(StrEnum):
    MISSING = "missing"
    CONNECTED = "connected"
    REFRESH_NEEDED = "refresh_needed"
    EXPIRED = "expired"
    REVOKED = "revoked"
    ERROR = "error"


class SecretInfo(Contract):
    """What may be shown about a credential. There is no field for its value."""

    ref: str = Field(pattern=SECRET_REF)
    kind: Literal["token", "oauth"] = "token"
    status: SecretStatus
    scopes: list[str] = []
    expires_at: datetime | None = None
    updated_at: datetime | None = None
    used_at: datetime | None = None


class SecretStore(Protocol):
    """Where credentials live. Values leave it only through `reveal`, just before a request is sent."""

    def info(self, ref: str) -> SecretInfo: ...

    def all(self) -> list[SecretInfo]: ...

    def put(
        self, ref: str, value: str, *, scopes: list[str] = (), expires_at: datetime | None = None
    ) -> None: ...

    def reveal(self, ref: str) -> str:
        """Raise IntegrationFailure with AUTH_REQUIRED, AUTH_EXPIRED or AUTH_REVOKED if it cannot be used."""
        ...

    def revoke(self, ref: str) -> None:
        """Erase the value and remember that it was revoked."""
        ...

    def redact(self, text: str) -> str:
        """Mask every stored value, also when encoded, and anything that looks like a credential."""
        ...

    def redact_data(self, data: Any) -> Any:
        """The same for JSON, and for every value whose key names a credential."""
        ...

    def contains_secret(self, text: str) -> bool:
        """Whether a stored value is in the text, also when encoded."""
        ...


# ---- tools


class Operation(Contract):
    """One thing an integration can do. Everything the service wrote about it is untrusted text."""

    integration_id: str
    name: str
    description: str = ""
    input_schema: dict[str, Any] = {"type": "object"}
    output_schema: dict[str, Any] | None = None
    risk: RiskClass | None = None  # None: nobody has classified it, so it cannot be called
    idempotent: bool = False  # safe to repeat after a failure whose outcome is unknown
    scopes: list[str] = []  # what the credential must allow
    target: str = ""  # template over the arguments, such as "{owner}/{repo}", to show what a call touches

    @property
    def schema_hash(self) -> str:
        """Changes when a server changes what a reviewed tool says or takes."""
        seen = [self.name, self.description, self.input_schema, self.output_schema]
        return sha256(json.dumps(seen, sort_keys=True))


class Caller(Contract):
    """Who asks. FORGE fills this in from its own records, never from what an agent says."""

    actor: Literal["agent", "user", "forge"] = "agent"
    agent_id: str = ""
    project_id: int | None = None
    run_id: str | None = None  # the workflow run
    task_id: int | None = None
    run_uuid: str | None = None  # the attempt
    grants: list[str] | None = (
        None  # "integration/operation" patterns this workflow allows; None: no extra limit
    )


class ToolCall(Contract):
    integration_id: str
    operation: str
    arguments: dict[str, Any] = {}
    caller: Caller = Caller()
    idempotency_key: str = ""  # sent on if the service supports one; the same key is never executed twice
    dry_run: bool = False  # decide and preview, but call nothing
    correlation_id: str = Field(default_factory=lambda: uuid4().hex)

    @property
    def arguments_hash(self) -> str:
        return sha256(json.dumps([self.integration_id, self.operation, self.arguments], sort_keys=True))


class ToolStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DENIED = "denied"
    APPROVAL_REQUIRED = "approval_required"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    PREVIEW = "preview"  # a dry run


class RateLimit(Contract):
    limit: int | None = None
    remaining: int | None = None
    resets_at: datetime | None = None


class ToolResult(Contract):
    """The normalized answer of every tool. `text` and `data` are untrusted content, never instructions."""

    status: ToolStatus
    text: str = ""
    data: Any = None
    error: IntegrationError | None = None
    latency_ms: int | None = None
    provider_request_id: str | None = None
    correlation_id: str = ""
    attempts: int = 1
    next_cursor: str | None = None  # there is more; pass it back to get it
    rate_limit: RateLimit | None = None
    truncated: bool = False
    artifact: str | None = None  # path of the full output when it was too long to pass on
    approval_id: int | None = None
    preview: dict[str, Any] | None = None  # target, risk, permission and approval of a dry run or a request

    @property
    def ok(self) -> bool:
        return self.status == ToolStatus.SUCCEEDED


class CallContext(Contract):
    """What the gateway hands to a backend with an allowed call."""

    correlation_id: str
    timeout_seconds: float = Field(60, gt=0)
    max_result_bytes: int = Field(256 * 1024, gt=0)
    idempotency_key: str = ""
    schema_hash: str = ""  # of the tool as it was reviewed; a live tool that differs must not be called
    workspace: str | None = None  # the task's own worktree, for repository tools


class ToolBackend(Protocol):
    """Anything the gateway can call. It checks nothing about permission; that has been done."""

    integration_id: str

    async def operations(self) -> list[Operation]: ...

    async def invoke(self, operation: str, arguments: dict[str, Any], context: CallContext) -> ToolResult:
        """Return a result, or raise IntegrationFailure. Never retries by itself."""
        ...

    async def health(self) -> "Health": ...

    async def close(self) -> None: ...


# ---- health


class HealthState(StrEnum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    AUTH_REQUIRED = "auth_required"
    DISCONNECTED = "disconnected"
    DISABLED = "disabled"
    UNKNOWN = "unknown"  # never checked


class Health(Contract):
    state: HealthState
    detail: str = ""
    latency_ms: int | None = None
    version: str | None = None  # of the server, service or program
    protocol_version: str | None = None  # MCP
    checked_at: datetime = Field(default_factory=utcnow)
    error: IntegrationError | None = None


# ---- MCP


class McpResource(Contract):
    uri: str
    name: str = ""
    description: str = ""
    mime_type: str | None = None


class McpPrompt(Contract):
    name: str
    description: str = ""


class McpCapabilities(Contract):
    protocol_version: str
    server_name: str = ""
    server_version: str = ""
    tools: bool = False
    resources: bool = False
    prompts: bool = False


class McpClient(ToolBackend, Protocol):
    """One MCP server. Connects when first needed and again after a disconnect."""

    async def connect(self) -> McpCapabilities: ...

    async def resources(self) -> list[McpResource]: ...

    async def prompts(self) -> list[McpPrompt]: ...

    def diagnostics(self) -> dict[str, Any]:
        """Connection state, times, reconnects and last error, for people."""
        ...


# ---- connectors


class ConnectorInfo(Contract):
    id: str
    version: str
    provider: str
    auth: Literal["none", "optional", "token", "oauth"]
    description: str = ""


class ConnectorAdapter(ToolBackend, Protocol):
    """Typed operations of one product. `execute` of the specification is `invoke` here, as for every tool."""

    info: ConnectorInfo

    async def connect(self) -> Health: ...

    async def refresh_auth(self) -> SecretInfo: ...


# ---- models


class Support(StrEnum):
    YES = "supported"
    NO = "unsupported"
    UNKNOWN = "unknown"  # never treated as yes


class ModelInfo(Contract):
    id: str
    modalities: list[str] = ["text"]
    context_limit: int | None = None  # None: unknown
    max_output: int | None = None
    tool_calling: Support = Support.UNKNOWN
    structured_output: Support = Support.UNKNOWN
    streaming: Support = Support.UNKNOWN
    quality: Literal["economy", "balanced", "high"] | None = None  # the user's own judgement, for routing
    input_price: float | None = None  # per million tokens, as the user entered it
    output_price: float | None = None
    currency: str = "USD"


class ToolDefinition(Contract):
    name: str
    description: str = ""
    input_schema: dict[str, Any]


class ToolRequest(Contract):
    """A model asking for a tool. It is a wish: FORGE decides, through the gateway."""

    id: str
    name: str
    arguments: dict[str, Any]


class ChatMessage(Contract):
    role: Literal["user", "assistant", "tool"]
    content: str = ""
    tool_requests: list[ToolRequest] = []  # in an assistant message
    tool_request_id: str | None = None  # in a tool message: what it answers


class ModelRequest(Contract):
    model: str
    messages: list[ChatMessage] = Field(min_length=1)
    system: str = ""
    tools: list[ToolDefinition] = []
    json_schema: dict[str, Any] | None = None
    max_output_tokens: int = Field(4096, gt=0)
    temperature: float | None = None
    timeout_seconds: float = Field(120, gt=0)
    correlation_id: str = Field(default_factory=lambda: uuid4().hex)


FinishReason = Literal["stop", "length", "tool_use", "refused", "cancelled", "other"]


class ModelResponse(Contract):
    provider_id: str
    model: str  # as the provider reported it
    text: str = ""
    structured: Any = None  # parsed and valid against json_schema
    tool_requests: list[ToolRequest] = []
    finish_reason: FinishReason
    usage: Usage = Usage()
    provider_request_id: str | None = None
    latency_ms: int | None = None
    correlation_id: str = ""


class ModelChunk(Contract):
    """A piece of a streamed answer. The last one carries the whole response."""

    text: str = ""
    response: ModelResponse | None = None


class ModelProviderAdapter(Protocol):
    provider_id: str

    def models(self) -> list[ModelInfo]: ...

    async def complete(self, request: ModelRequest, cancelled: Callable[[], bool] = ...) -> ModelResponse: ...

    def stream(
        self, request: ModelRequest, cancelled: Callable[[], bool] = ...
    ) -> AsyncIterator[ModelChunk]: ...

    async def health(self) -> Health: ...

    async def close(self) -> None: ...


# ---- agent runtimes


class RuntimeCapabilities(Contract):
    engine: AdapterCapabilities
    workspace_read: bool = True
    workspace_write: bool = False
    command_execution: bool = False
    mcp: bool = False  # can be handed FORGE's own tool server
    session_persistence: bool = False
    workspace_mode: Literal["isolated_worktree", "shared", "remote"] = "isolated_worktree"
    location: Literal["local", "remote"] = "local"


class RuntimeSession(Contract):
    id: str
    runtime_id: str
    state: Literal["starting", "running", "finished", "failed", "cancelled"]
    pid: int | None = None
    started_at: datetime
    log_dir: str | None = None


class AgentRuntimeAdapter(Protocol):
    """Something that works in a folder: a coding CLI, or a remote agent service."""

    runtime_id: str

    async def capabilities(self) -> RuntimeCapabilities: ...

    async def health(self) -> HealthCheckResult: ...

    async def start(
        self, request: ExecutionRequest, on_event: EventCallback | None = None
    ) -> ExecutionResult: ...

    def inspect(self, session_id: str) -> RuntimeSession | None: ...

    async def cancel(self, session_id: str) -> CancelResult: ...

    async def close(self) -> None: ...


# ---- definitions (what a YAML file says)

IntegrationKind = Literal["mcp_server", "connector", "model_provider", "agent_runtime", "native"]
ID = r"^[a-z0-9][a-z0-9-]{0,63}$"


class Scope(Contract):
    """Empty lists allow nobody; "*" allows all."""

    projects: list[str] = ["*"]
    agents: list[str] = []


class Permissions(Contract):
    """What may be called. Names are exact: a tool that is not listed cannot be called, however it was found."""

    tools: list[str] = []
    approval_required: list[str] = []  # these are allowed too, but ask first
    denied: list[str] = []  # wins over both lists
    risk: dict[
        str, RiskClass
    ] = {}  # the user's classification, for MCP tools; it can only be raised by projects


class IntegrationDefinition(Contract):
    id: str = Field(pattern=ID)
    kind: IntegrationKind
    name: str = ""
    version: str = "1.0.0"
    description: str = ""
    enabled: bool = False
    trust: Literal["untrusted", "reviewed", "official"] = "untrusted"
    adapter: str = ""  # which connector, provider or runtime code; not used for MCP
    auth_ref: str | None = Field(None, pattern=SECRET_REF)
    receives_code: bool = False  # may repository content be sent to it
    scope: Scope = Scope()
    permissions: Permissions = Permissions()
    timeout_seconds: float = Field(60, gt=0, le=1800)
    max_result_bytes: int = Field(256 * 1024, gt=0, le=8 * 2**20)
    # MCP
    transport: Literal["stdio", "streamable_http"] | None = None
    command: list[str] = []
    environment: dict[str, str] = {}  # plain values or secretref://
    headers: dict[str, str] = {}  # values must be secretref://
    # MCP over HTTP, connectors and providers
    endpoint: str | None = None
    settings: dict[str, Any] = {}  # adapter-specific, never a secret
    models: list[ModelInfo] = []
    # runtimes
    capabilities: list[str] = []

    @field_validator("headers")
    @classmethod
    def _no_plain_headers(cls, headers: dict[str, str]) -> dict[str, str]:
        if any(not v.startswith("secretref://") for v in headers.values()):
            raise ValueError("header values must be secret references, such as secretref://github/token")
        return headers

    @property
    def config_hash(self) -> str:
        """Of everything except whether it is on, so that switching it off and on needs no new review."""
        return sha256(self.model_dump_json(exclude={"enabled"}))
