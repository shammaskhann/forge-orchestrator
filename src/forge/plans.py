"""Turn a plan into the graph FORGE runs, and grow that graph when work has to be redone.

The planner proposes only the work itself. FORGE adds the design before it and the checks, the review and the
report after it, so no plan can leave them out. Tasks are never removed: a later revision adds new ones.
"""

import re
from collections.abc import Callable, Iterable, Mapping

import yaml

from .config import Settings
from .graph import Dependency, TaskGraph, TaskNode, validate_graph
from .models import Condition, Plan, PlanTask, Resource, Risk

# What the agent for each step must offer, and the routing profile of agents that name no capabilities.
STEPS = {
    "plan": (["requirements.analysis", "planning.delivery"], "planning"),
    "design": (["architecture.design"], "planning"),
    "triage": (["qa.failure_analysis"], "planning"),
    "revise": (["planning.delivery", "qa.failure_analysis"], "planning"),
    "review": (["review.change", "security.review"], "review"),
}
FIXERS = {  # what each kind of fix needs
    "code": (["backend.api"], "code_implementation"),
    "tests": (["qa.test_design"], "test_writing"),
    "docs": (["docs.authoring"], "documentation"),
}
WORK = ("build", "fix")  # these change files, each in a worktree of its own
TITLES = {
    "design": "Design the change",
    "check": "Run the project's checks",
    "review": "Review the change independently",
    "report": "Write the delivery report",
    "triage": "Find out why the checks failed",
    "revise": "Turn the owner's feedback into work",
}
PLAN_FILE = """# Edit the plan, then hand it back with `forge workflow plan RUN --from FILE`.
# A task can also have: files, optional, risk (low, medium, high), approval (why you want to be asked before it
# starts), priority (higher goes first), timeout_minutes and max_attempts.
"""


def step_key(kind: str, number: int) -> str:
    """Keys of FORGE's own steps start with an underscore, which a planned task's key cannot."""
    return "_design" if kind == "design" else f"_{kind}-{number}"


def _step(kind: str, number: int, after: Iterable[Dependency]) -> TaskNode:
    return TaskNode(
        key=step_key(kind, number), kind=kind, title=TITLES[kind], depends_on=list(after),
        capabilities=STEPS[kind][0] if kind in STEPS else [],
        resource=Resource.HEAVY if kind == "check" else Resource.LIGHT if kind == "report" else Resource.STANDARD,
    )  # fmt: skip


def finish_steps(after: Iterable[Dependency], number: int) -> list[TaskNode]:
    """Check, review and report: the way every change ends."""
    nodes = [_step("check", number, after)]
    for kind in ("review", "report"):
        nodes.append(_step(kind, number, [Dependency(task=nodes[-1].key)]))
    return nodes


def follow_up(kind: str, number: int, after: str | None = None) -> TaskNode:
    """A triage of failed checks, or a revision after the user refused a delivery."""
    return _step(kind, number, [Dependency(task=after, condition=Condition.FINISHED)] if after else [])


def fix_node(number: int, agent: str, text: str, writes: str | None, after: str | None) -> TaskNode:
    return TaskNode(
        key=f"fix-{number}", kind="fix", title=f"Fix {number} ({agent})", description=text, agent=agent, writes=writes,
        depends_on=[Dependency(task=after, condition=Condition.FINISHED)] if after else [],
        resource=cost(writes),
    )  # fmt: skip


def cost(writes: str | None) -> Resource:
    return Resource.LIGHT if writes in ("tests", "docs") else Resource.STANDARD


def _pattern(text: str) -> str:
    """The path at the start of an entry such as "src/app.py: the routes"."""
    found = re.match(r"[\s`*-]*?((?:\*|[\w.@+\[\]-])[^\s:`,]*)", text)
    return found[1].replace("\\", "/") if found else ""


def build_graph(plan: Plan, writes: Mapping[str, str | None]) -> TaskGraph:
    """The whole graph for a plan. `writes` says what each agent may write."""
    tasks = [
        PlanTask(**t.model_dump()) for t in plan.tasks
    ]  # the planner's tasks lack what only a user can set
    optional = {t.key for t in tasks if t.optional}

    def needs(key: str) -> Dependency:
        return Dependency(task=key, condition=Condition.FINISHED if key in optional else Condition.SUCCEEDED)

    design = _step("design", 1, [])
    nodes = [design]
    for t in tasks:
        role = writes.get(t.agent)
        nodes.append(
            TaskNode(
                key=t.key, title=t.title, description=t.description, agent=t.agent, capabilities=t.capabilities,
                depends_on=[Dependency(task=design.key), *(needs(d) for d in dict.fromkeys(t.depends_on))],
                acceptance=[a for a in t.acceptance if a.strip()] or plan.acceptance_criteria,
                files=[p for f in t.files if (p := _pattern(f))], writes=role, risk=t.risk,
                approval=t.approval or ("its risk is high" if t.risk == Risk.HIGH else ""), optional=t.optional,
                priority=t.priority, resource=cost(role), timeout_minutes=t.timeout_minutes, max_attempts=t.max_attempts,
            )
        )  # fmt: skip
    return TaskGraph(tasks=nodes + finish_steps([needs(t.key) for t in tasks], 1))


def plan_problems(settings: Settings, writes: Mapping[str, str | None]) -> Callable[[Plan], list[str]]:
    """The check of the whole graph that a plan must pass before anyone sees it."""

    def check(plan: Plan) -> list[str]:
        return validate_graph(
            build_graph(plan, writes),
            max_tasks=settings.max_graph_tasks,
            max_depth=settings.max_graph_depth + 4,  # the four steps FORGE adds
            agents=writes,
        )

    return check


def to_yaml(plan: Plan) -> str:
    data = plan.model_dump(mode="json")
    plain = PlanTask(key="k", title="t", description="", agent="a", depends_on=[], acceptance=[]).model_dump(
        mode="json"
    )
    always = ("key", "title", "description", "agent", "depends_on", "acceptance")
    data["tasks"] = [{k: v for k, v in t.items() if k in always or v != plain.get(k)} for t in data["tasks"]]
    return PLAN_FILE + yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)


def from_yaml(text: str) -> dict:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ValueError(f"the plan is not valid YAML: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(
            "the plan file must hold the settings of a plan, as `forge workflow plan` writes them"
        )
    return data
