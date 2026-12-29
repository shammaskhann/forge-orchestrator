"""A small model service on this PC that speaks both APIs: answers, streams and failures to order."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


def chat(text="Hello", finish="stop", usage=None, **message):
    """A chat completion."""
    answer = {
        "id": "chatcmpl-1", "object": "chat.completion", "model": "local-model-v1",
        "choices": [{"index": 0, "finish_reason": finish,
                     "message": {"role": "assistant", "content": text, **message}}],
    }  # fmt: skip
    return answer | ({"usage": usage} if usage is not None else {})


def message(*blocks, stop="end_turn", usage=None):
    """A Messages API answer."""
    answer = {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-test-1",
        "content": list(blocks) or [{"type": "text", "text": "Hello"}], "stop_reason": stop,
    }  # fmt: skip
    return answer | ({"usage": usage} if usage is not None else {})


def sse(*events):
    """A stream body. A string is written as it is."""
    lines = []
    for event in events:
        if isinstance(event, str):
            lines.append(event)
        else:
            name = f"event: {event['type']}\n" if "type" in event else ""
            lines.append(f"{name}data: {json.dumps(event)}\n\n")
    return "".join(lines).encode()


class FakeModels(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.requests: list[dict] = []
        self.key: str | None = None  # if set, requests must carry it
        self.answers: list[tuple] = []  # (status, JSON or bytes, headers), used in order; the last one stays
        self.hang = threading.Event()  # set: the answer is held back until `release`
        self.release = threading.Event()
        self.truncate = False  # promise more bytes than are sent


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _serve(self):
        server = self.server
        parts = urlsplit(self.path)
        sent = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        headers = {k.lower(): v for k, v in self.headers.items()}
        server.requests.append({
            "method": self.command, "path": parts.path,
            "query": {k: v[0] for k, v in parse_qs(parts.query).items()},
            "headers": headers, "json": json.loads(sent) if sent else None,
        })  # fmt: skip
        given = headers.get("x-api-key") or headers.get("authorization", "").removeprefix("Bearer ")
        if server.key and given != server.key:
            return self._write(401, {"error": {"message": f"bad key {given}"}}, {})
        status, body, more = server.answers.pop(0) if len(server.answers) > 1 else server.answers[0]
        self._write(status, body, more)

    def _write(self, status, body, headers):
        server = self.server
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        try:
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            if server.truncate:
                self.send_header("Content-Length", str(len(data) + 100))
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()
            if server.hang.is_set():
                server.release.wait(10)
        except OSError:
            pass  # the client went away

    do_GET = do_POST = _serve


def serve() -> FakeModels:
    server = FakeModels()
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    return server
