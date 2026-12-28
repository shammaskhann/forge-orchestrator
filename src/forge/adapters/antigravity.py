import json
from pathlib import Path

from ..contract import ErrorCategory, ExecutionRequest, Usage
from ..process import ProcResult
from .base import Adapter, Command, Parsed, error_text, failure, inline_schema, json_lines, no_result

CONTEXT_DIR = ".forge-context"
_SECRET_DIRS = (".ssh", ".aws", ".azure", ".gnupg", ".kube", ".docker", ".claude", ".config", ".local/share")


class Antigravity(Adapter):
    """Google's Antigravity CLI, used read-only.

    Its edit mode was seen writing outside the workspace, so FORGE never lets it write.
    It can still read outside the workspace; known credential folders are denied.
    """

    name = "antigravity"
    can_write = False
    exe_names = ("agy",)
    notes = (
        "Read-only: its edit mode was seen writing outside the workspace.",
        "Can read outside the workspace; known credential folders are denied.",
    )

    def command(self, exe: str, request: ExecutionRequest, log_dir: Path) -> Command:
        if request.writes:
            raise ValueError("Antigravity is limited to read-only work")
        home = Path.home().as_posix()
        deny = ["command(*)", "write_file(*)", "read_url(*)", "execute_url(*)", "download_url(*)", "mcp(*)"]
        deny += ["read_file(.env)"] + [f"read_file({home}/{d})" for d in _SECRET_DIRS]
        prompt = request.prompt
        if len(prompt) > 8000:  # Windows caps the whole command line at 32k characters
            write_context(request.working_directory, "prompt.md", prompt)
            prompt = f"Read {CONTEXT_DIR}/prompt.md in the workspace and follow it exactly. Use file tools, not the shell."
        argv = [
            exe, "--output-format", "stream-json", "--disable-slash-commands",
            "--settings", json.dumps({"permissions": {"deny": deny}}),
            "--print-timeout", f"{request.timeout_seconds}s", "--log-file", str(log_dir / "agy.log"),
        ]  # fmt: skip
        if self.model:
            argv += ["--model", self.model]
        if request.output_contract.json_schema:
            schema = log_dir / "schema.json"
            schema.write_text(json.dumps(inline_schema(request.output_contract.json_schema)), "utf-8")
            argv += ["--json-schema", str(schema)]
        return Command([*argv, "-p", prompt])

    def parse(self, proc: ProcResult, request: ExecutionRequest) -> Parsed:
        results = [e["result"] for e in json_lines(proc.stdout) if e.get("event") == "result"]
        out = results[-1] if results else None
        if not isinstance(out, dict):
            return Parsed(error=no_result(proc))
        usage = _usage(out.get("usage") or {})
        if out.get("status") != "SUCCESS":
            detail = str(out.get("error") or "") or error_text(proc) or f"exit code {proc.exit_code}"
            return Parsed(usage=usage, error=failure(detail))
        text, data = out.get("response") or "", out.get("structured_output")
        if not text and data is None:  # a denied tool can end the turn with exit code 0
            denied = ErrorCategory.PERMISSION if out.get("denied_actions") else None
            return Parsed(usage=usage, error=failure(proc.stderr.strip() or "empty answer", denied))
        return Parsed(text, data, usage)

    def status_command(self):
        return ["login", "--status"]

    def signed_in(self, proc: ProcResult) -> bool:
        return "signed in as" in (proc.stdout + proc.stderr).lower()


def _usage(tokens: dict) -> Usage:
    if not tokens:
        return Usage()
    return Usage(
        input_tokens=tokens.get("input_tokens"),
        output_tokens=tokens.get("output_tokens"),
        cached_tokens=tokens.get("cache_read_tokens"),
        usage_source="cli_report",
    )


def write_context(worktree: Path, name: str, text: str | bytes) -> Path:
    """Put a file where every engine may read it, without it reaching a commit."""
    folder = worktree / CONTEXT_DIR
    folder.mkdir(exist_ok=True)
    (folder / ".gitignore").write_text("*\n", "utf-8")
    (folder / name).parent.mkdir(exist_ok=True)
    (folder / name).write_bytes(text.encode("utf-8") if isinstance(text, str) else text)
    return folder / name
