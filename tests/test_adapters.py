"""Parsing uses output recorded from the real CLIs, shortened."""

import asyncio
import json
import sys

import pytest

from forge.adapters.antigravity import Antigravity
from forge.adapters.base import Request, inline_schema
from forge.adapters.claude import Claude
from forge.adapters.opencode import OpenCode
from forge.config import EngineSettings, Settings
from forge.models import Plan
from forge.process import ProcResult, run_process
from forge.registry import load_agents, load_skills


def proc(out="", err="", code=0):
    return ProcResult(code, out, err, False, False, 0, 0)


def test_antigravity_structured_output():
    out = {"status": "SUCCESS", "response": "{}", "structured_output": {"a": 1}, "usage": {"input_tokens": 5}}
    r = Antigravity(Settings()).parse(proc(json.dumps({"event": "result", "result": out})))
    assert r.error_kind is None and r.data == {"a": 1}


def test_antigravity_denied_tool_with_exit_zero_is_a_failure():
    out = {"status": "SUCCESS", "response": "", "denied_actions": [{"action": "command"}]}
    r = Antigravity(Settings()).parse(
        proc(json.dumps({"event": "result", "result": out}), "agy: no output produced")
    )
    assert r.error_kind == "error"


def test_antigravity_never_writes_and_moves_long_prompts_to_a_file(tmp_path):
    engine = Antigravity(Settings())
    with pytest.raises(ValueError):
        engine.command("agy", Request("x", "p", tmp_path, write=True), tmp_path)
    cmd = engine.command("agy", Request("x", "p" * 50_000, tmp_path), tmp_path)
    assert sum(map(len, cmd.argv)) < 30_000
    assert (tmp_path / ".forge-context/prompt.md").read_text() == "p" * 50_000
    assert "write_file(*)" in cmd.argv[cmd.argv.index("--settings") + 1]


def test_opencode_reads_the_last_text_and_sums_tokens():
    lines = [
        {"type": "text", "part": {"text": "first"}},
        {"type": "step_finish", "part": {"tokens": {"input": 10, "output": 2}, "cost": 0}},
        {"type": "text", "part": {"text": "last"}},
        {"type": "step_finish", "part": {"tokens": {"input": 5, "output": 1}, "cost": 0}},
    ]
    r = OpenCode(Settings()).parse(proc("\n".join(map(json.dumps, lines))))
    assert r.text == "last" and r.usage["input_tokens"] == 15


def test_opencode_refuses_models_off_the_allowlist(tmp_path):
    settings = Settings(engines={"opencode": EngineSettings(model="opencode/big-pickle")})
    with pytest.raises(ValueError, match="allowlist"):
        OpenCode(settings).command("oc", Request("x", "p", tmp_path), tmp_path)


def test_claude_error_flag_beats_success_subtype():
    out = {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "result": "You've hit your session limit",
    }
    assert Claude(Settings()).parse(proc(json.dumps(out))).error_kind == "quota"


def test_claude_gets_no_shell(tmp_path):
    argv = Claude(Settings()).command("claude", Request("x", "p", tmp_path, write=True), tmp_path).argv
    assert argv[argv.index("--tools") + 1] == "Read,Glob,Grep,Edit,Write"
    # Approving Read outright was seen to allow reads outside the workspace.
    assert "--allowedTools" not in argv
    assert argv[argv.index("--permission-prompts") + 1] == "none"


def test_schemas_have_no_references():
    assert "$ref" not in json.dumps(inline_schema(Plan))


def test_shipped_agents_and_skills_load():
    assert len(load_agents()) == 8 and len(load_skills()) == 6


def test_opencode_that_never_exits_is_stopped_and_its_answer_kept(tmp_path):
    events = [
        {"type": "text", "part": {"text": "answer"}},
        {"type": "step_finish", "part": {"reason": "stop", "tokens": {}}},
    ]
    code = f"import time\nfor e in {[json.dumps(e) for e in events]!r}: print(e, flush=True)\ntime.sleep(60)"
    engine = OpenCode(Settings())
    p = asyncio.run(
        run_process([sys.executable, "-c", code], tmp_path, tmp_path, timeout=40, watch=engine.watch)
    )
    assert p.ended == "done" and p.seconds < 20
    assert engine.parse(p).text == "answer"


def test_opencode_watchdog_limits(tmp_path):
    engine, out = OpenCode(Settings()), tmp_path / "o"
    out.write_text(json.dumps({"type": "step_finish", "part": {"reason": "tool-calls"}}) + "\n")
    assert engine.watch(out, 200) is None and engine.watch(out, 241) == "stalled"
    out.write_text(json.dumps({"type": "text", "part": {"text": "I will now edit"}}) + "\n")
    assert engine.watch(out, 100) is None and engine.watch(out, 121) == "done"
