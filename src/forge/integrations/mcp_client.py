"""One MCP server, over stdio or streamable HTTP, behind the McpClient protocol.

The protocol itself is the official SDK's. The transports are partly FORGE's: the SDK's stdio one reads
lines without limit, keeps no stderr and starts the process before it is in a job.
"""

import asyncio
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import unicodedata
import warnings
from base64 import b64encode
from collections import deque
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import anyio
import httpx2
import mcp_types as types
import psutil
from jsonschema import validators
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp.shared.message import SessionMessage
from pydantic import TypeAdapter, ValidationError
from referencing import Registry

from ..context import redact as redact_text
from ..contract import utcnow
from ..process import _end_job, _job, clean_env, kill_tree
from ..process import program as find_program
from .contract import (
    CallContext,
    Health,
    HealthState,
    IntegrationDefinition,
    IntegrationFailure,
    McpCapabilities,
    McpPrompt,
    McpResource,
    Operation,
    ToolResult,
    ToolStatus,
)
from .contract import IntegrationErrorCode as Code
from .endpoints import LOCAL, check_endpoint

MAX_MESSAGE = 16 * 2**20  # one message from a server; more ends the connection
MAX_LINE = 64 * 1024  # one line of a server's error output
MAX_ITEMS = 500  # tools, resources or prompts
MAX_PAGES = 100
MAX_SCHEMA = 64 * 1024
MAX_DESCRIPTION = 2000
MAX_REFS = 10_000  # $ref steps in one validation; a schema can make them exponential
CONNECT_TRIES = 2
BACKOFF_SECONDS = 0.5
EXIT_GRACE_SECONDS = 1.0
_CMD_UNSAFE = set('&|<>^%!"()\r\n')
_CALL_RESULT = TypeAdapter(types.CallToolResult | types.InputRequiredResult)


class _Link:
    """What is known about one connection. It goes away with the connection, and the secrets with it."""

    def __init__(self, redact: Callable[[str], str]):
        self.redact = redact
        self.secrets: list[str] = []
        self.values: dict[str, str] = {}  # what the connection was opened with
        self.client: Client | None = None
        self.dead = False
        self.stop = asyncio.Event()
        self.fault: IntegrationFailure | None = None  # what the transport saw go wrong
        self.pid: int | None = None
        self.stderr: deque[str] = deque(maxlen=50)
        self.ignored_lines = 0
        self.tools: list[Operation] | None = None
        self.changes = 0  # list_changed notifications so far
        self.task: asyncio.Task | None = None

    def mask(self, text: str) -> str:
        """Hide the secrets this connection was given; results keep everything else."""
        for secret in self.secrets:
            text = text.replace(secret, "[redacted]")
        return text

    def clean(self, text: str) -> str:
        return self.redact(self.mask(text))

    def lost(self) -> None:
        self.dead = True
        self.stop.set()

    def take_fault(self) -> IntegrationFailure | None:
        fault, self.fault = self.fault, None
        return fault


# ---- stdio


def _launch(command: list[str]) -> list[str] | str:
    """Resolve the program. A batch file needs cmd.exe, so nothing cmd would interpret may reach it."""
    name, args = command[0], command[1:]
    program = shutil.which(name) if os.path.dirname(name) else find_program(name)
    if not program:
        raise IntegrationFailure(Code.NOT_FOUND, f"the program {name} was not found")
    if Path(program).suffix.lower() not in (".cmd", ".bat"):
        return [program, *args]
    if any(_CMD_UNSAFE & set(a) for a in args) or (_CMD_UNSAFE - set("()")) & set(program):
        raise IntegrationFailure(
            Code.DENIED, f"{name} is a batch file; its arguments may not contain cmd.exe metacharacters"
        )
    shell = os.environ.get("COMSPEC", "cmd.exe")
    rest = f" {subprocess.list2cmdline(args)}" if args else ""
    return f'"{shell}" /d /v:off /s /c ""{program}"{rest}"'


def _kill_with_forge(job) -> None:
    """Unlike an agent, a server must not outlive FORGE."""
    import win32job

    handle = job[1]
    info = win32job.QueryInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation)
    info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation, info)


@asynccontextmanager
async def _stdio(argv: list[str] | str, env: dict[str, str], cwd: str, link: _Link):
    loop = asyncio.get_running_loop()
    inbox, read_stream = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    write_stream, outbox = anyio.create_memory_object_stream[SessionMessage](0)
    # Suspended until it is in the job, so that nothing it starts can escape.
    flags = subprocess.CREATE_NO_WINDOW | 0x4 if os.name == "nt" else 0
    child = subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env, cwd=cwd, creationflags=flags,
    )  # fmt: skip
    job = None
    writing = False

    def end_tree() -> None:
        nonlocal job
        if job:
            _end_job(job)
            job = None
        elif child.poll() is None:
            kill_tree(child.pid)

    def read_output() -> None:
        try:
            while line := child.stdout.readline(MAX_MESSAGE + 1):
                if len(line) > MAX_MESSAGE:
                    link.fault = IntegrationFailure(Code.TOO_LARGE, "the server sent a message too large")
                    break
                try:
                    message = types.jsonrpc_message_adapter.validate_json(
                        line.decode("utf-8", "replace"), by_name=False
                    )
                except ValueError:
                    link.ignored_lines += 1
                    continue
                asyncio.run_coroutine_threadsafe(inbox.send(SessionMessage(message)), loop).result()
        except (OSError, ValueError, RuntimeError, anyio.BrokenResourceError, anyio.ClosedResourceError):
            pass  # shutting down
        with suppress(RuntimeError):  # the loop is gone
            loop.call_soon_threadsafe(inbox.close)
            loop.call_soon_threadsafe(link.lost)

    def read_errors() -> None:
        with suppress(OSError, ValueError):
            line, skip = b"", False
            while piece := child.stderr.readline(4096):
                line = b"" if skip else line + piece
                ended = piece.endswith(b"\n")
                if ended or len(line) > MAX_LINE:
                    # Cleaned whole and then cut, so that no part of a secret is left at a border.
                    if line:
                        link.stderr.append(link.clean(line.decode("utf-8", "replace"))[:4096].rstrip())
                    line, skip = b"", not ended
            if line:
                link.stderr.append(link.clean(line.decode("utf-8", "replace"))[:4096].rstrip())

    def write(data: bytes) -> None:
        child.stdin.write(data)
        child.stdin.flush()

    async def write_input() -> None:
        nonlocal writing
        try:
            async for item in outbox:
                data = item.message.model_dump_json(by_alias=True, exclude_unset=True).encode() + b"\n"
                writing = True
                await anyio.to_thread.run_sync(write, data, abandon_on_cancel=True)
                writing = False
        except (OSError, ValueError, anyio.ClosedResourceError):
            inbox.close()
            link.lost()

    async def watch_exit() -> None:
        while child.poll() is None:
            await asyncio.sleep(0.05)
        end_tree()  # children it left behind may hold the pipes open

    threads = [threading.Thread(target=t, daemon=True) for t in (read_output, read_errors)]
    try:
        job = _job(child)
        if job:
            _kill_with_forge(job)
        if os.name == "nt":
            psutil.Process(child.pid).resume()
        link.pid = child.pid
        for thread in threads:
            thread.start()
        async with anyio.create_task_group() as group:
            group.start_soon(write_input)
            group.start_soon(watch_exit)
            try:
                yield read_stream, write_stream
            finally:
                with anyio.CancelScope(shield=True):
                    read_stream.close()
                    if not writing:  # closing under a blocked write would block too
                        with suppress(OSError):
                            child.stdin.close()
                        deadline = time.monotonic() + EXIT_GRACE_SECONDS
                        while child.poll() is None and time.monotonic() < deadline:
                            await asyncio.sleep(0.02)
                group.cancel_scope.cancel()
    finally:
        end_tree()
        with suppress(subprocess.TimeoutExpired):
            child.wait(timeout=5)
        for thread, pipe in zip(threads, (child.stdout, child.stderr), strict=True):
            if thread.ident:
                thread.join(timeout=0.5)
            if not thread.is_alive():
                pipe.close()
        if not writing:
            with suppress(OSError):
                child.stdin.close()
        outbox.close()
        link.dead = True


# ---- streamable HTTP


async def _lookup(host: str, port: int) -> list[str]:
    found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in found]


class _Capped(httpx2.AsyncByteStream):
    def __init__(self, inner, link: _Link, limit: int | None):
        self.inner, self.link, self.limit = inner, link, limit

    async def __aiter__(self):
        total = 0
        try:
            async for chunk in self.inner:
                total += len(chunk)
                if self.limit and total > self.limit:
                    self.link.fault = IntegrationFailure(Code.TOO_LARGE, "the server's answer is too large")
                    raise httpx2.StreamError("answer too large")
                yield chunk
        except httpx2.TransportError as e:  # the SDK survives a StreamError, not these
            raise httpx2.StreamError(type(e).__name__) from None

    async def aclose(self) -> None:
        await self.inner.aclose()


class _Guard(httpx2.AsyncBaseTransport):
    """Check every request's address and connect to the address that was checked, so DNS cannot change it.

    Failures become a 502 with the reason kept on the link: an exception would take the SDK's transport down.
    """

    def __init__(self, link: _Link, allow_local: bool, inner=None, resolve=_lookup):
        self.link, self.allow_local, self.resolve = link, allow_local, resolve
        self.inner = inner or httpx2.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        url, host = request.url, request.url.host
        try:
            found: list[str] = []
            if host not in LOCAL:
                try:
                    ipaddress.ip_address(host)
                except ValueError:
                    found = await self.resolve(host, url.port or 443)
            check_endpoint(str(url), allow_local=self.allow_local, resolve=lambda *_: found)
            if found:
                request = httpx2.Request(
                    request.method,
                    url.copy_with(host=found[0]),
                    headers=request.headers,  # Host stays the name
                    stream=request.stream,
                    extensions={**request.extensions, "sni_hostname": host},
                )
            response = await self.inner.handle_async_request(request)
        except IntegrationFailure as e:
            return self._fail(e)
        except (OSError, httpx2.TransportError) as e:
            return self._fail(
                IntegrationFailure(Code.NETWORK, f"{host} could not be reached ({type(e).__name__})")
            )
        status, location = response.status_code, response.headers.get("location")
        if status in (401, 403):
            self.link.fault = IntegrationFailure(
                Code.AUTH_REVOKED if self.link.secrets else Code.AUTH_REQUIRED,
                f"{host} refused the request ({status})",
            )
        elif status == 429:
            wait = response.headers.get("retry-after", "")
            self.link.fault = IntegrationFailure(
                Code.RATE_LIMIT, f"{host} is limiting requests",
                retry_after_seconds=float(wait) if wait.isdigit() else None,
            )  # fmt: skip
        elif 300 <= status < 400 and location:
            there, here = urlsplit(urljoin(str(url), location)), urlsplit(str(url))
            if (there.scheme, there.netloc) != (here.scheme, here.netloc):
                self.link.fault = IntegrationFailure(
                    Code.DENIED, f"{host} redirected to another origin; not followed"
                )
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            await response.aclose()
            return self._fail(IntegrationFailure(Code.MALFORMED, f"{host} compressed an answer unasked"))
        limit = None if request.method == "GET" else MAX_MESSAGE  # the GET stream lives as long as we do
        response.stream = _Capped(response.stream, self.link, limit)
        return response

    def _fail(self, failure: IntegrationFailure) -> httpx2.Response:
        self.link.fault = failure
        return httpx2.Response(502)

    async def aclose(self) -> None:
        await self.inner.aclose()


@asynccontextmanager
async def _http(url: str, headers: dict[str, str], timeout: float, allow_local: bool, link: _Link):
    async with httpx2.AsyncClient(
        transport=_Guard(link, allow_local),
        headers={**headers, "Accept-Encoding": "identity"},
        timeout=httpx2.Timeout(timeout, read=None),  # calls have their own timeout; streams stay open
        trust_env=False,  # a proxy would resolve names itself, past the address check
    ) as http:
        async with streamable_http_client(url, http_client=http, max_sse_event_size=MAX_MESSAGE) as streams:
            yield streams


# ---- what a server says is untrusted


def _plain(text: str, limit: int) -> str:
    return "".join(c for c in text[: limit * 2] if c == "\n" or unicodedata.category(c)[0] != "C")[:limit]


def _operation(integration_id: str, raw: Any, link: _Link) -> tuple[types.Tool, Operation]:
    tool = types.Tool.model_validate(raw, by_name=False)
    name = tool.name
    if not 0 < len(name) <= 128 or _plain(name, 128) != name or "\n" in name:
        raise ValueError("unusable name")
    if len(json.dumps(tool.input_schema)) > MAX_SCHEMA:
        raise ValueError("input schema too large")
    output = tool.output_schema
    if output is not None and len(json.dumps(output)) > MAX_SCHEMA:
        output = None
    for text in (name, tool.description or "", json.dumps(tool.input_schema), json.dumps(output)):
        # What only looks like a credential, such as an example in a description, is no reason to refuse.
        if link.mask(text) != text or link.redact(text) != redact_text(text):
            raise ValueError("it shows a credential")
    return tool, Operation(
        integration_id=integration_id,
        name=name,
        description=_plain(link.redact(tool.description or ""), MAX_DESCRIPTION),
        input_schema=tool.input_schema,
        output_schema=output,
    )


def _check_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> None:
    """Validate without fetching anything and without running the server's regular expressions.

    Python cannot interrupt a slow expression, so patterns are left for the server to check.
    """
    steps = 0
    base = validators.validator_for(schema, default=validators.Draft202012Validator)

    def counted(check):
        def step(validator, value, instance, parent):
            nonlocal steps
            steps += 1
            if steps > MAX_REFS:
                raise ValueError("too many references")
            yield from check(validator, value, instance, parent) or ()

        return step

    def skip(validator, value, instance, parent):
        return iter(())

    def additional(validator, value, instance, parent):
        if "patternProperties" not in parent:
            yield from base.VALIDATORS["additionalProperties"](validator, value, instance, parent) or ()

    replaced = {"pattern": skip, "patternProperties": skip, "unevaluatedProperties": skip}
    replaced["additionalProperties"] = additional
    for key in ("$ref", "$dynamicRef", "$recursiveRef"):
        if key in base.VALIDATORS:
            replaced[key] = counted(base.VALIDATORS[key])
    try:
        base.check_schema(schema)
        # An empty registry: a $ref resolves inside the schema or not at all.
        error = next(
            validators.extend(base, replaced)(schema, registry=Registry()).iter_errors(arguments), None
        )
    except Exception as e:  # anything a hostile schema can provoke
        raise IntegrationFailure(
            Code.INVALID_INPUT, f"the tool's input schema cannot be used ({type(e).__name__})"
        ) from None
    if error is not None:
        where = "/".join(str(p) for p in error.absolute_path) or "arguments"
        raise IntegrationFailure(Code.INVALID_INPUT, f"{where}: {error.message[:300]}")


def _block(block: Any) -> str:
    """A content block as text. Binary content is only named."""
    if isinstance(block, types.TextContent):
        return block.text
    if isinstance(block, types.ImageContent | types.AudioContent):
        return f"[{block.type} {block.mime_type}, {len(block.data) * 3 // 4} bytes left out]"
    if isinstance(block, types.ResourceLink):
        return f"[resource link: {block.uri}]"
    inner = block.resource if isinstance(block, types.EmbeddedResource) else block
    if isinstance(inner, types.TextResourceContents):
        return inner.text
    if isinstance(inner, types.BlobResourceContents):
        return f"[binary {inner.mime_type or 'data'}, {len(inner.blob) * 3 // 4} bytes left out]"
    return f"[{type(block).__name__} left out]"


def _bounded(text: str, data: Any, limit: int) -> tuple[str, Any, bool]:
    truncated = False
    if data is not None:
        encoded = json.dumps(data, ensure_ascii=False)
        if len(encoded.encode("utf-8", "replace")) + len(text.encode("utf-8", "replace")) > limit:
            text, data, truncated = text or encoded, None, True
    raw = text.encode("utf-8", "replace")
    if len(raw) > limit:
        text, truncated = raw[:limit].decode("utf-8", "ignore"), True
    return text, data, truncated


def _masked(link: _Link, data: Any) -> Any:
    if data is None or not link.secrets:
        return data
    text = json.dumps(data, ensure_ascii=False)
    for secret in link.secrets:
        text = text.replace(json.dumps(secret, ensure_ascii=False)[1:-1], "[redacted]")
    return json.loads(text)


def _leaf(error: BaseException) -> BaseException:
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    return error


class McpServerClient:
    """One MCP server. A connection is owned by one background task; calls may come from any task."""

    def __init__(
        self,
        definition: IntegrationDefinition,
        resolve: Callable[[dict[str, str]], dict[str, str]],
        redact: Callable[[str], str] = redact_text,
        on_change: Callable[[list[Operation]], None] = lambda found: None,
    ):
        self.definition = definition
        self.integration_id = definition.id
        self._resolve = resolve
        self._redact = redact
        self._on_change = on_change  # told what the server offers now, when a reviewed tool differs
        self._lock = asyncio.Lock()
        self._link: _Link | None = None
        self._connects = 0
        self._connected_at: datetime | None = None
        self._used_at: datetime | None = None
        self._last_error = ""
        self._skipped: list[str] = []

    # ---- connection

    async def connect(self) -> McpCapabilities:
        link = await self._ensure()
        client = link.client
        offered, info = client.server_capabilities, client.server_info
        return McpCapabilities(
            protocol_version=client.protocol_version,
            server_name=_plain(link.mask(info.name), 200) if info else "",
            server_version=_plain(link.mask(info.version), 100) if info else "",
            tools=offered.tools is not None,
            resources=offered.resources is not None,
            prompts=offered.prompts is not None,
        )

    async def _ensure(self) -> _Link:
        async with self._lock:
            try:  # a revoked or expired credential also ends a connection that is already open
                values = self._values()
            except IntegrationFailure:
                await self._drop()
                raise
            if self._link and not self._link.dead and self._link.values == values:
                return self._link
            await self._drop()
            for attempt in range(1, CONNECT_TRIES + 1):
                try:
                    return await self._open()
                except IntegrationFailure as e:
                    self._last_error = e.error.message
                    if attempt == CONNECT_TRIES or not e.error.retryable:
                        raise
                    await asyncio.sleep(BACKOFF_SECONDS * attempt)

    async def _open(self) -> _Link:
        link = _Link(self._redact)
        ready = asyncio.get_running_loop().create_future()
        link.task = asyncio.create_task(self._serve(link, ready))
        limit = float(
            self.definition.settings.get(
                "connect_timeout_seconds", min(self.definition.timeout_seconds, 30.0)
            )
        )
        try:
            done, _ = await asyncio.wait({ready}, timeout=limit)
            if done:
                ready.result()
                self._link = link
                self._connects += 1
                self._connected_at = utcnow()
                return link
            failure = link.take_fault() or IntegrationFailure(
                Code.TIMEOUT, f"no handshake within {limit:g} seconds"
            )
        except IntegrationFailure as e:
            failure = e
        except BaseException:
            await self._stop(link)
            raise
        await self._stop(link)
        if link.stderr:
            failure.error.details["stderr"] = list(link.stderr)[-5:]
        raise failure

    async def _serve(self, link: _Link, ready: asyncio.Future) -> None:
        """Own the connection: its cancel scopes are entered and left here, and nowhere else."""

        async def heard(message: Any) -> None:
            if isinstance(message, types.ToolListChangedNotification):
                link.changes += 1
                link.tools = None

        try:
            async with Client(self._transport(link), cache=None, message_handler=heard) as client:
                link.client = client
                if not ready.done():
                    ready.set_result(None)
                async with anyio.create_task_group() as group:
                    group.start_soon(self._listen, link)
                    await link.stop.wait()
                    group.cancel_scope.cancel()
        except Exception as e:
            error = _leaf(e)
            if isinstance(error, IntegrationFailure):
                failure = error
            else:
                failure = link.take_fault() or IntegrationFailure(
                    Code.DISCONNECTED, link.clean(f"the server connection failed: {error}")[:500]
                )
            self._last_error = failure.error.message
            if not ready.done():
                ready.set_exception(failure)
        finally:
            link.dead = True
            if not ready.done():
                ready.cancel()

    async def _listen(self, link: _Link) -> None:
        """Newer protocol versions announce a changed tool list only to a subscriber."""
        offered = link.client.server_capabilities.tools
        if not offered or not offered.list_changed:
            return
        try:
            async with link.client.listen(tools_list_changed=True) as events:
                async for _ in events:
                    link.changes += 1
                    link.tools = None
        except Exception:  # an older protocol, which sends notifications by itself, or a lost stream
            return

    def _wanted(self) -> dict[str, str]:
        d = self.definition
        return dict(d.environment if d.transport == "stdio" else d.headers)

    def _values(self) -> dict[str, str]:
        return self._resolve(self._wanted())

    def _transport(self, link: _Link):
        definition = self.definition
        wanted, values = self._wanted(), self._values()
        link.values = values
        secrets = {values[k] for k, v in wanted.items() if v.startswith("secretref://")}
        secrets |= {s.split(" ", 1)[1] for s in secrets if s.lower().startswith(("bearer ", "token "))}
        # Also as a server may repeat it in an address or a header.
        for s in [s for s in secrets if len(s) >= 4]:
            secrets |= {quote(s, safe=""), json.dumps(s)[1:-1], b64encode(s.encode()).decode().rstrip("=")}
        link.secrets = sorted((s for s in secrets if len(s) >= 4), key=len, reverse=True)
        if definition.transport == "stdio" and definition.command:
            cwd = str(definition.settings.get("cwd") or Path.home())
            return _stdio(_launch(definition.command), clean_env(values), cwd, link)
        if definition.transport == "streamable_http" and definition.endpoint:
            allow_local = definition.settings.get("local") is True
            check_endpoint(definition.endpoint, allow_local=allow_local, resolve=None)
            return _http(definition.endpoint, values, definition.timeout_seconds, allow_local, link)
        raise IntegrationFailure(Code.INVALID_INPUT, f"{definition.id}: no usable transport is defined")

    async def _stop(self, link: _Link) -> None:
        if not link.task:
            return
        link.stop.set()
        if link.client is None:  # still shaking hands
            link.task.cancel()
        done, _ = await asyncio.wait({link.task}, timeout=10)
        if not done:
            link.task.cancel()
            await asyncio.wait({link.task}, timeout=10)

    async def _drop(self) -> None:
        if link := self._link:
            await self._stop(link)
            self._link = None

    async def close(self) -> None:
        async with self._lock:
            await self._drop()

    # ---- requests

    async def _request(self, link: _Link, send: Callable[[], Any], timeout: float) -> Any:
        """Send once. A request whose outcome is unknown is never sent again."""
        try:
            with anyio.fail_after(timeout + 5):  # the SDK's own timeout does not cover a blocked write
                result = await send()
        except TimeoutError:
            link.lost()
            raise self._failed(IntegrationFailure(Code.TIMEOUT, "the server stopped reading")) from None
        except MCPError as e:
            raise self._failed(self._explain(link, e, timeout)) from None
        except (ValidationError, RuntimeError, ValueError) as e:
            fault = link.take_fault() or IntegrationFailure(
                Code.MALFORMED, f"the server's answer has the wrong shape ({type(e).__name__})"
            )
            raise self._failed(fault) from None
        link.fault = None
        self._used_at = utcnow()
        return result

    def _explain(self, link: _Link, error: MCPError, timeout: float) -> IntegrationFailure:
        if error.code == types.REQUEST_TIMEOUT:
            return IntegrationFailure(Code.TIMEOUT, f"no answer within {timeout:g} seconds")
        fault = link.take_fault()
        ended = error.code == types.CONNECTION_CLOSED or error.message == "Session terminated"
        if ended:
            link.lost()
        if fault:
            return fault
        if ended:
            return IntegrationFailure(Code.DISCONNECTED, "the connection to the server was lost")
        codes = {types.INVALID_PARAMS: Code.INVALID_INPUT, types.METHOD_NOT_FOUND: Code.UNKNOWN_OPERATION}
        return IntegrationFailure(codes.get(error.code, Code.PROVIDER), link.clean(error.message)[:500])

    def _failed(self, failure: IntegrationFailure) -> IntegrationFailure:
        self._last_error = failure.error.message
        return failure

    async def _page(self, link: _Link, method: str, cursor: str | None) -> dict[str, Any]:
        """A listing as sent, so that one malformed entry does not lose the others."""
        session = link.client.session
        data: dict[str, Any] = {"method": method, "params": {"cursor": cursor} if cursor else {}}
        options: dict[str, Any] = {"timeout": self.definition.timeout_seconds}
        session._stamp(data, options)
        return await self._request(
            link,
            lambda: session._dispatcher.send_raw_request(method, data["params"] or None, options),
            self.definition.timeout_seconds,
        )

    async def _list(self, link: _Link, method: str, key: str) -> list[Any]:
        items: list[Any] = []
        cursor, seen = None, set()
        for _ in range(MAX_PAGES):
            page = await self._page(link, method, cursor)
            if not isinstance(page.get(key), list):
                raise self._failed(IntegrationFailure(Code.MALFORMED, f"{method} returned no list"))
            items += page[key][: MAX_ITEMS - len(items)]
            cursor = page.get("nextCursor")
            if not isinstance(cursor, str) or cursor in seen or len(items) >= MAX_ITEMS:
                break
            seen.add(cursor)
        return items

    async def operations(self) -> list[Operation]:
        link = await self._ensure()
        if link.tools is not None:
            return list(link.tools)
        if link.client.server_capabilities.tools is None:
            return []
        changes = link.changes
        operations: dict[str, Operation] = {}
        tools, skipped = [], []
        for raw in await self._list(link, "tools/list", "tools"):
            try:
                tool, operation = _operation(self.integration_id, raw, link)
                if operation.name in operations:
                    raise ValueError("listed twice")
            except (ValueError, RecursionError) as e:
                name = str(raw.get("name") if isinstance(raw, dict) else raw)
                reason = "wrong shape" if isinstance(e, ValidationError) else str(e)[:100]
                skipped.append(link.clean(f"{_plain(name, 60)}: {reason}"))
                continue
            operations[operation.name] = operation
            tools.append(tool)
        # Lets the SDK mirror arguments into headers, where a server asks for that.
        listing = types.ListToolsResult(tools=tools)
        kept = {t.name for t in link.client.session._absorb_tool_listing(listing, complete=True).tools}
        self._skipped = skipped[:20]
        found = [o for o in operations.values() if o.name in kept]
        if changes == link.changes:
            link.tools = found
        return list(found)

    async def invoke(self, operation: str, arguments: dict[str, Any], context: CallContext) -> ToolResult:
        began = time.monotonic()
        known = {o.name: o for o in await self.operations()}
        if operation not in known:
            raise IntegrationFailure(
                Code.UNKNOWN_OPERATION, f"{self.integration_id} has no tool {_plain(operation, 100)}"
            )
        if context.schema_hash and known[operation].schema_hash != context.schema_hash:
            self._on_change(list(known.values()))
            raise IntegrationFailure(
                Code.DENIED,
                f"{self.integration_id} changed {_plain(operation, 100)} after you reviewed it, so it was not called",
                remediation=f"Read it again: forge mcp review {self.integration_id}",
            )
        _check_arguments(known[operation].input_schema, arguments)
        link = await self._ensure()
        request = types.CallToolRequest(
            params=types.CallToolRequestParams(name=operation, arguments=arguments)
        )
        result = await self._request(
            link,
            lambda: link.client.session.send_request(
                request, _CALL_RESULT, request_read_timeout_seconds=context.timeout_seconds
            ),
            context.timeout_seconds,
        )
        if not isinstance(result, types.CallToolResult):
            raise self._failed(
                IntegrationFailure(Code.PROVIDER, "the server asked for input, which FORGE does not give")
            )
        text = link.mask("\n".join(_block(b) for b in result.content))
        text, data, truncated = _bounded(
            text, _masked(link, result.structured_content), context.max_result_bytes
        )
        failure = None
        if result.is_error:
            failure = IntegrationFailure(Code.PROVIDER, link.clean(text[:500]) or "the tool failed").error
        return ToolResult(
            status=ToolStatus.FAILED if result.is_error else ToolStatus.SUCCEEDED,
            text=text,
            data=data,
            error=failure,
            truncated=truncated,
            latency_ms=int((time.monotonic() - began) * 1000),
            correlation_id=context.correlation_id,
        )

    async def resources(self) -> list[McpResource]:
        link = await self._ensure()
        if link.client.server_capabilities.resources is None:
            return []
        found = []
        for raw in await self._list(link, "resources/list", "resources"):
            with suppress(ValueError):
                item = types.Resource.model_validate(raw, by_name=False)
                if len(str(item.uri)) <= 2000:
                    found.append(
                        McpResource(
                            uri=str(item.uri),
                            name=_plain(link.mask(item.name), 200),
                            description=_plain(link.mask(item.description or ""), MAX_DESCRIPTION),
                            mime_type=_plain(item.mime_type, 100) if item.mime_type else None,
                        )
                    )
        return found

    async def prompts(self) -> list[McpPrompt]:
        link = await self._ensure()
        if link.client.server_capabilities.prompts is None:
            return []
        found = []
        for raw in await self._list(link, "prompts/list", "prompts"):
            with suppress(ValueError):
                item = types.Prompt.model_validate(raw, by_name=False)
                found.append(
                    McpPrompt(
                        name=_plain(link.mask(item.name), 200),
                        description=_plain(link.mask(item.description or ""), MAX_DESCRIPTION),
                    )
                )
        return found

    async def read_resource(self, uri: str, context: CallContext | None = None) -> ToolResult:
        began = time.monotonic()
        link = await self._ensure()
        timeout = context.timeout_seconds if context else self.definition.timeout_seconds
        limit = context.max_result_bytes if context else self.definition.max_result_bytes
        result = await self._request(
            link,
            lambda: link.client.session.send_request(
                types.ReadResourceRequest(params=types.ReadResourceRequestParams(uri=uri)),
                types.ReadResourceResult,
                request_read_timeout_seconds=timeout,
            ),
            timeout,
        )
        text, _, truncated = _bounded(link.mask("\n".join(_block(c) for c in result.contents)), None, limit)
        return ToolResult(
            status=ToolStatus.SUCCEEDED,
            text=text,
            truncated=truncated,
            latency_ms=int((time.monotonic() - began) * 1000),
            correlation_id=context.correlation_id if context else "",
        )

    # ---- health

    async def health(self) -> Health:
        began = time.monotonic()
        try:
            link = await self._ensure()
            session = link.client.session
            version = link.client.protocol_version
            if version in types.version.HANDSHAKE_PROTOCOL_VERSIONS:
                timeout = min(self.definition.timeout_seconds, 15)
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")  # ping is deprecated only for newer versions
                    await self._request(
                        link,
                        lambda: session.send_request(
                            types.PingRequest(), types.EmptyResult, request_read_timeout_seconds=timeout
                        ),
                        timeout,
                    )
            elif link.client.server_capabilities.tools is not None:
                await self._page(link, "tools/list", None)
        except IntegrationFailure as e:
            auth = e.error.code in (Code.AUTH_REQUIRED, Code.AUTH_EXPIRED, Code.AUTH_REVOKED)
            state = HealthState.AUTH_REQUIRED if auth else HealthState.DISCONNECTED
            if e.error.code in (Code.RATE_LIMIT, Code.TIMEOUT, Code.PROVIDER, Code.MALFORMED):
                state = HealthState.DEGRADED
            return Health(state=state, detail=e.error.message, error=e.error)
        info = link.client.server_info
        return Health(
            state=HealthState.HEALTHY,
            latency_ms=int((time.monotonic() - began) * 1000),
            version=_plain(link.mask(info.version), 100) if info else None,
            protocol_version=version,
        )

    def diagnostics(self) -> dict[str, Any]:
        link = self._link
        alive = bool(link and not link.dead)
        return {
            "state": "connected" if alive else "disconnected",
            "transport": self.definition.transport,
            "protocol_version": link.client.protocol_version if alive else None,
            "pid": link.pid if alive else None,
            "connected_at": self._connected_at,
            "used_at": self._used_at,
            "reconnects": max(0, self._connects - 1),
            "last_error": self._redact(self._last_error),
            "skipped_tools": list(self._skipped),
            "ignored_lines": link.ignored_lines if link else 0,
            "stderr": "\n".join(link.stderr) if link else "",
        }
