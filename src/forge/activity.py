"""Turn an engine's raw event stream into short, uniform steps for people to follow."""

import json
import re
from pathlib import Path

_KINDS = {
    "read": "read", "read_file": "read", "view_file": "read", "glob": "search", "grep": "search", "list": "search",
    "list_dir": "search", "find_by_name": "search", "grep_search": "search", "edit": "edit", "write": "edit",
    "apply_patch": "edit",
}  # fmt: skip
_TOOL = re.compile(r"(?:mcp__forge__|forge_)(\w[\w-]*__[\w-]+)$")
_WORKTREE = re.compile(r"^.*?[\\/]wt[\\/][^\\/]+[\\/][^\\/]+[\\/]?")


def _step(tool: str, args: dict, failed: bool = False) -> dict | None:
    kind = _KINDS.get(tool.lower())
    if found := _TOOL.match(tool):  # one of the tools FORGE's own server offers
        return {"kind": "denied" if failed else "tool", "text": found[1].replace("__", "/", 1)}
    if kind is None:
        return None
    args = {k.lower(): v for k, v in args.items() if isinstance(v, str)}
    target = args.get("pattern") or args.get("query") if kind == "search" else None
    target = target or next(
        (args[k] for k in ("file_path", "filepath", "path", "absolutepath") if k in args), ""
    )
    target = _WORKTREE.sub("", target).replace("\\", "/") or "the project"
    return {"kind": "denied" if failed else kind, "text": target[:160]}


def _say(text) -> dict | None:
    text = str(text or "").strip()
    return {"kind": "say", "text": text[:400]} if text and not text.startswith("{") else None


def _claude(e: dict) -> list[dict | None]:
    if e.get("type") != "assistant":
        return []
    blocks = (e.get("message") or {}).get("content") or []
    return [
        _step(b.get("name", ""), b.get("input") or {}) if b.get("type") == "tool_use" else _say(b.get("text"))
        for b in blocks
        if b.get("type") in ("tool_use", "text")
    ]


def _antigravity(e: dict) -> list[dict | None]:
    s = e.get("step_update") or {}
    if s.get("step_type") == "tool" and s.get("state") in ("DONE", "ERROR"):
        info = s.get("tool_info") or {}
        return [_step(s.get("tool_name", ""), info.get("parameters") or {}, s["state"] == "ERROR")]
    if e.get("event") == "result":
        return [_say((e.get("result") or {}).get("response"))]
    return []


def _opencode(e: dict) -> list[dict | None]:
    part = e.get("part") or {}
    if e.get("type") == "tool_use":
        state = part.get("state") or {}
        return [_step(part.get("tool", ""), state.get("input") or {}, state.get("status") == "error")]
    return [_say(part.get("text"))] if e.get("type") == "text" else []


_READERS = {"claude": _claude, "antigravity": _antigravity, "opencode": _opencode}


def read_activity(engine: str, log_dir: str, limit: int = 200) -> list[dict]:
    """The latest steps of one attempt. Safe to call while the engine is still writing."""
    path, reader = Path(log_dir) / "agent.out", _READERS.get(engine)
    if reader is None or not log_dir or not path.exists():
        return []
    steps: list[dict] = []
    for line in path.read_text("utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue  # the last line may be half written
        if isinstance(event, dict):
            steps += [s for s in reader(event) if s]
    return steps[-limit:]
