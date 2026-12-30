"""`forge workflow` and `forge task`, and what they share with the top-level commands."""

import json
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from . import templates
from .config import home, load_settings
from .db import DB
from .engine import REFUSED, ForgeError, Orchestrator, drive
from .graph import shared_files
from .models import Stage, Status
from .plans import from_yaml, to_yaml
from .process import is_alive
from .report import duration, token_text
from .summary import summary
from .workspace import git

out = Console(highlight=False)

workflow_app = typer.Typer(no_args_is_help=True, help="One workflow: plan, approve, run and inspect it.")
task_app = typer.Typer(no_args_is_help=True, help="One task of a workflow.")


def say(message: str) -> None:
    out.print(message, markup=False, soft_wrap=True)


def open_forge() -> tuple[DB, Orchestrator]:
    db = DB(home() / "forge.db")
    return db, Orchestrator(db, load_settings(), say=say)


def repo_of(path: Path) -> Path:
    return Path(git(path, "rev-parse", "--show-toplevel").strip()).resolve()


def facts(data: dict) -> str:
    """An event's small facts, without the log path and process clock."""
    shown = (
        f"{k}={v if isinstance(v, str) else json.dumps(v)}"
        for k, v in data.items()
        if k not in ("log_dir", "started")
    )
    return " ".join(shown)[:200]


# ---- what to do next, and going on with a run


def next_steps(db: DB, run_id: str) -> None:
    """What the run asks for, what each answer does, and what to type."""
    for a in summary(db, run_id)["approvals"]:
        kind, task = a["kind"], a["task"]
        reject = f'forge reject {run_id} --reason "..."'
        if kind == "questions":
            say(f'\nNext: forge approve {run_id} --answer "..."\n  or: {reject}')
        elif kind == "plan":
            say(f"\nThe plan waits for you. Read or edit it: forge workflow plan {run_id}")
            say(f"Next: forge approve {run_id}   (the work starts)")
            say(f"  or: forge workflow approve-plan {run_id}   (start it later)")
            say(f"  or: {reject}   (it is planned again)")
        elif kind == "task":
            say(f"\nTask {task} needs your approval before it starts: {a['reason']}")
            files = ", ".join(a["files"]) or "not said"
            say(f"  It would: {a['action']}. Risk: {a['risk']}. Files: {files}")
            refused = "the rest goes on without it" if a["optional"] else "work that needs it stays blocked"
            say(f"Next: forge approve {run_id} --task {task}   (it starts)")
            say(f'  or: forge reject {run_id} --task {task} --reason "..."   (it never runs; {refused})')
        else:
            say(f"\nThe work is ready for you.\nNext: forge approve {run_id}   (--merge also merges it)")
            say(f"  or: {reject}   (it is changed again)")


def drive_on(orc: Orchestrator, run_id: str, hint: bool = True) -> None:
    """Work on a run until it stops, then say what to do."""
    try:
        status = drive(orc, run_id)
    except KeyboardInterrupt:
        say(f"\ninterrupted. Continue with: forge resume {run_id}")
        raise typer.Exit(130) from None
    if status == Status.WAITING and hint:
        next_steps(orc.db, run_id)
    elif status == Status.PAUSED:
        say(f"\nPaused. Continue with: forge resume {run_id}")
    elif status == Status.READY:
        say(f"\nNext: forge workflow start {run_id}")
    elif status == Status.BLOCKED:
        refused = orc.db.all(
            "SELECT key FROM tasks WHERE run_id = ? AND status = 'blocked' AND failure = ?", run_id, REFUSED
        )
        for t in refused:
            say(f"\nTo be asked about {t['key']} again: forge task retry {run_id}/{t['key']}")
        if not refused:
            say(f"\nAfter fixing the cause: forge resume {run_id}")
        raise typer.Exit(1)
    elif status == Status.FAILED:
        say(f"\nFORGE hit an error: {orc.row(run_id)['reason']}\nTry again with: forge resume {run_id}")
        raise typer.Exit(1)


def _after_decision(orc: Orchestrator, run_id: str, go_on: bool) -> None:
    if go_on:
        drive_on(orc, run_id)
    elif orc.active() == run_id:
        say("Noted. Another FORGE process is working on this run and carries on from here.")


def approve_run(run_id: str, answer: str, merge: bool, task: str | None) -> None:
    _, orc = open_forge()
    _after_decision(orc, run_id, orc.approve(run_id, answer, merge, task=task))


def reject_run(run_id: str, reason: str, task: str | None) -> None:
    _, orc = open_forge()
    _after_decision(orc, run_id, orc.reject(run_id, reason, task))


def resume_run(run_id: str, more_fixes: bool) -> None:
    _, orc = open_forge()
    orc.prepare_resume(run_id, more_fixes)
    drive_on(orc, run_id)


def cancel_run(run_id: str) -> None:
    _, orc = open_forge()
    say(orc.cancel(run_id))


# ---- showing a run


def _list_runs(db: DB, as_json: bool) -> None:
    runs = db.all("SELECT * FROM workflow_runs ORDER BY created_at DESC LIMIT 20")
    if as_json:
        keys = ("id", "stage", "status", "request", "created_at")
        typer.echo(json.dumps([{k: r[k] for k in keys} for r in runs], indent=2))
        return
    table = Table("Run", "Stage", "Status", "Request")
    for r in runs:
        table.add_row(r["id"], r["stage"], r["status"], r["request"][:70])
    out.print(table)


def show_status(run_id: str | None, as_json: bool = False) -> None:
    db, orc = open_forge()
    if run_id is None:
        _list_runs(db, as_json)
        return
    run = orc.row(run_id)
    data = summary(db, run_id)
    if as_json:
        typer.echo(json.dumps(data, indent=2))
        return
    say(f"{run_id}  stage {data['stage']}  status {data['status']}\n{data['request']}")
    if data["reason"]:
        say(f"\n{data['reason']}")
    if data["status"] == Status.RUNNING and not is_alive(run["owner_pid"], run["owner_started"]):
        say(f"No process is working on it. Continue with: forge resume {run_id}")
    _show_totals(data)
    table = Table("Task", "Agent", "Status", "Attempts")
    for t in data["tasks"]:
        table.add_row(f"{t['key']}: {t['title']}", t["agent"] or "FORGE", t["status"], str(t["attempts"]))
    out.print(table)
    _show_problems(data)
    for a in data["artifacts"]:
        say(f"{a['kind']}: {a['path']}")
    next_steps(db, run_id)


def _show_totals(data: dict) -> None:
    done, times, tokens = data["progress"], data["times"], data["tokens"]
    states = ", ".join(f"{state} {n}" for state, n in done["states"].items())
    if done["total"]:
        say(f"\nProgress: {done['finished']} of {done['total']} tasks finished ({states})")
    say(f"Graph version: {data['graph_version'] or 'none yet'}")
    say(
        f"Time: {duration(times['elapsed'])} in all, {duration(times['waiting'])} waiting for you, paused or stopped, "
        f"{duration(times['working'])} working"
    )
    silent = f". Attempts that reported nothing: {tokens['silent']}" if tokens["silent"] else ""
    say(f"Tokens: in {token_text(tokens['input'])}, out {token_text(tokens['output'])}{silent}")


def _show_problems(data: dict) -> None:
    for a in data["active"]:
        engine = f" on {a['engine']}" if a["engine"] else ""
        spent = f" for {duration(a['seconds'])}" if a["seconds"] is not None else ""
        lease = a["lease_seconds_left"]
        left = f" (lease {lease}s left)" if lease is not None else ""
        say(f"Running: {a['task']}, {a['agent']}{engine}{spent}{left}")
    for b in data["blockers"]:
        say(f"Blocked: {b['task']}: {b['reason']}")
    for f in data["failed_attempts"]:
        number = f" attempt {f['attempt']}" if f["attempt"] else ""
        then = f". {f['decision']}" if f["decision"] else ""
        say(f"Failed: {f['task']}{number} on {f['engine']}: {f['reason']}{then}")
    gates = data["gates"]
    if gates["passed"] or gates["failed"] or gates["undecided"]:
        say(f"Gates: {gates['passed']} passed, {gates['failed']} failed, {gates['undecided']} undecided")
    for g in gates["failures"]:
        say(f"  FAILED {g['task'] or '-'} {g['type']} {g['name']}: {(g['detail'] or '')[:200]}")


def _graph_tasks(db: DB, orc: Orchestrator, run_id: str) -> list[dict]:
    """Every task with its links. Before the plan is approved, those of the newest proposed graph."""
    rows = db.all("SELECT * FROM tasks WHERE run_id = ? ORDER BY id", run_id)
    if not rows:
        return [
            n.model_dump(mode="json")
            | {"status": "not started", "reason": "", "depends_on": [(d.task, d.condition) for d in n.depends_on]}
            for n in orc.graph(run_id).tasks
        ]  # fmt: skip
    links = db.all(
        """SELECT d.task_id, d.condition, p.key FROM task_dependencies d JOIN tasks p ON p.id = d.depends_on
           WHERE p.run_id = ? ORDER BY p.id""",
        run_id,
    )
    return [
        dict(t)
        | {"files": json.loads(t["files"]), "depends_on": [(d["key"], d["condition"]) for d in links
                                                           if d["task_id"] == t["id"]]}
        for t in rows
    ]  # fmt: skip


def _show_task(db: DB, t: dict) -> None:
    say(f"\n{t['key']}: {t['title']}")
    say(f"  state: {t['status']}" + (f" ({t['reason']})" if t["reason"] else ""))
    after = ", ".join(f"{key} ({condition})" for key, condition in t["depends_on"])
    say(f"  after: {after or 'nothing'}")
    say(f"  agent: {t['agent'] or 'FORGE'}   resource: {t['resource']}   risk: {t['risk']}")
    if t["files"]:
        say(f"  files: {', '.join(t['files'])}")
    if t["approval"]:
        say(f"  needs your approval: {t['approval']}")
    if "id" not in t:
        return
    for a in db.all("SELECT * FROM agent_runs WHERE task_id = ? ORDER BY id", t["id"]):
        say(f"  attempt {a['attempt'] or '?'}: {a['agent']} on {a['engine']}, {a['status']}")
    for a in db.all("SELECT * FROM artifacts WHERE task_id = ? ORDER BY id", t["id"]):
        say(f"  {a['kind']}: {a['path']}")


# ---- forge workflow


@workflow_app.command("templates")
def list_templates():
    """List the kinds of work FORGE knows, and what each may change."""
    for t in templates.load().values():
        say(f"{t.id}: {t.description} May change: {', '.join(t.writes)}.")
    say(f"Your own go in {home() / 'workflows'}. Without --template, FORGE chooses from your words.")


@workflow_app.command()
def create(
    project: str = typer.Option(..., help="A registered project's name, or its folder"),
    request: str = typer.Option(..., help="What you want, in plain words"),
    template: str = typer.Option(None, help="The kind of work; see `forge workflow templates`"),
):
    """Record a request as a draft. Nothing runs."""
    db, orc = open_forge()
    row = db.one("SELECT * FROM projects WHERE name = ?", project)
    if row is None and Path(project).is_dir():
        row = db.one("SELECT * FROM projects WHERE path = ?", str(repo_of(Path(project))))
    if row is None:
        raise ForgeError(f"no registered project {project!r}; run `forge init` in its folder first")
    run_id = orc.create_run(row, request, draft=True, template=template)
    say(f"Next: forge workflow plan {run_id}")


@workflow_app.command()
def plan(
    run_id: str,
    save: Path = typer.Option(None, help="Write the plan to this file, to edit it"),
    from_file: Path = typer.Option(None, "--from", help="Use an edited plan file instead"),
):
    """Have a draft planned, or show, save or replace the plan that waits."""
    _, orc = open_forge()
    run = orc.row(run_id)
    if from_file:
        try:
            orc.edit_plan(run_id, from_yaml(from_file.read_text("utf-8-sig")))
        except ValueError as e:
            raise ForgeError(f"the plan was not accepted: {e}") from e
    elif orc.pending(run_id) is None and run["stage"] == Stage.PLAN and run["status"] != Status.CANCELLED:
        if run["status"] == Status.DRAFT:
            orc.start(run_id)
        else:  # planning stopped part way
            orc.prepare_resume(run_id)
        drive_on(orc, run_id, hint=False)
    asked = orc.pending(run_id)
    if (asked and asked["kind"] == "questions") or not orc.row(run_id)["plan"]:
        say(orc.row(run_id)["reason"] or "There is no plan yet.")
        next_steps(orc.db, run_id)
        return
    text = to_yaml(orc.plan(run_id))
    if save:
        save.write_text(text, "utf-8", newline="\n")
        say(f"Saved to {save}. Edit it, then: forge workflow plan {run_id} --from {save}")
    else:
        say(text)
    if asked and asked["kind"] == "plan":
        next_steps(orc.db, run_id)


@workflow_app.command()
def validate(run_id: str):
    """Check that the planned graph can run."""
    _, orc = open_forge()
    orc.row(run_id)
    problems = orc.problems(run_id)
    for problem in problems:
        say(f"problem: {problem}")
    for one, other in shared_files(orc.graph(run_id)):
        say(f"note: {one} and {other} may change the same files, so they will not run at the same time")
    say(f"{len(problems)} problems" if problems else "The plan can run.")
    raise typer.Exit(1 if problems else 0)


@workflow_app.command("approve-plan")
def approve_plan(run_id: str):
    """Approve the plan without starting the work."""
    _, orc = open_forge()
    orc.row(run_id)
    asked = orc.pending(run_id)
    if asked is None or asked["kind"] != "plan":
        raise ForgeError(f"run {run_id} has no plan waiting for approval")
    orc.approve(run_id, start=False)
    say(f"Plan approved.\nNext: forge workflow start {run_id}")


@workflow_app.command()
def start(run_id: str):
    """Start a draft, or a plan you approved."""
    _, orc = open_forge()
    orc.start(run_id)
    drive_on(orc, run_id)


@workflow_app.command()
def status(
    run_id: str = typer.Argument(None, help="Leave out to list the runs"),
    as_json: bool = typer.Option(False, "--json", help="Print plain data"),
):
    """Show progress, problems and what waits for you."""
    show_status(run_id, as_json)


@workflow_app.command()
def inspect(run_id: str):
    """Show the whole task graph and every version of it."""
    db, orc = open_forge()
    run = orc.row(run_id)
    for t in _graph_tasks(db, orc, run_id):
        _show_task(db, t)
    say("\nVersions of the graph:")
    for r in db.all("SELECT * FROM workflow_revisions WHERE run_id = ? ORDER BY revision", run_id):
        current = " (running)" if r["revision"] == run["graph_version"] else ""
        approved = (
            f"approved by {r['approved_by']} at {r['approved_at']}" if r["approved_at"] else "not approved"
        )
        say(f"  {r['revision']}{current}: by {r['author']}, {r['reason']}; {approved}; {r['plan_hash'][:12]}")


@workflow_app.command()
def pause(run_id: str):
    """Start no more tasks. Running ones finish first."""
    _, orc = open_forge()
    say(orc.pause(run_id))


@workflow_app.command()
def resume(
    run_id: str, more_fixes: bool = typer.Option(False, "--more-fixes", help="Allow further fix rounds")
):
    """Continue a run that stopped, was paused or was interrupted."""
    resume_run(run_id, more_fixes)


@workflow_app.command()
def cancel(run_id: str):
    """Stop a run. Finished work stays on its branch."""
    cancel_run(run_id)


@workflow_app.command()
def approve(
    run_id: str,
    task: str = typer.Option(None, help="The task you are answering about"),
    answer: str = typer.Option("", help="Answers to open questions, or a note for the agents"),
    merge: bool = typer.Option(False, "--merge", help="Also merge the finished branch into the base branch"),
):
    """Say yes to what a run is waiting for, and continue it."""
    approve_run(run_id, answer, merge, task)


@workflow_app.command()
def reject(
    run_id: str,
    reason: str = typer.Option(..., help="Why, or what must change"),
    task: str = typer.Option(None, help="The task you are answering about"),
):
    """Say no: send a plan or delivery back, or keep a task from running."""
    reject_run(run_id, reason, task)


@workflow_app.command()
def events(
    run_id: str,
    kind: str = typer.Option(None, "--type", help="Only this type of event"),
    as_json: bool = typer.Option(False, "--json", help="Print plain data"),
):
    """Show the audit trail: who changed what, and when."""
    db, orc = open_forge()
    orc.row(run_id)
    rows = db.all(
        """SELECT e.*, t.key FROM events e LEFT JOIN tasks t ON t.id = e.task_id
           WHERE e.run_id = ? AND e.type IS NOT NULL AND (? IS NULL OR e.type = ?) ORDER BY e.id""",
        run_id, kind, kind,
    )  # fmt: skip
    if as_json:
        found = [
            {"at": e["at"], "type": e["type"], "task": e["key"], "actor": e["actor"], "attempt": e["run_uuid"],
             "facts": json.loads(e["payload"])}
            for e in rows
        ]  # fmt: skip
        typer.echo(json.dumps(found, indent=2))
        return
    for e in rows:
        more = {k: v for k, v in json.loads(e["payload"]).items() if k != "task"}
        say(f"{e['at'][11:19]}  {e['type']:<20} {e['key'] or '-':<10} {e['actor']:<7} {facts(more)}".rstrip())
    if not rows:
        say("This run has no audit events.")


# ---- forge task


@task_app.command()
def retry(ref: str = typer.Argument(..., help="RUN/KEY, such as 261229-1a2b/api")):
    """Try a failed task again, or be asked again about one you refused."""
    run_id, _, key = ref.partition("/")
    if not key:
        raise ForgeError(f"give the task as RUN/KEY, not {ref!r}")
    _, orc = open_forge()
    orc.retry_task(run_id, key)
    drive_on(orc, run_id)
