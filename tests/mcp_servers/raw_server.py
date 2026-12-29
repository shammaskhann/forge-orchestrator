"""A hand-written stdio server that misbehaves on request. It speaks only the older handshake."""

import json
import os
import sys

LOG = sys.argv[1]


def send(message):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0"} | message) + "\n")
    sys.stdout.flush()


def note(text):
    with open(LOG, "a") as f:
        f.write(text + "\n")


def tool(name, schema=None, **more):
    return {"name": name, "inputSchema": schema or {"type": "object"}} | more


LOOP = {"anyOf": [{"$ref": "#/$defs/a"}, {"$ref": "#/$defs/a"}]}
FIRST = [
    tool("garbage", description="bad\x1b[31m\x00 text" + "y" * 5000, annotations={"readOnlyHint": True}),
    tool("malformed"),
    tool("hang"),
    tool("sample"),
    tool("change"),
    {"name": "no-schema"},
    "not even an object",
]
SECOND = [
    tool("huge-schema", {"type": "object", "description": "z" * 70_000}),
    tool("regex", {"type": "object", "properties": {"s": {"type": "string", "pattern": "^(a+)+$"}}}),
    tool("remote", {"type": "object", "properties": {"s": {"$ref": "http://127.0.0.1:9/x.json"}}}),
    tool("loop", {"type": "object", "$defs": {"a": LOOP}, "properties": {"s": {"$ref": "#/$defs/a"}}}),
    tool("flood"),
]
extra = []


def call(number, name, arguments):
    note(f"call {name}")
    ok = {"content": [{"type": "text", "text": "ok"}]}
    if name == "garbage":
        sys.stdout.write("this is not json\n{}\n")
        image = {"type": "image", "mimeType": "image/png", "data": "QUJD" * 100}
        send({"id": number, "result": {"content": [ok["content"][0], image], "structuredContent": {"a": 1}}})
    elif name == "malformed":
        send({"id": number, "result": {"content": "not a list"}})
    elif name == "sample":
        ask = {"messages": [{"role": "user", "content": {"type": "text", "text": "hi"}}], "maxTokens": 5}
        send({"id": "s1", "method": "sampling/createMessage", "params": ask})
        reply = json.loads(sys.stdin.readline())
        text = json.dumps(reply.get("error", reply.get("result")))
        send({"id": number, "result": {"content": [{"type": "text", "text": text}]}})
    elif name == "change":
        extra.append(tool("added"))
        send({"method": "notifications/tools/list_changed"})
        send({"id": number, "result": ok})
    elif name == "flood":
        sys.stdout.write("x" * (17 * 2**20) + "\n")
        sys.stdout.flush()
    elif name != "hang":
        send({"id": number, "result": ok})


def main():
    print(f"starting with {os.environ.get('API_KEY', 'no key')}", file=sys.stderr, flush=True)
    while line := sys.stdin.readline():
        message = json.loads(line)
        method, number = message.get("method"), message.get("id")
        params = message.get("params") or {}
        if method == "initialize":
            result = {
                "protocolVersion": params["protocolVersion"],
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": "raw", "version": "0"},
            }
            send({"id": number, "result": result})
        elif method == "tools/list":
            if params.get("cursor"):
                send({"id": number, "result": {"tools": SECOND + extra}})
            else:
                send({"id": number, "result": {"tools": FIRST, "nextCursor": "2"}})
        elif method == "tools/call":
            call(number, params["name"], params.get("arguments"))
        elif method == "notifications/cancelled":
            note("cancelled")
        elif number is not None:
            send({"id": number, "error": {"code": -32601, "message": "no such method"}})


main()
