"""Load agents, skills and capabilities from files, and refuse definitions that do not fit together.

Files in git are the only definitions. Nothing here runs a skill's scripts or calls a model. Loading again is
cheap because parsed files are cached by their content, so every piece of work can start from what is on disk.
"""

import re
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import ValidationError

from .config import ROOT, ProjectConfig, Settings, load_settings
from .context import estimate_tokens
from .contract import sha256
from .definitions import Agent, Capability, Problem, RegistryError, Skill, satisfies

PROJECT_SKILLS = ".forge/skills"  # inside the user's repository; agents cannot write there
MAX_SKILL_CHARS = 16_000


# ---- reading files


class _Loader(yaml.SafeLoader):
    """YAML that refuses a repeated key, where the last one would silently win."""

    def construct_mapping(self, node, deep=False):
        keys = [k.value for k, _ in node.value if isinstance(k, yaml.ScalarNode)]
        if repeated := {k for k in keys if keys.count(k) > 1}:
            raise yaml.constructor.ConstructorError(None, None, f"repeated key {sorted(repeated)}")
        return super().construct_mapping(node, deep)


@lru_cache(maxsize=512)
def _parse(text: str) -> dict:
    raw = yaml.load(text, _Loader)  # noqa: S506  (a SafeLoader)
    if not isinstance(raw, dict):
        raise ValueError("expected a list of `key: value` settings")
    return raw


def _read(path: Path) -> str:
    return path.read_text("utf-8-sig")


def _front(text: str) -> tuple[dict, str]:
    match = re.match(r"---\n(.*?)\n---\n(.*)", text, re.S)
    if not match:
        raise ValueError("missing front matter between two --- lines")
    return _parse(match[1]), match[2].strip()


def _why(error: Exception) -> str:
    if isinstance(error, ValidationError):
        found = (f"{'.'.join(map(str, e['loc'])) or 'definition'}: {e['msg']}" for e in error.errors())
        return "; ".join(found)
    if isinstance(error, yaml.YAMLError):
        return "not valid YAML: " + " ".join(str(error).split())
    return str(error)


def _agent(path: Path, profiles: dict) -> Agent:
    """An agent file names a profile; the engines come from settings, so users can reorder them."""
    text = _read(path)
    raw = _parse(text)
    if "engines" in raw:
        raise ValueError("use `profile:`; engine order belongs in routing.profiles")
    if set(raw) & {"definition_path", "content_hash"}:
        raise ValueError("definition_path and content_hash are worked out by FORGE; remove them")
    if (profile := profiles.get(raw.get("profile"))) is None:
        raise ValueError(f"unknown routing profile {raw.get('profile')!r}; use one of {sorted(profiles)}")
    found = {"engines": profile.engines, "definition_path": str(path), "content_hash": sha256(text)}
    agent = Agent.model_validate(raw | found)
    if agent.id != path.stem:
        raise ValueError(f"id {agent.id!r} must match the file name")
    return agent


def _skill(path: Path, scope: str) -> Skill:
    text = _read(path)
    raw, body = _front(text)
    if set(raw) & {"path", "content_hash", "estimated_tokens"}:
        raise ValueError("path, content_hash and estimated_tokens are worked out by FORGE; remove them")
    folder = path.parent.name
    if "id" not in raw and raw.get("name") != folder:  # the format before skills had ids
        raise ValueError(f"add `id: {scope}.{folder}`, or make name match the folder")
    if raw.setdefault("id", f"{scope}.{folder}") != f"{scope}.{folder}":
        raise ValueError(f"id {raw['id']!r} must be {scope}.{folder}, from its folders")
    if not body:
        raise ValueError("the skill has no instructions")
    if len(body) > MAX_SKILL_CHARS:
        raise ValueError(f"longer than {MAX_SKILL_CHARS} characters; move detail to references/")
    found = {"path": str(path), "content_hash": sha256(text), "estimated_tokens": estimate_tokens(body)}
    return Skill.model_validate(raw | found)


def _skill_files(root: Path) -> Iterable[tuple[Path, str]]:
    """skills/<scope>/<name>/SKILL.md, and the older skills/<name>/SKILL.md, which counts as global."""
    for path in sorted(root.glob("*/SKILL.md")):
        yield path, "global"
    for path in sorted(root.glob("*/*/SKILL.md")):
        if not (path.parent.parent / "SKILL.md").exists():
            yield path, path.parent.parent.name


# ---- the registry


class Registry:
    def __init__(self, agents, skills, capabilities, problems, off=frozenset(), project: Path | None = None):
        self.all_agents: dict[str, Agent] = agents
        self.skills: dict[str, Skill] = skills  # disabled ones included
        self.capabilities: dict[str, Capability] = capabilities
        self.problems: list[Problem] = problems
        self.off: frozenset[str] = frozenset(off)  # ids the user turned off with `forge agent disable`
        self.project = project

    @classmethod
    def load(
        cls,
        settings: Settings | None = None,
        *,
        root: Path | None = None,
        project: Path | None = None,
        off: Iterable[str] = (),
        strict: bool = True,
    ) -> "Registry":
        """Read everything. With `strict`, any error raises RegistryError listing all of them."""
        root = root or ROOT
        profiles = (settings or load_settings()).routing.profiles
        problems: list[Problem] = []
        agents, skills, capabilities = {}, {}, {}

        def keep(into: dict, where: Path, make) -> None:
            try:
                found = make()
            except (ValidationError, ValueError, OSError, yaml.YAMLError) as e:
                problems.append(Problem(str(where), _why(e)))
                return
            for item in found if isinstance(found, list) else [found]:
                if item.id in into:
                    problems.append(Problem(str(where), f"the id {item.id} is already used"))
                into.setdefault(item.id, item)

        listed = root / "config" / "capabilities.yaml"
        keep(capabilities, listed, lambda: [Capability(**c) for c in _parse(_read(listed))["capabilities"]])
        for path in sorted((root / "agents").glob("*.yaml")):
            keep(agents, path, lambda path=path: _agent(path, profiles))
        for path, scope in _skill_files(root / "skills"):
            if scope == "project":
                problems.append(Problem(str(path), "`project` skills belong in the project's .forge/skills"))
                continue
            keep(skills, path, lambda path=path, scope=scope: _skill(path, scope))
        if project:
            for path in sorted((project / PROJECT_SKILLS).glob("*/SKILL.md")):
                keep(skills, path, lambda path=path: _skill(path, "project"))
        registry = cls(agents, skills, capabilities, problems, frozenset(off), project)
        from .lint import check_registry  # it needs the finished registry

        problems += check_registry(registry)
        if strict:
            registry.require_valid()
        return registry

    @property
    def errors(self) -> list[Problem]:
        return [p for p in self.problems if p.level == "error"]

    def require_valid(self) -> None:
        if self.errors:
            raise RegistryError(self.errors)

    # ---- looking things up

    @property
    def agents(self) -> dict[str, Agent]:
        """Agents that may be given work."""
        return {i: a for i, a in self.all_agents.items() if a.enabled and i not in self.off}

    def is_on(self, item: Agent | Skill) -> bool:
        return item.enabled and item.id not in self.off

    def agent(self, agent_id: str) -> Agent:
        if agent_id not in self.all_agents:
            raise RegistryError(f"no agent called {agent_id}; there are {', '.join(self.all_agents)}")
        return self.all_agents[agent_id]

    def skill(self, ref: str) -> Skill:
        """A skill by id, or by its short name when only one skill has it."""
        ref = ref.partition("@")[0].strip()
        if ref in self.skills:
            return self.skills[ref]
        found = [s for s in self.skills.values() if s.short == ref]
        # A project skill never takes over a short name; it has to say what it overrides.
        shared = [s for s in found if s.scope != "project"]
        found = shared or found
        if len(found) == 1:
            return found[0]
        if found:
            raise RegistryError(f"{ref!r} could be any of {', '.join(s.id for s in found)}; use the full id")
        raise RegistryError(f"no skill called {ref}")

    def body(self, skill: Skill) -> str:
        """The instructions, read when needed. The file must still be the one that was indexed."""
        text = _read(Path(skill.path))
        if sha256(text) != skill.content_hash:
            raise RegistryError(f"{skill.path} changed while the work was being prepared; try again")
        return _front(text)[1]

    def reference(self, skill: Skill, name: str) -> str:
        """A file from the skill's references/ folder. Declared paths were checked when loading."""
        return _read(Path(skill.path).parent / name).strip()

    def meets(self, offered: Iterable[str], need: str) -> str | None:
        """How a set of capabilities meets one need: `exact`, the compatible capability's id, or None."""
        offered = list(offered)
        if need in offered:
            return "exact"
        listed = self.capabilities[need].compatible if need in self.capabilities else []
        return next((c for c in offered if c in listed), None)

    def search(self, words: str) -> list[Skill]:
        """Skills whose metadata has every word."""
        wanted = words.lower().split()

        def text(s: Skill) -> str:
            return " ".join([s.id, s.name, s.description, *s.tags, *s.capabilities, *s.project_types]).lower()

        return [s for s in self.skills.values() if all(w in text(s) for w in wanted)]

    @property
    def hash(self) -> str:
        """Changes whenever any definition, or what is turned off, changes."""
        items = [*self.all_agents.values(), *self.skills.values()]
        parts = [f"{i.id}@{i.version}:{i.content_hash}" for i in items]
        parts += [c.model_dump_json() for c in self.capabilities.values()]
        return sha256("\n".join(sorted(parts) + sorted(self.off)))


def load_agents(settings: Settings | None = None) -> dict[str, Agent]:
    """The agents that ship with FORGE, by id."""
    return Registry.load(settings).agents


__all__ = [
    "PROJECT_SKILLS",
    "Agent",
    "ProjectConfig",
    "Registry",
    "RegistryError",
    "Skill",
    "load_agents",
    "satisfies",
]
