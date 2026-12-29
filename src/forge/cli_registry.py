"""`forge agent`, `forge skill` and `forge registry`: look at the definitions and turn them on or off."""

from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from .config import ROOT, home, load_project, load_settings
from .db import DB
from .definitions import RegistryError, Skill
from .registry import Registry
from .registry_store import RegistryStore
from .workspace import git

out = Console(highlight=False)

agent_app = typer.Typer(no_args_is_help=True, help="The agents: what they may do, and which are on.")
skill_app = typer.Typer(no_args_is_help=True, help="The skills: what they say, and which are on.")
registry_app = typer.Typer(no_args_is_help=True, help="Check all definitions and see what changed.")

PROJECT = typer.Option(None, "--project", help="Also use this repository's project skills")


def _say(message: str) -> None:
    out.print(message, markup=False, soft_wrap=True)


def _fail(message: str) -> typer.Exit:
    _say(f"error: {message}")
    return typer.Exit(1)


class _Session:
    """The definitions as they are on disk now, with the index brought up to date."""

    def __init__(self, project: Path | None = None):
        self.store = RegistryStore(DB(home() / "forge.db"))
        self.repo, self.project_id = None, 0
        if project:
            if not project.is_dir():
                raise _fail(f"there is no folder at {project}; give --project a repository")
            top = git(project, "rev-parse", "--show-toplevel", check=False).strip()
            self.repo = Path(top or project).resolve()
            row = self.store.db.one("SELECT id FROM projects WHERE path = ?", str(self.repo))
            self.project_id = row["id"] if row else 0
        self.settings = load_settings()
        self.off = self.store.off(self.project_id)
        self.registry = self.load()
        self.changes = self.store.sync(self.registry, self.project_id)

    def load(self, extra: tuple = ()) -> Registry:
        return Registry.load(self.settings, project=self.repo, off=self.off | set(extra), strict=False)

    def find(self, kind: str, ref: str):
        try:
            return self.registry.agent(ref) if kind == "agent" else self.registry.skill(ref)
        except RegistryError as e:
            raise _fail(str(e)) from None

    def switch(self, kind: str, ref: str, on: bool) -> None:
        item = self.find(kind, ref)
        if not on:
            self._check_can_go(item)
        try:
            self.store.set_enabled(kind, item.id, on, self.project_id)
        except RegistryError as e:
            raise _fail(str(e)) from None
        _say(f"{item.id} is {'on' if on else 'off'}")
        if on and not item.enabled:
            _say("Its own file still says `enabled: false`; change that too.")

    def _check_can_go(self, item) -> None:
        if isinstance(item, Skill) and item.policy:
            raise _fail(f"{item.id} is a policy skill and cannot be turned off")
        before = {str(p) for p in self.registry.errors}
        new = [p for p in self.load((item.id,)).errors if str(p) not in before]
        if new:
            for problem in new:
                _say(f"error: {problem}")
            raise _fail(f"{item.id} stays on: fix what needs it first")


def _print_problems(session: _Session, problems: list) -> None:
    session.store.record_validation(problems)
    for p in problems:
        _say(f"{p.level}: {p}")
    if not problems:
        r = session.registry
        _say(f"{len(r.all_agents)} agents, {len(r.skills)} skills, no problems")
    if any(p.level == "error" for p in problems):
        raise typer.Exit(1)


def _on(registry: Registry, item) -> str:
    return "yes" if registry.is_on(item) else "no"


def _relations(registry: Registry, agent) -> dict[str, str]:
    """The agent's skills by full id, with how it uses each. An unknown one keeps its written name."""
    found = {}
    for relation, refs in (("default", agent.skills), ("required", agent.required_skills)):
        for ref in refs:
            try:
                found[registry.skill(ref).id] = relation
            except RegistryError:
                found[ref] = f"{relation}, missing"
    return found


# ---- agents


@agent_app.command("list")
def agent_list():
    """List the agents."""
    r = _Session().registry
    table = Table("Agent", "Version", "Department", "Engines", "May write", "Skills", "On")
    for a in r.all_agents.values():
        table.add_row(
            a.id, a.version, a.department, " > ".join(a.engines), a.writes or "nothing",
            ", ".join(_relations(r, a)), _on(r, a),
        )  # fmt: skip
    out.print(table)


@agent_app.command("show")
def agent_show(agent_id: str = typer.Argument(..., metavar="ID")):
    """Show one agent."""
    session = _Session()
    r, a = session.registry, session.find("agent", agent_id)
    p = a.permissions
    only = f", only {', '.join(p.write_paths)}" if p.write_paths else ""
    attempts = a.max_attempts or session.settings.retry.max_attempts
    _say(f"{a.id} {a.version}: {a.name} (on: {_on(r, a)})")
    _say(f"department: {a.department}")
    _say(f"purpose: {a.purpose}")
    _say(f"engines: {' > '.join(a.engines)} (profile {a.profile})")
    _say(f"capabilities: {', '.join(a.capabilities) or 'none'}")
    _say(f"may write: {a.writes or 'nothing'}{only}; no shell, no network")
    _say(f"new dependencies: {p.dependencies.replace('_', ' ')}")
    _say("skills:")
    for skill_id, relation in _relations(r, a).items():
        _say(f"  {skill_id} ({relation})")
    _say(f"limits: {a.timeout_minutes} minutes, {attempts} attempts per engine")
    _say(f"file: {a.definition_path}")
    _say(f"hash: {a.content_hash}")


@agent_app.command("validate")
def agent_validate():
    """Check all definitions."""
    session = _Session()
    _print_problems(session, session.registry.problems)


@agent_app.command("enable")
def agent_enable(agent_id: str = typer.Argument(..., metavar="ID")):
    """Let an agent be given work again."""
    _Session().switch("agent", agent_id, True)


@agent_app.command("disable")
def agent_disable(agent_id: str = typer.Argument(..., metavar="ID")):
    """Give an agent no more work."""
    _Session().switch("agent", agent_id, False)


# ---- skills


@skill_app.command("list")
def skill_list(words: list[str] = typer.Argument(None, help="Only skills with all these words"),
               project: Path = PROJECT):  # fmt: skip
    """List or search the skills."""
    r = _Session(project).registry
    found = r.search(" ".join(words or []))
    if not found:
        _say("No skill has all those words.")
        return
    table = Table("Skill", "Version", "Tokens", "On", "Description")
    for s in sorted(found, key=lambda s: s.id):
        table.add_row(s.id, s.version, str(s.estimated_tokens), _on(r, s), escape(s.description))
    out.print(table)


@skill_app.command("show")
def skill_show(
    skill_id: str = typer.Argument(..., metavar="ID"),
    body: bool = typer.Option(False, "--body", help="Also print the instructions"),
    project: Path = PROJECT,
):
    """Show one skill."""
    session = _Session(project)
    r, s = session.registry, session.find("skill", skill_id)
    users = [f"{a.id} ({found[s.id]})" for a in r.all_agents.values() if s.id in (found := _relations(r, a))]
    _say(f"{s.id} {s.version}: {s.name} (on: {_on(r, s)}{', policy' if s.policy else ''})")
    _say(s.description)
    for label, values in (
        ("tags", s.tags), ("capabilities", s.capabilities), ("depends on", s.dependencies),
        ("project types", s.project_types), ("file patterns", s.paths), ("used by", users),
    ):  # fmt: skip
        if values:
            _say(f"{label}: {', '.join(values)}")
    if s.overrides:
        _say(f"overrides: {s.overrides} ({s.mode})")
    _say(f"tokens (estimated): {s.estimated_tokens}")
    _say(f"file: {s.path}")
    _say(f"hash: {s.content_hash}")
    if body:
        _say("")
        _say(r.body(s))


@skill_app.command("validate")
def skill_validate(project: Path = PROJECT):
    """Check all definitions."""
    session = _Session(project)
    _print_problems(session, session.registry.problems)


@skill_app.command("enable")
def skill_enable(skill_id: str = typer.Argument(..., metavar="ID"), project: Path = PROJECT):
    """Let a skill be sent again."""
    _Session(project).switch("skill", skill_id, True)


@skill_app.command("disable")
def skill_disable(skill_id: str = typer.Argument(..., metavar="ID"), project: Path = PROJECT):
    """Never send a skill."""
    _Session(project).switch("skill", skill_id, False)


# ---- the whole registry


def _cost(registry: Registry, agent) -> int:
    """Tokens of the agent's required and default skills, with what they depend on."""
    todo, seen = list(_relations(registry, agent)), {}
    while todo:
        try:
            skill = registry.skill(todo.pop())
        except RegistryError:
            continue  # the checks report it
        if skill.id not in seen:
            seen[skill.id] = skill.estimated_tokens
            todo += [ref for ref, _ in skill.needs]
    return sum(seen.values())


def _where(skill: Skill, repo: Path | None) -> str:
    folder = Path(skill.path).parent
    base = repo if repo and skill.scope == "project" else ROOT
    return folder.relative_to(base).as_posix() if folder.is_relative_to(base) else str(folder)


@registry_app.command("doctor")
def doctor(project: Path = PROJECT):
    """Check every definition and show what skills cost."""
    session = _Session(project)
    r = session.registry
    problems = list(r.problems)
    if session.repo and (session.repo / "forge.yaml").exists():
        from .lint import check_project

        problems += check_project(session.repo, load_project(session.repo), r)

    table = Table("Agent", "Version", "On", "Skill tokens")
    for a in r.all_agents.values():
        table.add_row(a.id, a.version, _on(r, a), str(_cost(r, a)))
    out.print(table)
    table = Table("Skill", "Version", "Tokens", "Hash", "Where")
    for s in sorted(r.skills.values(), key=lambda s: s.id):
        where = escape(_where(s, session.repo))
        table.add_row(s.id, s.version, str(s.estimated_tokens), s.content_hash[:12], where)
    out.print(table)
    total = sum(s.estimated_tokens for s in r.skills.values())
    _say(f"All skills together: {total} tokens (estimated). An agent is sent only its own, as above.")

    for event, kind, id in session.changes:
        _say(f"index updated: {kind} {id} {event}")
    if not session.changes:
        _say("The index matched the files.")
    if session.repo and not session.project_id:
        _say("This repository is not registered, so its skills are not indexed. Run `forge init` in it.")
    _print_problems(session, problems)


@registry_app.command("events")
def events(
    entity: str = typer.Option(None, "--entity", help="An id, or a kind such as skill"),
    limit: int = typer.Option(50, help="How many, newest first"),
):
    """Show what changed, and when."""
    rows = _Session().store.events(limit, entity)
    if not rows:
        _say("No events.")
    for row in rows:
        kind, id = row["entity_type"], row["entity_id"]
        _say(f"{row['timestamp']}  {row['event_type']:<9} {kind} {id}  {row['details_json']}")
