"""FORGE's own repository tools: read, search, patch and check one worktree. No free commands."""

import asyncio
import json
import os
import re
import tempfile
import time
import tomllib
from collections.abc import Callable
from fnmatch import fnmatch
from pathlib import Path
from uuid import uuid4
from xml.etree.ElementTree import Element, TreeBuilder
from xml.parsers import expat

import jsonschema
from pydantic import BaseModel

from ..checks import find_program
from ..config import ProjectConfig, home, load_project
from ..context import is_secret_path, redact
from ..process import git_program, run_process
from ..workspace import CHECK_CONFIG, MANIFESTS, PROTECTED, GitError, git, matches
from .contract import (
    CallContext,
    Health,
    HealthState,
    IntegrationError,
    IntegrationErrorCode,
    IntegrationFailure,
    Operation,
    RiskClass,
    ToolResult,
    ToolStatus,
)
from .repository import SAFE_GIT, UnsafePath, changed_entries, run_bounded, safe_path, try_lock

Code = IntegrationErrorCode
MAX_READ = 2 * 2**20
MAX_WRITE = 2**20
SEARCH_SECONDS = 20
TAIL_CHARS = 4000
# Programs the other tools run from these folders, so no tool may write into them.
_INSTALLED = {"node_modules", ".venv", "venv"}
# Executable configuration of the built-in formatters and linters.
_TOOL_CONFIG = [".prettierrc*", "prettier.config.*", ".eslintrc*", "eslint.config.*"]


def _schema(required: tuple[str, ...] = (), **properties) -> dict:
    return {
        "type": "object", "properties": properties, "required": list(required), "additionalProperties": False,
    }  # fmt: skip


_PATH = {"type": "string", "minLength": 1, "maxLength": 1000}
_PATHS = {"type": "array", "items": _PATH, "maxItems": 200}


def _count(most: int) -> dict:
    return {"type": "integer", "minimum": 1, "maximum": most}


_R, _W = RiskClass.READ_ONLY, RiskClass.WRITE_LOCAL
# name: (risk, what it does, input schema)
_OPERATIONS = {
    "read_file": (_R, "Read a text file, or some of its lines.",
                  _schema(("path",), path=_PATH, start_line=_count(10**7), end_line=_count(10**7))),
    "list_files": (_R, "List the project's files, optionally matching a glob.",
                   _schema(glob=_PATH, max_results=_count(5000))),
    "search": (_R, "Search file contents for plain text, or a Perl-style regular expression.",
               _schema(("pattern",), pattern={"type": "string", "minLength": 1, "maxLength": 500},
                       regex={"type": "boolean"}, ignore_case={"type": "boolean"}, globs=_PATHS,
                       max_results=_count(500))),
    "git_status": (_R, "Uncommitted files.", _schema()),
    "git_diff": (_R, "Uncommitted changes to tracked files.",
                 _schema(paths=_PATHS, staged={"type": "boolean"})),
    "git_log": (_R, "Recent commits.", _schema(max_count=_count(50), path=_PATH)),
    "apply_patch": (_W, "Apply a unified diff, all of it or none of it.",
                    _schema(("patch",), patch={"type": "string", "minLength": 1, "maxLength": MAX_WRITE})),
    "write_file": (_W, "Create or replace a text file.",
                   _schema(("path", "content"), path=_PATH,
                           content={"type": "string", "maxLength": MAX_WRITE})),
    "run_check": (_W, "Run one of the project's registered checks or setup steps, by name.",
                  _schema(("name",), name={"type": "string", "minLength": 1, "maxLength": 100})),
    "format": (_W, "Format the given files, or the changed ones, with the project's formatter.",
               _schema(paths=_PATHS)),
    "lint": (_W, "Run the project's linter.", _schema(paths=_PATHS)),
    "dependencies": (_R, "Dependencies listed in the project's manifests.", _schema()),
    "static_analysis": (_R, "Static analysis with ruff, when it is available.", _schema()),
}  # fmt: skip


def _fail(code: Code, message: str, **details) -> IntegrationFailure:
    return IntegrationFailure(code, redact(message), **details)


def _clean_text(text: str) -> str:
    """Redact, also lines that carry a diff's + or - in front of an assignment."""
    lines = redact(text).split("\n")
    return "\n".join(x[0] + redact(x[1:]) if x[:1] in ("+", "-") else x for x in lines)


def _registered_config(workspace: Path) -> ProjectConfig | None:
    """forge.yaml of the main checkout: an agent cannot change what runs by editing its own worktree."""
    common = Path(git(workspace, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    repo = common.parent if common.name == ".git" else workspace
    return load_project(repo) if (repo / "forge.yaml").is_file() else None


class RepositoryTools:
    """The ToolBackend "forge". `runs_dir` receives the output of every program it starts."""

    integration_id = "forge"

    def __init__(
        self,
        runs_dir: Path,
        config_for: Callable[[Path], ProjectConfig | None] = _registered_config,
        *,
        allow_manifests: bool = False,
    ):
        self.runs_dir, self.config_for = Path(runs_dir), config_for
        self.allow_manifests = allow_manifests

    async def operations(self) -> list[Operation]:
        return self.listing()

    def listing(self) -> list[Operation]:
        return [
            Operation(
                integration_id=self.integration_id, name=name, description=text, input_schema=schema,
                risk=risk, idempotent=risk == _R,
            )
            for name, (risk, text, schema) in _OPERATIONS.items()
        ]  # fmt: skip

    async def health(self) -> Health:
        code, out, _, _ = await asyncio.to_thread(run_bounded, [git_program(), "--version"], Path.cwd(), 10)
        state = HealthState.DISCONNECTED if code else HealthState.HEALTHY
        return Health(state=state, version=out.strip() or None)

    async def close(self) -> None:
        pass

    async def invoke(self, operation: str, arguments: dict, context: CallContext) -> ToolResult:
        if operation not in _OPERATIONS:
            raise _fail(Code.UNKNOWN_OPERATION, f"there is no operation {operation!r}")
        try:
            jsonschema.validate(arguments, _OPERATIONS[operation][2])
        except jsonschema.ValidationError as e:
            raise _fail(Code.INVALID_INPUT, f"{operation}: {e.message[:300]}") from None
        root = Path(context.workspace).resolve() if context.workspace else None
        if root is None or not (root / ".git").exists():
            raise _fail(Code.INVALID_INPUT, "these tools work only inside a task's worktree")
        began = time.monotonic()
        handler = getattr(self, f"_{operation}")
        try:
            if asyncio.iscoroutinefunction(handler):
                result = await handler(root, context, **arguments)
            else:
                result = await asyncio.to_thread(handler, root, context, **arguments)
        except UnsafePath as e:
            raise _fail(Code.DENIED, str(e)) from None
        except GitError as e:
            raise _fail(Code.PROVIDER, str(e)[:500]) from None
        except OSError as e:
            raise _fail(Code.PROVIDER, f"{operation}: {e.strerror or e}") from None
        return result.model_copy(
            update={
                "correlation_id": context.correlation_id,
                "latency_ms": int((time.monotonic() - began) * 1000),
            }
        )

    def _done(self, context: CallContext, text: str, data=None, truncated: bool = False) -> ToolResult:
        raw = text.encode("utf-8", "replace")
        if len(raw) > context.max_result_bytes:
            text, truncated = raw[: context.max_result_bytes].decode("utf-8", "ignore"), True
        return ToolResult(status=ToolStatus.SUCCEEDED, text=text, data=data, truncated=truncated)

    # ---- paths

    def _relative(self, root: Path, path: str) -> tuple[Path, list[str]]:
        """The real file, and both its given and its real relative name, for the rules to look at."""
        found = safe_path(root, path)
        given = "/".join(p for p in path.replace("\\", "/").split("/") if p not in ("", "."))
        return found, list(dict.fromkeys([given, found.relative_to(root).as_posix()]))

    def _readable(self, root: Path, path: str) -> tuple[Path, str]:
        found, names = self._relative(root, path)
        if any(map(is_secret_path, names)):
            raise _fail(Code.DENIED, f"{path} may hold secrets and is not read")
        return found, names[-1]

    def _refusal(self, root: Path, path: str, protected: list[str]) -> str | None:
        _, names = self._relative(root, path)
        for rel in names:
            name = rel.rsplit("/", 1)[-1]
            if is_secret_path(rel):
                return "may hold secrets"
            if matches(rel, PROTECTED) or matches(rel, protected):
                return "is protected"
            if matches(name, CHECK_CONFIG + _TOOL_CONFIG) or name.lower() == "conftest.py":
                return "configures the checks"
            if _INSTALLED.intersection(rel.lower().split("/")):
                return "belongs to installed packages"
            if not self.allow_manifests and matches(name, MANIFESTS):
                return "is a dependency file and no new dependency was approved"
        return None

    def _protected(self, root: Path) -> list[str]:
        cfg = self._config(root)
        return cfg.paths.protected if cfg else []

    def _config(self, root: Path) -> ProjectConfig | None:
        try:
            return self.config_for(root)
        except (ValueError, OSError) as e:
            raise _fail(Code.INVALID_INPUT, f"forge.yaml cannot be read: {e}"[:500]) from None

    def _check_writable(self, root: Path, paths: list[str]) -> None:
        protected = self._protected(root)
        if bad := [f"{p} ({why})" for p in paths if (why := self._refusal(root, p, protected))]:
            raise _fail(Code.DENIED, f"not writable: {', '.join(bad[:10])}")

    def _files(self, root: Path) -> list[str]:
        out = git(root, *SAFE_GIT, "ls-files", "-z", "-co", "--exclude-standard")
        return sorted({f for f in out.split("\0") if f})

    # ---- reading

    def _read_file(self, root, context, path, start_line=1, end_line=None) -> ToolResult:
        found, rel = self._readable(root, path)
        if not found.is_file():
            raise _fail(Code.NOT_FOUND, f"there is no file {path}")
        if found.stat().st_size > MAX_READ:
            raise _fail(Code.TOO_LARGE, f"{path} is larger than {MAX_READ // 2**20} MB; use search")
        raw = found.read_bytes()
        if b"\0" in raw:
            raise _fail(Code.INVALID_INPUT, f"{path} is not a text file")
        # Redacted as a whole first: a private key spans lines.
        lines = _clean_text(raw.decode("utf-8", "replace")).splitlines()
        if end_line is not None and end_line < start_line:
            raise _fail(Code.INVALID_INPUT, "end_line is before start_line")
        chosen = lines[start_line - 1 : end_line]
        data = {
            "path": rel, "start_line": start_line, "end_line": start_line + len(chosen) - 1,
            "total_lines": len(lines),
        }  # fmt: skip
        return self._done(context, "\n".join(chosen), data)

    def _list_files(self, root, context, glob=None, max_results=1000) -> ToolResult:
        found = []
        for f in self._files(root):
            if glob and not fnmatch(f.lower(), glob.lower()):
                continue
            try:
                safe_path(root, f)
            except UnsafePath:
                continue
            found.append(f)
            if len(found) > max_results:
                break
        shown = found[:max_results]
        return self._done(context, "\n".join(shown), {"files": shown}, len(found) > max_results)

    def _search(
        self, root, context, pattern, regex=False, ignore_case=False, globs=(), max_results=100
    ) -> ToolResult:
        if "\n" in pattern or "\0" in pattern:
            raise _fail(Code.INVALID_INPUT, "search for one line at a time")
        argv = [git_program(), "-c", "core.quotepath=off", *SAFE_GIT, "grep", "--untracked", "--exclude-standard",
                "-n", "-I", "-z", "--no-color", "--no-textconv", "-P" if regex else "-F"]  # fmt: skip
        argv += ["-i"] if ignore_case else []
        # "-e" takes the next argument as the pattern even if it starts with a dash.
        argv += ["-e", pattern]
        limit = min(SEARCH_SECONDS, context.timeout_seconds)
        code, out, err, stopped = run_bounded(argv, root, limit)
        if stopped and not out:
            raise _fail(Code.TIMEOUT, f"the search did not finish within {limit:g} s")
        if not stopped and code not in (0, 1):
            raise _fail(Code.INVALID_INPUT, f"search failed: {err.strip()[:300]}")
        matches, skip = [], {}
        for line in out.split("\n"):
            parts = line.split("\0", 2)
            if len(parts) != 3:
                continue
            path, number, text = parts
            if globs and not any(fnmatch(path.lower(), g.lower()) for g in globs):
                continue
            if path not in skip:
                skip[path] = self._hidden(root, path)
            if skip[path]:
                continue
            matches.append({"path": path, "line": int(number), "text": _clean_text(text.rstrip("\r"))[:300]})
            if len(matches) > max_results:
                break
        shown = matches[:max_results]
        body = "\n".join(f"{m['path']}:{m['line']}: {m['text']}" for m in shown)
        return self._done(context, body, {"matches": shown}, stopped or len(matches) > max_results)

    def _hidden(self, root: Path, path: str) -> bool:
        try:
            found, _ = self._readable(root, path)
            # A key's inner lines look like ordinary text, so the whole file is left out.
            return found.stat().st_size <= MAX_READ and b"PRIVATE KEY" in found.read_bytes()
        except (IntegrationFailure, UnsafePath, OSError):
            return True

    def _git_status(self, root, context) -> ToolResult:
        entries = [{"status": s, "path": p} for s, p in changed_entries(root)]
        text = "\n".join(f"{e['status']} {e['path']}" for e in entries)
        return self._done(context, redact(text), {"files": entries, "clean": not entries})

    def _git_diff(self, root, context, paths=None, staged=False) -> ToolResult:
        base = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", *(["--cached"] if staged else [])]
        if not staged and git(root, "rev-parse", "--verify", "-q", "HEAD", check=False).strip():
            base.append("HEAD")
        wanted = [f":(literal){self._readable(root, p)[1]}" for p in paths or []]
        names = git(root, *SAFE_GIT, *base, "--name-only", "-z", "--", *wanted).split("\0")
        shown = [n for n in names if n and not is_secret_path(n)]
        text = git(root, *SAFE_GIT, *base, "--", *(f":(literal){n}" for n in shown)) if shown else ""
        return self._done(context, _clean_text(text), {"files": shown})

    def _git_log(self, root, context, max_count=20, path=None) -> ToolResult:
        only = [f":(literal){self._readable(root, path)[1]}"] if path else []
        out = git(root, *SAFE_GIT, "log", f"-{int(max_count)}", "--no-show-signature",
                  "--format=%H%x1f%an%x1f%aI%x1f%s", "--", *only, check=False)  # fmt: skip
        keys = ("sha", "author", "date", "subject")
        commits = [dict(zip(keys, redact(x).split("\x1f", 3), strict=False)) for x in out.splitlines()]
        text = "\n".join(f"{c['sha'][:10]} {c['date']} {c['subject']}" for c in commits)
        return self._done(context, text, {"commits": commits})

    # ---- writing

    def _apply_patch(self, root, context, patch) -> ToolResult:
        # Only header lines can start this way: every line of a hunk begins with a space, + or -.
        refused = re.compile(
            r"^(?:(?:rename|copy) (?:from|to) |(?:old|new) mode |new file mode (?!100644)"
            r"|deleted file mode (?!100(?:644|755))|index \S+ (?:120000|160000)|GIT binary patch)",
            re.M,
        )
        if found := refused.search(patch):
            line = patch[found.start() :].split("\n", 1)[0]
            raise _fail(Code.DENIED, f"renames, copies, links, mode changes and binaries are refused: {line}")
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp) / "change.patch"
            file.write_bytes((patch if patch.endswith("\n") else patch + "\n").encode("utf-8"))
            try:
                stat = git(root, *SAFE_GIT, "apply", "--numstat", "-z", str(file))
                paths = [entry.split("\t", 2)[2] for entry in stat.split("\0") if entry]
                if not paths:
                    raise _fail(Code.INVALID_INPUT, "the patch changes nothing")
                self._check_writable(root, paths)
                git(root, *SAFE_GIT, "apply", "--check", "--whitespace=nowarn", str(file))
                git(root, *SAFE_GIT, "apply", "--whitespace=nowarn", str(file))
            except UnsafePath:
                raise
            except GitError as e:
                raise _fail(Code.CONFLICT, f"the patch does not apply: {str(e)[:500]}") from None
        return self._done(context, "changed: " + ", ".join(paths), {"files": paths})

    def _write_file(self, root, context, path, content) -> ToolResult:
        self._check_writable(root, [path])
        found = safe_path(root, path)
        data = content.encode("utf-8")
        if len(data) > MAX_WRITE:
            raise _fail(Code.TOO_LARGE, "the content is too large")
        if found.is_dir():
            raise _fail(Code.INVALID_INPUT, f"{path} is a folder")
        found.parent.mkdir(parents=True, exist_ok=True)
        temp = found.with_name(f".forge-{uuid4().hex}.tmp")
        temp.write_bytes(data)
        os.replace(temp, found)  # a new file, so a hard link elsewhere is not written through
        rel = found.relative_to(root).as_posix()
        return self._done(context, f"wrote {rel}", {"path": rel, "bytes": len(data)})

    # ---- running programs

    async def _program(
        self, argv: list[str], root: Path, context: CallContext, name: str, timeout: float
    ) -> dict:
        """Run one program and keep the evidence. Only the redacted output stays on disk."""
        folder = self.runs_dir / "tools" / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:8]}"
        p = await run_process(argv, root, folder, name=name, timeout=timeout)
        output = redact((p.stdout + "\n" + p.stderr).strip())
        log = folder / f"{name}.log"
        log.write_text(output, "utf-8", errors="replace", newline="\n")
        for suffix in ("in", "out", "err"):
            (folder / f"{name}.{suffix}").unlink(missing_ok=True)
        return {
            "command": [redact(a) for a in argv], "cwd": str(root), "exit_code": p.exit_code,
            "seconds": round(p.seconds, 3), "timed_out": p.timed_out,
            "passed": p.exit_code == 0 and not p.timed_out and p.ended is None,
            "artifact": str(log), "tail": output[-TAIL_CHARS:],
        }  # fmt: skip

    def _evidence(self, context: CallContext, runs: list[dict]) -> ToolResult:
        text = "\n\n".join(
            f"$ {' '.join(r['command'])}\nexit code {r['exit_code']} after {r['seconds']} s\n{r['tail']}"
            for r in runs
        )
        result = self._done(context, text, {"configured": True, "runs": runs})
        result = result.model_copy(update={"artifact": runs[-1]["artifact"]})
        failed = [r for r in runs if not r["passed"]]
        if not failed:
            return result
        late = any(r["timed_out"] for r in failed)
        message = "timed out" if late else f"failed with exit code {failed[0]['exit_code']}"
        return result.model_copy(
            update={
                "status": ToolStatus.TIMED_OUT if late else ToolStatus.FAILED,
                "error": IntegrationError(code=Code.TIMEOUT if late else Code.PROVIDER, message=message),
            }
        )

    async def _run_check(self, root, context, name) -> ToolResult:
        cfg = self._config(root)
        steps = {c.name: c for c in [*cfg.setup, *cfg.checks]} if cfg else {}
        if not (check := steps.get(name)):
            known = ", ".join(steps) or "none"
            raise _fail(Code.NOT_FOUND, f"no registered check is called {name!r} (registered: {known})")
        if not (exe := find_program(check.command[0], root)):
            raise _fail(Code.NOT_FOUND, f"command not found: {check.command[0]}")
        deadline = time.monotonic() + context.timeout_seconds
        lock = home() / "heavy-check.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        with lock.open("a+b") as handle:  # one build or test run at a time on this PC
            while not try_lock(handle):
                if time.monotonic() > deadline:
                    raise _fail(Code.TIMEOUT, "another check was still running")
                await asyncio.sleep(0.1)
            timeout = min(check.timeout_seconds, max(1, deadline - time.monotonic()))
            safe_name = "check-" + re.sub(r"[^A-Za-z0-9_-]", "_", name)[:60]
            run = await self._program([exe, *check.command[1:]], root, context, safe_name, timeout)
        return self._evidence(context, [run])

    def _targets(self, root: Path, paths: list[str] | None, writing: bool) -> list[str]:
        """Existing files to hand to a program, written so that none can be read as an option."""
        if paths is None:
            if not writing:
                return []
            protected = self._protected(root)
            paths = []
            for status, name in changed_entries(root):
                if "D" in status:
                    continue
                try:
                    if not self._refusal(root, name, protected):
                        paths.append(name)
                except UnsafePath:
                    pass
        elif writing:
            self._check_writable(root, paths)
        targets = []
        for path in paths:
            found, rel = self._readable(root, path)
            if not found.is_file():
                raise _fail(Code.NOT_FOUND, f"there is no file {path}")
            targets.append(f"./{rel}")
        return targets

    def _commands(self, root: Path, paths: list[str] | None, writing: bool) -> list[tuple[str, list[str]]]:
        """(tool, argv) from the built-in table, for the tools this project actually has."""
        targets = self._targets(root, paths, writing)
        everything = paths is None and not writing
        found: list[tuple[str, list[str]]] = []

        def of(*endings: str) -> list[str]:
            return [t for t in targets if t.lower().endswith(endings)]

        python = of(".py", ".pyi")
        has_python = any((root / f).is_file() for f in ("pyproject.toml", "ruff.toml", "requirements.txt"))
        ruff = find_program("ruff", root)
        if ruff and (python or (everything and has_python)):
            verb = ["format"] if writing else ["check", "--no-fix"]
            found.append(("ruff", [ruff, *verb, "--no-cache", "--force-exclude", "--", *(python or ["."])]))
        node = find_program("node", root)
        # node runs the script itself: an npm .cmd file would hand file names to the Windows shell.
        if writing:
            tool, script = "prettier", root / "node_modules/prettier/bin/prettier.cjs"
            chosen = of(".js", ".jsx", ".ts", ".tsx", ".json", ".css", ".scss", ".html", ".vue", ".md")
            flags = ["--write"]
        else:
            tool, script = "eslint", root / "node_modules/eslint/bin/eslint.js"
            chosen = of(".js", ".jsx", ".ts", ".tsx", ".vue", ".mjs", ".cjs") or (["."] if everything else [])
            flags = []
        if node and chosen and script.is_file():
            found.append((tool, [node, str(script), *flags, "--", *chosen]))
        pom = root / "pom.xml"
        if paths is None and pom.is_file() and "spotless" in pom.read_text("utf-8", errors="replace"):
            if (targets or not writing) and (mvn := find_program("mvn", root)):
                found.append(("spotless", [mvn, "-q", f"spotless:{'apply' if writing else 'check'}"]))
        return found

    async def _tool_runs(self, root, context, paths, writing: bool) -> ToolResult:
        commands = await asyncio.to_thread(self._commands, root, paths, writing)
        if not commands:
            what = "formatter" if writing else "linter"
            text = f"not configured: no {what} for these files"
            return self._done(context, text, {"configured": False, "runs": []})
        runs = [await self._program(c, root, context, t, context.timeout_seconds) for t, c in commands]
        return self._evidence(context, runs)

    async def _format(self, root, context, paths=None) -> ToolResult:
        return await self._tool_runs(root, context, paths, writing=True)

    async def _lint(self, root, context, paths=None) -> ToolResult:
        return await self._tool_runs(root, context, paths, writing=False)

    async def _static_analysis(self, root, context) -> ToolResult:
        ruff = find_program("ruff", root)
        if not ruff or not any(f.endswith(".py") for f in await asyncio.to_thread(self._files, root)):
            text = "not available: ruff is not installed or there is no Python code"
            return self._done(context, text, {"configured": False, "runs": []})
        argv = [ruff, "check", "--no-fix", "--no-cache", "--output-format", "concise", "--", "."]
        run = await self._program(argv, root, context, "ruff", context.timeout_seconds)
        return self._evidence(context, [run])

    # ---- dependencies

    def _dependencies(self, root, context) -> ToolResult:
        found = []
        for f in self._files(root):
            name = f.rsplit("/", 1)[-1].lower()
            if f.count("/") > 1 or not (reader := _reader(name)):
                continue
            try:
                path, _ = self._readable(root, f)
                if not path.is_file() or path.stat().st_size > MAX_READ:
                    continue
                ecosystem, items = reader(path.read_bytes())
            except (ValueError, TypeError, AttributeError, expat.ExpatError, UnsafePath, IntegrationFailure):
                found.append({"file": f, "error": "could not be read"})
                continue
            found.append({"file": f, "ecosystem": ecosystem, "dependencies": [redact(i) for i in items]})
        text = json.dumps(found, indent=1)
        return self._done(context, text, {"manifests": found})


def _python_requirements(raw: bytes) -> tuple[str, list[str]]:
    lines = (x.split(" #")[0].strip() for x in raw.decode("utf-8-sig", "replace").splitlines())
    return "python", [x for x in lines if x and not x.startswith(("#", "-"))]


def _pyproject(raw: bytes) -> tuple[str, list[str]]:
    data = tomllib.loads(raw.decode("utf-8-sig"))
    project = data.get("project") or {}
    items = list(project.get("dependencies") or [])
    for group in [*(project.get("optional-dependencies") or {}).values(),
                  *(data.get("dependency-groups") or {}).values()]:  # fmt: skip
        items += [x for x in group if isinstance(x, str)]
    poetry = ((data.get("tool") or {}).get("poetry") or {}).get("dependencies") or {}
    return "python", items + [n for n in poetry if n != "python"]


def _package_json(raw: bytes) -> tuple[str, list[str]]:
    data = json.loads(raw.decode("utf-8-sig"))
    keys = ("dependencies", "devDependencies", "peerDependencies")
    return "node", [f"{n}@{v}" for k in keys for n, v in (data.get(k) or {}).items()]


def _pom(raw: bytes) -> tuple[str, list[str]]:
    items = []
    for dep in _parse_xml(raw).iter():
        if _local(dep) == "dependency":
            values = {_local(c): (c.text or "").strip() for c in dep}
            items.append(":".join(values[k] for k in ("groupId", "artifactId", "version") if values.get(k)))
    return "maven", items


def _gradle(raw: bytes) -> tuple[str, list[str]]:
    pattern = (
        r"""^\s*(?:implementation|api|compileOnly|runtimeOnly|testImplementation)\s*\(?\s*["']([^"']+)"""
    )
    return "gradle", re.findall(pattern, raw.decode("utf-8", "replace"), re.M)


def _reader(name: str) -> Callable[[bytes], tuple[str, list[str]]] | None:
    if name.startswith("requirements") and name.endswith(".txt"):
        return _python_requirements
    return {
        "pyproject.toml": _pyproject, "package.json": _package_json, "pom.xml": _pom,
        "build.gradle": _gradle, "build.gradle.kts": _gradle,
    }.get(name)  # fmt: skip


# ---- quality reports

_MAX_REPORT = 5 * 2**20
_MAX_SEEN = 20_000


class TestCounts(BaseModel):
    __test__ = False  # not a pytest class

    tests: int
    failures: int
    errors: int
    skipped: int


class Coverage(BaseModel):
    lines_covered: int
    lines_total: int


class QualityReports(BaseModel):
    """None means no report was found, which is not the same as zero."""

    tests: TestCounts | None = None
    coverage: Coverage | None = None
    files: list[str] = []
    unreadable: list[str] = []


def _parse_xml(raw: bytes) -> Element:
    """Parse without ever expanding an entity; a document that declares one is refused."""
    builder, parser = TreeBuilder(), expat.ParserCreate()

    def refuse(*_):
        raise ValueError("XML entities are not allowed")

    parser.EntityDeclHandler = refuse
    parser.StartElementHandler, parser.EndElementHandler = builder.start, builder.end
    parser.CharacterDataHandler = builder.data
    parser.Parse(raw, True)
    return builder.close()


def _local(element: Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _junit(root: Element) -> list[int] | None:
    if root.tag not in ("testsuite", "testsuites"):
        return None
    totals = [0, 0, 0, 0]
    for suite in root.iter("testsuite"):
        if suite.find("testsuite") is not None:
            continue  # its numbers repeat those of the suites inside
        cases = suite.findall("testcase")
        for i, (key, tag) in enumerate(
            [("tests", None), ("failures", "failure"), ("errors", "error"), ("skipped", "skipped")]
        ):
            counted = len(cases) if tag is None else sum(c.find(tag) is not None for c in cases)
            totals[i] += int(suite.get(key, counted))
    return totals


def _report_files(folder: Path):
    seen = 0
    for here, dirs, files in os.walk(folder):
        dirs[:] = sorted(
            d for d in dirs
            if d not in _INSTALLED | {".git"} and not os.path.isjunction(os.path.join(here, d))
        )  # fmt: skip
        for name in sorted(files):
            seen += 1
            if seen > _MAX_SEEN:
                return
            path = Path(here) / name
            if (name.lower().endswith((".xml", ".info", ".lcov"))) and not path.is_symlink():
                yield path


def detect_quality_reports(folder: Path) -> QualityReports:
    """Counts from the JUnit, Cobertura and lcov reports found under `folder`."""
    folder = Path(folder)
    found = QualityReports()
    tests: list[int] | None = None
    lines: dict[str, list[int]] = {}  # by format: the same run is often written in both
    for path in _report_files(folder):
        rel = path.relative_to(folder).as_posix()
        xml = path.suffix.lower() == ".xml"
        try:
            if path.stat().st_size > _MAX_REPORT:
                found.unreadable.append(rel)
                continue
            raw = path.read_bytes()
            if xml:
                root = _parse_xml(raw)
                if counts := _junit(root):
                    tests = [a + b for a, b in zip(tests or [0, 0, 0, 0], counts, strict=True)]
                elif root.tag == "coverage" and root.get("lines-valid") is not None:
                    total = lines.setdefault("xml", [0, 0])
                    total[0] += int(root.get("lines-covered", ""))
                    total[1] += int(root.get("lines-valid", ""))
                else:
                    continue
            else:
                text = raw.decode("utf-8", "replace")
                hit, have = (re.findall(rf"^{k}:(\d+)\s*$", text, re.M) for k in ("LH", "LF"))
                if not have:
                    continue
                total = lines.setdefault("lcov", [0, 0])
                total[0] += sum(map(int, hit))
                total[1] += sum(map(int, have))
        except (OSError, ValueError, expat.ExpatError, LookupError):
            found.unreadable.append(rel)
            continue
        found.files.append(rel)
    if tests:
        found.tests = TestCounts(tests=tests[0], failures=tests[1], errors=tests[2], skipped=tests[3])
    if lines:
        covered, total = lines.get("xml") or lines["lcov"]
        found.coverage = Coverage(lines_covered=covered, lines_total=total)
    return found
