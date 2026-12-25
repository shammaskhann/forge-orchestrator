"""The `forge` command."""

import os
import shutil
import sys
from pathlib import Path

import psutil
import typer
import yaml
from pydantic import ValidationError
from rich.console import Console
from rich.table import Table

from .config import Check, ProjectConfig, home, load_project, load_settings
from .db import DB
from .doctor import engine_status
from .engine import ForgeError, Orchestrator, drive
from .models import Status
from .projects import register
from .registry import load_agents, load_skills
from .workspace import GitError, git

if sys.stdout is None:  # started from the desktop shortcut, without a console
    sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115

app = typer.Typer(
    no_args_is_help=True, add_completion=False, help="Run AI coding agents through a controlled workflow."
)
out = Console(highlight=False)
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")


def _say(message: str) -> None:
    out.print(message, markup=False, soft_wrap=True)


def _open() -> tuple[DB, Orchestrator]:
    db = DB(home() / "forge.db")
    return db, Orchestrator(db, load_settings(), say=_say)


def _repo(path: Path) -> Path:
    return Path(git(path, "rev-parse", "--show-toplevel").strip()).resolve()


def _continue(orc: Orchestrator, run_id: str) -> None:
    try:
        status = drive(orc, run_id)
    except KeyboardInterrupt:
        _say(f"\ninterrupted. Continue with: forge resume {run_id}")
        raise typer.Exit(130) from None
    if status == Status.WAITING:
        kind = orc.pending(run_id)["kind"]
        extra = ' --answer "..."' if kind == "questions" else ""
        _say(f'\nNext: forge approve {run_id}{extra}\n  or: forge reject {run_id} --reason "..."')
    elif status == Status.BLOCKED:
        _say(f"\nAfter fixing the cause: forge resume {run_id}")
        raise typer.Exit(1)


@app.command()
def init(path: Path = typer.Argument(Path("."), help="A git repository")):
    """Register a project, or re-read its forge.yaml after you edit it."""
    repo = _repo(path)
    file = repo / "forge.yaml"
    if not file.exists():
        branch = git(repo, "branch", "--show-current").strip() or "main"
        cfg = ProjectConfig(
            name=repo.name, base_branch=branch, checks=[Check(name="tests", command=["pytest", "-q"])]
        )
        file.write_text(yaml.safe_dump(cfg.model_dump(), sort_keys=False), "utf-8")
        _say(f"Created {file}. Set its check commands, commit it, then run `forge init` again.")
        return
    cfg = load_project(repo)
    db, _ = _open()
    register(db, repo, cfg)
    _say(f"Registered {cfg.name} with checks: {', '.join(c.name for c in cfg.checks)}")


@app.command()
def run(request: str, project: Path = typer.Option(Path("."), help="The project's folder")):
    """Start a workflow from a plain-language request."""
    db, orc = _open()
    row = db.one("SELECT * FROM projects WHERE path = ?", str(_repo(project)))
    if row is None:
        raise ForgeError("this repository is not registered; run `forge init` in it first")
    _continue(orc, orc.create_run(row, request))


@app.command()
def approve(
    run_id: str,
    answer: str = typer.Option("", help="Answers to open questions, or a note for the agents"),
    merge: bool = typer.Option(False, "--merge", help="Also merge the finished branch into the base branch"),
):
    """Approve what a run is waiting for, and continue it."""
    _, orc = _open()
    if orc.approve(run_id, answer, merge):
        _continue(orc, run_id)


@app.command()
def reject(run_id: str, reason: str = typer.Option(..., help="What must change")):
    """Send a plan or a delivery back with feedback."""
    _, orc = _open()
    orc.reject(run_id, reason)
    _continue(orc, run_id)


@app.command()
def resume(
    run_id: str, more_fixes: bool = typer.Option(False, "--more-fixes", help="Allow further fix rounds")
):
    """Continue a run that stopped or was interrupted."""
    _, orc = _open()
    orc.prepare_resume(run_id, more_fixes)
    _continue(orc, run_id)


@app.command()
def cancel(run_id: str):
    """Stop a run. Finished work stays on its branch."""
    _, orc = _open()
    _say(orc.cancel(run_id))


@app.command()
def status(run_id: str = typer.Argument(None)):
    """List runs, or show one run in detail."""
    db, orc = _open()
    if run_id is None:
        table = Table("Run", "Stage", "Status", "Request")
        for r in db.all("SELECT * FROM workflow_runs ORDER BY created_at DESC LIMIT 20"):
            table.add_row(r["id"], r["stage"], r["status"], r["request"][:70])
        out.print(table)
        return
    r = orc.row(run_id)
    _say(f"{r['id']}  stage {r['stage']}  status {r['status']}\n{r['request']}")
    if r["reason"]:
        _say(f"\n{r['reason']}")
    table = Table("Task", "Agent", "Status", "Attempts")
    for t in db.all("SELECT * FROM tasks WHERE run_id = ? ORDER BY id", run_id):
        tries = db.one("SELECT COUNT(*) FROM agent_runs WHERE task_id = ?", t["id"])[0]
        table.add_row(f"{t['key']}: {t['title']}", t["agent"], t["status"], str(tries))
    out.print(table)
    for a in db.all("SELECT * FROM artifacts WHERE run_id = ?", run_id):
        _say(f"{a['kind']}: {a['path']}")


@app.command()
def logs(run_id: str):
    """Show a run's events and where each attempt's raw output is."""
    db, orc = _open()
    orc.row(run_id)
    for e in db.all("SELECT * FROM events WHERE run_id = ? ORDER BY id", run_id):
        _say(f"{e['at'][11:19]}  {e['kind']:<9} {e['message']}")
    for r in db.all("SELECT * FROM agent_runs WHERE run_id = ? ORDER BY id", run_id):
        _say(f"{r['agent']} on {r['engine']}: {r['status']}  {r['log_dir']}")


@app.command()
def agents():
    """List the agents."""
    table = Table("Agent", "Department", "Engines", "May write", "Skills")
    for a in load_agents().values():
        table.add_row(a.id, a.department, " > ".join(a.engines), a.writes or "nothing", ", ".join(a.skills))
    out.print(table)


@app.command()
def skills():
    """List the skills."""
    for s in load_skills().values():
        _say(f"{s.name}: {s.description}")


@app.command()
def doctor():
    """Check that this PC is ready."""
    settings, ok = load_settings(), True
    table = Table("Check", "Result", "Detail")

    def add(name: str, good: bool, detail: str, required: bool = True) -> None:
        nonlocal ok
        ok = ok and (good or not required)
        table.add_row(name, "ok" if good else ("PROBLEM" if required else "note"), detail)

    add("git", bool(shutil.which("git")), shutil.which("git") or "not found")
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
        _say(f"Created {create_shortcut()}")
        return
    server = None if (url := running_url()) else Server()
    _say(f"FORGE is at {url or server.url}")
    if window:
        open_window(url or server.url)
    if server:
        serve(server)


@app.command(hidden=True)
def work(run_id: str):
    """Advance a run; started by the app."""
    _, orc = _open()
    drive(orc, run_id)


def main() -> None:
    try:
        app()
    except (ForgeError, GitError, ValidationError, FileNotFoundError) as e:
        _say(f"error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
