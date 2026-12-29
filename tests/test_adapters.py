"""Parsing uses output recorded from the real CLIs, shortened. No real engine is ever started."""

import asyncio
import json
import sys
import tempfile
import uuid

import psutil
import pytest

from forge import doctor
from forge.adapters.antigravity import Antigravity
from forge.adapters.base import classify, inline_schema, log_dir_for, retry_after
from forge.adapters.claude import Claude
from forge.adapters.fake import Fake
from forge.adapters.opencode import OpenCode
from forge.config import EngineSettings, Settings
from forge.contract import (
    ErrorCategory,
    EventType,
    ExecutionRequest,
    OutputContract,
    RequestMetadata,
    ResultStatus,
)
from forge.models import Plan
from forge.process import ProcResult, run_process
from forge.registry import Registry, load_agents

ENGINES = [Claude, Antigravity, OpenCode]

# The stand-in engine: does what the FAKE variable says. It is a real child process.
STAND_IN = """
import json, os, subprocess, sys, time
spec = json.loads(os.environ["FAKE"])
if spec.get("child"):
    code = "import os,sys,time,pathlib; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)"
    subprocess.Popen([sys.executable, "-c", code, spec["child"]])
    while not os.path.exists(spec["child"]) or not open(spec["child"]).read():
        time.sleep(0.02)
for line in spec.get("out", []):
    print(line, flush=True)
sys.stderr.write(spec.get("err", ""))
sys.stderr.flush()
time.sleep(spec.get("sleep", 0))
sys.exit(spec.get("code", 0))
"""


@pytest.fixture(autouse=True)
def forge_home(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))


def request(tmp_path, **kw):
    fields = dict(
        task_id="t1",
        project_id="p",
        agent_id="dev",
        engine="claude",
        working_directory=tmp_path,
        prompt="do it",
    )
    return ExecutionRequest(**fields | kw)


def stand_in(cls, **spec):
    """An adapter whose real command is built, then swapped for the stand-in process."""
    engine = cls(Settings())
    build = engine.command

    def command(exe, req, log_dir):
        cmd = build(exe, req, log_dir)
        cmd.argv = [sys.executable, "-c", STAND_IN]
        cmd.env = cmd.env | {"FAKE": json.dumps(spec)}
        return cmd

    engine.command, engine.executable = command, lambda: sys.executable
    return engine


def answer(cls, text="done", data=None):
    """A successful run's output, as each engine prints it."""
    if cls is Claude:
        out = {"type": "result", "subtype": "success", "result": text, "structured_output": data}
        return [json.dumps(out)]
    if cls is Antigravity:
        out = {"status": "SUCCESS", "response": text, "structured_output": data}
        return [json.dumps({"event": "result", "result": out})]
    finish = {"type": "step_finish", "part": {"reason": "stop", "tokens": {"input": 3, "output": 1}}}
    return [json.dumps({"type": "text", "part": {"text": text}}), json.dumps(finish)]


def failed(cls, message):
    if cls is Claude:
        return [json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": message})]
    if cls is Antigravity:
        out = {"status": "ERROR", "error": message}
        return [json.dumps({"event": "result", "result": out})]
    return [json.dumps({"type": "error", "error": {"data": {"message": message}}})]


def run(engine, req, on_event=None):
    return asyncio.run(engine.execute(req, on_event))


def gone(pid_file):
    pid = int(pid_file.read_text())
    try:
        psutil.Process(pid).wait(5)
    except psutil.NoSuchProcess:
        pass
    return not psutil.pid_exists(pid)


def canned(cls, tmp_path, out="", err="", code=0, **kw):
    return cls(Settings()).parse(ProcResult(code, out, err, False, False, 0, 0), request(tmp_path, **kw))


# ---- the plan's adapter checks, for every engine -------------------------------------------------


@pytest.mark.parametrize("cls", [*ENGINES, Fake])
def test_adp_001_capabilities_are_normalised(cls):
    engine = cls(Settings())
    caps = asyncio.run(engine.capabilities())
    assert caps.engine == engine.name and caps.shell is False and caps.cancellation
    assert caps.file_editing == engine.can_write and caps.authentication_modes


@pytest.mark.parametrize("cls", ENGINES)
def test_success_reports_events_logs_and_timing(cls, tmp_path):
    events = []
    result = run(stand_in(cls, out=answer(cls)), request(tmp_path), events.append)
    assert result.ok and result.assistant_output == "done" and result.summary == "done"
    assert result.exit_code == 0 and result.changed_files == [] and result.error is None
    assert result.timing.queued_at <= result.timing.started_at <= result.timing.finished_at
    assert {a.kind for a in result.artifacts} == {"log"}
    first, last = events[0], events[-1]
    assert first.type == EventType.PROCESS_STARTED and first.data["pid"] and first.data["log_dir"]
    assert last.type == EventType.PROCESS_COMPLETED and last.data["exit_code"] == 0


@pytest.mark.parametrize("cls", ENGINES)
def test_adp_002_missing_binary_is_clear_and_not_retryable(cls, tmp_path):
    engine = cls(Settings(engines={cls.name: EngineSettings(path=str(tmp_path / "nothing.exe"))}))
    result = run(engine, request(tmp_path))
    assert result.error.category == ErrorCategory.MISSING_BINARY and not result.error.retryable
    assert cls.name in result.error.message
    health = asyncio.run(engine.health_check())
    assert not health.healthy and not health.installed


def test_binary_that_cannot_be_started_is_missing(tmp_path):
    bad = tmp_path / "bad.exe"
    bad.write_text("not a program")
    engine = Claude(Settings(engines={"claude": EngineSettings(path=str(bad))}))
    assert run(engine, request(tmp_path)).error.category == ErrorCategory.MISSING_BINARY


@pytest.mark.parametrize("cls", ENGINES)
def test_adp_003_expired_sign_in_fails_safely(cls, tmp_path):
    spec = {"out": failed(cls, "OAuth token has expired (401)"), "code": 1}
    result = run(stand_in(cls, **spec), request(tmp_path))
    assert result.status == ResultStatus.FAILED and result.error.category == ErrorCategory.AUTH


@pytest.mark.parametrize("cls", [Claude, Antigravity])
def test_adp_003_health_check_asks_once_about_sign_in(cls):
    engine = cls(Settings())
    asked = []
    engine.executable = lambda: sys.executable
    engine.status_command = lambda: asked.append(1) or ["-c", "print('not logged in'); raise SystemExit(1)"]
    health = asyncio.run(engine.health_check())
    assert health.installed and not health.healthy and health.authenticated is False
    assert health.error.category == ErrorCategory.AUTH and health.version and len(asked) == 1


def test_engine_status_keeps_its_shape(monkeypatch):
    signed_in, signed_out = Claude(Settings()), Antigravity(Settings())
    for engine, said in ((signed_in, '{"loggedIn": true}'), (signed_out, "")):
        engine.executable = lambda: sys.executable
        engine.status_command = lambda said=said: ["-c", f"print({said!r})"]
    monkeypatch.setattr(doctor, "all_adapters", lambda settings: {"a": signed_in, "b": signed_out})
    assert doctor.engine_status(Settings()) == [
        {"name": "claude", "model": "default", "ready": True, "detail": "signed in"},
        {"name": "antigravity", "model": "default", "ready": False, "detail": "not signed in"},
    ]


@pytest.mark.parametrize("cls", ENGINES)
def test_permission_denial(cls, tmp_path):
    spec = {"out": failed(cls, "Permission denied: edit rejected"), "code": 1}
    assert run(stand_in(cls, **spec), request(tmp_path)).error.category == ErrorCategory.PERMISSION


@pytest.mark.parametrize("cls", ENGINES)
def test_adp_004_malformed_output_is_rejected(cls, tmp_path):
    result = run(stand_in(cls, out=["{not json", "Segmentation garbage"]), request(tmp_path))
    assert result.error.category == ErrorCategory.INVALID_OUTPUT


@pytest.mark.parametrize("cls", ENGINES)
def test_adp_004_answer_without_the_required_json_is_rejected(cls, tmp_path):
    contract = OutputContract(name="x", json_schema={"type": "object"})
    req = request(tmp_path, output_contract=contract)
    result = run(stand_in(cls, out=answer(cls, "no object here")), req)
    assert result.error.category == ErrorCategory.INVALID_OUTPUT and result.structured_output is None
    result = run(
        stand_in(cls, out=answer(cls, 'here: {"a": 1}')), request(tmp_path, output_contract=contract)
    )
    assert result.ok and result.structured_output == {"a": 1}


@pytest.mark.parametrize("cls", ENGINES)
def test_non_zero_exit_is_a_failure(cls, tmp_path):
    result = run(stand_in(cls, out=answer(cls), err="boom", code=3), request(tmp_path))
    assert result.status == ResultStatus.FAILED and result.exit_code == 3
    assert result.error.category == ErrorCategory.ENGINE


@pytest.mark.parametrize("cls", ENGINES)
def test_adp_005_timeout_kills_the_whole_tree(cls, tmp_path):
    pid = tmp_path / "pid"
    result = run(stand_in(cls, child=str(pid), sleep=60), request(tmp_path, timeout_seconds=4))
    assert result.status == ResultStatus.TIMED_OUT and result.error.category == ErrorCategory.TIMEOUT
    assert gone(pid)


async def _start(engine, req, pid):
    task = asyncio.create_task(engine.execute(req))
    for _ in range(200):
        if pid.exists() and pid.read_text():
            return task
        await asyncio.sleep(0.05)
    raise AssertionError("the stand-in never started")


@pytest.mark.parametrize("cls", ENGINES)
def test_adp_006_cancel_is_acknowledged_and_reaped(cls, tmp_path):
    pid, engine = tmp_path / "pid", stand_in(cls, child=str(tmp_path / "pid"), sleep=60)
    req = request(tmp_path)

    async def go():
        task = await _start(engine, req, pid)
        ack = await engine.cancel(req.run_id)
        result = await task
        return ack, result, await engine.cancel(req.run_id), await engine.cancel(uuid.uuid4())

    ack, result, after, unknown = asyncio.run(go())
    assert ack.acknowledged and not after.acknowledged and not unknown.acknowledged
    assert result.status == ResultStatus.CANCELLED and result.error.category == ErrorCategory.CANCELLED
    assert gone(pid)


def test_adp_006_close_cancels_and_waits(tmp_path):
    pid, engine = tmp_path / "pid", stand_in(Claude, child=str(tmp_path / "pid"), sleep=60)

    async def go():
        task = await _start(engine, request(tmp_path), pid)
        await engine.close()
        return await task

    assert asyncio.run(go()).status == ResultStatus.CANCELLED
    assert gone(pid)


def test_cancelled_task_kills_the_tree_and_propagates(tmp_path):
    pid, engine = tmp_path / "pid", stand_in(Claude, child=str(tmp_path / "pid"), sleep=60)

    async def go():
        task = await _start(engine, request(tmp_path), pid)
        task.cancel()
        await task

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(go())
    assert gone(pid)


@pytest.mark.parametrize("cls", ENGINES)
def test_interrupted_process_is_a_failure_with_no_survivors(cls, tmp_path):
    pid = tmp_path / "pid"
    started = []

    def interrupt(event):
        started.append(event.data.get("pid"))

    async def with_kill():
        engine = stand_in(cls, child=str(pid), sleep=60)
        task = asyncio.create_task(engine.execute(request(tmp_path), interrupt))
        while not (pid.exists() and pid.read_text()):
            await asyncio.sleep(0.05)
        # Someone else ends the engine, not FORGE: only the direct child, leaving its child behind.
        psutil.Process(started[0]).kill()
        return await task

    result = asyncio.run(with_kill())
    assert result.status == ResultStatus.FAILED and result.error.category == ErrorCategory.ENGINE
    assert gone(pid)


@pytest.mark.parametrize("cls", ENGINES)
def test_surviving_children_of_a_finished_engine_are_killed(cls, tmp_path):
    pid = tmp_path / "pid"
    assert run(stand_in(cls, child=str(pid), out=answer(cls)), request(tmp_path)).ok
    assert gone(pid)


def test_write_requests_need_an_engine_that_may_write(tmp_path):
    result = run(stand_in(Antigravity), request(tmp_path, allowed_commands_profile="edit-files"))
    assert result.error.category == ErrorCategory.PERMISSION


def test_refused_model_is_a_permission_error(tmp_path):
    engine = OpenCode(Settings(engines={"opencode": EngineSettings(model="opencode/big-pickle")}))
    engine.executable = lambda: sys.executable
    result = run(engine, request(tmp_path))
    assert result.error.category == ErrorCategory.PERMISSION and "allowlist" in result.error.message


def test_log_folder_is_short_and_safe(tmp_path):
    req = request(
        tmp_path, task_id="a/b:c" * 20, engine="claude", metadata=RequestMetadata(correlation_id="..")
    )
    folder = log_dir_for(req)
    assert folder.parent.name == "x" and len(folder.name) < 75 and ":" not in folder.name


# ---- the scripted engine --------------------------------------------------------------------------


def test_fake_maps_errors_and_usage(tmp_path):
    scripts = tmp_path / "home" / "fake"
    scripts.mkdir(parents=True)
    steps = [
        {"text": "hi", "usage": {"input_tokens": 7}},
        {"error": "429 rate limit, try again in 2 minutes"},
        {"raw": "nonsense"},
    ]
    (scripts / "claude.json").write_text(json.dumps({"dev": steps}))
    engine = Fake(Settings(), "claude")
    first, second, third = (run(engine, request(tmp_path)) for _ in steps)
    assert first.ok and first.usage.input_tokens == 7 and first.usage.usage_source == "cli_report"
    assert second.error.category == ErrorCategory.RATE_LIMIT and second.error.retry_after_seconds == 120
    assert second.usage.usage_source == "unavailable"
    assert third.error.category == ErrorCategory.INVALID_OUTPUT


# ---- engine details -------------------------------------------------------------------------------


def test_errors_are_sorted_from_error_text_only(tmp_path):
    assert classify("getaddrinfo ENOTFOUND api.example") == ErrorCategory.NETWORK
    assert classify("something broke") == ErrorCategory.ENGINE
    assert retry_after("usage limit; resets in 1h 30m") == 5400
    assert retry_after("Retry-After: 45") == 45
    assert retry_after("resets 3pm") is None and retry_after("retry in 5 files") is None
    # An answer that talks about quotas and 401s is not an error.
    talk = json.dumps({"type": "assistant", "text": "handle 401 and quota errors"})
    result = canned(Claude, tmp_path, talk + "\n" + talk[:30])
    assert result.error.category == ErrorCategory.INVALID_OUTPUT


def test_claude_usage_keeps_cache_reads_apart(tmp_path):
    windows = {"five_hour": {"utilization": 0.25}, "seven_day": {"utilization": 0.5}, "other": {}}
    out = {
        "type": "result",
        "result": "ok",
        "total_cost_usd": 0.1,
        "usage": {
            "input_tokens": 4,
            "cache_creation_input_tokens": 6,
            "cache_read_input_tokens": 90,
            "output_tokens": 2,
        },
    }
    events = [{"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": windows}}, out]
    usage = canned(Claude, tmp_path, "\n".join(map(json.dumps, events))).usage
    assert (usage.input_tokens, usage.cached_tokens, usage.output_tokens) == (10, 90, 2)
    assert usage.quota == {"five_hour": 0.25, "seven_day": 0.5} and usage.usage_source == "cli_report"


def test_claude_error_flag_beats_success_subtype(tmp_path):
    out = {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "result": "You've hit your session limit",
    }
    assert canned(Claude, tmp_path, json.dumps(out)).error.category == ErrorCategory.RATE_LIMIT


def test_antigravity_structured_output_and_usage(tmp_path):
    out = {
        "status": "SUCCESS",
        "response": "{}",
        "structured_output": {"a": 1},
        "usage": {"input_tokens": 5, "output_tokens": 2, "cache_read_tokens": 9},
    }
    parsed = canned(Antigravity, tmp_path, json.dumps({"event": "result", "result": out}))
    assert parsed.error is None and parsed.data == {"a": 1}
    assert (parsed.usage.input_tokens, parsed.usage.cached_tokens) == (5, 9)


def test_antigravity_denied_tool_with_exit_zero_is_a_failure(tmp_path):
    out = {"status": "SUCCESS", "response": "", "denied_actions": [{"action": "command"}]}
    line = json.dumps({"event": "result", "result": out})
    parsed = canned(Antigravity, tmp_path, line, "agy: no output produced")
    assert parsed.error.category == ErrorCategory.PERMISSION


def test_antigravity_never_writes_and_moves_long_prompts_to_a_file(tmp_path):
    engine = Antigravity(Settings())
    with pytest.raises(ValueError):
        engine.command("agy", request(tmp_path, allowed_commands_profile="edit-files"), tmp_path)
    cmd = engine.command("agy", request(tmp_path, prompt="p" * 50_000), tmp_path)
    assert sum(map(len, cmd.argv)) < 30_000
    assert (tmp_path / ".forge-context/prompt.md").read_text() == "p" * 50_000
    assert "write_file(*)" in cmd.argv[cmd.argv.index("--settings") + 1]


def test_opencode_reads_the_last_text_and_sums_tokens(tmp_path):
    step = {"tokens": {"input": 10, "output": 2, "reasoning": 1, "cache": {"write": 4, "read": 8}}, "cost": 0}
    lines = [
        {"type": "text", "part": {"text": "first"}},
        {"type": "step_finish", "part": step},
        {"type": "text", "part": {"text": "last"}},
        {"type": "step_finish", "part": step},
    ]
    parsed = canned(OpenCode, tmp_path, "\n".join(map(json.dumps, lines)))
    usage = parsed.usage
    assert parsed.text == "last"
    assert (usage.input_tokens, usage.output_tokens, usage.cached_tokens) == (28, 6, 16)


def test_opencode_usage_is_unknown_without_a_finished_step(tmp_path):
    usage = canned(OpenCode, tmp_path, json.dumps({"type": "text", "part": {"text": "x"}})).usage
    assert usage.input_tokens is None and usage.usage_source == "unavailable"


def test_opencode_refuses_models_off_the_allowlist(tmp_path):
    settings = Settings(engines={"opencode": EngineSettings(model="opencode/big-pickle")})
    with pytest.raises(ValueError, match="allowlist"):
        OpenCode(settings).command("oc", request(tmp_path), tmp_path)


def test_claude_gets_no_shell(tmp_path):
    req = request(tmp_path, allowed_commands_profile="edit-files")
    argv = Claude(Settings()).command("claude", req, tmp_path).argv
    assert argv[argv.index("--tools") + 1] == "Read,Glob,Grep,Edit,Write"
    # Approving Read outright was seen to allow reads outside the workspace.
    assert "--allowedTools" not in argv
    assert argv[argv.index("--permission-prompts") + 1] == "none"


def test_schemas_have_no_references():
    schema = Plan.model_json_schema()
    assert "$ref" not in json.dumps(inline_schema(Plan))
    assert "$ref" not in json.dumps(inline_schema(schema)) and "$defs" in schema


def test_shipped_agents_and_skills_load():
    assert len(load_agents()) == 8 and len(Registry.load().skills) == 8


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
    assert engine.parse(p, request(tmp_path)).text == "answer"


def test_opencode_watchdog_limits(tmp_path):
    engine, out = OpenCode(Settings()), tmp_path / "o"
    out.write_text(json.dumps({"type": "step_finish", "part": {"reason": "tool-calls"}}) + "\n")
    assert engine.watch(out, 200) is None and engine.watch(out, 241) == "stalled"
    out.write_text(json.dumps({"type": "text", "part": {"text": "I will now edit"}}) + "\n")
    assert engine.watch(out, 100) is None and engine.watch(out, 121) == "done"
