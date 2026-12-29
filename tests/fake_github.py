"""A small GitHub on this PC: enough paths, pages, limits and failures to try the connector against."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

USER = {"login": "octocat"}
WHEN = "2026-01-02T03:04:05Z"


def issue(number, **more):
    return {
        "number": number, "title": f"Issue {number}", "state": "open", "user": USER, "comments": 0,
        "labels": [{"name": "bug"}], "body": "text", "html_url": f"https://github.test/i/{number}",
        "created_at": WHEN, "updated_at": WHEN, "closed_at": None,
    } | more  # fmt: skip


def pull(number, **more):
    return issue(number, **{
        "draft": False, "head": {"label": "o:topic", "ref": "topic", "sha": "a" * 40},
        "base": {"ref": "main"}, "merged_at": None,
    } | more)  # fmt: skip


REPO = {
    "full_name": "o/r", "description": "d", "private": False, "archived": False, "default_branch": "main",
    "language": "Python", "stargazers_count": 3, "open_issues_count": 1, "html_url": "https://github.test/o/r",
    "created_at": WHEN, "updated_at": WHEN, "pushed_at": WHEN,
}  # fmt: skip
COMMENT = {"id": 7, "user": USER, "body": "hi", "html_url": "u", "created_at": WHEN, "updated_at": WHEN}
FILE = {"filename": "a.py", "status": "modified", "additions": 1, "deletions": 0, "patch": "@@" + "x" * 5000}
CHECK = {"name": "ci", "status": "completed", "conclusion": "success", "app": {"slug": "actions"}}

ROUTES = {
    ("GET", "/repos/o/r"): REPO,
    ("GET", "/repos/o/r/issues"): [issue(1), issue(2, pull_request={})],
    ("GET", "/repos/o/r/issues/1"): issue(1, body="y" * 9000),
    ("GET", "/repos/o/r/issues/1/comments"): [COMMENT],
    ("GET", "/repos/o/r/pulls"): [pull(2)],
    ("GET", "/repos/o/r/pulls/2"): pull(2, merged=False, mergeable=True, changed_files=1),
    ("GET", "/repos/o/r/pulls/2/files"): [FILE],
    ("GET", "/repos/o/r/commits/feature/x/check-runs"): {"total_count": 1, "check_runs": [CHECK]},
    ("GET", "/search/issues"): {
        "total_count": 1, "incomplete_results": False,
        "items": [issue(1, repository_url="https://github.test/repos/o/r")],
    },
    ("GET", "/rate_limit"): {},
    ("POST", "/repos/o/r/issues"): (201, issue(3)),
    ("POST", "/repos/o/r/issues/1/comments"): (201, COMMENT),
    ("POST", "/repos/o/r/pulls"): (201, pull(4)),
    ("PUT", "/repos/o/r/pulls/2/merge"): {"merged": True, "sha": "b" * 40, "message": "Merged"},
}  # fmt: skip


class FakeGitHub(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.requests: list[dict] = []
        self.tokens: dict[str, str] = {}  # token: "ok", "expired" or "revoked"
        self.answer = None  # (status, body as bytes or JSON, headers), instead of the routes
        self.headers: dict[str, str] = {}  # added to every routed answer


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _serve(self):
        server = self.server
        parts = urlsplit(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        sent = self.rfile.read(length)
        server.requests.append({
            "method": self.command, "path": parts.path,
            "query": {k: v[0] for k, v in parse_qs(parts.query).items()},
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "json": json.loads(sent) if sent else None,
        })  # fmt: skip
        token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
        state = server.tokens.get(token, "revoked") if token else "ok"
        if state != "ok":
            said = "The token has expired" if state == "expired" else "Bad credentials"
            return self._write(401, {"message": f"{said} {token}"}, {})
        if server.answer:
            return self._write(*server.answer)
        found = ROUTES.get((self.command, parts.path))
        if found is None:
            return self._write(404, {"message": "Not Found"}, {})
        status, body = found if isinstance(found, tuple) else (200, found)
        self._write(status, body, server.headers)

    def _write(self, status, body, headers):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = _serve


def serve():
    server = FakeGitHub()
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    return server
