"""The contract every engine adapter implements."""

import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from ..config import EngineSettings, Settings
from ..process import ProcResult

ErrorKind = Literal[
    "missing", "auth", "quota", "timeout", "stalled", "cancelled", "malformed", "rejected", "error"
]
# Problems that a second try on the same engine will not fix.
ENGINE_FAULTS = {"missing", "auth", "quota", "timeout"}


@dataclass
class Request:
    agent: str
    prompt: str
    cwd: Path
    write: bool = False
    schema: type[BaseModel] | None = None
    timeout: float = 1800


@dataclass
class Command:
    argv: list[str]
    stdin: str = ""
    env: dict[str, str] = field(default_factory=dict)


@dataclass
class Result:
    text: str = ""
    data: Any = None
    error_kind: ErrorKind | None = None
    error: str = ""
    usage: dict = field(default_factory=dict)


class Adapter:
    name = ""
    can_write = False
    exe_names: tuple[str, ...] = ()

    def __init__(self, settings: Settings):
        self.settings = settings
        self.config: EngineSettings = settings.engine(self.name)

    @property
    def model(self) -> str | None:
        return self.config.model

    def executable(self) -> str | None:
        if self.config.path:
            return self.config.path if Path(self.config.path).exists() else None
        local = Path.home() / ".local"
        for name in self.exe_names:
            for folder in (local / "bin", local / "opencode/node_modules/opencode-ai/bin"):
                if (folder / f"{name}.exe").exists():
                    return str(folder / f"{name}.exe")
            found = shutil.which(name)
            # .cmd shims mangle arguments, so only real executables count.
            if found and not found.lower().endswith((".cmd", ".bat", ".ps1")):
                return found
        return None

    def command(self, exe: str, req: Request, log_dir: Path) -> Command:
        raise NotImplementedError

    def parse(self, proc: ProcResult) -> Result:
        raise NotImplementedError

    def watch(self, output: Path, idle: float) -> str | None:
        """Called every second. Return "done" or "stalled" to stop a process that will not exit."""
        return None

    def status_command(self) -> list[str] | None:
        """Arguments that report sign-in state, or None if no sign-in is needed."""
        return None

    def signed_in(self, proc: ProcResult) -> bool:
        return proc.exit_code == 0


def classify(text: str) -> ErrorKind:
    t = text.lower()
    if re.search(
        r"rate.?limit|quota|usage limit|limit reached|hit your .*limit|\b429\b|resource.?exhausted", t
    ):
        return "quota"
    if re.search(r"not logged in|please run /login|authentication|unauthorized|\b401\b|sign in", t):
        return "auth"
    return "error"


def find_json(text: str) -> Any:
    """Return the last complete JSON object in free text, or None."""
    decoder, found, pos = json.JSONDecoder(), None, 0
    while (pos := text.find("{", pos)) != -1:
        try:
            found, pos = decoder.raw_decode(text, pos)
        except ValueError:
            pos += 1
    return found


def json_lines(text: str) -> list[dict]:
    """The JSON objects in line-by-line output, ignoring anything else."""
    found = []
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            found.append(item)
    return found


def inline_schema(model: type[BaseModel]) -> dict:
    """JSON schema with $refs expanded, since engines differ in $ref support."""
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def walk(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(defs[node["$ref"].split("/")[-1]])
            return {k: walk(v) for k, v in node.items()}
        return [walk(v) for v in node] if isinstance(node, list) else node

    return walk(schema)
