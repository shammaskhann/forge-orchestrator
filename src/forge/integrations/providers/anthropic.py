"""The Anthropic Messages API, version 2026-10-21.

That version has no temperature. Thinking blocks are not part of FORGE's messages, so an earlier answer is
sent back without them, which the API allows.
"""

from collections.abc import AsyncIterator
from typing import Any

from ...contract import Usage
from ..contract import ChatMessage, FinishReason, IntegrationFailure, ModelRequest
from ..contract import IntegrationErrorCode as Code
from .base import Answer, ModelProvider, count, malformed, usage

VERSION = "2026-10-21"
_FINISH: dict[str, FinishReason] = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "tool_use": "tool_use",
    "refusal": "refused",
}


def _usage(data: dict) -> Usage:
    """Tokens written to the cache were not served from it, so they count as input."""
    read, written = count(data.get("input_tokens")), count(data.get("cache_creation_input_tokens"))
    if read is not None:
        read += written or 0
    return usage(read, count(data.get("output_tokens")), count(data.get("cache_read_input_tokens")))


def _answer(reason: str, model: str, text: str, calls: list, used: Usage) -> Answer:
    if reason == "schema_enforcement_failed":
        raise malformed("the provider could not keep to the schema", usage=used.model_dump())
    finish = _FINISH.get(reason, "other")
    if finish == "refused":  # what was written before a refusal is to be thrown away
        text, calls = "", []
    return Answer(finish_reason=finish, model=model, text=text, tool_calls=calls, usage=used)


def _messages(messages: list[ChatMessage]) -> list[dict[str, Any]]:
    """Results of tools go into one user message, however many there are."""
    sent: list[dict[str, Any]] = []
    results: list[dict] | None = None
    for m in messages:
        if m.role == "tool":
            if results is None:
                results = []
                sent.append({"role": "user", "content": results})
            results.append({"type": "tool_result", "tool_use_id": m.tool_request_id, "content": m.content})
            continue
        results = None
        content: Any = m.content
        if m.tool_requests:
            content = [{"type": "text", "text": m.content}] if m.content else []
            content += [
                {"type": "tool_use", "id": t.id, "name": t.name, "input": t.arguments}
                for t in m.tool_requests
            ]
        sent.append({"role": m.role, "content": content})
    return sent


class AnthropicProvider(ModelProvider):
    default_endpoint = "https://api.anthropic.com"
    chat_path = "/v1/messages"
    models_path = "/v1/models"
    request_id_header = "request-id"

    def headers(self, key: str | None) -> dict[str, str]:
        return {"anthropic-version": VERSION} | ({"x-api-key": key} if key else {})

    def body(self, request: ModelRequest, stream: bool) -> dict[str, Any]:
        if request.temperature is not None:
            raise IntegrationFailure(Code.INVALID_INPUT, "the Anthropic API takes no temperature")
        body: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_output_tokens,
            "messages": _messages(request.messages),
        }
        if request.system:
            body["system"] = request.system
        if request.tools:
            body["tools"] = [t.model_dump() for t in request.tools]
        if request.json_schema is not None:
            body["output_config"] = {"format": {"type": "json_schema", "schema": request.json_schema}}
        if stream:
            body["stream"] = True
        return body

    def parse(self, data: Any) -> Answer:
        blocks = data["content"]
        return _answer(
            data["stop_reason"],
            data.get("model") or "",
            "".join(b["text"] for b in blocks if b["type"] == "text"),
            [(b["id"], b["name"], b["input"]) for b in blocks if b["type"] == "tool_use"],
            _usage(data.get("usage") or {}),
        )

    async def parse_stream(self, events: AsyncIterator[dict]) -> AsyncIterator[str | Answer]:
        model, reason, used = "", None, {}
        text: list[str] = []
        calls: dict[int, list] = {}  # index: [id, name, input at the start, pieces of JSON]
        async for event in events:
            kind = event["type"]
            if kind == "message_start":
                model = event["message"].get("model") or ""
                used = dict(event["message"].get("usage") or {})
                used.pop("output_tokens", None)  # only just begun; the total comes later
            elif kind == "content_block_start" and event["content_block"]["type"] == "tool_use":
                block = event["content_block"]
                calls[event["index"]] = [block["id"], block["name"], block.get("input"), ""]
            elif kind == "content_block_delta":
                delta = event["delta"]
                if delta["type"] == "text_delta":
                    text.append(delta["text"])
                    yield delta["text"]
                elif delta["type"] == "input_json_delta" and event["index"] in calls:
                    calls[event["index"]][3] += delta["partial_json"]
            elif kind == "message_delta":
                reason = event["delta"].get("stop_reason") or reason
                used |= {k: v for k, v in (event.get("usage") or {}).items() if v is not None}
            elif kind == "message_stop" and reason:
                found = [(id, name, pieces or start) for id, name, start, pieces in calls.values()]
                yield _answer(reason, model, "".join(text), found, _usage(used))
                return

    async def fetch_models(self) -> list[dict[str, Any]]:
        found, params = [], {"limit": 1000}
        for _ in range(10):  # pages
            data = await self.get(self.models_path, params)
            found += [_model(m) for m in data["data"]]
            if not data.get("has_more"):
                break
            params["after_id"] = data["last_id"]
        return found


def _model(data: dict) -> dict[str, Any]:
    """Only what the API states; tool calling and streaming are not in its list."""
    read: dict[str, Any] = {"id": data["id"]}
    for ours, theirs in (("context_limit", "max_input_tokens"), ("max_output", "max_tokens")):
        if data.get(theirs):
            read[ours] = data[theirs]
    capabilities = data.get("capabilities") or {}
    if structured := capabilities.get("structured_outputs"):
        read["structured_output"] = "supported" if structured["supported"] else "unsupported"
    if (capabilities.get("image_input") or {}).get("supported"):
        read["modalities"] = ["text", "image"]
    return read
