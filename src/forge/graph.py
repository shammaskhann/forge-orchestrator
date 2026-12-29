"""The task graph: what it is, whether it may run, and which tasks can start.

Plain functions over plain data. Nothing here reads the database, starts anything or asks a model.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache

from pydantic import Field

from .config import Strict
from .contract import sha256
from .models import TASK_FINAL, Condition, Resource, Risk, TaskStatus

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
    if not graph.tasks:
        return ["The graph has no tasks."]
    problems = []
    if len(graph.tasks) > max_tasks:
        problems.append(f"The graph has {len(graph.tasks)} tasks; the most allowed is {max_tasks}.")
    known_capabilities = None if capabilities is None else set(capabilities)
    known_agents = None if agents is None else set(agents)
    keys = {task.key for task in graph.tasks}
    seen: set[str] = set()

    for number, task in enumerate(graph.tasks, 1):
        name = f"Task '{task.key}'" if task.key.strip() else f"Task number {number}"
        if not task.key.strip():
            problems.append(f"{name} ('{task.title}') has an empty key.")
        elif task.key in seen:
            problems.append(f"{name} appears more than once; every key must be different.")
        seen.add(task.key)
        if not task.title.strip():
            problems.append(f"{name} has an empty title.")
        if task.kind not in KINDS:
            problems.append(f"{name} has the unknown kind '{task.kind}'.")

        conditions: dict[str, set[Condition]] = {}
        for dependency in task.depends_on:
            conditions.setdefault(dependency.task, set()).add(dependency.condition)
        for other, wanted in conditions.items():
            if other == task.key:
                problems.append(f"{name} depends on itself.")
            elif other not in keys:
                problems.append(f"{name} depends on unknown task '{other}'.")
            if len(wanted) > 1:
                problems.append(f"{name} lists the dependency '{other}' twice with different conditions.")

        if task.kind == "build" and not any(line.strip() for line in task.acceptance):
            problems.append(f"{name} has no acceptance criteria.")
        if known_capabilities is not None:
            for capability in task.capabilities:
                if capability not in known_capabilities:
                    problems.append(f"{name} asks for the unknown capability '{capability}'.")
        if known_agents is not None and task.agent and task.agent not in known_agents:
            problems.append(f"{name} names the unknown agent '{task.agent}'.")
        if task.writes and task.risk == Risk.HIGH and not task.approval.strip():
            problems.append(f"{name} changes files at high risk but gives no approval reason.")

    lengths, cycle = _chains(_needs(graph))
    if cycle:
        problems.append(f"Tasks depend on each other in a cycle: {' -> '.join(cycle)}.")
    else:
        deepest = max(lengths, key=lengths.__getitem__)
        if lengths[deepest] > max_depth:
            problems.append(
                f"Task '{deepest}' ends a chain of {lengths[deepest]} tasks; "
                f"the longest allowed is {max_depth}."
            )
    return problems


def shared_files(graph: TaskGraph) -> list[tuple[str, str]]:
    """Pairs that write in the same role to files that may be the same, with no order between them.

    The scheduler keeps such tasks apart while they run, so this is not a fault in the graph.
    """
    needs = _needs(graph)
    writers = {task.key: task for task in graph.tasks if task.writes and task.files}
    before: dict[str, set[str]] = {}  # everything a writer depends on, directly or not
    for key in writers:
        found: set[str] = set()
        waiting = [key]
        while waiting:
            for other in needs[waiting.pop()]:
                if other not in found:
                    found.add(other)
                    waiting.append(other)
        before[key] = found
    ordered = list(writers.values())
    return [
        (one.key, other.key)
        for index, one in enumerate(ordered)
        for other in ordered[index + 1 :]
        if one.writes == other.writes
        and other.key not in before[one.key]
        and one.key not in before[other.key]
        and overlap(one.files, other.files)
    ]


def resolve(tasks: Sequence[TaskState]) -> dict[str, Resolution]:
    """Where every task that has not started belongs now. Started and finished tasks are left out."""
    statuses = {task.key: task.status for task in tasks}
    waiting = {
        task.key: task
        for task in tasks
        if task.status in (TaskStatus.PENDING, TaskStatus.READY, TaskStatus.BLOCKED)
    }
    lost = (TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.SKIPPED)

    # The old BLOCKED marks are ignored: blocking is worked out again from what caused it.
    blocked: dict[str, str] = {}
    followers: dict[str, list[str]] = {}
    for key, task in waiting.items():
        if task.held:
            blocked[key] = "the user refused to approve it"
        for dependency in task.depends_on:
            other = dependency.task
            if other not in statuses:
                blocked.setdefault(key, f"needs {other}, which is not in the graph")
            elif dependency.condition == Condition.SUCCEEDED:
                if statuses[other] in lost:
                    blocked.setdefault(key, f"needs {other}, which is {statuses[other].value}")
                elif other in waiting:
                    followers.setdefault(other, []).append(key)
    spread = list(blocked)
    while spread:
        cause = spread.pop()
        for key in followers.get(cause, ()):
            if key not in blocked:
                blocked[key] = ""
                spread.append(key)

    result = {}
    for key, task in waiting.items():
        if key in blocked:
            # Name the first blocked dependency, so the reason does not depend on the order of the list.
            reason = blocked[key] or next(
                f"needs {d.task}, which is blocked"
                for d in task.depends_on
                if d.condition == Condition.SUCCEEDED and d.task in blocked
            )
            result[key] = Resolution(TaskStatus.BLOCKED, reason)
            continue
        unmet = [
            d.task
            for d in task.depends_on
            if not (
                statuses[d.task] == TaskStatus.SUCCEEDED
                or (d.condition == Condition.FINISHED and statuses[d.task] in TASK_FINAL)
            )
        ]
        if unmet:
            result[key] = Resolution(TaskStatus.PENDING, f"waits for {', '.join(dict.fromkeys(unmet))}")
        else:
            result[key] = Resolution(TaskStatus.READY)
    return result


def path_lengths(tasks: Sequence[TaskState]) -> dict[str, int]:
    """How many tasks the longest chain that starts with each task holds, itself included."""
    followers: dict[str, list[str]] = {task.key: [] for task in tasks}
    for task in tasks:
        for dependency in task.depends_on:
            if dependency.task in followers:
                followers[dependency.task].append(task.key)
    return _chains(followers)[0]


def overlap(one: Sequence[str], other: Sequence[str]) -> bool:
    """Whether two lists of file patterns could name the same file. An empty list could name any."""
    if not one or not other:
        return True
    return any(_patterns_meet(a, b) for a in one for b in other)


def _needs(graph: TaskGraph) -> dict[str, list[str]]:
    """What each key depends on, leaving out itself and unknown tasks."""
    needs: dict[str, list[str]] = {task.key: [] for task in graph.tasks}
    for task in graph.tasks:
        needs[task.key] += [d.task for d in task.depends_on if d.task in needs and d.task != task.key]
    return needs


def _chains(edges: Mapping[str, Sequence[str]]) -> tuple[dict[str, int], list[str]]:
    """The longest chain from each key, and one cycle if there is any (first key repeated at the end).

    A depth-first walk with its own stack. A link that closes a cycle does not count towards a length.
    """
    lengths: dict[str, int] = {}
    cycle: list[str] = []
    for start in edges:
        if start in lengths:
            continue
        path = {start: iter(edges[start])}  # the keys being visited, in order
        while path:
            key = next(reversed(path))
            for after in path[key]:
                if after in path:
                    if not cycle:
                        open_keys = list(path)
                        cycle = [*open_keys[open_keys.index(after) :], after]
                elif after not in lengths:
                    path[after] = iter(edges[after])
                    break
            else:
                path.popitem()
                lengths[key] = 1 + max((lengths.get(after, 0) for after in edges[key]), default=0)
    return lengths, cycle


def _clean(pattern: str) -> str:
    """One spelling for a pattern: lower case, forward slashes, no leading "./"."""
    pattern = re.sub(r"/{2,}", "/", pattern.strip().replace("\\", "/").casefold())
    pattern = re.sub(r"^(\./|/)+", "", pattern)
    return "*" if pattern in ("", ".") else pattern


def _forms(pattern: str) -> set[str]:
    """The globs that together cover what a cleaned pattern may name."""
    if pattern.endswith("/"):
        return {pattern + "*"}
    # A [set] is taken as any one character, which can only make two patterns meet more often.
    pattern = re.sub(r"\[[^\]/]+\]", "?", pattern)
    forms = {pattern, re.sub(r"(^|/)\*\*/", r"\1", pattern)}  # "**/" may stand for no folder at all
    last = pattern.rsplit("/", 1)[-1]
    # A name without an extension may be a folder.
    if not re.search(r"[*?]|.\.[a-z]\w*$", last):
        forms.add(pattern + "/*")
    return forms


@lru_cache(maxsize=4096)
def _patterns_meet(one: str, other: str) -> bool:
    one, other = _clean(one), _clean(other)
    # A plain path also covers what is under it, even if its name looks like a file.
    for folder, inside in ((one, other), (other, one)):
        if not re.search(r"[*?\[]", folder) and inside.startswith(folder.rstrip("/") + "/"):
            return True
    return any(_globs_meet(a, b) for a in _forms(one) for b in _forms(other))


def _globs_meet(one: str, other: str) -> bool:
    """Whether some name matches both globs, where "*" is any text and "?" any one character."""
    one, other = re.sub(r"\*+", "*", one), re.sub(r"\*+", "*", other)
    seen: set[tuple[int, int]] = set()
    waiting = [(0, 0)]  # how far into each glob a shared name has got
    while waiting:
        i, j = waiting.pop()
        if (i, j) in seen:
            continue
        seen.add((i, j))
        if i == len(one) and j == len(other):
            return True
        a, b = one[i : i + 1], other[j : j + 1]
        if a == "*":
            waiting.append((i + 1, j))  # the star ends here
            if b and b != "*":
                waiting.append((i, j + 1))  # or takes one character of the other
        if b == "*":
            waiting.append((i, j + 1))
            if a and a != "*":
                waiting.append((i + 1, j))
        if a and b and "*" not in (a, b) and (a == b or "?" in (a, b)):
            waiting.append((i + 1, j + 1))
    return False
