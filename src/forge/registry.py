"""Load agent definitions (agents/*.yaml) and skills (skills/*/SKILL.md)."""

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field

from .config import ROOT, Settings, Strict, load_settings


class Agent(Strict):
    id: str
    name: str
    department: str
    profile: str
    engines: list[str] = Field(min_length=1)  # filled from the routing profile
    writes: Literal["code", "tests", "docs"] | None = None
    skills: list[str] = []
    timeout_minutes: int = 20
    instructions: str


class Skill(Strict):
    name: str = Field(pattern=r"^[a-z0-9-]{1,64}$")
    description: str = Field(min_length=1, max_length=1024)
    body: str = Field(min_length=1)


def load_skills() -> dict[str, Skill]:
    skills = {}
    for path in sorted((ROOT / "skills").glob("*/SKILL.md")):
        match = re.match(r"---\n(.*?)\n---\n(.*)", path.read_text("utf-8"), re.S)
        if not match:
            raise ValueError(f"{path}: missing front matter")
        skill = Skill(**yaml.safe_load(match[1]), body=match[2].strip())
        if skill.name != path.parent.name:
            raise ValueError(f"{path}: name must match its folder")
        skills[skill.name] = skill
    return skills


def load_agent(path: Path, profiles: dict) -> Agent:
    """An agent file names a profile; the engines come from settings, so users can reorder them."""
    raw = yaml.safe_load(path.read_text("utf-8"))
    if "engines" in raw:
        raise ValueError(f"{path}: use `profile:`; engine order belongs in routing.profiles")
    if (profile := profiles.get(raw.get("profile"))) is None:
        raise ValueError(f"{path}: unknown routing profile {raw.get('profile')!r}")
    return Agent.model_validate(raw | {"engines": profile.engines})


def load_agents(settings: Settings | None = None) -> dict[str, Agent]:
    profiles = (settings or load_settings()).routing.profiles
    skills, agents = load_skills(), {}
    for path in sorted((ROOT / "agents").glob("*.yaml")):
        agent = load_agent(path, profiles)
        if agent.id != path.stem:
            raise ValueError(f"{path}: id must match the file name")
        if missing := set(agent.skills) - set(skills):
            raise ValueError(f"{path}: unknown skills {sorted(missing)}")
        agents[agent.id] = agent
    return agents
