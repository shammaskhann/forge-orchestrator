import asyncio
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx2
import psutil
import pytest

from forge.integrations import mcp_client
from forge.integrations.contract import (
    CallContext,
    HealthState,
    IntegrationDefinition,
    IntegrationFailure,
    ToolStatus,
)
from forge.integrations.contract import IntegrationErrorCode as Code
from forge.integrations.mcp_client import McpServerClient

SERVERS = Path(__file__).parent / "mcp_servers"
SECRET = "plainsecretvalue-7731"


def context(**more) -> CallContext:
    return CallContext(correlation_id="c1", **{"timeout_seconds": 20} | more)


def resolve(values: dict[str, str]) -> dict[str, str]:
    return {k: SECRET if v.startswith("secretref://") else v for k, v in values.items()}


def client(command=None, **more) -> McpServerClient:
    fields = {"id": "test", "kind": "mcp_server", "transport": "stdio"} | more
    if fields["transport"] == "stdio":
        fields["command"] = command or [sys.executable, str(SERVERS / "sdk_server.py")]
    return McpServerClient(IntegrationDefinition(**fields), resolve)


def raw(tmp_path, **more) -> McpServerClient:
    return client([sys.executable, str(SERVERS / "raw_server.py"), str(tmp_path / "log")], **more)


def run(server: McpServerClient, body):
    async def main():
        try:
            return await body(server)
        finally:
            await server.close()

    return asyncio.run(main())


async def failure(awaitable) -> Code:
    with pytest.raises(IntegrationFailure) as caught:
        await awaitable
    return caught.value.error.code


def gone(pid: int) -> bool:
    deadline = time.monotonic() + 5
    while psutil.pid_exists(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not psutil.pid_exists(pid)


def test_handshake_discovery_calls_and_clean_close(monkeypatch):
    monkeypatch.setenv("FORGE_PRIVATE", "do-not-pass")
    server = client(environment={"PLAIN": "yes", "API_KEY": "secretref://a/b"})
    pids = []

    async def body(s):
        found = await s.connect()
        assert (found.server_name, found.server_version) == ("forge-test", "1.2.3")
        assert found.tools and found.resources and found.prompts
        operations = {o.name: o for o in await s.operations()}
        assert operations["echo"].risk is None and operations["echo"].description == "Return the text."
        result = await s.invoke("echo", {"text": "héllo"}, context())
        assert result.ok and result.text == "héllo" and result.correlation_id == "c1"
        assert result.latency_ms is not None
        assert (await s.invoke("env", {"name": "FORGE_PRIVATE"}, context())).text == "(unset)"
        assert (await s.invoke("env", {"name": "PLAIN"}, context())).text == "yes"
        assert (await s.invoke("env", {"name": "API_KEY"}, context())).text == "[redacted]"
        assert await failure(s.invoke("echo", {"text": 5}, context())) == Code.INVALID_INPUT
        assert await failure(s.invoke("nothing", {}, context())) == Code.UNKNOWN_OPERATION
        broken = await s.invoke("fail", {}, context())
        assert broken.status == ToolStatus.FAILED and broken.error.code == Code.PROVIDER
        cut = await s.invoke("big", {"size": 5000}, context(max_result_bytes=1000))
        assert cut.truncated and len(cut.text) <= 1000
        both = await asyncio.gather(*(s.invoke("echo", {"text": str(n)}, context()) for n in range(8)))
        assert [r.text for r in both] == [str(n) for n in range(8)]
        assert [r.uri for r in await s.resources()] == ["test://note"]
        assert [p.name for p in await s.prompts()] == ["greet"]
        read = await s.read_resource("test://note", context(max_result_bytes=10))
        assert read.text == "a notea no" and read.truncated
        await s.invoke("grow", {}, context())
        for _ in range(50):  # the announcement arrives on its own stream
            if "grown" in {o.name for o in await s.operations()}:
                break
            await asyncio.sleep(0.05)
        assert "grown" in {o.name for o in await s.operations()}
        health = await s.health()
        assert health.state == HealthState.HEALTHY and health.protocol_version
        pids.append(s.diagnostics()["pid"])
        pids.append(int((await s.invoke("spawn", {}, context())).text))

    run(server, body)
    assert all(gone(pid) for pid in pids)
    assert server.diagnostics()["state"] == "disconnected"


def test_crash_is_reported_once_and_never_resent(tmp_path):
    marker = tmp_path / "marker"

    async def body(s):
        grandchild = int((await s.invoke("spawn", {}, context())).text)
        first = s.diagnostics()["pid"]
        assert await failure(s.invoke("crash", {"marker": str(marker)}, context())) == Code.DISCONNECTED
        assert await asyncio.to_thread(gone, grandchild)
        assert (await s.invoke("echo", {"text": "back"}, context())).text == "back"
        assert s.diagnostics()["pid"] != first and s.diagnostics()["reconnects"] == 1

    run(client(), body)
    assert marker.read_text() == "called\n"


def test_timeout_tells_the_server_and_close_ends_calls_in_flight(tmp_path):
    async def body(s):
        assert await failure(s.invoke("hang", {}, context(timeout_seconds=0.5))) == Code.TIMEOUT
        waiting = asyncio.create_task(s.invoke("hang", {}, context()))
        await asyncio.sleep(0.3)
        pid = s.diagnostics()["pid"]
        await s.close()
        assert await failure(waiting) == Code.DISCONNECTED
        assert await asyncio.to_thread(gone, pid)

    run(raw(tmp_path), body)
    log = (tmp_path / "log").read_text().splitlines()
    assert log.count("call hang") == 2 and "cancelled" in log


def test_a_misbehaving_server(tmp_path):
    server = raw(tmp_path, environment={"API_KEY": "secretref://a/b"})

    async def body(s):
        operations = {o.name: o for o in await s.operations()}
        assert "added" not in operations and "no-schema" not in operations
        assert "huge-schema" not in operations and len(s.diagnostics()["skipped_tools"]) == 3
        text = operations["garbage"].description
        assert len(text) == 2000 and "\x1b" not in text and "\x00" not in text
        assert all(o.risk is None for o in operations.values())

        result = await s.invoke("garbage", {}, context())
        assert result.text == "ok\n[image image/png, 300 bytes left out]" and result.data == {"a": 1}
        assert s.diagnostics()["ignored_lines"] == 2
        assert await failure(s.invoke("malformed", {}, context())) == Code.MALFORMED
        assert "not supported" in (await s.invoke("sample", {}, context())).text

        began = time.monotonic()
        assert (await s.invoke("regex", {"s": "a" * 60 + "!"}, context())).ok
        assert await failure(s.invoke("remote", {"s": "x"}, context())) == Code.INVALID_INPUT
        assert await failure(s.invoke("loop", {"s": "x"}, context())) == Code.INVALID_INPUT
        assert time.monotonic() - began < 10

        await s.invoke("change", {}, context())
        assert "added" in {o.name for o in await s.operations()}
        assert "starting with [redacted]" in s.diagnostics()["stderr"]
        assert await failure(s.invoke("flood", {}, context())) == Code.TOO_LARGE
        assert (await s.invoke("garbage", {}, context())).ok
        assert SECRET not in str(s.diagnostics()) and SECRET not in str(vars(s))

    run(server, body)


def test_a_program_that_is_not_a_server():
    async def body(s):
        assert await failure(s.connect()) == Code.DISCONNECTED
        assert s.diagnostics()["last_error"]
        assert (await s.health()).state == HealthState.DISCONNECTED

    run(client([sys.executable, "-c", "raise SystemExit('boom')"]), body)

    async def silent(s):
        assert await failure(s.connect()) == Code.TIMEOUT

    quiet = [sys.executable, "-c", "import time; time.sleep(30)"]
    run(client(quiet, settings={"connect_timeout_seconds": 0.5}), silent)


@pytest.mark.skipif(sys.platform != "win32", reason="batch files are Windows")
def test_batch_files_get_no_shell_metacharacters(tmp_path):
    folder = tmp_path / "with space"
    folder.mkdir()
    shim = folder / "serve.cmd"
    shim.write_text(f'@"{sys.executable}" "{SERVERS / "sdk_server.py"}" %*\n')

    async def works(s):
        assert (await s.invoke("echo", {"text": "hi"}, context())).text == "hi"

    run(client([str(shim), "an argument"]), works)

    async def refused(s):
        assert await failure(s.connect()) == Code.DENIED

    run(client([str(shim), "a & calc"]), refused)


def http(port: int, path: str = "/mcp", **more) -> McpServerClient:
    return client(
        transport="streamable_http",
        endpoint=f"http://127.0.0.1:{port}{path}",
        headers={"Authorization": "secretref://a/b"},
        **{"settings": {"local": True}} | more,
    )


def test_http(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    log = tmp_path / "requests"
    process = subprocess.Popen(
        [sys.executable, str(SERVERS / "sdk_server.py"), "http", str(port), str(log)],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        for _ in range(200):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)

        async def body(s):
            assert (await s.invoke("echo", {"text": "over http"}, context())).text == "over http"
            assert (await s.health()).state == HealthState.HEALTHY
            assert (
                await failure(s.invoke("slow", {"seconds": 5}, context(timeout_seconds=0.5))) == Code.TIMEOUT
            )
            assert SECRET not in str(s.diagnostics()) and SECRET not in str(vars(s))

        run(http(port), body)
        assert f"/mcp {SECRET}" in log.read_text()

        async def away(s):
            assert await failure(s.connect()) == Code.DENIED

        run(http(port, "/away"), away)
        assert "/stolen" not in log.read_text()

        async def deny(s):
            assert (await s.health()).state == HealthState.AUTH_REQUIRED

        run(http(port, "/deny"), deny)

        async def local_not_allowed(s):
            assert await failure(s.connect()) == Code.DENIED

        run(http(port, settings={}), local_not_allowed)
    finally:
        process.kill()
        process.wait()


def test_the_checked_address_is_the_one_connected_to():
    sent = []

    class Inner(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request):
            sent.append((request.url.host, request.headers["host"], request.extensions["sni_hostname"]))
            return httpx2.Response(200)

    answers = iter([["93.184.216.34"], ["127.0.0.1"]])

    async def lookup(host, port):
        return next(answers)

    async def main():
        link = mcp_client._Link(str)
        guard = mcp_client._Guard(link, False, Inner(), lookup)
        request = httpx2.Request("POST", "https://example.com/mcp")
        assert (await guard.handle_async_request(request)).status_code == 200
        assert (await guard.handle_async_request(request)).status_code == 502
        assert link.fault.error.code == Code.DENIED

    asyncio.run(main())
    assert sent == [("93.184.216.34", "example.com", "example.com")]
