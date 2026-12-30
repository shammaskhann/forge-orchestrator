import json
from pathlib import Path

from ..contract import ExecutionRequest, Usage
from ..process import ProcResult
from .base import Adapter, Command, Parsed, failure, find_json, inline_schema, json_lines, no_result

_WINDOWS = ("five_hour", "seven_day")


class Claude(Adapter):
    """Claude Code in print mode, on the user's own sign-in."""

    name = "claude"
    can_write = True
    exe_names = ("claude",)
    tool_servers = True
    notes = ("No OS sandbox on native Windows; access is limited by the tool rules.",)

    def command(self, exe: str, request: ExecutionRequest, log_dir: Path) -> Command:
        tools = ["Read", "Glob", "Grep"] + (["Edit", "Write"] if request.writes else [])
        rules = {
            "permissions": {
                "deny": ["Read(**/.env)", "Read(**/.env.*)", "Read(~/.ssh/**)", "Read(~/.aws/**)"]
            }
        }
        servers = {}
        if server := request.tool_server:
            servers[server.name] = {
                "type": "stdio", "command": server.command[0], "args": server.command[1:], "env": server.environment,
            }  # fmt: skip
            rules["permissions"]["allow"] = [f"mcp__{server.name}__{t}" for t in server.tools]
        argv = [
            exe, "-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence",
            "--tools", ",".join(tools),  # no blanket approval: that would allow reads outside the workspace
            "--permission-mode", "acceptEdits" if request.writes else "dontAsk", "--permission-prompts", "none",
            # Ignore the user's and the repository's own hooks, plugins and MCP servers.
            "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands",
            "--settings", json.dumps(rules), "--max-turns", str(self.settings.max_turns),
        ]  # fmt: skip
        if servers:
            argv += ["--mcp-config", json.dumps({"mcpServers": servers})]
        if self.model:
            argv += ["--model", self.model]
        if request.output_contract.json_schema:
            argv += ["--json-schema", json.dumps(inline_schema(request.output_contract.json_schema))]
        return Command(argv, stdin=request.prompt)

    def parse(self, proc: ProcResult, request: ExecutionRequest) -> Parsed:
        events = json_lines(proc.stdout)
        out = next((e for e in reversed(events) if e.get("type") == "result"), None)
        if out is None:
            return Parsed(usage=_usage({}, events), error=no_result(proc))
        text, usage = str(out.get("result") or ""), _usage(out, events)
        # `subtype` can say "success" on an API error, so is_error decides.
        if out.get("is_error") or out.get("subtype") not in (None, "success"):
            # Without is_error the text is the model's own words, not an error message.
            detail = text if out.get("is_error") and text else str(out.get("subtype"))
            return Parsed(text, usage=usage, error=failure(detail))
        return Parsed(text, out.get("structured_output"), usage)

    def status_command(self):
        return ["auth", "status"]

    def signed_in(self, proc: ProcResult) -> bool:
        return bool((find_json(proc.stdout) or {}).get("loggedIn"))


def _usage(out: dict, events: list[dict]) -> Usage:
    tokens = out.get("usage") or {}
    quota = {}
    for e in events:  # how much of the plan's limits is used, as a fraction
        windows = (e.get("rate_limit_info") or {}).get("unifiedWindows") or {}
        for key in _WINDOWS:
            used = (windows.get(key) or {}).get("utilization")
            if used is not None:
                quota[key] = used
    read, made = tokens.get("input_tokens"), tokens.get("cache_creation_input_tokens")
    usage = Usage(
        input_tokens=None if read is None else read + (made or 0),
        output_tokens=tokens.get("output_tokens"),
        cached_tokens=tokens.get("cache_read_input_tokens"),
        estimated_usd=out.get("total_cost_usd"),
        quota=quota,
    )
    if tokens or quota or usage.estimated_usd is not None:
        usage.usage_source = "cli_report"
    return usage
