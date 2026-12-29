"""What an agent, a skill and a capability are, and what choosing between them produces.

These are plain data. `registry.py` loads them from files, `select.py` chooses, `compose.py` writes the prompt.
"""

import re
from dataclasses import dataclass
from functools import cached_property
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from .config import Strict
from .contract import sha256

SHORT = r"[a-z0-9]+(?:-[a-z0-9]+)*"
Version = Annotated[str, StringConstraints(pattern=r"^\d+\.\d+\.\d+$")]
ShortName = Annotated[str, StringConstraints(pattern=rf"^{SHORT}$", max_length=64)]
CapabilityId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9]+(\.[a-z0-9_]+)+$", max_length=64)]
SkillId = Annotated[str, StringConstraints(pattern=rf"^{SHORT}\.{SHORT}$", max_length=130)]
Writes = Literal["code", "tests", "docs"]


class RegistryError(ValueError):
    """Definitions that must not be used. The message lists every problem and how to fix it."""

    def __init__(self, problems: "list[Problem] | str"):
        self.problems = [Problem("registry", problems)] if isinstance(problems, str) else problems
        super().__init__(problems if isinstance(problems, str) else "\n".join(map(str, problems)))


@dataclass(frozen=True)
class Problem:
    where: str  # a file, or the id of what is wrong
    message: str  # what is wrong and what to do about it
    level: Literal["error", "warning"] = "error"

    def __str__(self) -> str:
        return f"{self.where}: {self.message}"


# ---- versions


def _numbers(version: str) -> tuple[int, int, int]:
    major, minor, patch = version.split(".")
    return int(major), int(minor), int(patch)


_CONSTRAINT = re.compile(r"(\^|>=|<=|==|<|>)?\s*(\d+\.\d+(?:\.\d+)?|\d+)")


def satisfies(version: str, constraint: str) -> bool:
    """`^1.2` means 1.2.0 or later within major version 1. Parts joined by commas must all hold."""
    have = _numbers(version)
    for part in filter(None, (p.strip() for p in constraint.split(","))):
        if not (m := _CONSTRAINT.fullmatch(part)):
            raise ValueError(f"cannot read the version constraint {part!r}; use ^1.2, >=1.0.0 or 1.2.3")
        want = tuple(int(n) for n in (m[2].split(".") + ["0", "0"])[:3])
        holds = {
            "^": have >= want and have[0] == want[0] and (want[0] > 0 or have[1] == want[1]),
            ">=": have >= want, "<=": have <= want, "<": have < want, ">": have > want,
        }.get(m[1], have == want)  # fmt: skip
        if not holds:
            return False
    return True


# ---- definitions


class Capability(Strict):
    id: CapabilityId
    description: str = Field(min_length=1)
    compatible: list[CapabilityId] = []  # having one of these also meets a need for this one


class Permissions(Strict):
    """What an agent may do beyond reading the project. It can only narrow what FORGE allows anyway."""

    write_paths: list[str] = []  # if set, only these files, on top of the limits of `writes`
    dependencies: Literal["with_approval", "never"] = "with_approval"
    # Accepted so that the answer is explicit. FORGE has no way to grant either, so true is an error.
    shell: bool = False
    network: bool = False


class Agent(Strict):
    id: ShortName
    name: str
    version: Version = "1.0.0"
    department: ShortName
    purpose: str = ""  # one line, shown to the planner
    enabled: bool = True
    profile: str
    engines: list[str] = Field(min_length=1)  # filled from the routing profile
    writes: Writes | None = None
    permissions: Permissions = Permissions()
    capabilities: list[CapabilityId] = []  # the most typical first: earlier ones win a tie
    project_types: list[str] = []  # empty means any
    required_skills: list[str] = []  # always sent; the work stops if they cannot be
    skills: list[str] = []  # sent when they fit the work
    timeout_minutes: int = Field(20, gt=0)
    max_attempts: int | None = Field(None, ge=1)  # per engine; can only lower the setting
    max_parallel_runs: int | None = Field(None, ge=1)  # of this agent; can only lower the settings
    instructions: str = Field(min_length=1)
    definition_path: str = ""
    content_hash: str = ""


class SkillFile(Strict):
    """A file in a skill's references/ folder, sent only when the work mentions one of `when`."""

    path: str
    when: list[str] = Field(min_length=1)


class Skill(Strict):
    """A skill's metadata. The body stays on disk until the skill is selected."""

    id: SkillId
    name: str = Field(min_length=1, max_length=64)
    version: Version = "1.0.0"
    description: str = Field(min_length=1, max_length=1024)
    enabled: bool = True
    tags: list[str] = []
    capabilities: list[CapabilityId] = []
    dependencies: list[str] = []  # "global.secure-coding" or "global.secure-coding@^1.2"
    project_types: list[str] = []  # stack names; empty means any
    paths: list[str] = []  # file patterns that show the skill applies, such as "*.py"
    policy: bool = False  # a project can add to it, but not replace, contradict or drop it
    rules: dict[str, str] = {}  # named decisions, so that two skills that disagree can be caught
    overrides: SkillId | None = None
    mode: Literal["refine", "replace"] = "refine"
    conflicts_with: list[SkillId] = []
    references: list[SkillFile] = []
    path: str = ""  # of SKILL.md
    content_hash: str = ""
    estimated_tokens: int = 0

    @property
    def scope(self) -> str:
        """`global`, a department, or `project`."""
        return self.id.split(".")[0]

    @property
    def short(self) -> str:
        return self.id.split(".")[1]

    @property
    def needs(self) -> list[tuple[str, str]]:
        """(skill, version constraint) of each dependency."""
        return [(d.partition("@")[0].strip(), d.partition("@")[2].strip()) for d in self.dependencies]


# ---- choices


class Work(Strict):
    """What a choice may depend on. Nothing here comes from a model's opinion about skills."""

    kind: str  # plan, design, build, fix, triage, review, revise
    capabilities: list[str] = []  # what the work needs; empty means everything its agent offers
    text: str = ""
    files: list[str] = []
    stack: list[str] = []


class AgentMatch(Strict):
    agent: str
    eligible: bool
    exact: int = 0  # capabilities met directly
    compatible: int = 0  # met through a declared compatible one
    reason: str


class SkillChoice(Strict):
    id: str
    version: str
    content_hash: str
    path: str
    included: bool
    relation: Literal["required", "default", "optional"]
    reason: str
    estimated_tokens: int
    references: list[str] = []  # chosen files under the skill's folder


class Selection(Strict):
    """The skills for one piece of work: chosen ones in prompt order, then the rest with the reason."""

    agent: str
    agent_version: str
    agent_hash: str
    capabilities: list[str]
    chosen: list[SkillChoice]
    omitted: list[SkillChoice]
    settled: dict[str, str] = {}  # rule name -> the skill to follow, from the project's `resolutions`
    estimated_tokens: int

    @cached_property
    def selection_hash(self) -> str:
        return sha256(self.model_dump_json())


# ---- the finished prompt


class ContextEntry(Strict):
    """One thing that was put in a prompt or left out of it, for the record."""

    item_type: Literal["agent", "skill", "reference", "project", "file"]
    item_id: str
    version: str = ""
    content_hash: str = ""
    included: bool = True
    reason: str
    estimated_tokens: int = 0
    path: str = ""  # of the definition; files of the repository have theirs as the id


class Composed(Strict):
    prompt: str
    agent: str
    agent_version: str
    agent_hash: str
    entries: list[ContextEntry]
    context_hash: str  # of the prompt; the same inputs always give the same one
    estimated_tokens: int  # of the whole prompt
