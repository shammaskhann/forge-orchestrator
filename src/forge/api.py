"""The shapes the Command Center receives. Live data and the demo data in console/demo.json both have to fit them.

None always means "not known" or "not reported". The page shows it as such and never as zero.
"""

from typing import Any, Literal

from .contract import Contract

At = str  # ISO 8601 with a time zone


class Tokens(Contract):
    input: int | None = None
    output: int | None = None
    cached: int | None = None
    source: str = "unavailable"  # provider, cli_report, estimated or unavailable


class WorkflowCard(Contract):
    id: str
    title: str
    request: str
    project_id: int
    project: str
    status: str
    stage: str
    template: str | None = None
    done: int = 0  # tasks finished
    total: int = 0
    current: str = ""  # what is going on, in a few words
    agents: list[str] = []
    needs_you: bool = False
    reason: str = ""
    revision: int = 0
    attempts: int = 0
    retries: int = 0
    created_at: At
    updated_at: At


class DependsOn(Contract):
    task: str
    condition: str = "succeeded"


class TaskView(Contract):
    id: int
    run_id: str
    key: str
    kind: str
    title: str
    description: str = ""
    agent: str = ""
    agent_reason: str = ""
    capabilities: list[str] = []
    status: str
    reason: str = ""
    failure: str | None = None
    depends_on: list[DependsOn] = []
    acceptance: list[str] = []
    files: list[str] = []
    risk: str = "low"
    approval: str = ""
    optional: bool = False
    priority: int = 0
    resource: str = "standard"
    revision: int = 0
    attempts: int = 0
    max_attempts: int | None = None
    timeout_minutes: int | None = None
    summary: str = ""


class SkillChoice(Contract):
    id: str
    version: str = ""
    why: str = ""
    tokens: int | None = None
    hash: str = ""


class ContextView(Contract):
    skills: list[SkillChoice] = []
    left_out: list[SkillChoice] = []
    files: list[SkillChoice] = []
    tokens: int | None = None  # an estimate
    hash: str = ""


class GateView(Contract):
    gate: str
    name: str
    passed: bool | None
    detail: str = ""
    evidence: str = ""
    task_id: int | None = None
    run_uuid: str | None = None
    at: At | None = None


class Step(Contract):
    kind: str  # read, search, edit, tool, denied or say
    text: str
    at: At | None = None  # engines do not say when each step happened, so this is usually unknown


class AttemptView(Contract):
    id: int
    uuid: str | None = None
    run_id: str
    task_id: int | None = None
    stage: str
    agent: str
    engine: str
    model: str | None = None
    status: str
    outcome: str
    error: str = ""
    next: str = ""
    attempt: int | None = None
    previous: str | None = None
    started_at: At
    ended_at: At | None = None
    exit_code: int | None = None
    pid: int | None = None
    timeout_minutes: int | None = None
    tokens: Tokens = Tokens()
    usd: float | None = None
    peak_mb: int | None = None
    files: list[str] = []
    context: ContextView | None = None
    gates: list[GateView] = []
    now: Step | None = None
    steps: list[Step] = []  # only those with a known time


class EventView(Contract):
    id: int
    at: At
    run_id: str | None = None
    type: str
    message: str = ""
    actor: str = "forge"
    task_id: int | None = None
    run_uuid: str | None = None
    data: dict[str, Any] = {}


class ApprovalView(Contract):
    id: str  # "workflow:3" or "tool:7"
    kind: str  # plan, questions, delivery, task, budget or tool
    status: str
    title: str
    target: str = ""
    risk: str = "read_only"
    agent: str = ""
    run_id: str | None = None
    task_id: int | None = None
    project: str = ""
    reason: str = ""
    preview: Any = None
    comment: str = ""
    confirm: str = ""  # text the user has to type first, for actions that cannot be undone
    created_at: At
    decided_at: At | None = None
    expires_at: At | None = None


class CallView(Contract):
    id: int
    at: At
    finished_at: At | None = None
    integration_id: str
    operation: str
    risk: str | None = None
    decision: str
    reason: str = ""
    status: str
    error_code: str | None = None
    error: str | None = None
    actor: str = "agent"
    agent_id: str = ""
    project_id: int | None = None
    run_id: str | None = None
    task_id: int | None = None
    run_uuid: str | None = None
    target: str = ""
    arguments: Any = None
    attempts: int = 0
    latency_ms: int | None = None
    provider_request_id: str | None = None
    correlation_id: str = ""
    approval_id: int | None = None
    artifact: str | None = None
    config_hash: str | None = None


class ArtifactView(Contract):
    id: int
    kind: str
    name: str
    task_id: int | None = None
    created_at: At


class RevisionView(Contract):
    revision: int
    reason: str
    author: str
    plan_hash: str
    created_at: At
    approved_at: At | None = None
    tasks: list[dict[str, Any]] = []  # as planned, to compare versions


class Message(Contract):
    """One line of the conversation about a run."""

    id: int
    at: At
    kind: str
    message: str
    ask: str | None = None  # for a request to the user: plan, questions or delivery
    decision: str | None = None
    comment: str = ""


class CheckView(Contract):
    name: str
    passed: bool
    detail: str = ""


class WorkflowDetail(Contract):
    card: WorkflowCard
    waiting_for: str | None = None
    fix_round: int = 0
    attachments: list[str] = []
    plan: dict[str, Any] | None = None
    design: dict[str, Any] | None = None
    review: dict[str, Any] | None = None
    checks: list[CheckView] = []
    tasks: list[TaskView] = []
    attempts: list[AttemptView] = []
    events: list[EventView] = []
    approvals: list[ApprovalView] = []
    calls: list[CallView] = []
    gates: list[GateView] = []
    artifacts: list[ArtifactView] = []
    revisions: list[RevisionView] = []
    conversation: list[Message] = []
    report: str | None = None
    can: list[
        str
    ] = []  # the actions FORGE would accept now: pause, resume, cancel, approve, reject, merge, accept
    server_time: At


class Attention(Contract):
    severity: Literal["ask", "bad", "warn"]
    title: str
    detail: str = ""
    link: str  # a route, such as /approvals


class Meter(Contract):
    label: str
    value: float | None
    limit: float | None = None
    unit: str = ""


class SystemPulse(Contract):
    memory_free_mb: int
    memory_total_mb: int
    memory_needed_mb: int
    cpu_percent: float | None = None
    disk_free_mb: int | None = None
    database: str = "unknown"  # ok, or what is wrong
    plan_usage: dict[str, float | None] | None = None  # share of the coding engine's plan windows


class Overview(Contract):
    server_time: At
    active: str | None = None  # the run being worked on
    featured: str | None = None  # the run to show: the active one, one that waits, or the newest
    workflows: list[WorkflowCard] = []
    counts: dict[str, int] = {}  # active, waiting, failed, delivered
    agents_working: list[AttemptView] = []
    approvals_pending: int = 0
    attention: list[Attention] = []
    tokens: Tokens = Tokens()
    tokens_unreported: int = 0  # attempts that reported nothing
    pulse: SystemPulse


class AgentView(Contract):
    id: str
    name: str
    version: str
    department: str
    purpose: str
    enabled: bool = True
    status: str = "idle"  # idle, working or off
    engines: list[str] = []  # best first
    profile: str = ""
    capabilities: list[str] = []
    writes: str | None = None
    write_paths: list[str] = []
    required_skills: list[str] = []
    skills: list[str] = []
    timeout_minutes: int | None = None
    max_attempts: int | None = None
    hash: str = ""
    yaml: str = ""
    tools: list[str] = []  # integration/operation it may call
    attempts: int = 0
    accepted: int = 0
    current: AttemptView | None = None


class SkillView(Contract):
    id: str
    version: str
    scope: str
    description: str
    capabilities: list[str] = []
    dependencies: list[str] = []
    tags: list[str] = []
    stacks: list[str] = []
    policy: bool = False
    overrides: str | None = None
    enabled: bool = True
    hash: str = ""
    used: int = 0  # prompts it was sent in
    used_by: list[str] = []
    text: str = ""


class CapabilityView(Contract):
    id: str
    description: str
    compatible: list[str] = []
    agents: list[dict[str, str]] = []  # id and why it matches
    skills: list[str] = []


class ProjectView(Contract):
    id: int
    name: str
    path: str
    exists: bool
    stack: list[str] = []
    branch: str | None = None
    head: str | None = None
    changed: int | None = None
    remotes: list[str] = []
    worktrees: int = 0
    workflows: int = 0
    health: str = "unknown"
    problem: str = ""


class WorktreeView(Contract):
    task: str
    run_id: str | None = None
    branch: str
    path: str
    state: str
    changed: int | None = None
    removable: bool = False
    why: str = ""


class RepositoryView(Contract):
    project: ProjectView
    commits: list[dict[str, str]] = []
    protected: list[str] = []
    setup: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    architecture: str = ""
    conventions: list[str] = []
    skills: list[str] = []
    worktrees: list[WorktreeView] = []


class QualityRun(Contract):
    run_id: str
    title: str
    project: str
    checks: list[CheckView] = []
    gates: list[GateView] = []
    findings: list[dict[str, Any]] = []
    coverage: float | None = None
    tests: dict[str, int | None] | None = None
    at: At


class Quality(Contract):
    runs: list[QualityRun] = []
    passed: int = 0
    failed: int = 0
    undecided: int = 0


class OperationView(Contract):
    name: str
    description: str = ""
    input_schema: dict[str, Any] = {}
    output_schema: dict[str, Any] | None = None
    risk: str | None = None
    idempotent: bool = False
    access: str = "denied"  # allowed, approval_required or denied
    why: str = ""
    reviewed: bool = False


class IntegrationView(Contract):
    id: str
    kind: str
    name: str
    description: str = ""
    adapter: str = ""
    version: str
    enabled: bool
    trust: str
    source: str
    state: str  # HealthState
    detail: str = ""
    checked_at: At | None = None
    latency_ms: int | None = None
    server_version: str | None = None
    protocol_version: str | None = None
    transport: str | None = None
    target: str = ""  # command or endpoint
    auth_ref: str | None = None
    auth_status: str | None = None
    receives_code: bool = False
    projects: list[str] = []
    agents: list[str] = []
    operations: list[OperationView] = []
    models: list[dict[str, Any]] = []
    capabilities: dict[str, str] = {}  # name -> supported, unsupported or unknown
    limits: dict[str, Any] = {}
    config_hash: str = ""
    problem: str = ""  # why the definition is not usable
    calls: int = 0
    failures: int = 0
    affects: list[str] = []  # running workflows that would lose it


class Candidate(Contract):
    id: str
    kind: str  # model_provider or agent_runtime
    model: str | None = None
    eligible: bool
    reason: str


class RouteView(Contract):
    work: str
    agents: list[str] = []
    needs: list[str] = []
    candidates: list[Candidate] = []
    chosen: str | None = None


class SeriesPoint(Contract):
    label: str
    values: dict[str, float | None]


class Analytics(Contract):
    since: At | None = None
    tokens: Tokens = Tokens()
    unreported: int = 0
    attempts: int = 0
    usd: float | None = None
    usd_reported: int = 0  # attempts behind that figure
    first_pass: float | None = None
    accepted: float | None = None
    retry_rate: float | None = None
    delivered: int = 0
    finished: int = 0
    tokens_per_delivery: float | None = None
    by_day: list[SeriesPoint] = []
    by_engine: list[dict[str, Any]] = []
    by_agent: list[dict[str, Any]] = []
    by_integration: list[dict[str, Any]] = []
    lost_seconds: dict[str, float] = {}


class SecretView(Contract):
    ref: str
    status: str
    kind: str = "token"
    scopes: list[str] = []
    expires_at: At | None = None
    used_at: At | None = None
    used_by: list[str] = []
    command: str = ""  # what the user runs to store it; the page never takes a value


class Security(Contract):
    agents: list[str] = []
    rows: list[dict[str, Any]] = []  # integration, operation, risk and access per agent
    secrets: list[SecretView] = []
    endpoints: list[dict[str, str]] = []
    blocked: list[CallView] = []
    policies: list[dict[str, str]] = []


class Setting(Contract):
    group: str
    key: str
    value: Any
    default: Any = None
    source: str = "default"  # default, global or project
    help: str = ""


class Diagnostic(Contract):
    name: str
    state: Literal["ok", "warn", "bad", "unknown"]
    detail: str = ""
    fix: str = ""


class ProcessView(Contract):
    pid: int
    name: str
    role: str
    memory_mb: int | None = None
    cpu_percent: float | None = None
    seconds: int | None = None
    children: int = 0


class System(Contract):
    pulse: SystemPulse
    diagnostics: list[Diagnostic] = []
    processes: list[ProcessView] = []
    storage: list[Meter] = []
    slots: list[Meter] = []
    settings: list[Setting] = []
    config_path: str = ""


class ApiError(Contract):
    code: str
    message: str
    details: dict[str, Any] = {}
    retryable: bool = False
    permission_required: bool = False
    approval_required: bool = False
    correlation_id: str = ""
    remediation: str = ""


RESPONSES: dict[str, Any] = {
    "overview": Overview,
    "workflows": list[WorkflowCard],
    "workflow": WorkflowDetail,
    "tasks": list[TaskView],
    "approvals": list[ApprovalView],
    "activity": list[EventView],
    "agents": list[AgentView],
    "skills": list[SkillView],
    "capabilities": list[CapabilityView],
    "runs": list[AttemptView],
    "projects": list[ProjectView],
    "repository": RepositoryView,
    "quality": Quality,
    "integrations": list[IntegrationView],
    "calls": list[CallView],
    "routing": list[RouteView],
    "analytics": Analytics,
    "security": Security,
    "system": System,
}
