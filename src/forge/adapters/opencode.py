import json
from pathlib import Path

from ..contract import ExecutionRequest, Usage
from ..process import ProcResult
from .base import Adapter, Command, Parsed, error_text, failure, json_lines, no_result


class OpenCode(Adapter):
    """OpenCode with an allowlisted free model. Works without an account."""

    name = "opencode"
    can_write = True
    exe_names = ("opencode",)
    auth_modes = ("none (free models)",)
    native_schema = False
    tool_servers = True
    notes = (
        "No schema option: FORGE finds the JSON in the answer.",
        "Can go silent and never exit; a watchdog stops it.",
    )

    @property
    def model(self) -> str:
        return self.config.model or self.settings.opencode_model_allowlist[0]

    def command(self, exe: str, request: ExecutionRequest, log_dir: Path) -> Command:
        if self.model not in self.settings.opencode_model_allowlist:
            raise ValueError(f"{self.model} is not in opencode_model_allowlist; check its data policy first")
        config = {
            "permission": {
                "*": "deny",
                "read": {"*": "allow", "*.env": "deny", "*.env.*": "deny"},
                "glob": "allow", "grep": "allow", "list": "allow",
                "edit": "allow" if request.writes else "deny",
                "bash": "deny", "webfetch": "deny", "task": "deny", "external_directory": "deny",
            },
            "share": "disabled", "autoupdate": False,
        }  # fmt: skip
        if server := request.tool_server:
            config["mcp"] = {
                server.name: {
                    "type": "local", "command": server.command, "environment": server.environment, "enabled": True,
                }
            }  # fmt: skip
            config["permission"] |= {f"{server.name}_{t}": "allow" for t in server.tools}
        # Inline config outranks an opencode.json inside the repository.
        env = {"OPENCODE_CONFIG_CONTENT": json.dumps(config)}
        return Command(
            [exe, "run", "--pure", "--format", "json", "-m", self.model], stdin=request.prompt, env=env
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

    def parse(self, proc: ProcResult, request: ExecutionRequest) -> Parsed:
        text, error, steps = "", "", []
        events = json_lines(proc.stdout)
        for event in events:
            part = event.get("part") or {}
            if event.get("type") == "text":
                text = part.get("text", "")  # the last message is the answer
            elif event.get("type") == "step_finish":
                steps.append(part)
            elif event.get("type") == "error":
                error = json.dumps(event.get("error") or event)
        usage = _usage(steps)
        if error:
            return Parsed(text, usage=usage, error=failure(error))
        if not events:
            return Parsed(usage=usage, error=no_result(proc))
        if not text or (proc.exit_code and proc.ended != "done"):
            return Parsed(text, usage=usage, error=failure(error_text(proc) or "empty answer"))
        return Parsed(text, usage=usage)


def _total(*numbers) -> float | None:
    """The sum of the numbers that were reported, or None if none were."""
    known = [n for n in numbers if n is not None]
    return sum(known) if known else None


def _usage(steps: list[dict]) -> Usage:
    tokens = [s.get("tokens") or {} for s in steps]
    cache = [t.get("cache") or {} for t in tokens]
    usage = Usage(
        # Like Claude's figures: cache writes count as input, reasoning counts as output.
        input_tokens=_total(*(t.get("input") for t in tokens), *(c.get("write") for c in cache)),
        output_tokens=_total(*(t.get(k) for t in tokens for k in ("output", "reasoning"))),
        cached_tokens=_total(*(c.get("read") for c in cache)),
        estimated_usd=_total(*(s.get("cost") for s in steps)),
    )
    if (usage.input_tokens, usage.output_tokens, usage.estimated_usd) != (None, None, None):
        usage.usage_source = "cli_report"
    return usage
