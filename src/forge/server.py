"""The app window's local server.

It can start agents on this PC, so it listens on 127.0.0.1 only, checks the Host header (against DNS
rebinding) and requires a random token that only its own page receives (against other websites).
Work runs in separate worker processes, so closing the window does not stop a run.
"""

import base64
import json
import secrets
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

import psutil
from pydantic import ValidationError

from . import api, demo, desk, live, projects, templates, view
from .config import home, load_settings
from .context import redact
from .db import DB
from .doctor import engine_status
from .engine import ForgeError, Orchestrator
from .integrations.contract import IntegrationFailure
from .models import Status
from .registry import RegistryError
from .state import IllegalTransition
from .workspace import GitError

UI = Path(__file__).parent / "console"
_KINDS = {".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml"}
PAGES = {"/": ("index.html", "text/html")} | {  # a fixed list, so no address can lead anywhere else
    f"/{p.relative_to(UI).as_posix()}": (p.relative_to(UI).as_posix(), _KINDS[p.suffix])
    for p in sorted(UI.rglob("*")) if p.suffix in _KINDS
}  # fmt: skip
PORT = 4747
MAX_BODY = 45 * 2**20
MAX_FILES, MAX_FILE = 10, 10 * 2**20
IDLE_SECONDS = 60 * 60

_PICK = """
import sys, tkinter
from tkinter import filedialog
root = tkinter.Tk(); root.withdraw(); root.attributes("-topmost", True)
sys.stdout.buffer.write(filedialog.askdirectory(parent=root, title="Open a project in FORGE").encode())
"""
_HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class App:
    """What the page can ask for. Each request gets its own database connection."""

    def __init__(self):
        self.engines: tuple[float, list[dict]] | None = None
        self.indexed = False
        self.lock = threading.Lock()  # one change at a time

    def launch(self, run_id: str) -> None:
        folder = home() / "runs" / run_id
        with (folder / "worker.log").open("ab") as log:
            subprocess.Popen(
                [sys.executable, "-m", "forge.cli", "work", run_id],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=home(), creationflags=_HIDDEN,
            )  # fmt: skip

    def get(self, parts: list[str], query: dict[str, str], db: DB, orc: Orchestrator):
        if not self.indexed:  # once per start: a new install has no tool lists yet
            with self.lock:
                if not self.indexed:
                    orc.integrations.refresh()
                    self.indexed = True
        match parts:
            case ["engines"]:
                if self.engines is None or time.time() - self.engines[0] > 300:
                    self.engines = (time.time(), engine_status(orc.settings))
                return self.engines[1]
            case [name] if name in live.BUILDERS:
                return _plain(live.BUILDERS[name](orc))
            case ["workflow", run_id]:
                return _plain(live.workflow(orc, run_id))
            case ["repository", project]:
                return _plain(live.repository(orc, self._project(db, project)["id"]))
            case ["analytics"]:
                return _plain(live.analytics(orc, max(0, min(int(query.get("days") or 0), 3650))))
            case ["log", attempt]:
                return live.log(orc, int(attempt) if len(attempt) < 16 else 0)
            case ["audit", "export"]:
                return live.audit_export(orc)
            case ["templates"]:
                return [
                    {"id": t.id, "name": t.name, "description": t.description, "writes": t.writes}
                    for t in templates.load().values()
                ]
            case ["demo"]:
                return demo.responses()
            case ["run", run_id, "diff"]:
                return {"diff": view.diff(orc, run_id)}
        raise LookupError

    def post(self, parts: list[str], body: dict, db: DB, orc: Orchestrator):
        if parts == [
            "project",
            "pick",
        ]:  # outside the lock: the dialog stays open for as long as the user likes
            p = subprocess.run(
                [sys.executable, "-I", "-c", _PICK], capture_output=True, creationflags=_HIDDEN
            )
            return {"path": p.stdout.decode("utf-8", "replace").strip()}
        match (
            parts
        ):  # these wait for a server or a service, and the gateway and the registry guard themselves
            case ["integration", id, "test" | "call" as action]:
                orc.integrations.refresh()
                return desk.integration(orc, id, action, body)
            case ["approval", ref, "approve" | "reject" as answer] if ref.startswith("tool:"):
                return desk.approval(
                    orc, ref, answer == "approve", _text(body, "comment"), _text(body, "confirm")
                )[0]
            case ["routing", "preview"]:
                return desk.route(orc, body)
        with self.lock:
            match parts:
                case ["project", "inspect"]:
                    return projects.inspect(str(body.get("path", "")))
                case ["project", "save"]:
                    project = projects.save(
                        db,
                        body["path"],
                        body["name"],
                        body["setup"],
                        body["checks"],
                        bool(body.get("create_git")),
                    )
                    return {"id": project}
                case ["project", number, "commit"]:
                    projects.commit_all(Path(self._project(db, number)["path"]))
                    return {}
                case ["run"]:
                    project = self._project(db, body["project"])
                    self._free(orc)
                    if changes := projects.uncommitted(Path(project["path"])):
                        return {"uncommitted": changes[:50]}
                    text = str(body["text"]).strip()
                    if not text:
                        raise ForgeError("describe what you want built")
                    run_id = orc.create_run(
                        project, text, _files(body), template=_text(body, "template") or None
                    )
                    self.launch(run_id)
                    return {"id": run_id}
                case ["run", run_id, action]:
                    return self._act(orc, run_id, action, body)
                case ["approval", ref, "approve" | "reject" as answer]:
                    self._free(orc, _run_asked(db, ref))
                    said, go_on = desk.approval(orc, ref, answer == "approve", _text(body, "comment"), "")
                    if go_on and orc.row(go_on)["status"] == Status.RUNNING:
                        self.launch(go_on)
                    return said
                case ["agent", id, action]:
                    return desk.agent(orc, id, action, body)
                case ["integration", "check"]:
                    return {"yaml": orc.integrations.draft(desk.definition(body))}
                case ["integration", "add"]:
                    return {"id": orc.integrations.add(desk.definition(body))}
                case ["integration", id, action]:
                    orc.integrations.refresh()
                    return desk.integration(orc, id, action, body)
                case ["secret", "revoke"]:
                    orc.integrations.secrets.revoke(str(body["ref"]))
                    return {}
                case ["settings"]:
                    return desk.setting(str(body["key"]), body["value"])
                case ["worktree", "remove"]:
                    project = self._project(db, body["project"])
                    return desk.remove_copy(orc, project, str(body.get("run") or ""), str(body["task"]))
        raise LookupError

    def _project(self, db: DB, number):
        row = db.one("SELECT * FROM projects WHERE id = ?", int(number))
        if row is None:
            raise ForgeError("that project is not registered")
        return row

    def _free(self, orc: Orchestrator, run_id: str | None = None) -> None:
        """Refuse while FORGE works on another run than this one."""
        if (active := orc.active()) and active != run_id:
            raise ForgeError(f"FORGE is still working on run {active}. It runs one at a time.")

    def _act(self, orc: Orchestrator, run_id: str, action: str, body: dict):
        text = str(body.get("text", "")).strip()
        task = str(body["task"]) if body.get("task") else None
        if action == "cancel":
            return {"message": orc.cancel(run_id)}
        if action == "pause":
            return {"message": orc.pause(run_id)}
        merge = action == "merge"
        if not (merge or action == "accept"):  # accepting needs no worker
            self._free(orc, run_id)
        if action in ("approve", "reject"):
            asked = orc.pending(run_id, task)
            if asked is None:
                raise ForgeError("this run is not waiting for a decision")
            if action == "reject" and not text:
                raise ForgeError("say what should change" if asked["kind"] != "task" else "say why not")
            if action == "approve" and asked["kind"] == "delivery":
                raise ForgeError("choose whether to merge this delivery")
            orc.attach(run_id, _files(body))
            if action == "approve":
                go_on = orc.approve(run_id, text, task=task)
            else:
                go_on = orc.reject(run_id, text, task)
        elif merge or action == "accept":
            pending = orc.pending(run_id)
            if pending is None or pending["kind"] != "delivery":
                raise ForgeError("this run has nothing to deliver yet")
            orc.approve(run_id, text, merge)
            return {}
        elif action == "resume":
            orc.prepare_resume(run_id, bool(body.get("more_fixes")))
            go_on = True
        elif action == "retry":
            if task is None:
                raise ForgeError("say which task to try again")
            orc.retry_task(run_id, task)
            go_on = True
        else:
            raise LookupError
        # A worker already on this run picks the decision up itself, and a paused run needs none.
        if go_on and orc.row(run_id)["status"] == Status.RUNNING:
            self.launch(run_id)
        return {}


def _run_asked(db: DB, ref: str) -> str | None:
    row = db.one("SELECT run_id FROM approvals WHERE id = ?", ref.partition(":")[2])
    return row["run_id"] if row else None


def _text(body: dict, key: str) -> str:
    return str(body.get(key) or "").strip()


def _plain(found):
    return (
        [f.model_dump(mode="json") for f in found]
        if isinstance(found, list)
        else found.model_dump(mode="json")
    )


def _files(body: dict) -> list[tuple[str, bytes]]:
    files = [(str(f["name"]), base64.b64decode(f["data"], validate=True)) for f in body.get("files") or []]
    if len(files) > MAX_FILES or any(len(data) > MAX_FILE for _, data in files):
        raise ForgeError(f"attach at most {MAX_FILES} files of up to {MAX_FILE // 2**20} MB each")
    return files


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # on Windows, reuse would let two servers share the port

    def __init__(self, port: int = PORT):
        try:
            super().__init__(("127.0.0.1", port), Handler)
        except OSError:
            super().__init__(("127.0.0.1", 0), Handler)
        self.token = secrets.token_urlsafe(32)
        self.app = App()
        self.last_request = time.monotonic()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}/"


class Handler(BaseHTTPRequestHandler):
    server: Server
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, *args) -> None:
        pass

    def _send(self, code: int, body: bytes, kind: str) -> None:
        self.send_response(code)
        headers = {
            "Content-Type": f"{kind}; charset=utf-8",
            "Content-Length": str(len(body)),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; connect-src 'self'; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'none'",
        }
        for name, value in headers.items():
            self.send_header(name, value)
        if code >= 400:
            self.close_connection = True  # an unread request body must not be parsed as the next request
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, data) -> None:
        self._send(code, json.dumps(data).encode(), "application/json")

    def _refuse(self, status: int, code: str, message: str, **more) -> None:
        self._json(status, api.ApiError(code=code, message=message, **more).model_dump(mode="json"))

    def _allowed(self) -> bool:
        port = self.server.server_port
        return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def _handle(self, method: str) -> None:
        if not self._allowed():
            return self._refuse(403, "forbidden", "This address does not belong to FORGE")
        address = urlsplit(self.path)
        path = address.path
        if method == "GET" and path in PAGES:
            name, kind = PAGES[path]
            body = (UI / name).read_bytes().replace(b"%TOKEN%", self.server.token.encode())
            return self._send(200, body, kind)
        token = self.headers.get("X-Forge-Token", "")
        if not path.startswith("/api/") or not secrets.compare_digest(
            token.encode(), self.server.token.encode()
        ):
            return self._refuse(403, "forbidden", "Only FORGE's own window may ask this")
        self.server.last_request = time.monotonic()
        db = None
        try:
            body = self._body() if method == "POST" else {}
            db = DB(home() / "forge.db")
            orc = Orchestrator(db, load_settings(), say=lambda message: None)
            parts = [unquote(p) for p in path.removeprefix("/api/").split("/")]
            result = (
                self.server.app.get(parts, {k: v[-1] for k, v in parse_qs(address.query).items()}, db, orc)
                if method == "GET"
                else self.server.app.post(parts, body, db, orc)
            )
            self._json(200, result)
        except LookupError as e:
            if e.args:
                self._refuse(400, "invalid_input", f"missing {e}")
            else:
                self._refuse(404, "not_found", "FORGE has nothing here")
        except ValidationError as e:
            problems = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()[:5])
            self._refuse(400, "invalid_input", problems)
        except IntegrationFailure as e:
            self._json(409, desk.refused(e).model_dump(mode="json"))
        except (ForgeError, IllegalTransition, GitError, RegistryError, templates.TemplateError) as e:
            self._refuse(409, "conflict", str(e))
        except (ValueError, TypeError, AttributeError) as e:
            self._refuse(400, "invalid_input", f"bad request: {e}")
        except ConnectionError:
            pass  # the window was closed
        except Exception as e:
            traceback.print_exc()
            mark = uuid4().hex[:12]
            print(f"that was error {mark}", file=sys.stderr)
            self._refuse(
                500, "internal", f"FORGE hit an internal error: {redact(str(e))}", correlation_id=mark
            )
        finally:
            if db:
                db.close()

    def _body(self) -> dict:
        size = int(self.headers.get("Content-Length") or 0)
        if size < 0:
            raise ValueError("invalid length")
        if size > MAX_BODY:
            raise ForgeError("the attachments are too large together (limit 30 MB)")
        body = json.loads(self.rfile.read(size) or b"{}")
        if not isinstance(body, dict):
            raise ValueError("expected an object")
        return body


def _record() -> Path:
    return home() / "ui.json"


def _code() -> float:
    """Changes whenever FORGE's own files do."""
    return max(p.stat().st_mtime for p in Path(__file__).parent.rglob("*.py"))


def running_url() -> str | None:
    """The address of a server that is already up. One from before a FORGE update is stopped instead."""
    try:
        saved = json.loads(_record().read_text("utf-8"))
        process = psutil.Process(saved["pid"])
        if abs(process.create_time() - saved["started"]) > 1:
            return None
        if saved.get("code") == _code():
            return saved["url"]
        process.kill()  # not its children: a run in progress is a separate process and carries on
        process.wait(10)
        return None
    except (OSError, ValueError, KeyError, psutil.Error):
        return None


def serve(server: Server) -> None:
    """Serve until nobody has used the window for an hour."""
    me = psutil.Process()
    _record().parent.mkdir(parents=True, exist_ok=True)
    record = {"url": server.url, "pid": me.pid, "started": me.create_time(), "code": _code()}
    _record().write_text(json.dumps(record), "utf-8")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        while time.monotonic() - server.last_request < IDLE_SECONDS:
            time.sleep(2)
    except KeyboardInterrupt:
        pass
    finally:
        _record().unlink(missing_ok=True)
        server.shutdown()
