import json
from pathlib import Path

from ..process import ProcResult
from .base import Adapter, Command, Request, Result, classify, inline_schema, json_lines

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

    def command(self, exe: str, req: Request, log_dir: Path) -> Command:
        if req.write:
            raise ValueError("Antigravity is limited to read-only work")
        home = Path.home().as_posix()
        deny = ["command(*)", "write_file(*)", "read_url(*)", "execute_url(*)", "download_url(*)", "mcp(*)"]
        deny += ["read_file(.env)"] + [f"read_file({home}/{d})" for d in _SECRET_DIRS]
        prompt = req.prompt
        if len(prompt) > 8000:  # Windows caps the whole command line at 32k characters
            write_context(req.cwd, "prompt.md", prompt)
            prompt = f"Read {CONTEXT_DIR}/prompt.md in the workspace and follow it exactly. Use file tools, not the shell."
        argv = [
            exe, "--output-format", "stream-json", "--disable-slash-commands",
            "--settings", json.dumps({"permissions": {"deny": deny}}),
            "--print-timeout", f"{int(req.timeout)}s", "--log-file", str(log_dir / "agy.log"),
        ]  # fmt: skip
        if self.model:
            argv += ["--model", self.model]
        if req.schema:
            schema = log_dir / "schema.json"
            schema.write_text(json.dumps(inline_schema(req.schema)), "utf-8")
            argv += ["--json-schema", str(schema)]
        return Command([*argv, "-p", prompt])

    def parse(self, proc: ProcResult) -> Result:
        results = [e["result"] for e in json_lines(proc.stdout) if e.get("event") == "result"]
        out = results[-1] if results else None
        if not isinstance(out, dict) or out.get("status") != "SUCCESS":
            detail = str((out or {}).get("error") or "") or (proc.stderr or proc.stdout).strip()[-800:]
            return Result(error_kind=classify(detail), error=detail or f"exit code {proc.exit_code}")
        text, data = out.get("response") or "", out.get("structured_output")
        if not text and data is None:  # a denied tool can end the turn with exit code 0
            return Result(error_kind="error", error=proc.stderr.strip()[-800:] or "empty answer")
        return Result(text, data, usage=out.get("usage") or {})

    def status_command(self):
        return ["login", "--status"]

    def signed_in(self, proc: ProcResult) -> bool:
        return "signed in as" in (proc.stdout + proc.stderr).lower()


def write_context(worktree: Path, name: str, text: str | bytes) -> Path:
    """Put a file where every engine may read it, without it reaching a commit."""
    folder = worktree / CONTEXT_DIR
    folder.mkdir(exist_ok=True)
    (folder / ".gitignore").write_text("*\n", "utf-8")
    (folder / name).parent.mkdir(exist_ok=True)
    (folder / name).write_bytes(text.encode("utf-8") if isinstance(text, str) else text)
    return folder / name
