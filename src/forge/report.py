"""Markdown for the plan, the design and the final report."""

import json
from datetime import datetime

from .checks import CheckResult
from .contract import ErrorCategory
from .db import DB
from .models import Design, Plan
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

_VERDICT = {True: "passed", False: "FAILED", None: "unresolved"}


def plan_markdown(p: Plan) -> str:
    out = [f"# Plan\n\n{p.summary}", f"## Requirements\n{_list(p.requirements)}"]
    out.append(f"## Acceptance criteria\n{_list(p.acceptance_criteria)}")
    if p.open_questions:
        out.append(f"## Open questions\n{_list(p.open_questions)}")
    out.append(f"## New dependencies\n{_list(p.new_dependencies)}")
    out.append("## Tasks")
    for t in p.tasks:
        after = f", after {', '.join(t.depends_on)}" if t.depends_on else ""
        out.append(f"### {t.key}: {t.title}\n{t.agent}{after}\n\n{t.description}\n\n{_list(t.acceptance)}")
    return "\n\n".join(out) + "\n"


def design_markdown(d: Design) -> str:
    return (
        f"# Design\n\n{d.overview}\n\n## Files\n{_list(d.files)}\n\n## Interfaces\n{d.interfaces}\n\n"
        f"## Decisions\n{_list(d.decisions)}\n"
    )


def final_markdown(db: DB, run, ws: Workspace, checks: list[CheckResult]) -> str:
    plan, review = Plan.model_validate_json(run["plan"]), json.loads(run["review"])
    tasks = db.all("SELECT * FROM tasks WHERE run_id = ? ORDER BY id", run["id"])
    runs = db.all("SELECT * FROM agent_runs WHERE run_id = ? ORDER BY id", run["id"])
    who = (
        "independent of the author" if review["independent"] else "NOT independent: same engine as the author"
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
        "## Tasks\n| Task | Agent | Status |\n|---|---|---|\n"
        + "\n".join(f"| {t['title']} | {t['agent']} | {t['status']} |" for t in tasks),
        "## Attempts\n| Agent | Engine | Result | Seconds | Peak MB | Est. USD |\n|---|---|---|---|---|---|\n"
        + "\n".join(_attempt(r) for r in runs),
        f"## Changes\n```\n{ws.diff(run['base_sha'], '--stat').strip()}\n```",
        "## Limits\nTests run on this PC with your user rights. Agents could not run code; only the checks above did.",
        f"## Decide\n- `forge approve {run['id']}` accepts the branch, `--merge` also merges it\n"
        f'- `forge reject {run["id"]} --reason "..."` sends it back',
    ]
    return "\n\n".join(out) + "\n"


def _attempt(r) -> str:
    seconds = "-"
    if r["ended_at"]:
        seconds = int(
            (datetime.fromisoformat(r["ended_at"]) - datetime.fromisoformat(r["started_at"])).total_seconds()
        )
    usd = json.loads(r["usage"] or "{}").get("estimated_usd")
    result = r["status"] + (f" ({PROBLEMS.get(r['error_kind'], r['error_kind'])})" if r["error_kind"] else "")
    cost = f"{usd:.2f}" if usd is not None else "-"
    return f"| {r['agent']} | {r['engine']} | {result} | {seconds} | {r['peak_mb'] or '-'} | {cost} |"
