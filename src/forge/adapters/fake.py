"""A scripted engine for tests. It runs as a real child process.

$FORGE_HOME/fake/<engine>.json maps an agent to a list of steps; the last step repeats.
Step keys: write {path: text}, delete [path], data, text, error, usage, sleep, spawn_child, raw.
"""

import sys
from pathlib import Path

from ..config import home
from ..contract import ExecutionRequest, Usage
from .base import Adapter, Command, Parsed, failure, find_json, no_result


class Fake(Adapter):
    can_write = True
    auth_modes = ("none",)

    def __init__(self, settings, name="fake", can_write=True):
        self.name, self.can_write = name, can_write
        super().__init__(settings)

    def executable(self):
        return sys.executable if (home() / "fake" / f"{self.name}.json").exists() else None

    def command(self, exe: str, request: ExecutionRequest, log_dir: Path) -> Command:
        script = home() / "fake" / f"{self.name}.json"
        return Command(
            [exe, str(Path(__file__).with_name("fake_cli.py")), str(script), request.agent_id],
            stdin=request.prompt,
        )

    def parse(self, proc, request: ExecutionRequest) -> Parsed:
        out = find_json(proc.stdout)
        if not out:
            return Parsed(error=no_result(proc))
        usage = Usage(**{"usage_source": "cli_report", **out["usage"]}) if "usage" in out else Usage()
        if out.get("error"):
            return Parsed(usage=usage, error=failure(out["error"]))
        return Parsed(out.get("text", ""), out.get("data"), usage)
