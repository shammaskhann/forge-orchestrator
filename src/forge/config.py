"""Global settings (~/.forge/config.yaml) and per-project settings (forge.yaml)."""

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

ROOT = Path(__file__).resolve().parents[2]


def home() -> Path:
    # Not under AppData: packaged apps can get a private, virtualised view of that folder.
    return Path(os.environ.get("FORGE_HOME") or Path.home() / ".forge")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EngineSettings(Strict):
    enabled: bool = True
    path: str | None = None
    model: str | None = None
    max_processes: int | None = Field(None, ge=1)  # of this engine at once; None: only the limits below


# Antigravity stands where Gemini CLI would: Gemini CLI no longer serves Google AI Pro accounts.
Engine = Literal["claude", "antigravity", "opencode"]
ProfileName = Literal[
    "planning", "code_implementation", "repository_analysis", "review", "documentation", "test_writing"
]


class Profile(Strict):
    """Which engines do one kind of work, best first."""

    preferred: Engine
    fallback: list[Engine] = []

    @property
    def engines(self) -> list[str]:
        return list(dict.fromkeys([self.preferred, *self.fallback]))


# Running tests is not listed: that is FORGE's own check runner ("native"), not an engine.
DEFAULT_PROFILES = {
    "planning": Profile(preferred="claude", fallback=["antigravity"]),
    "code_implementation": Profile(preferred="claude", fallback=["opencode"]),
    "repository_analysis": Profile(preferred="antigravity", fallback=["claude"]),
    "review": Profile(preferred="antigravity", fallback=["claude"]),
    "documentation": Profile(preferred="opencode", fallback=["claude"]),
    "test_writing": Profile(preferred="opencode", fallback=["claude"]),
}


class Routing(Strict):
    profiles: dict[ProfileName, Profile] = Field(default_factory=lambda: dict(DEFAULT_PROFILES))

    @field_validator("profiles")
    @classmethod
    def _keep_the_rest(cls, chosen: dict) -> dict:
        """A config file that overrides one profile still gets all the others."""
        return DEFAULT_PROFILES | chosen


class RetrySettings(Strict):
    """Limits for policy.decide. Attempts count per engine, the first one included."""

    max_attempts: int = Field(2, ge=1)
    transient_network: bool = True
    rate_limits: bool = True
    malformed_output: int = Field(1, ge=0)
    timeout: int = Field(1, ge=0)
    max_backoff_seconds: float = Field(120, ge=0)


# Peak memory seen per engine on this PC (docs/ENGINES.md). A hung OpenCode can reach 1.3 GB.
ENGINE_PEAK_MB = {"claude": 210, "antigravity": 410, "opencode": 460}


class Settings(Strict):
    # Sized for this PC: 8 GB RAM, native Windows. The plan's 16 GB and WSL2 values are not used.
    max_coding_agents: int = Field(1, ge=1)
    max_light_workers: int = Field(1, ge=1)  # agents that only write docs or tests
    max_heavy_checks: int = Field(1, ge=1)  # builds and test runs
    max_parallel_tasks: int | None = Field(None, ge=1)  # of any kind; None means max_coding_agents
    max_graph_tasks: int = Field(60, ge=1)  # fix rounds included
    max_graph_depth: int = Field(12, ge=1)  # of the planned tasks
    lease_seconds: int = Field(60, ge=3)  # how long a task stays claimed without a sign of life
    # Nothing more starts beside running work while the PC is this busy. 0 turns a limit off.
    max_cpu_percent: int = Field(90, ge=0, le=100)
    max_processes: int = Field(0, ge=0)
    min_free_disk_mb: int = Field(500, ge=0)  # below this nothing starts at all
    min_free_mb: int = Field(1000, ge=0)  # 0 turns memory waiting off
    memory_reserve_mb: int = Field(300, ge=0)  # kept free on top of what an engine is expected to use
    engine_memory_mb: dict[Engine, int] = {}
    memory_poll_seconds: float = 5
    routing: Routing = Field(default_factory=Routing)
    retry: RetrySettings = Field(default_factory=RetrySettings)
    max_fix_rounds: int = Field(2, ge=0)
    max_turns: int = 60
    context_budget_tokens: int = Field(8000, ge=0)  # repository text put in one prompt, estimated
    skill_budget_tokens: int = Field(2000, ge=0)  # skills put in one prompt, estimated
    quota_cooldown_minutes: int = 30
    engines: dict[Engine, EngineSettings] = {}
    # Free models may retain or train on prompts, so only reviewed ones may be used.
    opencode_model_allowlist: list[str] = ["opencode/deepseek-v4.1-flash-free", "opencode/hy4-flash-free"]

    def engine(self, name: str) -> EngineSettings:
        return self.engines.get(name) or EngineSettings()

    def expected_mb(self, engine: str) -> int:
        return self.engine_memory_mb.get(engine, ENGINE_PEAK_MB.get(engine, 0))


class Check(Strict):
    name: str
    command: list[str] = Field(min_length=1)
    timeout_seconds: int = 600


class Paths(Strict):
    tests: list[str] = ["tests/**"]
    docs: list[str] = ["docs/**", "README.md"]
    protected: list[str] = []  # no agent may change these, on top of FORGE's own list


class ProjectConfig(Strict):
    name: str
    base_branch: str = "main"
    setup: list[Check] = []
    checks: list[Check] = Field(min_length=1)
    paths: Paths = Paths()
    # The project profile. All of it is optional, and none of it may hold a secret.
    stack: list[str] = []  # such as python or spring-boot; found from the project's files when empty
    architecture: str = Field("", max_length=2000)  # what every agent should know about the structure
    conventions: list[str] = Field([], max_length=20)
    skills: list[str] = []  # project or shared skills to send whenever they cover the work
    resolutions: dict[str, str] = {}  # rule name -> the skill to follow where two skills disagree


def load_settings() -> Settings:
    path = home() / "config.yaml"
    raw = yaml.safe_load(path.read_text("utf-8")) if path.exists() else None
    return Settings.model_validate(raw or {})


def load_project(repo: Path) -> ProjectConfig:
    return ProjectConfig.model_validate(yaml.safe_load((repo / "forge.yaml").read_text("utf-8")))
