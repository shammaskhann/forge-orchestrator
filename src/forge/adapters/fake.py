"""A scripted engine for tests. It runs as a real child process.

$FORGE_HOME/fake/<engine>.json maps an agent to a list of steps; the last step repeats.
Step keys: write {path: text}, delete [path], data, text, error, sleep, spawn_child.
"""

import sys
from pathlib import Path

from ..config import home
from .base import Adapter, Command, Request, Result, classify, find_json


class Fake(Adapter):
    can_write = True

    def __init__(self, settings, name="fake", can_write=True):
        self.name, self.can_write = name, can_write
        super().__init__(settings)

    def executable(self):
        return sys.executable if (home() / "fake" / f"{self.name}.json").exists() else None

    def command(self, exe: str, req: Request, log_dir: Path) -> Command:
        script = home() / "fake" / f"{self.name}.json"
        return Command(
            [exe, str(Path(__file__).with_name("fake_cli.py")), str(script), req.agent], stdin=req.prompt
        )

    def parse(self, proc) -> Result:
        out = find_json(proc.stdout)
        if not out or out.get("error"):
            detail = (out or {}).get("error") or proc.stderr[-500:] or "no output"
            return Result(error_kind=classify(detail), error=detail)
        return Result(out.get("text", ""), out.get("data"))
