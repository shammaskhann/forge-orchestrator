"""Workflow templates: what a kind of engineering work needs from the plan, and who may change what.

A template adds guidance for the planner and can only take away: kinds of agents, and tools. The graph stays the
one every run has, so no template can skip the design, the checks, the review or the user's approvals.
"""

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, ValidationError

from .config import ROOT, Strict, home
from .contract import sha256
from .db import DB

Role = Literal["code", "tests", "docs"]
DEFAULT = "feature"


class Template(Strict):
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,39}$")
    name: str
    description: str
    words: list[str] = []  # in a request, they suggest this template
    writes: list[Role] = Field(["code", "tests", "docs"], min_length=1)
    guidance: str = Field("", max_length=3000)
    tools: list[str] | None = None  # "integration/operation" patterns; None: no limit beyond the permissions

    @property
    def open(self) -> bool:
        """Whether it takes nothing away. Only such a template may be chosen without the user."""
        return len(set(self.writes)) == 3 and self.tools is None

    @property
    def stamp(self) -> str:
        """What a run remembers, so that its record says which version was used."""
        return f"{self.id}@{sha256(self.model_dump_json())[:12]}"


class TemplateError(ValueError):
    pass


def load() -> dict[str, Template]:
    """FORGE's templates, and the user's own in ~/.forge/workflows, which win."""
    found: dict[str, Template] = {}
    for folder in (ROOT / "config" / "workflows", home() / "workflows"):
        for path in sorted(folder.glob("*.yaml")):
            found[path.stem] = _read(path)
    return found


def _read(path: Path) -> Template:
    try:
        template = Template.model_validate(yaml.safe_load(path.read_text("utf-8")))
    except (ValidationError, yaml.YAMLError, UnicodeDecodeError) as e:
        raise TemplateError(f"{path}: {e}") from e
    if template.id != path.stem:
        raise TemplateError(f"{path}: id {template.id} must match the file name")
    return template


def get(name: str) -> Template:
    found = load()
    if name not in found:
        raise TemplateError(f"there is no workflow template {name!r}; choose one of {', '.join(found)}")
    return found[name]


def of(run) -> Template | None:
    """The template of a run, as it is on disk now. A run from before templates has none."""
    name = run["template"].partition("@")[0]
    return load().get(name) if name else None


def by_words(text: str, templates: dict[str, Template]) -> tuple[str | None, str]:
    """The open template that the request's own words point to, and why. None if they do not decide it."""
    said = re.findall(r"[a-z]+", text.lower())
    score = {t.id: len(set(t.words) & set(said)) for t in templates.values() if t.open}
    best = max(score.values(), default=0)
    leaders = [id for id, n in score.items() if n == best]
    if best == 0 or len(leaders) > 1:
        return None, "the words of the request do not say"
    words = sorted(set(templates[leaders[0]].words) & set(said))
    return leaders[0], f"the request says {', '.join(words)}"


async def choose(text: str, hub, db: DB, run_id: str) -> tuple[Template, str]:
    """The template for a request that names none.

    Words decide it if they can. Otherwise a small model is asked, if the user has switched one on, and it sees
    only the request. Without an answer it is the plain feature workflow.
    """
    templates = load()
    found, why = by_words(text, templates)
    if found is None:
        found, why = await _ask_model(text, templates, hub, db, run_id) or (None, why)
    if found is None:
        found, why = (
            (DEFAULT if DEFAULT in templates else next(iter(templates))),
            f"{why}, so it is the usual one",
        )
    return templates[found], why


async def _ask_model(text: str, templates: dict[str, Template], hub, db: DB, run_id: str):
    from .integrations.contract import ChatMessage, IntegrationFailure, ModelRequest, Support
    from .integrations.routing import Needs, RoutingPolicy, record, route
    from .integrations.usage import record_model_call

    project = db.one("SELECT project_id FROM workflow_runs WHERE id = ?", run_id)["project_id"]
    name = db.one("SELECT name FROM projects WHERE id = ?", project)["name"]
    offers = {
        offer.key: (definition, model, offer)
        for definition, model, offer in hub.models(project)
        if offer.available and {"*", name} & set(definition.scope.projects)
    }
    if not offers:
        return None
    decided = route(
        Needs(carries_code=False, quality="economy"), [o for _, _, o in offers.values()],
        RoutingPolicy(allow_unknown_context_models=True),
    )  # fmt: skip
    record(db, run_id, None, decided)
    if decided.chosen is None:
        return None
    definition, model, _ = offers[decided.chosen]
    choices = {t.id: t.description for t in templates.values() if t.open}
    schema = {
        "type": "object", "properties": {"template": {"type": "string", "enum": list(choices)}},
        "required": ["template"], "additionalProperties": False,
    }  # fmt: skip
    request = ModelRequest(
        model=model.id, max_output_tokens=300, timeout_seconds=30,
        system="Sort a software request into one kind of work. Answer with the id of the kind only.\n"
        + "\n".join(f"{id}: {what}" for id, what in choices.items()),
        messages=[ChatMessage(role="user", content=hub.secrets.redact(text)[:4000])],
        json_schema=schema if model.structured_output == Support.YES else None,
    )  # fmt: skip
    about = {"run_id": run_id, "purpose": "choose a workflow template"}
    try:
        response = await hub.provider(definition.id).complete(request)
    except IntegrationFailure as e:
        record_model_call(db, e.error, provider_id=definition.id, model=model.id, **about)
        return None
    record_model_call(db, response, info=model, **about)
    said = response.structured["template"] if isinstance(response.structured, dict) else response.text
    found = next((id for id in choices if re.search(rf"\b{re.escape(id)}\b", str(said).lower())), None)
    return (found, f"{decided.chosen} sorted the request") if found else None
