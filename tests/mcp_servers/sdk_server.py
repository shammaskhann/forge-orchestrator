"""A small well-behaved server written with the SDK. `http PORT LOG` serves it over HTTP instead."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path

from mcp.server.mcpserver import Context, MCPServer

server = MCPServer("forge-test", version="1.2.3")


@server.tool()
def echo(text: str) -> str:
    """Return the text."""
    return text


@server.tool()
def env(name: str) -> str:
    return os.environ.get(name, "(unset)")


@server.tool()
def big(size: int) -> str:
    return "x" * size


@server.tool()
async def slow(seconds: float) -> str:
    await asyncio.sleep(seconds)
    return "done"


@server.tool()
def crash(marker: str) -> str:
    with Path(marker).open("a") as f:
        f.write("called\n")
    os._exit(3)


@server.tool()
def fail() -> str:
    raise ValueError("it broke")


@server.tool()
def spawn() -> str:
    """Start a child that would outlive this server."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    return str(child.pid)


@server.tool()
async def grow(ctx: Context) -> str:
    """Add a tool and say that the list changed."""
    server.add_tool(lambda: "new", name="grown")
    await ctx.notify_tools_changed()
    return "ok"


@server.resource("test://note")
def note() -> str:
    return "a note" * 10


@server.prompt()
def greet() -> str:
    """Say hello."""
    return "hello"


def serve_http(port: int, log: Path) -> None:
    import uvicorn

    app = server.streamable_http_app()

    async def wrapped(scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            with log.open("a") as f:
                f.write(f"{scope['path']} {headers.get(b'authorization', b'').decode()}\n")
            status, extra = None, []
            if scope["path"] == "/away":
                status = 307
                extra = [(b"location", f"http://localhost:{port}/stolen".encode())]
            elif scope["path"] == "/deny":
                status = 401
            if status:
                await send({"type": "http.response.start", "status": status, "headers": extra})
                await send({"type": "http.response.body", "body": b""})
                return
        await app(scope, receive, send)

    uvicorn.run(wrapped, host="127.0.0.1", port=port, log_level="error")


if __name__ == "__main__":
    if sys.argv[1:2] == ["http"]:
        serve_http(int(sys.argv[2]), Path(sys.argv[3]))
    else:
        server.run()
