"""The task graph: what it is, whether it may run, and which tasks can start.

Plain functions over plain data. Nothing here reads the database, starts anything or asks a model.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from pydantic import Field

from .config import Strict
from .contract import sha256
from .models import Condition, Resource, Risk, TaskStatus

# Work FORGE adds to every graph. The planner proposes `build` tasks only.
KINDS = ("design", "build", "fix", "triage", "revise", "check", "review", "report")


class Dependency(Strict):
    task: str
    condition: Condition = Condition.SUCCEEDED


class TaskNode(Strict):
    key: str
    kind: str = "build"
    title: str
    description: str = ""
    agent: str = ""  # empty: chosen by capability when it starts, or FORGE does the work itself
    capabilities: list[str] = []
    depends_on: list[Dependency] = []
    acceptance: list[str] = []
    files: list[str] = []  # patterns it is expected to change; empty means not known
    writes: str | None = None  # code, tests or docs; None changes nothing
    risk: Risk = Risk.LOW
    approval: str = ""  # why the user must approve it before it starts
    optional: bool = False
    priority: int = 0
    resource: Resource = Resource.STANDARD
    timeout_minutes: int | None = Field(None, gt=0)
    max_attempts: int | None = Field(None, ge=1)


class TaskGraph(Strict):
    tasks: list[TaskNode]

    @property
    def plan_hash(self) -> str:
        return sha256(self.model_dump_json())


@dataclass(frozen=True)
class TaskState:
    """A task as the resolver sees it."""

    key: str
    status: TaskStatus
    depends_on: Sequence[Dependency] = ()
    held: bool = False  # its approval was refused, so only the user can free it


@dataclass(frozen=True)
class Resolution:
    """The state a task that has not started should be in: pending, ready or blocked."""

    status: TaskStatus
    reason: str = ""


def validate_graph(
    graph: TaskGraph,
    *,
    max_tasks: int,
    max_depth: int,
    capabilities: Iterable[str] | None = None,
    agents: Iterable[str] | None = None,
) -> list[str]:
    """Everything wrong with the graph, in plain words. An empty list means it may run.

    `capabilities` and `agents` are the known ids; None leaves that check out.
    """
    raise NotImplementedError


def resolve(tasks: Sequence[TaskState]) -> dict[str, Resolution]:
    """Where every task that has not started belongs now. Started and finished tasks are left out."""
    raise NotImplementedError


def path_lengths(tasks: Sequence[TaskState]) -> dict[str, int]:
    """How many tasks the longest chain that starts with each task holds, itself included."""
    raise NotImplementedError


def overlap(one: Sequence[str], other: Sequence[str]) -> bool:
    """Whether two lists of file patterns could name the same file. An empty list could name any."""
    raise NotImplementedError
