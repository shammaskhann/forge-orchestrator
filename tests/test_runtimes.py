import asyncio
import json
import subprocess
import sys
from uuid import uuid4

import pytest

from forge.adapters.fake import Fake
from forge.config import Settings
from forge.contract import ErrorCategory, ExecutionRequest, ResultStatus
from forge.integrations.runtimes import CliRuntime, runtimes


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "h"
    (home / "fake").mkdir(parents=True)
    (home / "wt" / "run").mkdir(parents=True)
    monkeypatch.setenv("FORGE_HOME", str(home))
    return home


def script(home, **step):
    (home / "fake" / "fake.json").write_text(json.dumps({"dev": [step]}))


def request(folder, **kw):
    base = dict(task_id="t", project_id="p", agent_id="dev", engine="fake", prompt="go")
    return ExecutionRequest(working_directory=folder, **base | kw)


def junction(link, target):
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


def test_capabilities_and_factory(home):
    made = runtimes({"fake": Fake(Settings())})
    caps = asyncio.run(made["fake"].capabilities())
    assert made["fake"].runtime_id == "fake"
    assert caps.workspace_write and not caps.command_execution
    assert caps.workspace_mode == "isolated_worktree"
    reader = CliRuntime(Fake(Settings(), can_write=False))
    assert not asyncio.run(reader.capabilities()).workspace_write


def test_a_session_runs_in_a_worktree(home):
    script(home, text="done")
    runtime = CliRuntime(Fake(Settings()))
    asked = request(home / "wt" / "run")
    events = []
    result = asyncio.run(runtime.start(asked, events.append))
    assert result.ok and events
    session = runtime.inspect(str(asked.run_id))
    assert session.state == "finished" and session.pid and session.log_dir
    assert not asyncio.run(runtime.cancel(session.id)).acknowledged
    again = asyncio.run(runtime.start(asked))
    assert "already exists" in again.error.message


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are a Windows thing")
def test_folders_outside_the_worktrees_are_refused(home, tmp_path):
    script(home, text="done")
    outside = tmp_path / "outside"
    outside.mkdir()
    junction(home / "wt" / "run" / "way-out", outside)
    runtime = CliRuntime(Fake(Settings()))
    for folder in (outside, home / "wt", home / "wt" / "none", home / "wt" / "run" / "way-out",
                   home / "wt" / "run" / ".." / ".."):  # fmt: skip
        asked = request(folder)
        result = asyncio.run(runtime.start(asked))
        assert result.error.category == ErrorCategory.PERMISSION, folder
        assert runtime.inspect(str(asked.run_id)) is None
    wrong = asyncio.run(runtime.start(request(home / "wt" / "run", engine="claude")))
    assert not wrong.ok


def test_cancel_and_close(home):
    script(home, sleep=30)
    runtime = CliRuntime(Fake(Settings()))
    asked = request(home / "wt" / "run")

    async def go():
        running = asyncio.create_task(runtime.start(asked))
        while (s := runtime.inspect(str(asked.run_id))) is None or s.state != "running":
            await asyncio.sleep(0.05)
        assert (await runtime.cancel(str(asked.run_id))).acknowledged
        result = await running
        await runtime.close()
        return result, await runtime.start(request(home / "wt" / "run"))

    result, late = asyncio.run(asyncio.wait_for(go(), 20))
    assert result.status == ResultStatus.CANCELLED
    assert runtime.inspect(str(asked.run_id)).state == "cancelled"
    assert "closed" in late.error.message
    assert not asyncio.run(runtime.cancel(str(uuid4()))).acknowledged
    assert not asyncio.run(runtime.cancel("nonsense")).acknowledged
