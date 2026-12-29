import asyncio
import sys
import threading

import pytest
from fake_models import chat, message, serve, sse

from forge.db import DB
from forge.integrations import usage
from forge.integrations.contract import (
    ChatMessage,
    HealthState,
    IntegrationDefinition,
    IntegrationFailure,
    ModelInfo,
    ModelRequest,
    Support,
    ToolDefinition,
    ToolRequest,
)
from forge.integrations.contract import IntegrationErrorCode as Code
from forge.integrations.providers import KNOWN, create
from forge.integrations.secrets import WindowsSecretStore

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows only")

REF = "secretref://models/key"
KEY = "sk-" + "FAKEfake0123456789" * 2
BOTH = ["openai_compatible", "anthropic"]
SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
TOOL = ToolDefinition(name="read", description="Read", input_schema={"type": "object"})


@pytest.fixture
def server():
    server = serve()
    yield server
    server.release.set()
    server.shutdown()
    server.server_close()


@pytest.fixture
def store(tmp_path):
    store = WindowsSecretStore(DB(tmp_path / "forge.db"), tmp_path / "secrets")
    store.put(REF, KEY)
    return store


@pytest.fixture
def make(server, store):
    server.key = KEY

    def make(adapter, **more):
        fields = {"id": "p", "kind": "model_provider", "adapter": adapter, "auth_ref": REF}
        return create(
            IntegrationDefinition(**fields | {"endpoint": server.url, "settings": {"local": True}} | more),
            store,
        )

    return make


def ask(**more):
    return ModelRequest(**{"model": "m", "messages": [ChatMessage(role="user", content="Hi")]} | more)


def complete(provider, **more):
    return asyncio.run(provider.complete(ask(**more)))


def streamed(provider, **more):
    """(chunks, failure or None)"""

    async def run():
        chunks = []
        try:
            async for chunk in provider.stream(ask(**more)):
                chunks.append(chunk)
        except IntegrationFailure as e:
            return chunks, e.error
        return chunks, None

    return asyncio.run(run())


def failure(call, *args, **more):
    with pytest.raises(IntegrationFailure) as caught:
        call(*args, **more)
    assert KEY not in str(caught.value.error.model_dump()) + str(caught.value)
    assert caught.value.__context__ is None or KEY not in str(caught.value.__context__)
    return caught.value.error


def answer(adapter, text="Hello", stop=None, used=None):
    if adapter == "anthropic":
        return message({"type": "text", "text": text}, stop=stop or "end_turn", usage=used)
    return chat(text, stop or "stop", used)


def stream_body(adapter, *pieces, stop=None, used=True):
    """A whole stream that says `pieces`."""
    if adapter == "anthropic":
        start = {"model": "claude-test-1", "usage": {"input_tokens": 7, "output_tokens": 1} if used else {}}
        deltas = [
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": p}}
            for p in pieces
        ]
        end = {"type": "message_delta", "delta": {"stop_reason": stop or "end_turn"}}
        if used:
            end["usage"] = {"output_tokens": 5}
        return sse({"type": "message_start", "message": start}, {"type": "ping"}, *deltas, end,
                   {"type": "message_stop"})  # fmt: skip
    deltas = [{"model": "local-model-v1", "choices": [{"delta": {"content": p}}]} for p in pieces]
    end = {"choices": [{"delta": {}, "finish_reason": stop or "stop"}]}
    last = [{"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 5}}] if used else []
    return sse(*deltas, end, *last, "data: [DONE]\n\n")


def test_adapter_names_fit_the_definitions():
    assert sorted(KNOWN) == sorted(BOTH)


def test_unknown_adapter(store):
    definition = IntegrationDefinition(id="p", kind="model_provider", adapter="other")
    assert failure(create, definition, store).code == Code.INVALID_INPUT


def test_openai_request_and_answer(server, make):
    used = {"prompt_tokens": 10, "completion_tokens": 3, "prompt_tokens_details": {"cached_tokens": 4}}
    server.answers = [(200, chat(usage=used), {"x-request-id": "req_1"})]
    history = [
        ChatMessage(role="user", content="Hi"),
        ChatMessage(role="assistant", tool_requests=[ToolRequest(id="c1", name="read", arguments={"a": 1})]),
        ChatMessage(role="tool", content="done", tool_request_id="c1"),
    ]
    got = complete(
        make("openai_compatible"), system="S", messages=history, tools=[TOOL], temperature=0.2,
        max_output_tokens=9,
    )  # fmt: skip
    assert (got.text, got.finish_reason, got.model, got.provider_request_id) == (
        "Hello", "stop", "local-model-v1", "req_1",
    )  # fmt: skip
    assert (got.usage.input_tokens, got.usage.output_tokens, got.usage.cached_tokens) == (6, 3, 4)
    sent = server.requests[0]
    assert sent["path"] == "/chat/completions" and sent["headers"]["authorization"] == f"Bearer {KEY}"
    body = sent["json"]
    assert [m["role"] for m in body["messages"]] == ["system", "user", "assistant", "tool"]
    assert body["messages"][2]["tool_calls"][0]["function"] == {"name": "read", "arguments": '{"a": 1}'}
    assert body["messages"][3]["tool_call_id"] == "c1"
    assert body["tools"][0]["function"]["parameters"] == {"type": "object"}
    assert (body["max_tokens"], body["temperature"]) == (9, 0.2) and "stream" not in body


def test_anthropic_request_and_answer(server, make):
    used = {"input_tokens": 10, "output_tokens": 3, "cache_read_input_tokens": 4}
    server.answers = [(200, message(usage=used), {"request-id": "req_1"})]
    calls = [ToolRequest(id=i, name="read", arguments={}) for i in ("t1", "t2")]
    history = [
        ChatMessage(role="user", content="Hi"),
        ChatMessage(role="assistant", content="Looking", tool_requests=calls),
        ChatMessage(role="tool", content="one", tool_request_id="t1"),
        ChatMessage(role="tool", content="two", tool_request_id="t2"),
    ]
    got = complete(make("anthropic"), system="S", messages=history, tools=[TOOL], json_schema=None)
    assert (got.text, got.finish_reason, got.provider_request_id) == ("Hello", "stop", "req_1")
    assert (got.usage.input_tokens, got.usage.output_tokens, got.usage.cached_tokens) == (10, 3, 4)
    sent = server.requests[0]
    assert sent["path"] == "/v1/messages" and sent["headers"]["x-api-key"] == KEY
    assert sent["headers"]["anthropic-version"] == "2026-10-21"
    body = sent["json"]
    assert body["system"] == "S" and body["max_tokens"] == 4096 and body["tools"][0]["name"] == "read"
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "user"]
    assert [b["type"] for b in body["messages"][1]["content"]] == ["text", "tool_use", "tool_use"]
    assert [b["tool_use_id"] for b in body["messages"][2]["content"]] == ["t1", "t2"]


def test_anthropic_takes_no_temperature(server, make):
    assert failure(complete, make("anthropic"), temperature=0.5).code == Code.INVALID_INPUT
    assert not server.requests


@pytest.mark.parametrize("adapter", BOTH)
def test_missing_usage_stays_unknown(server, make, adapter, tmp_path):
    server.answers = [(200, answer(adapter), {})]
    got = complete(make(adapter))
    assert got.usage.usage_source == "unavailable"
    assert (got.usage.input_tokens, got.usage.output_tokens, got.usage.cached_tokens) == (None, None, None)
    server.answers = [(200, stream_body(adapter, "a", used=False), {})]
    chunks, error = streamed(make(adapter))
    assert error is None and chunks[-1].response.usage == got.usage
    db = DB(tmp_path / "usage.db")
    usage.record_model_call(db, chunks[-1].response)
    assert db.one("SELECT input_tokens FROM model_calls")["input_tokens"] is None


@pytest.mark.parametrize("adapter", BOTH)
def test_stream(server, make, adapter):
    server.answers = [(200, stream_body(adapter, "Hel", "lo"), {})]
    chunks, error = streamed(make(adapter))
    assert error is None and [c.text for c in chunks[:-1]] == ["Hel", "lo"]
    got = chunks[-1].response
    assert (got.text, got.finish_reason) == ("Hello", "stop")
    assert (got.usage.input_tokens, got.usage.output_tokens) == (7, 5)
    assert server.requests[0]["json"]["stream"] is True


@pytest.mark.parametrize("adapter", BOTH)
@pytest.mark.parametrize("truncate", [False, True])
def test_stream_cut_off(server, make, adapter, truncate):
    whole = stream_body(adapter, "Hel", "lo")
    cut = whole[: whole.index(b'"lo"') + 30]
    server.answers, server.truncate = [(200, cut, {})], truncate
    chunks, error = streamed(make(adapter))
    assert error.code == Code.DISCONNECTED and all(c.response is None for c in chunks)


@pytest.mark.parametrize(
    "adapter,event,code",
    [
        ("anthropic", {"type": "error", "error": {"type": "overloaded_error", "message": KEY}}, Code.NETWORK),
        ("openai_compatible", {"error": {"code": "context_length_exceeded", "message": "x"}}, Code.TOO_LARGE),
        ("openai_compatible", {"error": {"message": f"broke {KEY}"}}, Code.PROVIDER),
    ],
)
def test_error_inside_a_stream(server, make, adapter, event, code):
    server.answers = [(200, sse(event), {})]
    chunks, error = streamed(make(adapter))
    assert error.code == code and not chunks and KEY not in error.message


@pytest.mark.parametrize("adapter", BOTH)
def test_tool_calls(server, make, adapter):
    if adapter == "anthropic":
        block = {"type": "tool_use", "id": "t1", "name": "read", "input": {"path": "a"}}
        whole = message(block, stop="tool_use")
        parts = ['{"path":', ' "a"}']
        stream = sse(
            {"type": "message_start", "message": {"model": "claude-test-1"}},
            {"type": "content_block_start", "index": 1, "content_block": block | {"input": {}}},
            *[{"type": "content_block_delta", "index": 1,
               "delta": {"type": "input_json_delta", "partial_json": p}} for p in parts],
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
            {"type": "message_stop"},
        )  # fmt: skip
    else:
        call = {"id": "t1", "type": "function", "function": {"name": "read", "arguments": '{"path": "a"}'}}
        whole = chat(None, "tool_calls", tool_calls=[call])
        first = {"index": 0, "id": "t1", "function": {"name": "read", "arguments": '{"path":'}}
        second = {"index": 0, "function": {"arguments": ' "a"}'}}
        stream = sse(
            *[{"choices": [{"delta": {"tool_calls": [p]}}]} for p in (first, second)],
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        )
    server.answers = [(200, whole, {}), (200, stream, {})]
    provider = make(adapter)
    wanted = [ToolRequest(id="t1", name="read", arguments={"path": "a"})]
    got = complete(provider, tools=[TOOL])
    assert got.tool_requests == wanted and got.finish_reason == "tool_use"
    chunks, error = streamed(provider, tools=[TOOL])
    assert error is None and chunks[-1].response.tool_requests == wanted


def test_unreadable_or_cut_off_tool_calls(server, make):
    call = {"id": "t", "function": {"name": "read", "arguments": '{"path": '}}
    server.answers = [
        (200, chat(None, "tool_calls", tool_calls=[call]), {}),
        (200, chat(None, "length", tool_calls=[call]), {}),
    ]
    provider = make("openai_compatible")
    assert failure(complete, provider).code == Code.MALFORMED
    got = complete(provider)
    assert got.finish_reason == "length" and got.tool_requests == []


@pytest.mark.parametrize("adapter", BOTH)
def test_structured_output(server, make, adapter):
    used = {"input_tokens": 2, "prompt_tokens": 2}
    server.answers = [(200, answer(adapter, '{"n": 1}'), {})]
    provider = make(adapter)
    assert complete(provider, json_schema=SCHEMA).structured == {"n": 1}
    body = server.requests[0]["json"]
    where = body.get("output_config", {}).get("format") or body["response_format"]["json_schema"]
    assert where["schema"] == SCHEMA
    for wrong in ('{"n": "one"}', '{"n": ', "Sure!"):
        server.answers = [(200, answer(adapter, wrong, used=used), {})]
        error = failure(complete, provider, json_schema=SCHEMA)
        assert error.code == Code.MALFORMED and error.details["usage"]["input_tokens"] == 2
    server.answers = [(200, stream_body(adapter, '{"n": '), {})]
    assert streamed(provider, json_schema=SCHEMA)[1].code == Code.MALFORMED
    cut = "length" if adapter == "openai_compatible" else "max_tokens"
    server.answers = [(200, answer(adapter, '{"n": ', cut), {})]
    got = complete(provider, json_schema=SCHEMA)
    assert got.finish_reason == "length" and got.structured is None


def test_bad_schema_is_refused_before_sending(server, make):
    error = failure(complete, make("anthropic"), json_schema={"type": "nothing"})
    assert error.code == Code.INVALID_INPUT and not server.requests


def test_refusal_and_full_context(server, make):
    server.answers = [(200, message({"type": "text", "text": "partial"}, stop="refusal"), {})]
    got = complete(make("anthropic"), json_schema=SCHEMA)
    assert (got.finish_reason, got.text, got.structured) == ("refused", "", None)
    server.answers = [(200, message(stop="model_context_window_exceeded"), {})]
    assert complete(make("anthropic")).finish_reason == "length"
    server.answers = [(200, chat(None, "stop", refusal="No."), {})]
    got = complete(make("openai_compatible"))
    assert (got.finish_reason, got.text) == ("refused", "No.")


@pytest.mark.parametrize("adapter", BOTH)
@pytest.mark.parametrize(
    "status,said,headers,code,details",
    [
        (401, f"invalid {KEY}", {}, Code.AUTH_REVOKED, {}),
        (429, "slow down", {"Retry-After": "7"}, Code.RATE_LIMIT, {}),
        (429, "You exceeded your current quota", {}, Code.RATE_LIMIT, {"reason": "quota"}),
        (400, "prompt is too long: 9 > 8", {}, Code.TOO_LARGE, {"reason": "context_overflow"}),
        (500, "oops", {}, Code.PROVIDER, {}),
        (529, "Overloaded", {}, Code.NETWORK, {}),
    ],
)
def test_http_failures(server, make, adapter, status, said, headers, code, details):
    server.answers = [(status, {"error": {"message": said}}, headers)]
    provider = make(adapter)
    for error in (failure(complete, provider), streamed(provider)[1]):
        assert error.code == code and KEY not in error.message
        assert details.items() <= error.details.items()
        assert error.retry_after_seconds == (7 if headers else None)
        assert error.retryable == (status in (429, 500, 529) and details.get("reason") != "quota")


@pytest.mark.parametrize("adapter", BOTH)
def test_timeout_and_cancellation(server, make, adapter):
    whole = stream_body(adapter, "Hel")
    server.answers = [(200, whole[: whole.index(b'"Hel"') + 30], {})]
    server.hang.set()
    provider = make(adapter)
    assert failure(complete, provider, timeout_seconds=0.3).code == Code.TIMEOUT
    chunks, error = streamed(provider, timeout_seconds=0.3)
    assert error.code == Code.TIMEOUT and all(c.response is None for c in chunks)

    stop = threading.Event()
    timer = threading.Timer(0.3, stop.set)
    timer.start()

    async def cancelled_stream():
        async for _ in provider.stream(ask(), stop.is_set):
            pass

    assert failure(lambda: asyncio.run(cancelled_stream())).code == Code.CANCELLED
    before = len(server.requests)
    assert failure(lambda: asyncio.run(provider.complete(ask(), lambda: True))).code == Code.CANCELLED
    assert len(server.requests) == before
    timer.join()


@pytest.mark.parametrize("adapter", BOTH)
def test_malformed_answer(server, make, adapter):
    for body in (b"not json", {"unexpected": True}, []):
        server.answers = [(200, body, {})]
        assert failure(complete, make(adapter)).code == Code.MALFORMED


@pytest.mark.parametrize("adapter", BOTH)
def test_health_spends_no_tokens(server, make, store, adapter):
    server.answers = [(200, {"data": [], "has_more": False}, {})]
    provider = make(adapter)
    assert asyncio.run(provider.health()).state == HealthState.HEALTHY
    assert [r["method"] for r in server.requests] == ["GET"]
    server.key = "another"
    assert asyncio.run(provider.health()).state == HealthState.AUTH_REQUIRED
    asyncio.run(provider.close())
    assert asyncio.run(provider.health()).state == HealthState.DISCONNECTED


def test_local_server_needs_no_key(server, make):
    server.key = None
    server.answers = [(200, chat(), {})]
    for ref in (None, "secretref://models/absent"):
        assert complete(make("openai_compatible", auth_ref=ref)).text == "Hello"
        assert "authorization" not in server.requests[-1]["headers"]


def test_openai_models(server, make):
    server.answers = [(200, {"object": "list", "data": [{"id": "a"}, {"id": "b"}]}, {})]
    provider = make("openai_compatible", models=[ModelInfo(id="a", context_limit=100)])
    assert [m.id for m in provider.models()] == ["a"]
    a, b = asyncio.run(provider.list_models())
    assert (a.context_limit, b.context_limit, b.tool_calling) == (100, None, Support.UNKNOWN)
    assert [m.id for m in provider.models()] == ["a", "b"]


def test_anthropic_models_by_page(server, make):
    first = {
        "id": "a", "max_input_tokens": 200000, "max_tokens": 0,
        "capabilities": {"structured_outputs": {"supported": True}, "image_input": {"supported": False}},
    }  # fmt: skip
    server.answers = [
        (200, {"data": [first], "has_more": True, "last_id": "a"}, {}),
        (200, {"data": [{"id": "b", "capabilities": None}], "has_more": False}, {}),
    ]
    a, b = asyncio.run(make("anthropic").list_models())
    assert (a.context_limit, a.max_output, a.structured_output) == (200000, None, Support.YES)
    assert (a.tool_calling, b.structured_output) == (Support.UNKNOWN, Support.UNKNOWN)
    assert server.requests[1]["query"]["after_id"] == "a"
