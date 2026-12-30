"""Markdown for the plan, the design and the final report."""

import json
import re
from datetime import datetime

from .checks import CheckResult
from .contract import ErrorCategory
from .db import DB
from .models import Design, Plan, Risk, TaskStatus
from .workspace import Workspace


def _list(items) -> str:
    return "\n".join(f"- {i}" for i in items) or "- None"


# People see these, never the category names.
PROBLEMS = {
    ErrorCategory.MISSING_BINARY: "engine program not found",
    ErrorCategory.AUTH: "not signed in",
    ErrorCategory.RATE_LIMIT: "usage limit reached",
    ErrorCategory.NETWORK: "connection failed",
    ErrorCategory.PERMISSION: "not allowed to do what it needed",
    ErrorCategory.TIMEOUT: "ran out of time",
    ErrorCategory.STALLED: "engine went silent",
    ErrorCategory.CANCELLED: "cancelled",
    ErrorCategory.INVALID_OUTPUT: "answer in the wrong format",
    ErrorCategory.SCOPE: "changed files outside its role",
    ErrorCategory.EVIDENCE: "no usable work found",
    ErrorCategory.ENGINE: "engine reported an error",
}

# Names of the gates on a single attempt.
GATES = {
    "G1": "process",
    "G2": "answer format",
    "G3": "allowed files",
    "G4": "evidence",
    "G5": "tests",
    "G6": "acceptance",
}
_VERDICT = {True: "passed", False: "FAILED", None: "unresolved"}


def duration(seconds: float | None) -> str:
    if seconds is None:
        return "no data"
    minutes, seconds = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02}m"
    return f"{minutes}m {seconds:02}s" if minutes else f"{seconds}s"


def token_text(tokens: dict) -> str:
    """A total as known, never zero for unknown."""
    if tokens["total"] is None:
        return "not reported"
    missing = tokens["unreported"]
    return f"{tokens['total']:,}" + (f" ({missing} not reported)" if missing else "")


def _cell(value) -> str:
    text = " ".join(str("-" if value is None or value == "" else value).split())
    return text.replace("|", "/")[:200]


def _table(head: list[str], rows: list[list]) -> str:
    if not rows:
        return "- None"
    lines = [head, ["---"] * len(head), *([_cell(c) for c in row] for row in rows)]
    return "\n".join(f"| {' | '.join(line)} |" for line in lines)


def next_step(decision: str | None) -> str:
    """The stored decision without its leading action word, which means nothing to a reader."""
    return re.sub(r"^(retry|repair|feedback|fallback|stop):\s*", "", decision or "")


def plan_markdown(p: Plan) -> str:
    out = [f"# Plan\n\n{p.summary}", f"## Requirements\n{_list(p.requirements)}"]
    out.append(f"## Acceptance criteria\n{_list(p.acceptance_criteria)}")
    if p.open_questions:
        out.append(f"## Open questions\n{_list(p.open_questions)}")
    out.append(f"## New dependencies\n{_list(p.new_dependencies)}")
    out.append("## Tasks")
    for t in p.tasks:
        after = f", after {', '.join(t.depends_on)}" if t.depends_on else ""
        facts = [f"{t.agent}{after}"]
        if t.files:
            facts.append(f"Files: {', '.join(t.files)}")
        if t.risk != Risk.LOW:
            facts.append(f"Risk: {t.risk}")
        if t.optional:
            facts.append("Optional: the work can be delivered without it")
        if why := t.approval or ("its risk is high" if t.risk == Risk.HIGH else ""):
            facts.append(f"Needs your approval before it starts: {why}")
        head = f"### {t.key}: {t.title}\n" + "  \n".join(facts)
        out.append(f"{head}\n\n{t.description}\n\n{_list(t.acceptance)}")
    return "\n\n".join(out) + "\n"


def design_markdown(d: Design) -> str:
    return (
        f"# Design\n\n{d.overview}\n\n## Files\n{_list(d.files)}\n\n## Interfaces\n{d.interfaces}\n\n"
        f"## Decisions\n{_list(d.decisions)}\n"
    )


def final_markdown(db: DB, run, ws: Workspace, checks: list[CheckResult]) -> str:
    from .summary import summary  # it reads this module's names

    plan, review = Plan.model_validate_json(run["plan"]), json.loads(run["review"])
    facts = summary(db, run["id"])
    tasks = db.all("SELECT * FROM tasks WHERE run_id = ? ORDER BY id", run["id"])
    runs = db.all("SELECT * FROM agent_runs WHERE run_id = ? ORDER BY id", run["id"])
    keys = {t["id"]: t["key"] for t in tasks}
    who = (
        "independent of the author" if review["independent"] else "NOT independent: same engine as the author"
    )
    tokens, times = facts["tokens"], facts["times"]
    silent = (
        f"; {tokens['silent']} of {tokens['attempts']} attempts reported nothing" if tokens["silent"] else ""
    )
    out = [
        f"# FORGE report: {run['id']}\n\n{run['request']}",
        f"Branch `{ws.branch}`, from `{run['base_sha'][:10]}`. Fix rounds used: {run['fix_round']}.",
        "## Checks, run by FORGE\n"
        + _list(f"{c.name}: {'passed' if c.passed else 'FAILED'}" for c in checks),
        f"## Review by {review['engine']} ({who})\n{review['summary']}",
        f"### Criteria judged met\n{_list(review['criteria_met'])}",
        "### Validation gates\n"
        + _list(
            f"{g['gate']}: {_VERDICT[g['passed']]}{': ' + g['detail'] if g['detail'] else ''}"
            for g in review.get("gates", [])
        ),
        "### Remaining minor findings\n"
        + _list(f"{f['file']}: {f['issue']} ({f['suggestion']})" for f in review["findings"]),
        f"## Requirements\n{_list(plan.requirements)}",
        f"### Your notes, which override the requirements\n{run['notes'].strip() or '- None'}",
        "## Tasks\n" + _task_table(db, run["id"], tasks),
        f"## Plan versions\nVersion {run['graph_version']} of the task graph ran last.\n\n"
        + _revision_table(db, run["id"]),
        "## Approvals\n" + _approval_table(db, run["id"], keys),
        "## Attempts\n"
        + _table(
            ["Task", "Try", "Agent", "Engine", "Result", "After a failure", "Seconds", "Peak MB", "Est. USD"],
            [_attempt(r, keys) for r in runs],
        ),
        f"## Cost and time\n- Tokens in: {token_text(tokens['input'])}; out: {token_text(tokens['output'])}; "
        f"cached: {token_text(tokens['cached'])}{silent}\n"
        f"- Time: {duration(times['elapsed'])} in all, {duration(times['waiting'])} waiting for you, paused or stopped, "
        f"{duration(times['working'])} working",
        f"## Changes\n```\n{ws.diff(run['base_sha'], '--stat').strip()}\n```",
        "## Limits\nTests run on this PC with your user rights. Agents could not run code; only the checks above did.",
        f"## Decide\n- `forge approve {run['id']}` accepts the branch, `--merge` also merges it\n"
        f'- `forge reject {run["id"]} --reason "..."` sends it back',
    ]
    return "\n\n".join(out) + "\n"


def _task_table(db: DB, run_id: str, tasks: list) -> str:
    gates = db.all("SELECT * FROM quality_gate_results WHERE run_id = ?", run_id)
    rows = []
    for t in tasks:
        mine = [g for g in gates if g["task_id"] == t["id"]]
        said = []
        if failed := sorted({GATES.get(g["name"], g["name"]) for g in mine if g["passed"] == 0}):
            said.append(f"FAILED: {', '.join(failed)}")
        if passed := sum(g["passed"] == 1 for g in mine):
            said.append(f"{passed} passed")
        if open_ := sum(g["passed"] is None for g in mine):
            said.append(f"{open_} undecided")
        state = t["status"]
        if t["kind"] == "report" and state in (TaskStatus.RUNNING, TaskStatus.VALIDATING):
            state = "writing this report"
        rows.append([t["key"], t["title"], t["agent"] or "FORGE", state, "; ".join(said)])
    return _table(["Key", "Task", "Agent", "Status", "Gates"], rows)


def _revision_table(db: DB, run_id: str) -> str:
    rows = db.all("SELECT * FROM workflow_revisions WHERE run_id = ? ORDER BY revision", run_id)
    return _table(
        ["Version", "By", "Why", "Approved by", "Approved at"],
        [[r["revision"], r["author"], r["reason"], r["approved_by"], r["approved_at"]] for r in rows],
    )


def _approval_table(db: DB, run_id: str, keys: dict) -> str:
    rows = db.all("SELECT * FROM approvals WHERE run_id = ? ORDER BY id", run_id)
    return _table(
        ["Asked about", "Decision", "Your comment", "When"],
        [
            [
                f"{a['kind']} {keys.get(a['task_id'], '')}",
                a["status"],
                a["comment"],
                a["decided_at"],
            ]
            for a in rows
        ],
    )


def _attempt(r, keys: dict) -> list:
    seconds = None
    if r["ended_at"]:
        seconds = int(
            (datetime.fromisoformat(r["ended_at"]) - datetime.fromisoformat(r["started_at"])).total_seconds()
        )
    usd = json.loads(r["usage"] or "{}").get("estimated_usd")
    result = r["status"] + (f" ({PROBLEMS.get(r['error_kind'], r['error_kind'])})" if r["error_kind"] else "")
    after = next_step(r["decision"]) if r["status"] != "succeeded" else ""
    return [
        keys.get(r["task_id"]) or r["stage"], r["attempt"], r["agent"], r["engine"], result, after, seconds,
        r["peak_mb"], None if usd is None else f"{usd:.2f}",
    ]  # fmt: skip
