"""The `forge` command."""

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

import psutil
import typer
import yaml
from pydantic import ValidationError
from rich.table import Table

from . import templates, view
from .adapters import all_adapters
from .cli_integration import (
    connector_app,
    integration_app,
    mcp_app,
    provider_app,
    repo_app,
    runtime_app,
    secret_app,
    show_failure,
    tool_app,
)
from .cli_registry import agent_app, registry_app, skill_app
from .cli_workflow import (
    approve_run,
    cancel_run,
    drive_on,
    facts,
    open_forge,
    out,
    reject_run,
    repo_of,
    resume_run,
    say,
    show_status,
    task_app,
    workflow_app,
)
from .compose import explain
from .config import Check, ProjectConfig, home, load_project, load_settings
from .db import DB
from .doctor import engine_status
from .engine import ForgeError, drive
from .integrations.contract import IntegrationFailure
from .lint import check_project
from .process import program
from .projects import check, project_stack, register
from .registry import Registry, RegistryError, load_agents
from .report import GATES, duration, next_step, token_text
from .router import Router
from .state import IllegalTransition
from .telemetry import RunRepository
from .workspace import GitError, git

if sys.stdout is None:  # started from the desktop shortcut, without a console
    sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115

app = typer.Typer(
    no_args_is_help=True, add_completion=False, help="Run AI coding agents through a controlled workflow."
)
project_app = typer.Typer(no_args_is_help=True, help="Look after registered projects.")
context_app = typer.Typer(no_args_is_help=True, help="See what an agent would be sent.")
app.add_typer(agent_app, name="agent")
app.add_typer(skill_app, name="skill")
app.add_typer(registry_app, name="registry")
app.add_typer(project_app, name="project")
app.add_typer(context_app, name="context")
app.add_typer(workflow_app, name="workflow")
app.add_typer(task_app, name="task")
app.add_typer(integration_app, name="integration")
app.add_typer(mcp_app, name="mcp")
app.add_typer(connector_app, name="connector")
app.add_typer(provider_app, name="provider")
app.add_typer(runtime_app, name="runtime")
app.add_typer(repo_app, name="repo")
app.add_typer(tool_app, name="tool")
app.add_typer(secret_app, name="secret")
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")


@app.command()
def init(path: Path = typer.Argument(Path("."), help="A git repository")):
    """Register a project, or re-read its forge.yaml after you edit it."""
    repo = repo_of(path)
    file = repo / "forge.yaml"
    if not file.exists():
        branch = git(repo, "branch", "--show-current").strip() or "main"
        cfg = ProjectConfig(
            name=repo.name, base_branch=branch, checks=[Check(name="tests", command=["pytest", "-q"])]
        )
        file.write_text(yaml.safe_dump(cfg.model_dump(), sort_keys=False), "utf-8")
        say(f"Created {file}. Set its check commands, commit it, then run `forge init` again.")
        return
    cfg = load_project(repo)
    db, _ = open_forge()
    for problem in check(repo, cfg):
        say(f"{problem.level}: {problem}")
    register(db, repo, cfg)
    say(f"Registered {cfg.name} with checks: {', '.join(c.name for c in cfg.checks)}")


@app.command()
def run(
    request: str,
    project: Path = typer.Option(Path("."), help="The project's folder"),
    template: str = typer.Option(None, help="The kind of work; see `forge workflow templates`"),
):
    """Start a workflow from a plain-language request."""
    db, orc = open_forge()
    row = db.one("SELECT * FROM projects WHERE path = ?", str(repo_of(project)))
    if row is None:
        raise ForgeError("this repository is not registered; run `forge init` in it first")
    drive_on(orc, orc.create_run(row, request, template=template))


@app.command()
def approve(
    run_id: str,
    answer: str = typer.Option("", help="Answers to open questions, or a note for the agents"),
    merge: bool = typer.Option(False, "--merge", help="Also merge the finished branch into the base branch"),
    task: str = typer.Option(None, help="The task you are answering about"),
):
    """Approve what a run is waiting for, and continue it."""
    approve_run(run_id, answer, merge, task)


@app.command()
def reject(
    run_id: str,
    reason: str = typer.Option(..., help="What must change"),
    task: str = typer.Option(None, help="The task you are answering about"),
):
    """Send a plan or a delivery back with feedback, or keep a task from running."""
    reject_run(run_id, reason, task)


@app.command()
def resume(
    run_id: str, more_fixes: bool = typer.Option(False, "--more-fixes", help="Allow further fix rounds")
):
    """Continue a run that stopped or was interrupted."""
    resume_run(run_id, more_fixes)


@app.command()
def cancel(run_id: str):
    """Stop a run. Finished work stays on its branch."""
    cancel_run(run_id)


@app.command()
def status(run_id: str = typer.Argument(None)):
    """List runs, or show one run in detail."""
    show_status(run_id)


@app.command()
def logs(run_id: str):
    """Show a run's messages and where each attempt's raw output is."""
    db, orc = open_forge()
    orc.row(run_id)
    for e in db.all("SELECT * FROM events WHERE run_id = ? AND type IS NULL ORDER BY id", run_id):
        say(f"{e['at'][11:19]}  {e['kind']:<9} {e['message']}")
    for r in db.all("SELECT * FROM agent_runs WHERE run_id = ? ORDER BY id", run_id):
        say(f"{r['agent']} on {r['engine']}: {r['status']}  {r['log_dir']}")


@app.command()
def agents():
    """List the agents."""
    table = Table("Agent", "Department", "Engines", "May write", "Skills")
    for a in load_agents().values():
        used = ", ".join([*a.required_skills, *a.skills])
        table.add_row(a.id, a.department, " > ".join(a.engines), a.writes or "nothing", used)
    out.print(table)


@app.command()
def skills():
    """List the skills."""
    for s in Registry.load(load_settings()).skills.values():
        say(f"{s.id}: {s.description}")


@project_app.command("validate")
def project_validate(name: str = typer.Argument(".", help="A registered project's name, or a folder")):
    """Check a project's forge.yaml and its own skills."""
    db = DB(home() / "forge.db")
    row = db.one("SELECT * FROM projects WHERE name = ?", name)
    repo = Path(row["path"]) if row else repo_of(Path(name))
    cfg = load_project(repo)
    found = Registry.load(load_settings(), project=repo, strict=False)
    problems = [*found.problems, *check_project(repo, cfg, found)]
    for p in problems:
        say(f"{p.level}: {p}")
    errors = sum(p.level == "error" for p in problems)
    say(f"{cfg.name}: {errors} errors, {len(problems) - errors} warnings")
    say(f"stack: {', '.join(project_stack(cfg, repo)) or 'not recognised'}")
    raise typer.Exit(1 if errors else 0)


def _task(db: DB, ref: str):
    """A task by its number, or as RUN/KEY."""
    run_id, _, key = ref.partition("/")
    if key:
        found = db.one("SELECT * FROM tasks WHERE run_id = ? AND key = ?", run_id, key)
    else:
        found = db.one("SELECT * FROM tasks WHERE id = ?", ref)
    if found is None:
        raise ForgeError(
            f"no task {ref!r}. Use RUN/KEY as shown by `forge status RUN`, such as 261229-1a2b/api"
        )
    return found


def _preview(ref: str, agent: str | None):
    db, orc = open_forge()
    return orc.preview(_task(db, ref), agent)


@context_app.command("preview")
def context_preview(
    task: str = typer.Option(..., help="RUN/KEY, such as 261229-1a2b/api"),
    agent: str = typer.Option(None, help="Another agent than the one that has the task"),
    prompt: bool = typer.Option(False, "--prompt", help="Also print the whole prompt"),
):
    """Show exactly what an agent would be sent for a task, and why. No model is called."""
    composed = _preview(task, agent)
    say(explain(composed))
    if prompt:
        say(f"\n{composed.prompt}")


@skill_app.command("explain-selection")
def explain_selection(
    task: str = typer.Option(..., help="RUN/KEY, such as 261229-1a2b/api"),
    agent: str = typer.Option(None, help="Another agent than the one that has the task"),
):
    """Say why each skill is sent or left out for a task."""
    for e in _preview(task, agent).entries:
        if e.item_type == "skill":
            say(f"{'sent    ' if e.included else 'left out'}  {e.item_id} {e.version}: {e.reason}")


_CAPABILITIES = {
    "file_editing": "edits files",
    "shell": "runs commands",
    "structured_output": "structured answers",
    "streaming": "streaming",
    "tool_approval_controls": "tool limits",
    "usage_reporting": "reports usage",
    "cancellation": "can be cancelled",
    "session_continuation": "continues sessions",
}


async def _probe(adapters: dict) -> list:
    """Capabilities and health of every engine. A disabled engine is not started."""

    async def one(adapter):
        health = await adapter.health_check() if adapter.config.enabled else None
        return adapter, await adapter.capabilities(), health

    return await asyncio.gather(*(one(a) for a in adapters.values()))


def _yes(value: bool | None, unknown: str) -> str:
    return unknown if value is None else "yes" if value else "no"


def _describe(adapter, caps, health) -> None:
    say(f"{adapter.name} (model {adapter.model or 'default'})")
    if health is None:
        say("  disabled in your settings")
    else:
        signed = _yes(health.authenticated, "not checked or not needed")
        say(f"  installed: {_yes(health.installed, '')}   signed in: {signed}")
        say(f"  version: {health.version or 'unknown'}")
        if health.error:
            say(f"  problem: {health.error.message}")
    can = [word for field, word in _CAPABILITIES.items() if getattr(caps, field)]
    say(f"  can: {', '.join(can)}")
    say(f"  sign-in: {', '.join(caps.authentication_modes)}")
    for note in caps.notes:
        say(f"  note: {note}")


@app.command()
def engines():
    """Show each engine, what it can do, and which work goes to it."""
    settings = load_settings()
    adapters = all_adapters(settings)
    for found in asyncio.run(_probe(adapters)):
        _describe(*found)
    db = DB(home() / "forge.db")
    router = Router(db, adapters, settings.quota_cooldown_minutes)
    say("\nRouting, in the order engines are tried:")
    for agent in load_agents(settings).values():
        choices = [
            f"{c.engine} ({c.reason})" if c.eligible else f"{c.engine} skipped: {c.reason}"
            for c in router.explain(agent)
        ]
        say(f"  {agent.id} [{agent.profile}]: {'; '.join(choices)}")


def _percent(value: float | None) -> str:
    return "no data" if value is None else f"{value:.0%}"


@app.command()
def metrics(run_id: str = typer.Argument(None, help="One run; all runs if left out")):
    """Show attempts, success, tokens and time for each engine."""
    db, orc = open_forge()
    if run_id:
        orc.row(run_id)
    data = view.metrics(db, run_id)
    if not data["overall"]["attempts"]:
        say("No agent has run yet.")
        return
    columns = [data["overall"], *data["engines"].values()]
    table = Table("", "overall", *data["engines"])

    def row(label: str, cell) -> None:
        table.add_row(label, *(cell(c) for c in columns))

    row("attempts", lambda c: str(c["attempts"]))
    row("succeeded", lambda c: str(c["succeeded"]))
    row("accepted first try", lambda c: _percent(c["first_attempt_acceptance"]))
    row("work retried", lambda c: _percent(c["retry_ratio"]))
    for name, label in (("input", "tokens in"), ("output", "tokens out"), ("cached", "tokens cached")):
        row(label, lambda c, key=f"{name}_tokens": token_text(c["tokens"][key]))
    estimate = "estimated_context_tokens"
    row("context (estimated)", lambda c: "no data" if c[estimate] is None else f"{c[estimate]:,}")
    row("time", lambda c: duration(c["wall_seconds"]))
    for problem in data["overall"]["lost"]:
        row(f"lost: {problem}", lambda c, p=problem: duration(c["lost"][p]) if p in c["lost"] else "-")
    out.print(table)


_VERDICTS = {True: "passed", False: "FAILED", None: "not decided"}


@app.command()
def events(run_id: str):
    """Show what happened in every attempt of a run, and what FORGE decided."""
    db, orc = open_forge()
    orc.row(run_id)
    runs = RunRepository(db)
    for r in db.all("SELECT * FROM agent_runs WHERE run_id = ? ORDER BY id", run_id):
        short = (r["uuid"] or "")[:8] or f"#{r['id']}"
        say(f"\n{short}  {r['agent']} on {r['engine']}: {view.outcome(r['status'], r['error_kind'])}")
        found = runs.events(r["uuid"]) if r["uuid"] else []
        for e in found:
            say(f"  {e.timestamp:%H:%M:%S}  {e.type:<26} {facts(e.data)}".rstrip())
        if not found:
            say("  no events were recorded for this attempt")
        for gate in json.loads(r["gates"] or "[]"):
            detail = f": {gate['detail'][:200]}" if gate["passed"] is False and gate["detail"] else ""
            name = GATES.get(gate["gate"], gate["gate"])
            say(f"  gate {name}: {_VERDICTS[gate['passed']]}{detail}")
        if r["decision"]:
            say(f"  next: {next_step(r['decision'])}")


@app.command()
def bench(
    only: list[str] = typer.Option(None, help="Case ids, repeated or separated by commas"),
    engine: str = typer.Option(None, help="Run every case on this engine"),
    yes: bool = typer.Option(False, "--yes", help="Do not ask for confirmation"),
    selection: bool = typer.Option(
        False, "--selection", help="Only measure skill selection; no engine is used"
    ),
    workflows: bool = typer.Option(
        False, "--workflows", help="Only measure the orchestration, on a scripted engine"
    ),
):
    """Measure the engines on FORGE's benchmark tasks. Uses your own quota."""
    if selection:
        from .bench_select import main_report

        say(main_report(load_settings()))
        return
    if workflows:
        from . import bench_workflow

        say(bench_workflow.markdown(bench_workflow.run(load_settings(), say=say)))
        return
    from .bench import run_bench

    say("Warning: this calls the real engines and uses your own plan quota.")
    if not yes:
        typer.confirm("Run the benchmark?", abort=True)
    ids = [i.strip() for value in only or [] for i in value.split(",") if i.strip()]
    run_bench(load_settings(), only=ids or None, engine=engine, say=say)


@app.command("clean-logs")
def clean_logs(
    days: int = typer.Option(30, min=0, help="Keep logs newer than this many days"),
    max_mb: int = typer.Option(500, min=0, help="Delete the oldest too while logs exceed this size"),
):
    """Delete old attempt logs of delivered and cancelled runs. Reports and patches stay."""
    db = DB(home() / "forge.db")
    removed = RunRepository(db).prune_logs(home() / "runs", days, max_mb)
    if not removed:
        say("No log files needed removing.")
        return
    runs = sorted({p.parent.parent.name for p in removed})
    say(f"Removed {len(removed)} log files from {len(runs)} runs: {', '.join(runs)}")


@app.command()
def doctor():
    """Check that this PC is ready."""
    settings, ok = load_settings(), True
    table = Table("Check", "Result", "Detail")

    def add(name: str, good: bool, detail: str, required: bool = True) -> None:
        nonlocal ok
        ok = ok and (good or not required)
        table.add_row(name, "ok" if good else ("PROBLEM" if required else "note"), detail)

    add("git", bool(program("git")), program("git") or "not found")
    vm = psutil.virtual_memory()
    free, total = vm.available // 2**20, vm.total // 2**20
    detail = f"{free} MB free of {total} MB; an agent starts at {settings.min_free_mb} MB"
    add("memory", free >= settings.min_free_mb, detail, required=False)
    home().mkdir(parents=True, exist_ok=True)
    disk = shutil.disk_usage(home()).free // 2**30
    add("disk", disk >= 5, f"{disk} GB free at {home()}")
    usable = set()
    for e in engine_status(settings):
        if e["ready"]:
            usable.add(e["name"])
        add(e["name"], e["ready"], f"{e['detail']}; model {e['model']}", required=False)
    for agent in load_agents().values():
        if not usable & set(agent.engines):
            add(agent.id, False, "none of its engines is usable")
    out.print(table)
    raise typer.Exit(0 if ok else 1)


@app.command()
def ui(
    window: bool = typer.Option(True, help="Open a window; --no-window only prints the address"),
    shortcut: bool = typer.Option(False, "--shortcut", help="Put a FORGE shortcut on the desktop and exit"),
):
    """Open the FORGE app."""
    from .server import Server, running_url, serve
    from .window import create_shortcut, open_window

    if shortcut:
        say(f"Created {create_shortcut()}")
        return
    server = None if (url := running_url()) else Server()
    say(f"FORGE is at {url or server.url}")
    if window:
        open_window(url or server.url)
    if server:
        serve(server)


@app.command(hidden=True)
def work(run_id: str):
    """Advance a run; started by the app."""
    _, orc = open_forge()
    drive(orc, run_id)


def main() -> None:
    try:
        app()
    except (
        ForgeError,
        IllegalTransition,
        GitError,
        RegistryError,
        ValidationError,
        FileNotFoundError,
        templates.TemplateError,
    ) as e:
        say(f"error: {e}")
        sys.exit(1)
    except IntegrationFailure as e:
        show_failure(e)
        sys.exit(1)


if __name__ == "__main__":
    main()
