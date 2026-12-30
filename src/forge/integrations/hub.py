"""One place where the parts of the integration layer meet: files, credentials, backends, gateway and routing.

Making a hub starts nothing and sends nothing. A server or service is contacted only by a call through the
gateway, or by a check that the user asked for.
"""

import json
import sys
import time
from collections.abc import Callable
from functools import cached_property
from pathlib import Path

import yaml

from ..adapters import Adapter, all_adapters
from ..config import Settings, home, load_settings
from ..contract import ErrorCategory, ToolServer
from ..db import DB, now
from . import connectors, providers, secrets
from .contract import (
    Caller,
    Health,
    HealthState,
    IntegrationDefinition,
    IntegrationErrorCode,
    IntegrationFailure,
    ModelInfo,
    ModelProviderAdapter,
    Operation,
    RiskClass,
    ToolBackend,
    ToolCall,
)
from .gateway import ToolGateway
from .permissions import Decision, decide
from .registry import IntegrationRegistry
from .routing import Offer
from .runtimes import CliRuntime
from .secrets import WindowsSecretStore
from .toolchain import RepositoryTools

SERVER = "forge"  # the name of the tool server, as engines see it
TOOL_KINDS = ("native", "mcp_server", "connector")


class Integrations:
    def __init__(self, db: DB, settings: Settings | None = None, adapters: dict[str, Adapter] | None = None):
        self.db = db
        self.settings = settings or load_settings()
        self.adapters = all_adapters(self.settings) if adapters is None else adapters
        self.registry = IntegrationRegistry(
            db,
            adapters={
                "connector": list(connectors.KNOWN),
                "model_provider": list(providers.KNOWN),
                "agent_runtime": ["cli"],
            },
        )
        self._backends: dict[tuple[str, str], ToolBackend] = {}
        self._providers: dict[tuple[str, str], ModelProviderAdapter] = {}
        self._off: dict[int | None, tuple[float, dict[str, str]]] = {}

    @cached_property
    def secrets(self) -> WindowsSecretStore:
        return WindowsSecretStore(self.db)

    @cached_property
    def gateway(self) -> ToolGateway:
        store = self.secrets
        return ToolGateway(
            self.db, self.registry, self.backend, redact=store.redact, contains_secret=store.contains_secret,
            redact_data=store.redact_data, workspace=self._workspace,
        )  # fmt: skip

    # ---- what there is

    def refresh(self) -> None:
        """Index the files, and what FORGE's own tools and connectors offer. Contacts nothing."""
        self.registry.sync()
        for id, definition in self.registry.definitions_for().items():
            if definition.kind == "native":
                self._record(id, RepositoryTools(home() / "runs" / "tools").listing())
            elif definition.kind == "connector":
                self._record(id, connectors.create(definition, self.secrets).listing())

    def _record(self, id: str, operations: list[Operation]) -> None:
        have = {o.name: o for o in self.registry.operations(id)}
        if have != {o.name: o for o in operations}:
            self.registry.record_operations(id, operations)

    async def backend(self, id: str) -> ToolBackend:
        definition = self.registry.get(id)
        key = (id, definition.config_hash)
        if key not in self._backends:
            self._backends[key] = self._make(definition)
        return self._backends[key]

    def _make(self, definition: IntegrationDefinition) -> ToolBackend:
        if definition.kind == "native":
            return RepositoryTools(home() / "runs" / "tools")
        if definition.kind == "connector":
            return connectors.create(definition, self.secrets)
        if definition.kind == "mcp_server":
            from .mcp_client import McpServerClient  # slow to load, and rarely needed

            store = self.secrets
            return McpServerClient(
                definition,
                lambda values: secrets.resolve(store, values),
                store.redact,
                lambda found: self.registry.record_operations(definition.id, found),
            )
        raise IntegrationFailure(IntegrationErrorCode.INVALID_INPUT, f"{definition.id} offers no tools")

    def provider(self, id: str) -> ModelProviderAdapter:
        definition = self.registry.get(id)
        if definition.kind != "model_provider":
            raise IntegrationFailure(IntegrationErrorCode.INVALID_INPUT, f"{id} is not a model provider")
        key = (id, definition.config_hash)
        if key not in self._providers:
            self._providers[key] = providers.create(definition, self.secrets)
        return self._providers[key]

    def runtime(self, id: str) -> CliRuntime:
        definition = self.registry.get(id)
        if definition.kind != "agent_runtime" or id not in self.adapters:
            raise IntegrationFailure(IntegrationErrorCode.INVALID_INPUT, f"{id} is not an agent runtime")
        return CliRuntime(self.adapters[id])

    def _workspace(self, caller: Caller) -> str | None:
        """The folder of the attempt that is calling. It is read from FORGE's record, not from the caller."""
        if not caller.run_uuid:
            return None
        row = self.db.one("SELECT cwd FROM agent_runs WHERE uuid = ?", caller.run_uuid)
        return row["cwd"] if row and row["cwd"] else None

    # ---- what an agent gets

    def tools_for(self, caller: Caller, writes: bool = False) -> list[tuple[Operation, Decision]]:
        """The tools this caller could call now. An agent that may not write files gets none that do."""
        with self.registry.still():
            return self._tools_for(caller, writes)

    def _tools_for(self, caller: Caller, writes: bool) -> list[tuple[Operation, Decision]]:
        found = []
        for id, definition in self.registry.definitions_for(caller.project_id).items():
            if (
                definition.kind not in TOOL_KINDS
                or not self.registry.effective(id, caller.project_id).enabled
            ):
                continue
            for operation in self.registry.operations(id):
                decision = self.decision(caller, id, operation.name)
                if decision.outcome == "denied":
                    continue
                if caller.actor == "agent" and definition.kind == "native":
                    # Engines read, search and edit by themselves, and FORGE runs the checks.
                    if operation.name not in AGENT_NATIVE:
                        continue
                elif decision.risk == RiskClass.WRITE_LOCAL and not writes and caller.actor == "agent":
                    continue
                found.append((operation, decision))
        return found

    def decision(self, caller: Caller, id: str, operation: str) -> Decision:
        entry = self.registry.lookup(id, operation, caller.project_id)
        project = None
        if caller.project_id is not None:
            row = self.db.one("SELECT name FROM projects WHERE id = ?", caller.project_id)
            project = row["name"] if row else None
        return decide(
            entry.definition, entry.operation, ToolCall(integration_id=id, operation=operation, caller=caller),
            enabled=entry.enabled, reviewed=entry.reviewed, project_name=project,
        )  # fmt: skip

    def wants_tools(self, caller: Caller, writes: bool = False) -> list[str]:
        """Names of the tools to hand to an agent, or none if only FORGE's own are on.

        The tool server is one more process and its tools cost tokens, so without an outside tool it is left out.
        """
        tools = [o for o, _ in self.tools_for(caller, writes)]
        native = {id for id, d in self.registry.definitions_for().items() if d.kind == "native"}
        outside = any(o.integration_id not in native for o in tools)
        return [tool_name(o) for o in tools] if outside else []

    # ---- runtimes

    def runtimes_off(self, project_id: int | None = None) -> dict[str, str]:
        """Agent runtimes that may not be used for a project, and why. Remembered for a moment: every route asks."""
        at, off = self._off.get(project_id, (0.0, {}))
        if not at or time.monotonic() - at > 2:
            row = self.db.one("SELECT name FROM projects WHERE id = ?", project_id) if project_id else None
            off = {}
            for id, definition in self.registry.definitions_for(project_id).items():
                if definition.kind != "agent_runtime":
                    continue
                found = self.registry.effective(id, project_id)
                if not found.enabled:
                    off[id] = found.why
                elif not definition.receives_code:
                    off[id] = "it may not receive code"
                elif row and not {"*", row["name"]} & set(definition.scope.projects):
                    off[id] = f"it is not allowed for the project {row['name']}"
            self._off[project_id] = (time.monotonic(), off)
        return off

    # ---- checks the user asks for

    async def check(self, id: str) -> Health:
        """Connect, note the state, and learn which tools there are. This starts a local MCP server."""
        definition = self.registry.get(id)
        try:
            if definition.kind == "model_provider":
                health = await self.provider(id).health()
            elif definition.kind == "agent_runtime":
                health = _runtime_health(await self.runtime(id).health())
            else:
                backend = await self.backend(id)
                health = await backend.health()
                if health.state in (HealthState.HEALTHY, HealthState.DEGRADED):
                    self.registry.record_operations(id, await backend.operations())
        except IntegrationFailure as e:
            health = Health(state=_state_after(e.error.code), detail=e.error.message, error=e.error)
        health = health.model_copy(update={"detail": self.secrets.redact(health.detail)})
        self.registry.save_health(id, health)
        return health

    # ---- the user's own definitions

    def add(self, raw: dict) -> str:
        """Write a new definition to ~/.forge/integrations. It is switched off and allows no tool yet."""
        id = str(raw.get("id", ""))
        text = self.draft(raw)
        if id in self.registry.definitions_for():
            raise IntegrationFailure(IntegrationErrorCode.CONFLICT, f"there is already an integration {id}")
        path = self._write(id, yaml.safe_load(text))
        problems = [p.message for p in self.registry.problems if p.id == id and p.level == "error"]
        if problems:
            path.unlink()
            raise IntegrationFailure(IntegrationErrorCode.INVALID_INPUT, "; ".join(problems))
        self.refresh()
        return id

    def draft(self, raw: dict) -> str:
        """The file that `add` would write."""
        definition = IntegrationDefinition.model_validate({**raw, "enabled": False})
        return yaml.safe_dump(
            definition.model_dump(mode="json", exclude_defaults=True), sort_keys=False, allow_unicode=True
        )

    def _write(self, id: str, data: dict) -> Path:
        folder = self.registry.global_dir
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{id}.yaml"
        text = "# Written by FORGE. You can edit it; FORGE then asks you to switch it on again.\n"
        path.write_text(
            text + yaml.safe_dump({"id": id, **data}, sort_keys=False, allow_unicode=True),
            "utf-8", newline="\n",
        )  # fmt: skip
        return path

    def allow(self, id: str, tool: str, risk: RiskClass | None = None) -> None:
        """The user has read an MCP tool, says how risky it is, and lets agents call it.

        A tool that no list names yet is added to the user's own file: harmless ones to `tools`, the others to
        `approval_required`. The integration stays on, because it is the user who changed it.
        """
        self.registry.review(id, tool, risk)
        found = self.registry.effective(id)
        permissions = found.definition.permissions
        level = RiskClass(risk or permissions.risk[tool])
        outside = level.rank > RiskClass.WRITE_LOCAL.rank
        if tool in (*permissions.approval_required, *permissions.denied):
            return
        if tool in permissions.tools and not outside:
            return
        path = self.registry.global_dir / f"{id}.yaml"
        data = (yaml.safe_load(path.read_text("utf-8")) or {}) if path.exists() else {}
        own = data.setdefault("permissions", {})
        where = "approval_required" if outside else "tools"
        if tool in permissions.tools:  # it ran without asking until now
            own["tools"] = [t for t in permissions.tools if t != tool]
        own[where] = [*getattr(permissions, where), tool]
        own["risk"] = {k: v.value for k, v in permissions.risk.items()} | {tool: level.value}
        self._write(id, {k: v for k, v in data.items() if k != "id"})
        if found.enabled:
            self.registry.enable(id)

    # ---- model providers

    def models(self, project_id: int | None = None) -> list[tuple[IntegrationDefinition, ModelInfo, Offer]]:
        """Every configured model, with whether it can be used now."""
        found = []
        for id, definition in self.registry.definitions_for(project_id).items():
            if definition.kind != "model_provider":
                continue
            state = self.registry.status(id)
            on = definition.model_copy(update={"enabled": state["enabled"]})
            health = Health(state=HealthState(state["state"])) if state["enabled"] else None
            for model in definition.models:
                found.append((definition, model, Offer.from_model(on, model, health)))
        return found

    def cancel_approvals(self, run_id: str) -> None:
        """A call that waited for the user must not be made for a run that is over."""
        self.db.run(
            "UPDATE tool_approvals SET status = 'cancelled', decided_at = ? WHERE run_id = ? AND status = 'pending'",
            now(), run_id,
        )  # fmt: skip

    async def close(self) -> None:
        for thing in [*self._backends.values(), *self._providers.values()]:
            await thing.close()
        self._backends.clear()
        self._providers.clear()


# FORGE's own tools that add something to what an engine can do by itself.
AGENT_NATIVE = {"git_status", "git_diff", "git_log", "dependencies", "static_analysis"}


def tool_name(operation: Operation) -> str:
    """How an engine sees a tool. Engines allow letters, digits, _ and -, and about 50 of them."""
    raw = f"{operation.integration_id}__{operation.name}"
    clean = "".join(c if c.isascii() and (c.isalnum() or c in "_-") else "_" for c in raw)
    if clean == raw and len(raw) <= 48:
        return raw
    return f"{clean[:39]}_{operation.schema_hash[:8]}"


def server_for(attempt: str, tools: list[str]) -> ToolServer:
    """How an engine starts the tool server of one attempt."""
    return ToolServer(
        name=SERVER,
        # -I: the working folder is the project's, and Python must not import anything from it.
        command=[sys.executable, "-I", "-m", "forge.integrations.bridge", attempt],
        environment={"FORGE_HOME": str(home())},
        tools=tools,
    )


def run_health(hub: Callable[[], Integrations], ids: list[str]):
    """For the command line and the window: check some integrations and let go of them again."""
    import asyncio

    async def go() -> dict[str, Health]:
        one = hub()
        try:
            return {id: await one.check(id) for id in ids}
        finally:
            await one.close()

    return asyncio.run(go())


def _state_after(code: IntegrationErrorCode) -> HealthState:
    if code in (
        IntegrationErrorCode.AUTH_REQUIRED,
        IntegrationErrorCode.AUTH_EXPIRED,
        IntegrationErrorCode.AUTH_REVOKED,
    ):
        return HealthState.AUTH_REQUIRED
    return HealthState.DISCONNECTED


def _runtime_health(found) -> Health:
    error = found.error
    if found.healthy:
        state = HealthState.HEALTHY
    elif error and error.category == ErrorCategory.AUTH:
        state = HealthState.AUTH_REQUIRED
    else:
        state = HealthState.DISCONNECTED
    return Health(state=state, detail=error.message if error else "", version=found.version)


def grants_of(tools: str | None) -> list[str] | None:
    """The tools a run's workflow template allows, as stored with the run. None: no extra limit."""
    return None if tools is None else json.loads(tools)
