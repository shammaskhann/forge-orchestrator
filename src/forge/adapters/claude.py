import json
from pathlib import Path

from ..process import ProcResult
from .base import Adapter, Command, Request, Result, classify, find_json, inline_schema, json_lines


class Claude(Adapter):
    """Claude Code in print mode, on the user's own sign-in."""

    name = "claude"
    can_write = True
    exe_names = ("claude",)

    def command(self, exe: str, req: Request, log_dir: Path) -> Command:
        tools = ["Read", "Glob", "Grep"] + (["Edit", "Write"] if req.write else [])
        rules = {
            "permissions": {
                "deny": ["Read(**/.env)", "Read(**/.env.*)", "Read(~/.ssh/**)", "Read(~/.aws/**)"]
            }
        }
        argv = [
            exe, "-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence",
            "--tools", ",".join(tools),  # no blanket approval: that would allow reads outside the workspace
            "--permission-mode", "acceptEdits" if req.write else "dontAsk", "--permission-prompts", "none",
            # Ignore the user's and the repository's own hooks, plugins and MCP servers.
            "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands",
            "--settings", json.dumps(rules), "--max-turns", str(self.settings.max_turns),
        ]  # fmt: skip
        if self.model:
            argv += ["--model", self.model]
        if req.schema:
            argv += ["--json-schema", json.dumps(inline_schema(req.schema))]
        return Command(argv, stdin=req.prompt)

    def parse(self, proc: ProcResult) -> Result:
        events = json_lines(proc.stdout)
        out = next((e for e in reversed(events) if e.get("type") == "result"), None)
        if out is None:
            detail = (proc.stderr or proc.stdout).strip()[-800:]
            return Result(error_kind=classify(detail), error=detail or f"exit code {proc.exit_code}")
        usage = dict(out.get("usage") or {})
        usage = {k: v for k, v in usage.items() if isinstance(v, int)}
        usage["estimated_usd"] = out.get("total_cost_usd")
        for e in events:  # how much of the plan's limits is used, as a fraction
            windows = (e.get("rate_limit_info") or {}).get("unifiedWindows") or {}
            usage |= {f"plan_{k}": v.get("utilization") for k, v in windows.items() if isinstance(v, dict)}
        text = str(out.get("result") or "")
        # `subtype` can say "success" on an API error, so is_error decides.
        if out.get("is_error") or out.get("subtype") not in (None, "success"):
            detail = text or str(out.get("subtype"))
            return Result(text, None, classify(detail), detail[-800:], usage)
        return Result(text, out.get("structured_output"), usage=usage)

    def status_command(self):
        return ["auth", "status"]

    def signed_in(self, proc: ProcResult) -> bool:
        return bool((find_json(proc.stdout) or {}).get("loggedIn"))
