"""Workflow states and the structured answers agents must return."""

from enum import StrEnum
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, create_model, model_validator


class Status(StrEnum):
    """Whether a workflow run can proceed. `waiting` is the specification's WAITING_APPROVAL, `delivered` its COMPLETED."""

    DRAFT = "draft"  # created, nothing has started
    READY = "ready"  # the plan is approved, the work has not started
    RUNNING = "running"
    WAITING = "waiting"  # needs a human decision
    PAUSED = "paused"  # by the user
    BLOCKED = "blocked"  # stopped by a problem; `forge resume` retries
    DELIVERED = "delivered"
    FAILED = "failed"  # FORGE itself hit an error; only an explicit recovery leaves this
    CANCELLED = "cancelled"


class Stage(StrEnum):
    """What a run is busy with, for people to read. The task graph decides what happens next."""

    PLAN = "plan"
    DESIGN = "design"
    BUILD = "build"
    CHECK = "check"
    REVIEW = "review"
    REPORT = "report"
    DELIVERY = "delivery"
    REVISE = "revise"  # after the user rejected a delivery


class TaskStatus(StrEnum):
    PENDING = "pending"  # waits for other tasks
    READY = "ready"  # everything it needs is there
    WAITING_APPROVAL = "waiting_approval"
    QUEUED = "queued"  # dispatched; waits for a slot, memory or an engine
    RUNNING = "running"  # holds a lease and has an active attempt
    VALIDATING = "validating"  # the attempt ended; FORGE judges it
    RETRY_WAIT = "retry_wait"
    BLOCKED = "blocked"  # cannot start: something it needs failed, or its approval was refused
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"  # a later revision of the graph replaced it


class AttemptStatus(StrEnum):
    """agent_runs.status: one attempt at a task."""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


def _moves(**table: str) -> dict[str, frozenset[str]]:
    return {state: frozenset(after.split()) for state, after in table.items()}


# Every legal change of state. Anything else is refused by state.py.
WORKFLOW_MOVES = _moves(
    draft="running cancelled",
    ready="running cancelled",
    running="waiting paused blocked failed cancelled",
    waiting="running ready blocked delivered cancelled",
    paused="running cancelled",
    blocked="running cancelled",
    delivered="", failed="", cancelled="",
)  # fmt: skip
TASK_MOVES = _moves(
    pending="ready blocked skipped cancelled",
    ready="pending waiting_approval queued blocked skipped cancelled",
    waiting_approval="ready blocked skipped cancelled",
    queued="running pending failed cancelled",
    running="validating pending failed cancelled",
    validating="succeeded retry_wait pending failed cancelled",
    retry_wait="queued pending failed cancelled",
    blocked="pending skipped cancelled",
    succeeded="", failed="", cancelled="", skipped="",
)  # fmt: skip
ATTEMPT_MOVES = _moves(running="succeeded failed interrupted", succeeded="", failed="", interrupted="")
APPROVAL_MOVES = _moves(pending="approved rejected cancelled", approved="", rejected="", cancelled="")
# Leaving a final state takes an explicit recovery, which is recorded as such.
WORKFLOW_RECOVERY = _moves(failed="running cancelled")
TASK_RECOVERY = _moves(failed="pending skipped")

TASK_FINAL = frozenset({TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.SKIPPED})
TASK_LIVE = frozenset({TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.VALIDATING, TaskStatus.RETRY_WAIT})
TASK_LEASED = frozenset({TaskStatus.RUNNING, TaskStatus.VALIDATING})


class Condition(StrEnum):
    """What a task needs from one it depends on."""

    SUCCEEDED = "succeeded"
    FINISHED = "finished"  # any final state: it has ended, well or not


class Risk(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"  # FORGE asks the user before the task starts


class Resource(StrEnum):
    """What a task costs this PC. The name says which limit in the settings counts it."""

    LIGHT = "light"  # an agent that writes tests or docs
    STANDARD = "standard"  # any other agent
    HEAVY = "heavy"  # builds and test runs


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AskedTask(Answer):
    """What the planner says about a task."""

    key: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,23}$", description="short lowercase id, e.g. auth-api")
    title: str
    description: str
    agent: str
    capabilities: list[str] = Field([], description="What the task needs, from the list of its agent")
    depends_on: list[str]
    acceptance: list[str]
    files: list[str] = Field(
        [], description="Files or patterns it will change, e.g. src/api/**. Lets separate tasks run together"
    )
    risk: Risk = Field(
        Risk.LOW,
        description="high only if it deletes or converts existing data, or loosens access; the owner must then approve it",
    )
    optional: bool = Field(False, description="True only if the work can be delivered without it")


class PlanTask(AskedTask):
    """A task with what the user can add when editing the plan."""

    approval: str = ""  # why the user must approve it before it starts; empty means no need
    priority: int = Field(0, ge=-100, le=100)
    timeout_minutes: int | None = Field(None, gt=0)
    max_attempts: int | None = Field(None, ge=1)


class Plan(Answer):
    testers: ClassVar[frozenset[str]] = frozenset()  # agents that write tests; one must get a task

    summary: str
    requirements: list[str] = Field(min_length=1)
    acceptance_criteria: list[str] = Field(min_length=1)
    open_questions: list[str] = Field(description="Only questions that block the work; otherwise empty")
    new_dependencies: list[str] = Field(
        description="Third-party packages that must be added; otherwise empty"
    )
    tasks: list[PlanTask] = Field(min_length=1, max_length=12)

    @model_validator(mode="after")
    def _graph(self):
        keys = [t.key for t in self.tasks]
        if len(set(keys)) != len(keys):
            raise ValueError("task keys must be unique")
        for t in self.tasks:
            if unknown := set(t.depends_on) - set(keys):
                raise ValueError(f"task {t.key} depends on unknown tasks {sorted(unknown)}")
        if self.testers and not self.testers & {t.agent for t in self.tasks}:
            raise ValueError(f"the plan needs at least one {' or '.join(sorted(self.testers))} task")
        done: set[str] = set()
        while len(done) < len(keys):
            ready = {t.key for t in self.tasks if t.key not in done and set(t.depends_on) <= done}
            if not ready:
                raise ValueError("task dependencies contain a cycle")
            done |= ready
        return self


def plan_model(writers: dict[str, str], capabilities: list[str]) -> type[Plan]:
    """The plan a model must return when these agents (id -> what it writes) can be given tasks."""
    task = create_model(
        "PlanTask",
        __base__=AskedTask,
        agent=(Literal[tuple(sorted(writers))], ...),
        capabilities=(
            list[Literal[tuple(capabilities)]] if capabilities else list[str],
            AskedTask.model_fields["capabilities"],
        ),
    )
    model = create_model("Plan", __base__=Plan, tasks=(list[task], Field(min_length=1, max_length=12)))
    model.testers = frozenset(a for a, writes in writers.items() if writes == "tests")
    return model


class Design(Answer):
    overview: str
    files: list[str] = Field(description="Files to create or change, each with its purpose")
    interfaces: str = Field(
        description="Exact public contract: endpoints, signatures, payloads, status codes"
    )
    decisions: list[str]


class Finding(Answer):
    severity: Literal["blocker", "major", "minor"]
    area: Literal["code", "tests", "docs"]
    file: str
    issue: str
    suggestion: str


class Review(Answer):
    summary: str
    criteria_met: list[str]
    criteria_not_met: list[str]
    findings: list[Finding]


class Triage(Answer):
    cause: str
    environment_problem: bool = Field(
        description="True if the fix is outside the code and tests, e.g. a missing program or a wrong check command"
    )
    code_instructions: str = Field(description="What to change in the code, or empty")
    test_instructions: str = Field(description="What to change in the tests, or empty")


class Revision(Answer):
    code_instructions: str = Field(description="What to change in the code, or empty")
    test_instructions: str = Field(description="What to change or add in the tests, or empty")
    docs_instructions: str = Field(description="What to change in the documentation, or empty")
