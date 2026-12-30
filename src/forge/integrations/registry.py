"""Load integration definitions from files, and keep the database's index of them and the user's choices.

The files are the definitions: FORGE's own, then ~/.forge/integrations, then a project's .forge/integrations.
The last one comes with a repository, so it is not trusted: it can only take away from what the others allow.
"""

import difflib
import json
import re
from collections.abc import Collection, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path, PureWindowsPath
from typing import Any, Literal

import yaml
from pydantic import ValidationError

from ..config import ROOT, home
from ..context import redact
from ..db import DB, now
from ..registry import _parse, _why
from .contract import (
    SECRET_REF,
    Health,
    HealthState,
    IntegrationDefinition,
    IntegrationErrorCode,
    IntegrationFailure,
    Operation,
    RiskClass,
)
from .endpoints import check_endpoint
from .gateway import Entry

PROJECT_INTEGRATIONS = ".forge/integrations"
MAX_FILE_BYTES = 64 * 1024

_SHELLS = {
    "cmd", "command", "powershell", "pwsh", "bash", "sh", "zsh", "dash", "fish", "ksh", "csh", "wsl",
    "wscript", "cscript", "mshta", "rundll32",
}  # fmt: skip
_SCRIPTS = {".bat", ".ps1", ".vbs", ".wsf", ".sh"}
_NPM_VERSION = r"@\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
_NPM_PINNED = re.compile(rf"(?:@[\w.-]+/)?[\w.-]+{_NPM_VERSION}")
_PY_PINNED = re.compile(r"[\w.-]+(?:\[[\w,.-]+\])?(?:==|@)\d+(?:\.\d+)*(?:(?:a|b|rc|\.post|\.dev)\d+)*")
# Options of the package runners whose next argument is not the package.
_TAKES_VALUE = {"--python", "--index", "--index-url", "--default-index", "--extra-index-url", "--registry"}
_SECRET_OPTION = re.compile(r"--?[\w-]*(?:token|secret|password|passwd|api[_-]?key|access[_-]?key)", re.I)
_DOWN = {HealthState.DEGRADED, HealthState.AUTH_REQUIRED, HealthState.DISCONNECTED}
_UNFINISHED = "r.status NOT IN ('delivered', 'failed', 'cancelled')"


@dataclass(frozen=True)
class Problem:
    path: str
    id: str
    message: str
    level: Literal["error", "warning"] = "error"

    def __str__(self) -> str:
        return f"{self.path}: {self.message}"


@dataclass(frozen=True)
class Effective:
    """One integration as it applies to one project (or to none)."""

    definition: IntegrationDefinition
    enabled: bool
    why: str  # why it is off; empty when it is on
    source: str  # builtin or global
    path: str


@dataclass
class _Loaded:
    definitions: dict[str, IntegrationDefinition] = field(default_factory=dict)
    sources: dict[str, tuple[str, str]] = field(default_factory=dict)  # id -> (layer, file)
    off: dict[str, str] = field(default_factory=dict)  # id -> why a file keeps it off
    problems: list[Problem] = field(default_factory=list)
    hashes: dict[str, str] = field(default_factory=dict)  # config_hash before a project narrows


def _files(folder: Path) -> list[Path]:
    return sorted([*folder.glob("*.yaml"), *folder.glob("*.yml")]) if folder.is_dir() else []


def _read(path: Path) -> dict:
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("the file is too large for a definition")
    text = path.read_text("utf-8-sig")
    # Aliases let a few lines stand for a huge structure.
    if any(isinstance(e, yaml.AliasEvent) for e in yaml.parse(text, yaml.SafeLoader)):
        raise ValueError("YAML aliases are not allowed here")
    return _parse(text)


def _merge(old: dict, new: dict) -> dict:
    """Fields given win, mappings are merged key by key and lists replace."""
    merged = dict(old)
    for key, value in new.items():
        both = isinstance(value, dict) and isinstance(merged.get(key), dict)
        merged[key] = _merge(merged[key], value) if both else value
    return merged


# ---- checking one definition


def _looks_secret(key: str, value: str) -> bool:
    if re.fullmatch(SECRET_REF, value):
        return False
    pair = f"{key.upper()}={value}"
    return redact(value) != value or redact(pair) != pair


def _leaves(key: str, value: Any):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _leaves(str(k), v)
    elif isinstance(value, list):
        for v in value:
            yield from _leaves(key, v)
    elif isinstance(value, str):
        yield key, value


def _packages(program: str, args: list[str]) -> list[str] | None:
    """What a package runner would download. None when the program is not one."""
    if program in ("uv", "npm", "pnpm", "yarn", "pipx"):
        lead = {"uv": ["tool", "run"], "npm": ["exec"], "pipx": ["run"]}.get(program, ["dlx"])
        if args[: len(lead)] != lead:
            return None
        args = args[len(lead) :]
    elif program not in ("npx", "uvx", "bunx"):
        return None
    named, extra, rest = [], [], iter(args)
    for arg in rest:
        option, eq, value = arg.partition("=")
        if option in ("--from", "--package", "--spec") or (option == "-p" and program in ("npx", "npm")):
            named.append(value if eq else next(rest, ""))
        elif option in ("--with", "--with-editable"):
            extra += (value if eq else next(rest, "")).split(",")
        elif option in _TAKES_VALUE or option == "-p":
            if not eq:
                next(rest, "")
        elif option in ("-c", "--call") and program in ("npx", "npm"):
            return [arg]  # a shell command line, which is never pinned
        elif arg != "--" and not arg.startswith("-"):
            return (named or [arg]) + extra
    return (named or [""]) + extra


def _command_problems(command: list[str]):
    path = PureWindowsPath(command[0].strip().rstrip(". ")) if command else None
    if not path or not path.name:
        yield "command needs a program"
        return
    program = path.stem.lower() if path.suffix.lower() in (".exe", ".cmd", ".com") else path.name.lower()
    if program in _SHELLS or path.suffix.lower() in _SCRIPTS:
        yield f"command may not run a shell or a script ({path.name}); name the program itself"
    npm = program in ("npx", "npm", "pnpm", "yarn", "bunx")
    for package in _packages(program, command[1:]) or []:
        if not (_NPM_PINNED if npm else _PY_PINNED).fullmatch(package):
            wanted = "name@1.2.3" if npm else "name==1.2.3"
            yield f"{program} must be given an exact version, such as {wanted}"
    for n, arg in enumerate(command[1:], 1):
        key, eq, value = arg.partition("=")
        if not eq and _SECRET_OPTION.fullmatch(arg) and n + 1 < len(command):
            key, value = arg, command[n + 1]
        if redact(arg) != arg or (_SECRET_OPTION.fullmatch(key) and _looks_secret("TOKEN", value)):
            yield "command seems to hold a credential; pass it through environment as a secretref://"
            return


def _errors(d: IntegrationDefinition, adapters: Mapping[str, Collection[str]] | None):
    if d.kind == "mcp_server":
        if d.transport == "stdio" and not d.command:
            yield "a stdio MCP server needs a command"
        elif d.transport == "streamable_http" and not d.endpoint:
            yield "a streamable_http MCP server needs an endpoint"
        elif not d.transport:
            yield "an MCP server needs a transport: stdio or streamable_http"
    elif adapters is not None and d.kind in adapters and d.adapter not in adapters[d.kind]:
        yield f"unknown adapter {d.adapter!r}; there are {', '.join(sorted(adapters[d.kind]))}"
    if d.command:
        yield from _command_problems(d.command)
    if d.endpoint:
        if redact(d.endpoint) != d.endpoint:
            yield "endpoint seems to hold a credential; use a secret reference"
        try:
            check_endpoint(d.endpoint, allow_local=d.settings.get("local") is True, resolve=None)
        except IntegrationFailure as e:
            yield f"endpoint: {e.error.message}"
    for name, ref in d.headers.items():
        if not re.fullmatch(SECRET_REF, ref):
            yield f"header {name} must be a secret reference, such as secretref://github/token"
    for where, values in (("environment", d.environment), ("settings", d.settings)):
        for key, value in _leaves("", values):
            if value.startswith("secretref://") and not re.fullmatch(SECRET_REF, value):
                yield f"{where}.{key} is not a valid secret reference"
            elif _looks_secret(key, value):
                yield f"{where}.{key} seems to hold a credential; store it and use a secretref://"


# ---- what a project may change


def _names(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError("expected a list of names")
    return value


def _narrow(
    base: IntegrationDefinition, raw: dict, known: Mapping[str, RiskClass]
) -> tuple[IntegrationDefinition, bool, list[str]]:
    """The definition as a project file leaves it, whether it switches it off, and what was refused.

    Raises ValueError for a value that cannot be read, so that a mistake never leaves the looser setting.
    """
    refused: list[str] = []
    changes: dict[str, Any] = {}
    off = False
    seen = base.model_dump(mode="json")
    allowed = base.permissions

    def refuse(what: str) -> None:
        refused.append(f"a project file cannot {what}; ignored")

    for key, value in raw.items():
        if key == "id":
            continue
        if key == "enabled":
            if not isinstance(value, bool):
                raise ValueError("enabled must be true or false")
            off = not value
            if value and not base.enabled:
                refuse("enable an integration")
        elif key == "timeout_seconds":
            if isinstance(value, bool) or not isinstance(value, int | float) or not value > 0:
                raise ValueError("timeout_seconds must be a number above 0")
            if value > base.timeout_seconds:
                refuse("lengthen the timeout")
            else:
                changes[key] = float(value)
        elif key == "scope":
            if not isinstance(value, dict):
                raise ValueError("scope must be a mapping")
            for part, given in value.items():
                if part != "agents":
                    if given != seen["scope"].get(part):
                        refuse(f"change scope.{part}")
                    continue
                given, agents = _names(given), base.scope.agents
                if "*" in agents:
                    narrowed = given
                else:
                    if set(given) - set(agents):
                        refuse("add agents")
                    narrowed = agents if "*" in given else [a for a in agents if a in given]
                changes["scope"] = base.scope.model_copy(update={"agents": narrowed})
        elif key == "permissions":
            if not isinstance(value, dict):
                raise ValueError("permissions must be a mapping")
            new: dict[str, Any] = {}
            for part, given in value.items():
                if part == "tools":
                    given = _names(given)
                    if set(given) - set(allowed.tools) - set(allowed.approval_required):
                        refuse("add tools")
                    new[part] = [t for t in allowed.tools if t in given]
                elif part == "denied":
                    new[part] = list(dict.fromkeys([*allowed.denied, *_names(given)]))
                elif part == "approval_required":
                    asked = list(allowed.approval_required)
                    for tool in _names(given):
                        if tool in asked:
                            continue
                        # A production tool that was only listed in `tools` is refused; asking would allow it.
                        risks = (allowed.risk.get(tool), known.get(tool))
                        if tool in allowed.tools and RiskClass.PRODUCTION not in risks:
                            asked.append(tool)
                        else:
                            refuse(f"add {tool} to the tools that may be called")
                    new[part] = asked
                elif part == "risk":
                    if not isinstance(given, dict):
                        raise ValueError("permissions.risk must map tool names to risk classes")
                    risk = dict(allowed.risk)
                    for tool, level in given.items():
                        level = RiskClass(level)
                        floors = [r for r in (allowed.risk.get(tool), known.get(tool)) if r is not None]
                        if any(level.rank < r.rank for r in floors):
                            refuse(f"lower the risk of {tool}")
                        else:
                            risk[tool] = level
                    new[part] = risk
                else:
                    refuse(f"set permissions.{part}")
            changes["permissions"] = allowed.model_copy(update=new)
        elif key not in seen or value != seen[key]:
            refuse(f"set {key}")
    return base.model_copy(update=changes), off, refused


class IntegrationRegistry:
    """The gateway's Catalog. Files are read again for every question, so an edit counts at once."""

    def __init__(
        self,
        db: DB,
        *,
        builtin: Path | None = None,
        global_dir: Path | None = None,
        adapters: Mapping[str, Collection[str]] | None = None,  # kind -> adapter names that exist
        agents: Collection[str] | None = None,  # None: those in the agents table
    ):
        self.db = db
        self.builtin = builtin or ROOT / "config" / "integrations"
        self.global_dir = global_dir or home() / "integrations"
        self.adapters, self.agents = adapters, agents
        self._held: dict[int | None, _Loaded] | None = None

    # ---- reading

    @contextmanager
    def still(self):
        """Read each file only once until the end of the block, for questions that belong together."""
        outer, self._held = self._held, self._held if self._held is not None else {}
        try:
            yield
        finally:
            self._held = outer

    def _base(self) -> _Loaded:
        if self._held is None:
            return self._read_base()
        if None not in self._held:
            self._held[None] = self._read_base()
        found = self._held[None]
        return replace(  # callers narrow what they get
            found, definitions=dict(found.definitions), off=dict(found.off), problems=list(found.problems)
        )

    def _read_base(self) -> _Loaded:
        loaded, merged = _Loaded(), {}
        for layer, folder in (("builtin", self.builtin), ("global", self.global_dir)):
            here: set[str] = set()
            for path in _files(folder):
                id, errors = path.stem, []
                try:
                    raw = _read(path)
                    if raw.get("id") != id:
                        errors = [f"id {raw.get('id')!r} must match the file name"]
                    elif id in here:
                        errors = [f"the id {id} is already used in this folder"]
                    else:
                        candidate = _merge(merged.get(id, {}), raw)
                        definition = IntegrationDefinition.model_validate(candidate)
                        errors = list(_errors(definition, self.adapters))
                except (ValidationError, ValueError, OSError, yaml.YAMLError, RecursionError) as e:
                    errors = [_why(e)]
                here.add(id)
                if errors:
                    loaded.problems += [Problem(str(path), id, redact(m)) for m in errors]
                    if id in loaded.definitions:
                        loaded.off[id] = f"{path} cannot be used; fix or remove it"
                    continue
                merged[id] = candidate
                loaded.definitions[id] = definition
                loaded.sources[id] = (layer, str(path))
        # The user's choice is about the definition without any project's narrowing.
        loaded.hashes = {id: d.config_hash for id, d in loaded.definitions.items()}
        self._scope_warnings(loaded)
        return loaded

    def _scope_warnings(self, loaded: _Loaded) -> None:
        projects = {r["name"] for r in self.db.all("SELECT name FROM projects")}
        agents = set(self.agents or [r["id"] for r in self.db.all("SELECT id FROM agents")])
        for id, d in loaded.definitions.items():
            for what, named, known in (
                ("project", d.scope.projects, projects),
                ("agent", d.scope.agents, agents),
            ):
                for name in named:
                    if name != "*" and name not in known and (known or what == "project"):
                        message = f"scope names the {what} {name!r}, which does not exist"
                        loaded.problems.append(Problem(loaded.sources[id][1], id, message, "warning"))

    def _load(self, project_id: int | None = None) -> _Loaded:
        if self._held is None or not project_id:
            return self._read_project(project_id)
        if project_id not in self._held:
            self._held[project_id] = self._read_project(project_id)
        return self._held[project_id]

    def _read_project(self, project_id: int | None) -> _Loaded:
        loaded = self._base()
        row = self.db.one("SELECT path FROM projects WHERE id = ?", project_id) if project_id else None
        if row is None:
            return loaded
        here: set[str] = set()
        for path in _files(Path(row["path"]) / PROJECT_INTEGRATIONS):
            id, refused = path.stem, []
            base = loaded.definitions.get(id)
            try:
                if base is None:
                    refused = ["a project file cannot add an integration; ignored"]
                else:
                    raw = _read(path)
                    if raw.get("id") != id:
                        raise ValueError(f"id {raw.get('id')!r} must match the file name")
                    if id in here:
                        raise ValueError(f"the id {id} is already used in this folder")
                    narrowed, off, refused = _narrow(base, raw, self._risks(id))
                    loaded.definitions[id] = narrowed
                    if off:
                        loaded.off.setdefault(id, "this project switches it off")
            except (ValidationError, ValueError, TypeError, OSError, yaml.YAMLError, RecursionError) as e:
                refused = [_why(e)]
                loaded.off[id] = f"{path} cannot be used; fix or remove it"
            here.add(id)
            loaded.problems += [Problem(str(path), id, redact(m)) for m in refused]
        return loaded

    @property
    def problems(self) -> list[Problem]:
        """Everything wrong with any layer of any registered project."""
        found = dict.fromkeys(self._base().problems)
        for row in self.db.all("SELECT id FROM projects ORDER BY id"):
            found |= dict.fromkeys(self._load(row["id"]).problems)
        return list(found)

    def _known(self, id: str, loaded: _Loaded) -> IntegrationDefinition:
        if id in loaded.definitions:
            return loaded.definitions[id]
        close = difflib.get_close_matches(id, loaded.definitions, 3, 0.5)
        hint = f"; did you mean {', '.join(close)}?" if close else ""
        raise IntegrationFailure(IntegrationErrorCode.NOT_FOUND, f"there is no integration {id!r}{hint}")

    def get(self, id: str, project_id: int | None = None) -> IntegrationDefinition:
        return self._known(id, self._load(project_id))

    def definitions_for(self, project_id: int | None = None) -> dict[str, IntegrationDefinition]:
        return self._load(project_id).definitions

    def effective(self, id: str, project_id: int | None = None) -> Effective:
        return self._effective(id, self._load(project_id))

    def _effective(self, id: str, loaded: _Loaded) -> Effective:
        definition = self._known(id, loaded)
        layer, path = loaded.sources[id]
        row = self.db.one("SELECT enabled, enabled_hash FROM integrations WHERE id = ?", id)
        if id in loaded.off:
            enabled, why = False, loaded.off[id]
        elif row is None or row["enabled_hash"] is None:
            enabled = definition.enabled
            why = "" if enabled else "it has not been switched on"
        elif row["enabled_hash"] == "":
            enabled, why = False, "you switched it off"
        elif row["enabled"] and row["enabled_hash"] == loaded.hashes[id]:
            enabled, why = True, ""
        else:
            enabled, why = False, "its definition changed since you switched it on; enable it again"
        return Effective(definition, enabled, why, layer, path)

    # ---- the gateway's Catalog

    def lookup(self, integration_id: str, operation: str, project_id: int | None) -> Entry:
        loaded = self._load(project_id)
        if integration_id not in loaded.definitions:
            return Entry()
        found = self._effective(integration_id, loaded)
        row = self.db.one(
            "SELECT * FROM integration_operations WHERE integration_id = ? AND name = ? AND present = 1",
            integration_id, operation,
        )  # fmt: skip
        if row is None:
            return Entry(found.definition, found.enabled)
        mcp = found.definition.kind == "mcp_server"
        reviewed = not mcp or row["reviewed_hash"] == row["schema_hash"]
        return Entry(found.definition, found.enabled, self._operation(row), reviewed)

    def _operation(self, row) -> Operation:
        return Operation(
            integration_id=row["integration_id"], name=row["name"], description=row["description"],
            input_schema=json.loads(row["input_schema"]),
            output_schema=json.loads(row["output_schema"]) if row["output_schema"] else None,
            risk=row["risk"], idempotent=bool(row["idempotent"]),
            scopes=json.loads(row["scopes"]), target=row["target"],
        )  # fmt: skip

    def operations(self, id: str) -> list[Operation]:
        rows = self.db.all(
            "SELECT * FROM integration_operations WHERE integration_id = ? AND present = 1 ORDER BY name", id
        )
        return [self._operation(r) for r in rows]

    def _risks(self, id: str) -> dict[str, RiskClass]:
        rows = self.db.all(
            "SELECT name, risk FROM integration_operations WHERE integration_id = ? AND risk IS NOT NULL", id
        )
        return {r["name"]: RiskClass(r["risk"]) for r in rows}

    # ---- the index and the user's choices

    def _event(self, event_type: str, id: str, details: dict | None = None) -> None:
        self.db.insert(
            "registry_events", event_type=event_type, entity_type="integration", entity_id=id,
            timestamp=now(), details_json=json.dumps(details or {}, sort_keys=True),
        )  # fmt: skip

    def sync(self) -> list[tuple[str, str]]:
        """Make the index match the files. Returns (event, id) for each real change."""
        loaded = self._base()
        broken = {p.path for p in loaded.problems if p.level == "error"}
        changes: list[tuple[str, str]] = []
        with self.db.tx():
            old = {r["id"]: r for r in self.db.all("SELECT * FROM integrations")}
            for id, d in sorted(loaded.definitions.items()):
                if id in loaded.off and id in old:  # a broken file: what was indexed stays until it is fixed
                    continue
                layer, path = loaded.sources[id]
                values = {
                    "kind": d.kind, "name": d.name or id, "adapter": d.adapter, "version": d.version,
                    "trust": d.trust, "source": layer, "definition_path": path,
                    "definition": d.model_dump_json(), "auth_ref": d.auth_ref,
                    "config_hash": d.config_hash, "present": 1,
                }  # fmt: skip
                self._put(id, values, old.get(id), changes)
                self._models(d)
            for id, row in sorted(old.items()):
                gone = id not in loaded.definitions and row["definition_path"] not in broken
                if gone and row["present"]:
                    self.db.run("UPDATE integrations SET present = 0, updated_at = ? WHERE id = ?", now(), id)
                    self._event("removed", id)
                    changes.append(("removed", id))
        return changes

    def _put(self, id: str, values: dict, row, changes: list) -> None:
        if row is None:
            self.db.insert("integrations", id=id, updated_at=now(), **values)
        else:
            if any(row[c] != v for c, v in values.items()):
                sets = ", ".join(f"{c} = ?" for c in values)
                self.db.run(
                    f"UPDATE integrations SET {sets}, updated_at = ? WHERE id = ?",
                    *values.values(), now(), id,
                )  # fmt: skip
            # Switched off for good: changing the file back does not switch it on again.
            if row["enabled"] and row["enabled_hash"] != values["config_hash"]:
                self.db.run("UPDATE integrations SET enabled = 0 WHERE id = ?", id)
        if row is None or not row["present"]:
            event, details = "added", {"hash": values["config_hash"]}
        elif row["config_hash"] != values["config_hash"]:
            event, details = "changed", {"old_hash": row["config_hash"], "hash": values["config_hash"]}
        else:
            return
        self._event(event, id, details)
        changes.append((event, id))

    def _models(self, d: IntegrationDefinition) -> None:
        want = {m.id: (m.context_limit, m.model_dump_json()) for m in d.models}
        rows = self.db.all("SELECT * FROM provider_models WHERE provider_id = ?", d.id)
        have = {r["model"]: (r["context_limit"], r["info"]) for r in rows}
        for model in have.keys() - want.keys():
            self.db.run("DELETE FROM provider_models WHERE provider_id = ? AND model = ?", d.id, model)
        for model, (limit, info) in want.items():
            if have.get(model) != (limit, info):
                self.db.run(
                    "INSERT OR REPLACE INTO provider_models VALUES (?, ?, ?, ?)", d.id, model, limit, info
                )

    def _indexed(self, id: str) -> _Loaded:
        """The definitions, with a row in the index for this one."""
        self.sync()
        loaded = self._base()
        self._known(id, loaded)
        return loaded

    def enable(self, id: str) -> None:
        loaded = self._indexed(id)
        if id in loaded.off:
            raise IntegrationFailure(IntegrationErrorCode.INVALID_INPUT, loaded.off[id])
        self._choose(id, True, loaded.definitions[id].config_hash, "enabled")

    def disable(self, id: str) -> None:
        self._indexed(id)
        self._choose(id, False, "", "disabled")

    def _choose(self, id: str, on: bool, hash: str, event: str) -> None:
        with self.db.tx():
            row = self.db.one("SELECT enabled, enabled_hash FROM integrations WHERE id = ?", id)
            if (bool(row["enabled"]), row["enabled_hash"]) != (on, hash):
                self.db.run(
                    "UPDATE integrations SET enabled = ?, enabled_hash = ?, updated_at = ? WHERE id = ?",
                    int(on), hash, now(), id,
                )  # fmt: skip
                self._event(event, id)

    # ---- operations

    def record_operations(self, id: str, operations: list[Operation]) -> None:
        """Keep what an integration says it offers. Being recorded allows nothing."""
        definition = self._indexed(id).definitions[id]
        mcp = definition.kind == "mcp_server"
        with self.db.tx():
            self.db.run("UPDATE integration_operations SET present = 0 WHERE integration_id = ?", id)
            for op in operations:
                if op.integration_id != id:
                    raise IntegrationFailure(
                        IntegrationErrorCode.INVALID_INPUT, f"{op.name} belongs to {op.integration_id}"
                    )
                # A server's own word on risk is never kept: that column is then the user's review.
                risk = None if mcp or op.risk is None else op.risk.value
                self.db.run(
                    "INSERT INTO integration_operations (integration_id, name, description, input_schema, "
                    "output_schema, risk, idempotent, scopes, target, schema_hash, seen_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT (integration_id, name) DO UPDATE SET description = excluded.description, "
                    "input_schema = excluded.input_schema, output_schema = excluded.output_schema, "
                    f"risk = {'risk' if mcp else 'excluded.risk'}, idempotent = excluded.idempotent, "
                    "scopes = excluded.scopes, target = excluded.target, "
                    "schema_hash = excluded.schema_hash, seen_at = excluded.seen_at, present = 1",
                    id, op.name, op.description, json.dumps(op.input_schema),
                    None if op.output_schema is None else json.dumps(op.output_schema),
                    risk, int(op.idempotent), json.dumps(op.scopes), op.target, op.schema_hash, now(),
                )  # fmt: skip

    def review(self, id: str, tool: str, risk: RiskClass | None = None) -> None:
        """The user has read an MCP tool and says how risky it is (by default, what the definition says)."""
        definition = self.get(id)
        row = self.db.one(
            "SELECT * FROM integration_operations WHERE integration_id = ? AND name = ? AND present = 1",
            id, tool,
        )  # fmt: skip
        if definition.kind != "mcp_server":
            raise IntegrationFailure(IntegrationErrorCode.INVALID_INPUT, "only MCP tools are reviewed")
        if row is None:
            raise IntegrationFailure(IntegrationErrorCode.UNKNOWN_OPERATION, f"{id} has no tool {tool!r}")
        risk = risk or definition.permissions.risk.get(tool)
        if risk is None:
            raise IntegrationFailure(IntegrationErrorCode.INVALID_INPUT, f"say how risky {tool} is")
        with self.db.tx():
            self.db.run(
                "UPDATE integration_operations SET risk = ?, reviewed_hash = schema_hash "
                "WHERE integration_id = ? AND name = ?",
                RiskClass(risk).value, id, tool,
            )  # fmt: skip
            self._event("reviewed", id, {"tool": tool, "risk": str(risk), "hash": row["schema_hash"]})

    # ---- runs and health

    def affected_runs(self, id: str) -> list[str]:
        """Unfinished workflow runs that have called this integration or wait to."""
        rows = self.db.all(
            "SELECT r.id FROM workflow_runs r WHERE " + _UNFINISHED + " AND r.id IN ("
            "SELECT run_id FROM tool_invocations WHERE integration_id = ? "
            "UNION SELECT run_id FROM tool_approvals WHERE integration_id = ? AND status = 'pending' "
            "UNION SELECT run_id FROM model_calls WHERE provider_id = ?) ORDER BY r.id",
            id, id, id,
        )  # fmt: skip
        return [r["id"] for r in rows]

    def save_health(self, id: str, health: Health, project_id: int = 0) -> None:
        self._indexed(id)
        ok = health.state == HealthState.HEALTHY
        down = health.state in _DOWN
        at = health.checked_at.isoformat(timespec="seconds")
        # `disabled` and `unknown` say nothing about the connection, so the count stays.
        count = "0" if ok else "failures + 1" if down else "failures"
        self.db.run(
            "INSERT INTO integration_connections (integration_id, project_id, state, detail, version, "
            "protocol_version, latency_ms, failures, checked_at, ok_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (integration_id, project_id) DO UPDATE SET state = excluded.state, "
            "detail = excluded.detail, version = excluded.version, "
            "protocol_version = excluded.protocol_version, latency_ms = excluded.latency_ms, "
            f"failures = {count}, checked_at = excluded.checked_at, ok_at = COALESCE(excluded.ok_at, ok_at)",
            id, project_id, health.state.value, redact(health.detail)[:500], health.version,
            health.protocol_version, health.latency_ms, int(down), at, at if ok else None,
        )  # fmt: skip

    def status(self, id: str, project_id: int = 0) -> dict[str, Any]:
        """Whether it is on, why not, and what the last check found."""
        found = self.effective(id, project_id or None)
        row = self.db.one(
            "SELECT * FROM integration_connections WHERE integration_id = ? AND project_id = ?",
            id, project_id,
        )  # fmt: skip
        keys = ("detail", "version", "protocol_version", "latency_ms", "checked_at", "ok_at")
        last = {k: row[k] if row else None for k in keys}
        state = row["state"] if row else HealthState.UNKNOWN.value
        if not found.enabled:
            state, last["detail"] = HealthState.DISABLED.value, found.why
        return {
            "id": id, "enabled": found.enabled, "why": found.why, "source": found.source, "state": state,
            "failures": row["failures"] if row else 0, **last,
        }  # fmt: skip


# ---- new definitions

_COMMON = """\
id: my-integration        # lower case and hyphens; also the file name
kind: {kind}
name: My integration
enabled: false            # or switch it on with FORGE, which asks again after the definition changes
trust: untrusted          # untrusted, reviewed or official
"""
_TOOLS = """\
scope:
  projects: ["*"]         # project names
  agents: []              # agent ids; empty means nobody, "*" means all
permissions:
  tools: []               # exact names; anything not listed cannot be called
  approval_required: []   # allowed, but asks you first
  denied: []
  risk: {}                # name: read_only, write_local, external_write, destructive or production
timeout_seconds: 60
"""
_TEMPLATES = {
    "mcp_server": _TOOLS
    + """\
transport: stdio          # or streamable_http with `endpoint:`
command: ["uvx", "some-mcp-server==1.0.0"]   # an exact version, never a shell
environment: {}           # plain values, or secretref://name/key for credentials
""",
    "connector": _TOOLS
    + """\
adapter: github
endpoint: https://api.github.com
auth_ref: secretref://my-integration/token   # never the token itself
""",
    "model_provider": """\
adapter: openai_compatible
# endpoint: https://api.example.com/v1
auth_ref: secretref://my-integration/key
receives_code: false      # true lets repository content be sent to it
models: []                # - {id: model-name, context_limit: null, input_price: null}
""",
    "agent_runtime": """\
adapter: cli
receives_code: true
scope:
  projects: ["*"]
  agents: ["*"]
""",
    "native": _TOOLS,
}


def template(kind: str) -> str:
    if kind not in _TEMPLATES:
        raise IntegrationFailure(
            IntegrationErrorCode.INVALID_INPUT, f"the kind must be one of {', '.join(_TEMPLATES)}"
        )
    return _COMMON.format(kind=kind) + _TEMPLATES[kind]
