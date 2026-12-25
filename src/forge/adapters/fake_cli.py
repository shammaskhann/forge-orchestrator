"""The scripted engine's process. Standard library only, so it starts fast. See fake.py."""

import json
import subprocess
import sys
import time
from pathlib import Path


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
