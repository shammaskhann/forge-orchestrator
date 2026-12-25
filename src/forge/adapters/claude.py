import json
from pathlib import Path

from ..process import ProcResult
from .base import Adapter, Command, Request, Result, classify, find_json, inline_schema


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
            exe, "-p", "--output-format", "json", "--no-session-persistence",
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
        out = find_json(proc.stdout)
        if not isinstance(out, dict) or "result" not in out and "subtype" not in out:
            detail = (proc.stderr or proc.stdout).strip()[-800:]
            return Result(error_kind=classify(detail), error=detail or f"exit code {proc.exit_code}")
        usage = dict(out.get("usage") or {})
        usage = {k: v for k, v in usage.items() if isinstance(v, int)}
        usage["estimated_usd"] = out.get("total_cost_usd")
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
