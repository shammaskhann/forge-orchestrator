"""Chat completions, as OpenAI offers them and as many services and local servers (Ollama, LM Studio) copy.

`endpoint` includes the version, such as http://127.0.0.1:11434/v1. `settings.max_tokens_field` names the
field for the output limit: by default `max_tokens` for a local server and `max_completion_tokens` otherwise.
"""

import json
from collections.abc import AsyncIterator
from typing import Any

from ...contract import Usage
from ..contract import ChatMessage, FinishReason, IntegrationFailure, ModelRequest
from ..contract import IntegrationErrorCode as Code
from .base import Answer, ModelProvider, count, usage

_FINISH: dict[str, FinishReason] = {
    "stop": "stop",
    "length": "length",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "content_filter": "refused",
}


def _usage(data: Any) -> Usage:
    """`prompt_tokens` includes what came from the cache, which FORGE counts apart."""
    if not isinstance(data, dict):
        return Usage()
    read, details = count(data.get("prompt_tokens")), data.get("prompt_tokens_details")
    cached = count(details.get("cached_tokens")) if isinstance(details, dict) else None
    if read is not None and cached is not None:
        read = max(read - cached, 0)
    return usage(read, count(data.get("completion_tokens")), cached)


def _finish(reason: str | None, refused: bool, tools: bool) -> FinishReason:
    if refused:
        return "refused"
    finish = _FINISH.get(reason, "other")
    return "tool_use" if tools and finish == "stop" else finish  # some servers say "stop" with tool calls


def _message(message: ChatMessage) -> dict[str, Any]:
    if message.role == "tool":
        return {"role": "tool", "tool_call_id": message.tool_request_id, "content": message.content}
    sent: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.tool_requests:
        sent["tool_calls"] = [
            {
                "id": t.id,
                "type": "function",
                "function": {"name": t.name, "arguments": json.dumps(t.arguments)},
            }
            for t in message.tool_requests
        ]
    return sent


class OpenAICompatibleProvider(ModelProvider):
    chat_path = "/chat/completions"
    models_path = "/models"

    def __init__(self, definition, store):
        super().__init__(definition, store)
        default = "max_tokens" if self.allow_local else "max_completion_tokens"
        self.limit_field = self.settings.get("max_tokens_field", default)
        if self.limit_field not in ("max_tokens", "max_completion_tokens"):
            raise IntegrationFailure(
                Code.INVALID_INPUT, "settings.max_tokens_field must be max_tokens or max_completion_tokens"
            )

    def headers(self, key: str | None) -> dict[str, str]:
        return {"Authorization": f"Bearer {key}"} if key else {}

    def body(self, request: ModelRequest, stream: bool) -> dict[str, Any]:
        system = [{"role": "system", "content": request.system}] if request.system else []
        body: dict[str, Any] = {
            "model": request.model,
            "messages": system + [_message(m) for m in request.messages],
            self.limit_field: request.max_output_tokens,
        }
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {"name": t.name, "description": t.description, "parameters": t.input_schema},
                }
                for t in request.tools
            ]
        if request.json_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "answer", "schema": request.json_schema},
            }
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if stream:
            body |= {"stream": True, "stream_options": {"include_usage": True}}
        return body

    def parse(self, data: Any) -> Answer:
        choice = data["choices"][0]
        message = choice["message"]
        refusal = message.get("refusal")
        calls = [
            (c.get("id"), c["function"]["name"], c["function"].get("arguments", ""))
            for c in message.get("tool_calls") or []
        ]
        return Answer(
            finish_reason=_finish(choice.get("finish_reason"), bool(refusal), bool(calls)),
            model=data.get("model") or "",
            text=refusal or message.get("content") or "",
            tool_calls=calls,
            usage=_usage(data.get("usage")),
        )

    async def parse_stream(self, events: AsyncIterator[dict]) -> AsyncIterator[str | Answer]:
        model, reason, used = "", None, Usage()
        text: list[str] = []
        refusal: list[str] = []
        calls: dict[int, list] = {}  # index: [id, name, arguments]
        async for event in events:
            model = event.get("model") or model
            if event.get("usage"):
                used = _usage(event["usage"])
            for choice in event.get("choices") or []:
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    text.append(delta["content"])
                    yield delta["content"]
                if delta.get("refusal"):
                    refusal.append(delta["refusal"])
                for part in delta.get("tool_calls") or []:
                    call = calls.setdefault(part.get("index", 0), [None, "", ""])
                    function = part.get("function") or {}
                    call[0] = part.get("id") or call[0]
                    call[1] = function.get("name") or call[1]
                    call[2] += function.get("arguments") or ""
                reason = choice.get("finish_reason") or reason
        if reason is None:  # nothing said that the answer is complete
            return
        yield Answer(
            finish_reason=_finish(reason, bool(refusal), bool(calls)),
            model=model,
            text="".join(refusal or text),
            tool_calls=[tuple(calls[i]) for i in sorted(calls)],
            usage=used,
        )

    async def fetch_models(self) -> list[dict[str, Any]]:
        """The list gives names only, so limits and capabilities stay unknown."""
        data = await self.get(self.models_path)
        return [{"id": m["id"]} for m in data["data"]]
