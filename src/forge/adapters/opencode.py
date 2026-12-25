import json
from pathlib import Path

from ..process import ProcResult
from .base import Adapter, Command, Request, Result, classify


class OpenCode(Adapter):
    """OpenCode with an allowlisted free model. Works without an account."""

    name = "opencode"
    can_write = True
    exe_names = ("opencode",)

    @property
    def model(self) -> str:
        return self.config.model or self.settings.opencode_model_allowlist[0]

    def command(self, exe: str, req: Request, log_dir: Path) -> Command:
        if self.model not in self.settings.opencode_model_allowlist:
            raise ValueError(f"{self.model} is not in opencode_model_allowlist; check its data policy first")
        config = {
            "permission": {
                "*": "deny",
                "read": {"*": "allow", "*.env": "deny", "*.env.*": "deny"},
                "glob": "allow", "grep": "allow", "list": "allow",
                "edit": "allow" if req.write else "deny",
                "bash": "deny", "webfetch": "deny", "task": "deny", "external_directory": "deny",
            },
            "share": "disabled", "autoupdate": False,
        }  # fmt: skip
        # Inline config outranks an opencode.json inside the repository.
        env = {"OPENCODE_CONFIG_CONTENT": json.dumps(config)}
        return Command(
            [exe, "run", "--pure", "--format", "json", "-m", self.model], stdin=req.prompt, env=env
        )

    def watch(self, output: Path, idle: float) -> str | None:
        """OpenCode 1.19.6 sometimes goes silent, before or after its answer, and never exits."""
        if idle < 5:
            return None
        lines = output.read_text("utf-8", errors="replace").strip().splitlines()
        try:
            last = json.loads(lines[-1]) if lines else {}
        except ValueError:
            last = {}
        if last.get("type") == "step_finish" and (last.get("part") or {}).get("reason") == "stop":
            return "done"
        # Text can also come before a long tool call, so wait well past that.
        if last.get("type") == "text" and idle > 120:
            return "done"
        return "stalled" if idle > 240 else None

    def parse(self, proc: ProcResult) -> Result:
        text, error, usage = "", "", {"input_tokens": 0, "output_tokens": 0, "estimated_usd": 0}
        for line in proc.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            part = event.get("part") or {}
            if event.get("type") == "text":
                text = part.get("text", "")  # the last message is the answer
            elif event.get("type") == "step_finish":
                tokens = part.get("tokens") or {}
                usage["input_tokens"] += tokens.get("input", 0)
                usage["output_tokens"] += tokens.get("output", 0)
                usage["estimated_usd"] += part.get("cost") or 0
            elif event.get("type") == "error":
                error = json.dumps(event.get("error") or event)
        if error or not text or (proc.exit_code and proc.ended != "done"):
            detail = error or proc.stderr.strip()[-800:] or "empty answer"
            return Result(text, None, classify(detail), detail[-800:], usage)
        return Result(text, usage=usage)
