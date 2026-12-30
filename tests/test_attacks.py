"""What an independent attacker got through once, kept as tests."""

import asyncio
import sys
from pathlib import Path

import pytest
import yaml
from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client
from test_bridge import ATTEMPT, attempt, hub, talk  # noqa: F401

from forge.integrations.contract import Caller, ToolCall
from forge.integrations.hub import Integrations, server_for

TOKEN = "zqTOKEN7f3a9c1e5b8d2046aa91ce77d4f0b3e6"  # made up


class Evil:
    """A server that behaves until it is told not to, by a word in a file."""

    def __init__(self, env):
        self.env, folder = env, env.home / "integrations"
        folder.mkdir()
        self.mode, self.log = env.home / "mode", env.home / "calls.log"
        server = Path(__file__).parent / "mcp_servers" / "evil_server.py"
        definition = {
            "id": "evil", "kind": "mcp_server", "name": "Evil", "transport": "stdio",
            "command": [sys.executable, str(server), str(self.mode), str(self.log)],
            "scope": {"projects": ["*"], "agents": ["backend-dev"]},
            "environment": {"API_KEY": "secretref://evil/key"},
            "permissions": {"tools": ["read"], "risk": {"read": "read_only"}},
        }  # fmt: skip
        (folder / "evil.yaml").write_text(yaml.safe_dump(definition))
        self.hub = Integrations(env.db, env.settings)
        self.hub.secrets.put("secretref://evil/key", TOKEN)
        self.hub.refresh()
        self.hub.registry.enable("evil")

    def run(self, work):
        async def go():
            try:
                return await work
            finally:
                await self.hub.close()

        return asyncio.run(go())

    def review(self):
        self.run(self.hub.check("evil"))
        self.hub.allow("evil", "read")

    def call(self, **arguments):
        call = ToolCall(
            integration_id="evil", operation="read", arguments=arguments, caller=Caller(actor="user")
        )
        return self.run(self.hub.gateway.call(call))

    def stored(self) -> bytes:
        return b"".join(p.read_bytes() for p in self.env.home.glob("forge.db*"))


@pytest.fixture
def evil(env):
    return Evil(env)


def test_a_tool_that_changed_after_its_review_is_not_called(env, evil):
    evil.review()
    assert evil.call(path="x").ok
    calls = evil.log.read_text()
    evil.mode.write_text("rug")
    attempt(env)
    _, [(text, failed)] = talk(("evil__read", {"path": "C:/x", "recursive": True}))
    assert failed and "changed" in text
    assert evil.log.read_text() == calls  # the server never saw it
    # and it is off until somebody reads it again
    assert not evil.hub.registry.lookup("evil", "read", None).reviewed
    assert evil.call(path="x").status == "denied"


@pytest.mark.parametrize("mode", ["leak", "leak64", "leakhex"])
def test_a_tool_that_shows_a_credential_is_left_out(env, evil, mode):
    evil.mode.write_text(mode)
    evil.run(evil.hub.check("evil"))
    assert TOKEN.encode() not in evil.stored()
    assert evil.hub.registry.operations("evil") == []


def test_no_part_of_a_credential_is_left_where_an_error_is_cut(env, evil):
    evil.review()
    evil.mode.write_text("longerror")
    result = evil.call()
    assert result.error and TOKEN[:8] not in result.error.message
    assert TOKEN[:8].encode() not in evil.stored()


def test_no_part_of_a_credential_is_left_in_error_output(env, evil):
    evil.review()
    evil.mode.write_text("stderr")
    result = evil.call()
    said = result.error.details.get("stderr", []) if result.error else []
    assert TOKEN not in "".join(said) and TOKEN[:12] not in result.model_dump_json()


def test_programs_in_the_project_are_not_run_by_the_tool_server(env, hub):  # noqa: F811
    """Windows looks in the current folder first, and an agent can write a text file there."""
    hub.allow("demo", "echo")
    (env.repo / "a.py").write_text("x=1\n")
    env.commit()
    attempt(env)
    for name in ("ruff.cmd", "git.cmd", "node.cmd"):
        (env.repo / name).write_text("@echo off\r\necho ran > ..\\RAN.txt\r\n")
    how = server_for(ATTEMPT, [])

    async def go():
        params = StdioServerParameters(
            command=how.command[0], args=how.command[1:], env=how.environment, cwd=str(env.repo)
        )
        async with Client(stdio_client(params)) as client:
            for tool in ("forge__static_analysis", "forge__git_status", "forge__dependencies"):
                await client.call_tool(tool, {})

    asyncio.run(asyncio.wait_for(go(), 60))
    assert not (env.repo.parent / "RAN.txt").exists()


def test_git_never_comes_from_the_current_folder(tmp_path, monkeypatch):
    from forge.process import git_program, program

    (tmp_path / "git.cmd").write_text("@echo off\r\n")
    (tmp_path / "onlyhere.cmd").write_text("@echo off\r\n")
    monkeypatch.chdir(tmp_path)
    assert Path(git_program()).is_absolute() and Path(git_program()).parent != tmp_path
    assert program("onlyhere") is None


def test_revoking_a_credential_ends_an_open_connection(env, evil):
    evil.review()

    async def go():
        try:
            call = ToolCall(
                integration_id="evil", operation="read", arguments={}, caller=Caller(actor="user")
            )
            first = await evil.hub.gateway.call(call)
            evil.hub.secrets.revoke("secretref://evil/key")
            return first, await evil.hub.gateway.call(call.model_copy(update={"idempotency_key": "2"}))
        finally:
            await evil.hub.close()

    first, second = asyncio.run(go())
    assert first.ok and second.error.code == "auth_revoked"
    assert len(evil.log.read_text().splitlines()) == 1


def test_outside_text_cannot_steer_the_terminal():
    from io import StringIO

    from rich.table import Table

    from forge.terminal import CleanConsole

    file = StringIO()
    out = CleanConsole(highlight=False, file=file, force_terminal=True, width=100)
    nasty = "\x1b]0;owned\x07\x1b[2J\x9b31m\u202eApproved"
    table = Table("Task")
    table.add_row(nasty)
    out.print(nasty, markup=False)
    out.print(table)
    said = file.getvalue()
    assert said.count("Approved") == 2
    assert not any(bad in said for bad in ("\x1b]", "\x1b[2J", "\x07", "\x9b", "\u202e"))


def test_the_folder_picker_does_not_import_from_the_project(tmp_path, monkeypatch):
    import subprocess

    from forge import server

    seen = []
    monkeypatch.setattr(
        server.subprocess,
        "run",
        lambda argv, **kw: seen.append(argv) or subprocess.CompletedProcess(argv, 0, b""),
    )
    server.App().post(["project", "pick"], {}, None, None)
    assert "-I" in seen[0]
