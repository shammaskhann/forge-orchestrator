"""A scripted engine for tests. It runs as a real child process.

$FORGE_HOME/fake/<engine>.json maps an agent to a list of steps; the last step repeats.
Step keys: write {path: text}, delete [path], data, text, error, sleep, spawn_child.
"""

import json
import subprocess
import sys
import time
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
        return Command([exe, "-m", "forge.adapters.fake", str(script), req.agent], stdin=req.prompt)

    def parse(self, proc) -> Result:
        out = find_json(proc.stdout)
        if not out or out.get("error"):
            detail = (out or {}).get("error") or proc.stderr[-500:] or "no output"
            return Result(error_kind=classify(detail), error=detail)
        return Result(out.get("text", ""), out.get("data"))


def _main(script: Path, agent: str) -> None:
    steps = json.loads(script.read_text("utf-8"))[agent]
    log = script.parent / "log.jsonl"
    prompt = sys.stdin.read()
    lines = [json.loads(x) for x in log.read_text("utf-8").splitlines()] if log.exists() else []
    used = sum(x["agent"] == agent and x["engine"] == script.stem and x["event"] == "start" for x in lines)
    step = steps[min(used, len(steps) - 1)]

    def note(event):
        entry = {"event": event, "agent": agent, "engine": script.stem, "at": time.time(), "prompt": prompt}
        with log.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")

    note("start")
    for name, text in step.get("write", {}).items():
        path = Path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, "utf-8")
    for name in step.get("delete", []):
        Path(name).unlink()
    if step.get("spawn_child"):
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    time.sleep(step.get("sleep", 0))
    note("end")
    print(step["raw"] if "raw" in step else json.dumps(step))


if __name__ == "__main__":
    _main(Path(sys.argv[1]), sys.argv[2])
