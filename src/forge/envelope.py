"""The task envelope every agent is given, the handoff it leaves, and the repair of a bad answer."""

import re
from dataclasses import dataclass, field

from .checks import CheckResult
from .context import fence, redact, render_context
from .contract import ContextPack, Handoff, HandoffTests

MAX_ITEMS = 8
MAX_FILES = 30
MAX_CHARS = 200
MAX_PREVIOUS = 40_000  # a whole plan or design fits, so it can be corrected instead of redone


@dataclass
class Envelope:
    title: str
    objective: str
    scope: list[str]
    non_goals: list[str]
    acceptance: list[str]
    constraints: list[str]
    allowed_paths: list[str]
    commands: list[str]  # what the workflow will run; agents have no shell
    output: str
    notes: str = ""  # from the product owner; they override the rest
    handoffs: list[Handoff] = field(default_factory=list)
    context: ContextPack | None = None
    extra: str = ""


def _list(items) -> str:
    return "\n".join(f"- {i}" for i in items)


def _handoff(h: Handoff) -> str:
    lines = [f"## {h.objective_completed}"]
    for label, values in [
        ("Changed", h.files_changed),
        ("Decisions", h.design_decisions),
        ("Ran", h.commands_run),
        ("Passed", h.tests.passed),
        ("Failed", h.tests.failed),
        ("Not run", h.tests.not_run),
        ("Open questions", h.open_questions),
        ("Risks", h.risks),
    ]:
        if values:
            lines.append(f"{label}: {'; '.join(values)}")
    if h.next_action:
        lines.append(f"Next: {h.next_action}")
    return "\n".join(lines)


def render(envelope: Envelope) -> str:
    """Concise sections in a fixed order, so prompts share a prefix that providers can cache."""
    e = envelope
    constraints = _list(e.constraints)
    if e.commands:
        constraints += "\nThe workflow runs these afterwards; you cannot:\n" + _list(e.commands)
    context = render_context(e.context, decisions=not e.handoffs) if e.context else ""
    sections = [
        ("TASK", e.title),
        ("OBJECTIVE", e.objective),
        ("OWNER NOTES (these override everything below)", e.notes),
        ("SCOPE", _list(e.scope)),
        ("NON-GOALS", _list(e.non_goals)),
        ("ACCEPTANCE", "\n".join(f"{n}. {a}" for n, a in enumerate(e.acceptance, 1))),
        ("CONSTRAINTS", constraints.strip()),
        ("ALLOWED PATHS", _list(e.allowed_paths)),
        ("HANDOFFS", "\n\n".join(map(_handoff, e.handoffs))),
        ("CONTEXT", "\n\n".join(filter(None, [context, e.extra.strip()]))),
        ("OUTPUT", e.output),
    ]
    return "\n\n".join(f"# {title}\n{body.strip()}" for title, body in sections if body.strip()) + "\n"


# ---- handoffs


def _short(text: str, limit: int = MAX_CHARS) -> str:
    text = " ".join(redact(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _bounded(items, limit: int = MAX_ITEMS) -> list[str]:
    items = list(dict.fromkeys(_short(i) for i in items if i.strip()))
    return items if len(items) <= limit else [*items[:limit], f"(+{len(items) - limit} more)"]


_RISKS = r"known gaps?|gaps?|risks?|limitations?|caveats?"
_QUESTIONS = r"open questions?"


def _marked(summary: str, labels: str) -> list[str]:
    """Lines under a plain "Known gaps:" style label or heading. Nothing is inferred from prose."""
    label = re.compile(rf"^[ \t]*(?:#+[ \t]*|[-*][ \t]+)?\**(?:{labels})\**[ \t]*(?::\**[ \t]*(.*)|$)", re.I)
    found, inside = [], False
    for line in summary.splitlines():
        if m := label.match(line):
            inside = True
            found.append((m[1] or "").strip())
        elif inside and (bullet := re.match(r"^[ \t]*(?:[-*]|\d+\.)[ \t]+(.*)", line)):
            found.append(bullet[1])
        elif line.strip():
            inside = False
    return [f for f in found if f.strip(" .*").lower() not in ("", "none", "n/a", "no", "none known")]


def handoff_from(
    *,
    objective: str,
    changed_files: list[str],
    summary: str,
    checks: list[CheckResult],
    decisions: list[str] = (),
) -> Handoff:
    """Facts for the next agent. Test results come only from the checks FORGE ran, never the summary."""
    ran = [c for c in checks if not c.missing]
    failed = [c.name for c in ran if not c.passed]
    tests = HandoffTests(
        passed=_bounded(c.name for c in ran if c.passed),
        failed=_bounded(failed),
        not_run=_bounded(c.name for c in checks if c.missing) if checks else ["all checks"],
    )
    return Handoff(
        objective_completed=_short(objective, 300),
        files_changed=_bounded(sorted(changed_files), MAX_FILES),
        design_decisions=_bounded(decisions),
        commands_run=_bounded(c.name for c in ran),
        tests=tests,
        open_questions=_bounded(_marked(summary, _QUESTIONS)),
        risks=_bounded(_marked(summary, _RISKS)),
        next_action=_short(f"Fix the failing checks: {', '.join(failed)}") if failed else "",
    )


# ---- repair


def repair_prompt(original: str, problem: str, previous_output: str | None) -> str:
    """Ask for a corrected answer. Only with no answer at all is the original task sent again."""
    problem = redact(problem.strip())[:2000]
    previous = redact((previous_output or "").strip())
    if not previous:
        return f"{original.rstrip()}\n\n# PREVIOUS ATTEMPT FAILED\n{problem}\n"
    if len(previous) > MAX_PREVIOUS:
        half = MAX_PREVIOUS // 2
        previous = f"{previous[:half]}\n... [middle cut] ...\n{previous[-half:]}"
    _, found, schema = original.rpartition("\n# OUTPUT\n")
    reminder = schema.strip()[:4000] if found else "Use exactly the required output format."
    return f"""# TASK
Correct the format of your previous answer. The work is done: do not redo it or explore the repository.

# PROBLEM
{problem}

# PREVIOUS ANSWER
{fence(previous)}

# OUTPUT
{reminder}
"""
