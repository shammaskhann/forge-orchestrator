"""Global settings (~/.forge/config.yaml) and per-project settings (forge.yaml)."""

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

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


class Settings(Strict):
    max_coding_agents: int = Field(1, ge=1)
    min_free_mb: int = Field(1000, ge=0)
    memory_poll_seconds: float = 5
    max_fix_rounds: int = Field(2, ge=0)
    max_turns: int = 60
    quota_cooldown_minutes: int = 30
    engines: dict[str, EngineSettings] = {}
    # Free models may retain or train on prompts, so only reviewed ones may be used.
    opencode_model_allowlist: list[str] = ["opencode/deepseek-v4.1-flash-free", "opencode/hy4-flash-free"]

    def engine(self, name: str) -> EngineSettings:
        return self.engines.get(name) or EngineSettings()


class Check(Strict):
    name: str
    command: list[str] = Field(min_length=1)
    timeout_seconds: int = 600


class Paths(Strict):
    tests: list[str] = ["tests/**"]
    docs: list[str] = ["docs/**", "README.md"]


class ProjectConfig(Strict):
    name: str
    base_branch: str = "main"
    setup: list[Check] = []
    checks: list[Check] = Field(min_length=1)
    paths: Paths = Paths()


def load_settings() -> Settings:
    path = home() / "config.yaml"
    raw = yaml.safe_load(path.read_text("utf-8")) if path.exists() else None
    return Settings.model_validate(raw or {})


def load_project(repo: Path) -> ProjectConfig:
    return ProjectConfig.model_validate(yaml.safe_load((repo / "forge.yaml").read_text("utf-8")))
