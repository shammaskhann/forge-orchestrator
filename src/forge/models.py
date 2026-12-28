"""Workflow states and the structured answers agents must return."""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Status(StrEnum):
    """Whether a workflow run can proceed."""

    RUNNING = "running"
    WAITING = "waiting"  # needs a human decision
    BLOCKED = "blocked"  # stopped by a problem; `forge resume` retries
    DELIVERED = "delivered"
    CANCELLED = "cancelled"


class Stage(StrEnum):
    PLAN = "plan"
    DESIGN = "design"
    BUILD = "build"
    CHECK = "check"
    REVIEW = "review"
    REPORT = "report"
    DELIVERY = "delivery"
    REVISE = "revise"  # after the user rejected a delivery


class TaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SUPERSEDED = "superseded"  # a fix that was dropped because the checks run again


WriterAgent = Literal["backend-dev", "frontend-dev", "database-engineer", "test-engineer", "technical-writer"]


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PlanTask(Answer):
    key: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,23}$", description="short lowercase id, e.g. auth-api")
    title: str
    description: str
    agent: WriterAgent
    depends_on: list[str]
    acceptance: list[str]


class Plan(Answer):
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
        agents = {t.agent for t in self.tasks}
        if "test-engineer" not in agents:
            raise ValueError("the plan needs at least one test-engineer task")
        done: set[str] = set()
        while len(done) < len(keys):
            ready = {t.key for t in self.tasks if t.key not in done and set(t.depends_on) <= done}
            if not ready:
                raise ValueError("task dependencies contain a cycle")
            done |= ready
        return self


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
