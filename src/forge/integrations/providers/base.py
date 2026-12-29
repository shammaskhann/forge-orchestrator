"""What every model provider shares: the key, requests, streams, cancellation and checking the answer.

A tool a model asks for is only handed back. Nothing here runs it.
"""

import asyncio
import contextlib
import json
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator
from referencing import Registry

from ...contract import Usage
from .. import http
from ..contract import (
    FinishReason,
    Health,
    HealthState,
    IntegrationDefinition,
    IntegrationFailure,
    ModelChunk,
    ModelInfo,
    ModelRequest,
    ModelResponse,
    SecretStatus,
    SecretStore,
    ToolRequest,
)
from ..contract import IntegrationErrorCode as Code
from ..endpoints import check_endpoint

MAX_ANSWER = 8 * http.MAX_BYTES
_OVERFLOW = re.compile(r"prompt is too long|context[_ ](length|window|size)|maximum context")
_QUOTA = re.compile(r"quota|spend limit|spending limit|usage limit|credit balance")
# What an error inside a stream means, by the code or type the service gives it.
_STREAM_ERRORS = {
    "overloaded_error": Code.NETWORK,
    "rate_limit_error": Code.RATE_LIMIT,
    "rate_limit_exceeded": Code.RATE_LIMIT,
    "insufficient_quota": Code.RATE_LIMIT,
    "timeout_error": Code.TIMEOUT,
    "authentication_error": Code.AUTH_REVOKED,
    "permission_error": Code.DENIED,
    "invalid_request_error": Code.INVALID_INPUT,
    "context_length_exceeded": Code.TOO_LARGE,
}

Cancelled = Callable[[], bool]


def _never() -> bool:
    return False


@dataclass
class Answer:
    """What an adapter read from the provider, before it is checked."""

    finish_reason: FinishReason
    model: str = ""
    text: str = ""
    tool_calls: list[tuple[str, str, Any]] = field(default_factory=list)  # id, name, arguments
    usage: Usage = field(default_factory=Usage)


def count(value: Any) -> int | None:
    """A token count as reported, or None. Nothing is made up."""
    return value if type(value) is int and value >= 0 else None


def usage(read: int | None, made: int | None, cached: int | None) -> Usage:
    known = any(v is not None for v in (read, made, cached))
    return Usage(
        input_tokens=read, output_tokens=made, cached_tokens=cached,
        usage_source="provider" if known else "unavailable",
    )  # fmt: skip


def malformed(why: str, **details: Any) -> IntegrationFailure:
    return IntegrationFailure(Code.MALFORMED, why, **details)


@contextlib.contextmanager
def reading():
    """An answer in an unexpected shape is a MALFORMED failure, not a bug."""
    wrong = False
    try:
        yield
    except (KeyError, IndexError, TypeError, AttributeError, ValueError):
        wrong = True
    if wrong:  # raised out here so that the answer is not attached
        raise malformed("the answer is not in the expected shape")


async def _unless(cancelled: Cancelled, work: Awaitable) -> Any:
    """The result of `work`, unless the caller cancels first."""
    task = asyncio.ensure_future(work)
    try:
        while not cancelled():
            done, _ = await asyncio.wait({task}, timeout=0.05)
            if done:
                return task.result()
        raise IntegrationFailure(Code.CANCELLED, "cancelled")
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task


def _refine(failure: IntegrationFailure) -> None:
    """Tell apart what one status code stands for."""
    error = failure.error
    said = error.message.lower()
    if error.code in (Code.INVALID_INPUT, Code.TOO_LARGE) and _OVERFLOW.search(said):
        error.code, error.details = Code.TOO_LARGE, error.details | {"reason": "context_overflow"}
    elif error.code == Code.RATE_LIMIT and _QUOTA.search(said):
        error.retryable, error.details = False, error.details | {"reason": "quota"}


class ModelProvider:
    """Implements contract.ModelProviderAdapter. A subclass says how one API is spoken."""

    default_endpoint = ""
    chat_path = ""
    models_path = ""
    request_id_header = "x-request-id"

    def __init__(self, definition: IntegrationDefinition, store: SecretStore):
        self.provider_id, self.store = definition.id, store
        self.auth_ref = definition.auth_ref
        self.settings = definition.settings
        self.allow_local = definition.settings.get("local") is True
        self.timeout = min(definition.timeout_seconds, 30)  # for health and lists
        self.base_url = (definition.endpoint or self.default_endpoint).rstrip("/")
        check_endpoint(self.base_url, allow_local=self.allow_local, resolve=None)
        parts = urlsplit(self.base_url)
        if parts.query or parts.fragment:
            raise IntegrationFailure(Code.INVALID_INPUT, "the endpoint must not carry a query")
        self.declared = list(definition.models)
        self._models = list(definition.models)
        self._closed = False

    # ---- what a subclass says

    def headers(self, key: str | None) -> dict[str, str]:
        raise NotImplementedError

    def body(self, request: ModelRequest, stream: bool) -> dict[str, Any]:
        raise NotImplementedError

    def parse(self, data: Any) -> Answer:
        raise NotImplementedError

    def parse_stream(self, events: AsyncIterator[dict]) -> AsyncIterator[str | Answer]:
        """Pieces of text, then one Answer, only if the provider said that the answer is complete."""
        raise NotImplementedError

    async def fetch_models(self) -> list[dict[str, Any]]:
        """The ModelInfo fields the provider reports, one dict for each model."""
        raise NotImplementedError

    # ---- requests

    def _headers(self) -> dict[str, str]:
        """The key is read just before each request and not kept. A local server needs none."""
        if self._closed:
            raise IntegrationFailure(Code.DISCONNECTED, f"{self.provider_id} is closed")
        key = None
        if self.auth_ref and not (
            self.allow_local and self.store.info(self.auth_ref).status == SecretStatus.MISSING
        ):
            key = self.store.reveal(self.auth_ref)
        return {"User-Agent": "forge", **self.headers(key)}

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        response = await http.request(
            "GET", self.base_url + path, headers=self._headers(), params=params,
            allow_local=self.allow_local, timeout=self.timeout, max_bytes=MAX_ANSWER, redact=self.store.redact,
        )  # fmt: skip
        return response.json()

    async def _events(self, body: dict, timeout: float) -> AsyncIterator[dict]:
        """The JSON of each server-sent event. An event cut off before its empty line is dropped."""
        lines = http.sse_lines(
            "POST", self.base_url + self.chat_path, headers=self._headers(), json=body,
            allow_local=self.allow_local, timeout=timeout, redact=self.store.redact,
        )  # fmt: skip
        data: list[str] = []
        async with contextlib.aclosing(lines):
            async for line in lines:
                if line.startswith("data:"):
                    data.append(line[5:].removeprefix(" "))
                elif not line and data:
                    text, data = "\n".join(data), []
                    if text == "[DONE]":
                        return
                    with reading():
                        event = json.loads(text)
                        error = event.get("error")
                    if error:
                        raise self._stream_error(error)
                    yield event

    def _stream_error(self, error: Any) -> IntegrationFailure:
        error = error if isinstance(error, dict) else {"message": str(error)}
        kind = next((k for k in (error.get("code"), error.get("type")) if k in _STREAM_ERRORS), None)
        said = " ".join(self.store.redact(str(error.get("message") or "")).split())[: http.MAX_MESSAGE]
        failure = IntegrationFailure(_STREAM_ERRORS.get(kind, Code.PROVIDER), f"the stream failed: {said}")
        if kind in (None, "overloaded_error", "api_error", "server_error"):
            failure.error.retryable = True
        return failure

    # ---- the answer

    def _check(self, request: ModelRequest) -> None:
        """Before any token is spent."""
        if request.json_schema is None:
            return
        try:
            Draft202012Validator.check_schema(request.json_schema)
            return
        except Exception:
            pass
        raise IntegrationFailure(Code.INVALID_INPUT, "json_schema is not a valid JSON schema")

    def _response(
        self, request: ModelRequest, answer: Answer, started: float, request_id: str | None
    ) -> ModelResponse:
        finish, tools = answer.finish_reason, []
        # kept in a failure, so that the tokens of an unusable answer can still be recorded
        seen = {"usage": answer.usage.model_dump(), "finish_reason": finish}
        if finish == "tool_use":  # calls of a cut-off or refused answer are left out: they may be incomplete
            for number, (id, name, arguments) in enumerate(answer.tool_calls):
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments or "{}")
                    except (ValueError, RecursionError):
                        arguments = None
                if not isinstance(arguments, dict) or not isinstance(name, str) or not name:
                    raise malformed("the model asked for a tool in a way that cannot be read", **seen)
                tools.append(ToolRequest(id=str(id or f"call_{number}"), name=name, arguments=arguments))
        structured = None
        if request.json_schema is not None and finish == "stop":
            structured = self._structured(answer.text, request.json_schema, seen)
        return ModelResponse(
            provider_id=self.provider_id,
            model=self.store.redact(answer.model[:200]) or request.model,
            text=answer.text,
            structured=structured,
            tool_requests=tools,
            finish_reason=finish,
            usage=answer.usage,
            provider_request_id=request_id and self.store.redact(request_id[:200]),
            latency_ms=int((time.monotonic() - started) * 1000),
            correlation_id=request.correlation_id,
        )

    def _structured(self, text: str, schema: dict, seen: dict) -> Any:
        try:
            value = json.loads(text)
        except (ValueError, RecursionError):
            value, why = None, "it is not JSON"
        else:
            why = ""
        if not why:
            try:  # an empty registry: a schema cannot make us fetch anything
                error = next(Draft202012Validator(schema, registry=Registry()).iter_errors(value), None)
            except Exception:
                raise IntegrationFailure(
                    Code.INVALID_INPUT, "json_schema cannot be checked", **seen
                ) from None
            if error is None:
                return value
            why = f"'{error.validator}' fails at {error.json_path}"[:200]
        raise malformed(f"the answer does not fit the schema: {self.store.redact(why)}", **seen)

    async def complete(self, request: ModelRequest, cancelled: Cancelled = _never) -> ModelResponse:
        started = time.monotonic()
        try:
            self._check(request)
            response = await _unless(cancelled, self._post(request))
            with reading():
                answer = self.parse(response.json())
            return self._response(request, answer, started, response.headers.get(self.request_id_header))
        except IntegrationFailure as e:
            _refine(e)
            raise

    async def _post(self, request: ModelRequest) -> http.Response:
        return await http.request(
            "POST", self.base_url + self.chat_path, headers=self._headers(), json=self.body(request, False),
            allow_local=self.allow_local, timeout=request.timeout_seconds, max_bytes=MAX_ANSWER,
            redact=self.store.redact,
        )  # fmt: skip

    async def stream(self, request: ModelRequest, cancelled: Cancelled = _never) -> AsyncIterator[ModelChunk]:
        """Text chunks are unfinished until the last chunk, with `response`, has arrived."""
        started = time.monotonic()
        try:
            self._check(request)
            events = self._events(self.body(request, True), request.timeout_seconds)
            pieces = self.parse_stream(events)
            async with contextlib.aclosing(events), contextlib.aclosing(pieces):
                while True:
                    with reading():
                        piece = await _unless(cancelled, anext(pieces, None))
                    if piece is None:
                        raise IntegrationFailure(
                            Code.DISCONNECTED, "the stream ended before the answer was complete"
                        )
                    if isinstance(piece, Answer):
                        break
                    yield ModelChunk(text=piece)
            yield ModelChunk(response=self._response(request, piece, started, None))
        except IntegrationFailure as e:
            _refine(e)
            raise

    # ---- models and health

    def models(self) -> list[ModelInfo]:
        """The definition's models, or what `list_models` last found."""
        return list(self._models)

    async def list_models(self) -> list[ModelInfo]:
        """Ask the provider. What the definition says wins; what nobody says stays unknown."""
        declared = {m.id: m for m in self.declared}
        with reading():
            found = {}
            for read in await self.fetch_models():
                mine = declared.get(read["id"])
                if mine:
                    said = mine.model_dump(exclude_unset=True, exclude_none=True)
                    read = read | {k: v for k, v in said.items() if v != "unknown"}
                found[read["id"]] = ModelInfo.model_validate(read)
        self._models = list((declared | found).values())
        return self.models()

    async def health(self) -> Health:
        """Reads the model list, which costs no tokens."""
        started = time.monotonic()
        state, detail, error = HealthState.HEALTHY, "", None
        try:
            await self.fetch_models()
        except IntegrationFailure as e:
            error, detail = e.error, e.error.message
            if error.code in (Code.AUTH_REQUIRED, Code.AUTH_EXPIRED, Code.AUTH_REVOKED):
                state = HealthState.AUTH_REQUIRED
            elif error.code in (Code.NETWORK, Code.TIMEOUT, Code.DISCONNECTED):
                state = HealthState.DISCONNECTED
            else:
                state = HealthState.DEGRADED
        except (KeyError, TypeError, AttributeError, ValueError):
            state, detail = HealthState.DEGRADED, "the model list is not in the expected shape"
        return Health(
            state=state, detail=detail, error=error, latency_ms=int((time.monotonic() - started) * 1000)
        )

    async def close(self) -> None:
        """Nothing is kept open between calls."""
        self._closed = True
