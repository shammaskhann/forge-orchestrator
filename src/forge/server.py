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

import psutil
from pydantic import ValidationError

from . import projects, view
from .config import home, load_settings
from .db import DB
from .doctor import engine_status
from .engine import ForgeError, Orchestrator
from .models import Status
from .registry import RegistryError
from .state import IllegalTransition
from .workspace import GitError

UI = Path(__file__).parent / "ui"
PAGES = {
    "/": ("index.html", "text/html"),
    "/app.css": ("app.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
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
        self.lock = threading.Lock()  # one change at a time

    def launch(self, run_id: str) -> None:
        folder = home() / "runs" / run_id
        with (folder / "worker.log").open("ab") as log:
            subprocess.Popen(
                [sys.executable, "-m", "forge.cli", "work", run_id],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=home(), creationflags=_HIDDEN,
            )  # fmt: skip

    def get(self, parts: list[str], db: DB, orc: Orchestrator):
        match parts:
            case ["state"]:
                return view.state(db, orc)
            case ["engines"]:
                if self.engines is None or time.time() - self.engines[0] > 300:
                    self.engines = (time.time(), engine_status(orc.settings))
                return self.engines[1]
            case ["routing"]:
                return view.routing(orc)
            case ["run", run_id]:
                return view.run_detail(db, orc, run_id)
            case ["run", run_id, "metrics"]:
                orc.row(run_id)  # an unknown run is an error, not an empty table
                return view.metrics(db, run_id)
            case ["run", run_id, "activity"]:
                return view.activity(db, run_id)
            case ["run", run_id, "diff"]:
                return {"diff": view.diff(orc, run_id)}
        raise LookupError

    def post(self, parts: list[str], body: dict, db: DB, orc: Orchestrator):
        if parts == [
            "project",
            "pick",
        ]:  # outside the lock: the dialog stays open for as long as the user likes
            p = subprocess.run([sys.executable, "-c", _PICK], capture_output=True, creationflags=_HIDDEN)
            return {"path": p.stdout.decode("utf-8", "replace").strip()}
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
                    run_id = orc.create_run(project, text, _files(body))
                    self.launch(run_id)
                    return {"id": run_id}
                case ["run", run_id, action]:
                    return self._act(orc, run_id, action, body)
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

    def _allowed(self) -> bool:
        port = self.server.server_port
        return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def _handle(self, method: str) -> None:
        if not self._allowed():
            return self._json(403, {"error": "forbidden"})
        path = self.path.split("?")[0]
        if method == "GET" and path in PAGES:
            name, kind = PAGES[path]
            body = (UI / name).read_bytes().replace(b"%TOKEN%", self.server.token.encode())
            return self._send(200, body, kind)
        token = self.headers.get("X-Forge-Token", "")
        if not path.startswith("/api/") or not secrets.compare_digest(
            token.encode(), self.server.token.encode()
        ):
            return self._json(403, {"error": "forbidden"})
        self.server.last_request = time.monotonic()
        db = None
        try:
            body = self._body() if method == "POST" else {}
            db = DB(home() / "forge.db")
            orc = Orchestrator(db, load_settings(), say=lambda message: None)
            parts = path.removeprefix("/api/").split("/")
            result = (
                self.server.app.get(parts, db, orc)
                if method == "GET"
                else self.server.app.post(parts, body, db, orc)
            )
            self._json(200, result)
        except LookupError as e:
            self._json(400 if e.args else 404, {"error": f"missing {e}" if e.args else "not found"})
        except ValidationError as e:
            problems = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()[:5])
            self._json(400, {"error": problems})
        except (ForgeError, IllegalTransition, GitError, RegistryError) as e:
            self._json(409, {"error": str(e)})
        except (ValueError, TypeError, AttributeError) as e:
            self._json(400, {"error": f"bad request: {e}"})
        except ConnectionError:
            pass  # the window was closed
        except Exception as e:
            traceback.print_exc()
            self._json(500, {"error": f"FORGE hit an internal error: {e}"})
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
