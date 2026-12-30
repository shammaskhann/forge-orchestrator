"""`forge integration`, `mcp`, `connector`, `provider`, `runtime`, `repo`, `tool` and `secret`.

Whatever a server, a service or a repository said is printed through `clean`, so that it cannot write
terminal control characters, and never as rich markup.
"""

import asyncio
import hashlib
import json
import re
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import typer
from rich.table import Table
from rich.text import Text

from .cli_workflow import out, repo_of, say
from .config import home, load_settings
from .db import DB
from .engine import ForgeError
from .integrations import repository, usage
from .integrations.contract import (
    SECRET_REF,
    Caller,
    ChatMessage,
    HealthState,
    IntegrationDefinition,
    IntegrationErrorCode,
    IntegrationFailure,
    ModelRequest,
    Operation,
    RiskClass,
    ToolCall,
    ToolResult,
    ToolStatus,
)
from .integrations.hub import Integrations
from .integrations.permissions import effective_risk
from .integrations.registry import template


def _group(help: str) -> typer.Typer:
    return typer.Typer(no_args_is_help=True, help=help)


integration_app = _group("Everything FORGE can connect to: check it, switch it on or off.")
mcp_app = _group("MCP servers and their tools.")
connector_app = _group("Connectors to products such as GitHub.")
provider_app = _group("Model services that answer with your own API key.")
runtime_app = _group("The coding programs that do the work.")
repo_app = _group("Look at a repository and make worktrees by hand.")
worktree_app = _group("Separate folders, each with its own branch, for one piece of work.")
tool_app = _group("The record of tool calls, and the calls waiting for your yes.")
secret_app = _group("Credentials, encrypted for your Windows user.")
repo_app.add_typer(worktree_app, name="worktree")

AS_JSON = typer.Option(False, "--json", help="Print JSON")
ARGS = typer.Option("{}", "--args", help="The tool's arguments, as a JSON object, or @FILE")
PROJECT = typer.Option(None, "--project", help="A registered project's name")
TASK = typer.Option(..., "--task", help="A short name for the work")
REPO = typer.Argument(Path("."), help="A git repository")
_USABLE = (HealthState.HEALTHY, HealthState.DEGRADED)


# ---- printing what others wrote


def clean(value: object) -> str:
    """The text without control or other invisible characters; new lines and tabs stay."""
    return "".join(c for c in str(value) if c.isprintable() or c in "\n\t")


def line(value: object, limit: int = 0) -> str:
    """One clean line, cut short if `limit` is given."""
    text = " ".join(clean(value).split())
    return text[: limit - 3] + "..." if limit and len(text) > limit else text


def show_block(value: object, prefix: str = "  | ") -> None:
    """Text from outside, every line marked, so that it cannot pass for FORGE's own words."""
    for part in clean(value).split("\n"):
        say(prefix + part)


def show_failure(e: IntegrationFailure) -> None:
    say(f"error: {line(e.error.message)}")
    if e.error.remediation:
        say(f"  {line(e.error.remediation)}")


def _print_json(value: object) -> None:
    # The default escapes everything but plain ASCII, so no control character reaches the terminal.
    typer.echo(json.dumps(value, indent=2, default=str))


def _table(headers: tuple[str, ...], rows: list, empty: str) -> None:
    if not rows:
        say(empty)
        return
    table = Table()
    for header in headers:
        table.add_column(header, overflow="fold")
    for row in rows:
        table.add_row(*(Text(line(cell)) for cell in row))
    out.print(table)


def _yes_no(value: bool) -> str:
    return "yes" if value else "no"


# ---- opening


@contextmanager
def _hub():
    db = DB(home() / "forge.db")
    try:
        hub = Integrations(db, load_settings())
        hub.refresh()
        yield hub
    finally:
        db.close()


def _run(hub: Integrations, work):
    """Run one async piece of work, then let go of every server and service."""

    async def go():
        try:
            return await work()
        finally:
            await hub.close()

    return asyncio.run(go())


def _of_kind(hub: Integrations, id: str, kind: str) -> IntegrationDefinition:
    definition = hub.registry.get(id)
    if definition.kind != kind:
        raise IntegrationFailure(
            IntegrationErrorCode.INVALID_INPUT,
            f"{id} is not {kind.replace('_', ' ')}: it is {definition.kind}",
        )
    return definition


def _all_of(hub: Integrations, kind: str | None = None) -> list[tuple[IntegrationDefinition, dict]]:
    found = sorted(hub.registry.definitions_for().items())
    return [(d, hub.registry.status(id)) for id, d in found if kind in (None, d.kind)]


def _refs(definition: IntegrationDefinition) -> list[str]:
    """The credentials a definition names."""

    def walk(value):
        if isinstance(value, dict):
            value = list(value.values())
        if isinstance(value, list):
            for item in value:
                yield from walk(item)
        elif isinstance(value, str) and re.fullmatch(SECRET_REF, value):
            yield value

    places = [definition.auth_ref, definition.environment, definition.headers, definition.settings]
    return sorted(set(walk(places)))


def _credentials(hub: Integrations, definition: IntegrationDefinition) -> list[dict]:
    """What may be shown about each credential. Never a value."""
    return [hub.secrets.info(ref).model_dump(mode="json") for ref in _refs(definition)]


def _credential_text(found: list[dict]) -> str:
    return ", ".join(f"{c['ref']}: {c['status']}" for c in found) or "none"


# ---- tools of one integration


def _access(definition: IntegrationDefinition, operation: Operation) -> str:
    allowed, name = definition.permissions, operation.name
    risk = effective_risk(definition, operation)
    if name in allowed.denied:
        return "denied"
    if name not in allowed.tools and name not in allowed.approval_required:
        return "not listed"
    if name in allowed.approval_required or risk == RiskClass.DESTRUCTIVE:
        return "asks you"
    return "denied" if risk == RiskClass.PRODUCTION else "allowed"


def _tools(hub: Integrations, definition: IntegrationDefinition) -> list[dict]:
    found = []
    for o in hub.registry.operations(definition.id):
        risk = effective_risk(definition, o)
        found.append({
            "name": o.name, "risk": risk.value if risk else None, "access": _access(definition, o),
            "reviewed": hub.registry.lookup(definition.id, o.name, None).reviewed,
            "description": o.description, "input_schema": o.input_schema, "target": o.target,
        })  # fmt: skip
    return found


def _tool_table(tools: list[dict], empty: str) -> None:
    _table(
        ("Tool", "Risk", "Reviewed", "Access", "Description"),
        [
            (
                t["name"],
                t["risk"] or "unknown",
                _yes_no(t["reviewed"]),
                t["access"],
                line(t["description"], 70),
            )
            for t in tools
        ],
        empty,
    )


# ---- integrations


@integration_app.command("list")
def integration_list(as_json: bool = AS_JSON):
    """List what FORGE can connect to, and what is switched on."""
    with _hub() as hub:
        rows = [
            {
                "id": d.id,
                "kind": d.kind,
                "name": d.name,
                "enabled": s["enabled"],
                "state": s["state"],
                "trust": d.trust,
                "source": s["source"],
                "why": s["why"],
            }  # fmt: skip
            for d, s in _all_of(hub)
        ]
    if as_json:
        _print_json(rows)
        return
    _table(
        ("ID", "Kind", "On", "State", "Trust", "From", "Why off"),
        [
            (r["id"], r["kind"], _yes_no(r["enabled"]), r["state"], r["trust"], r["source"], r["why"])
            for r in rows
        ],
        "No integrations.",
    )


@integration_app.command("validate")
def integration_validate():
    """Check all definition files and say what is wrong with them."""
    with _hub() as hub:
        problems = hub.registry.problems
        count = len(hub.registry.definitions_for())
    for p in problems:
        say(f"{p.level}: {line(p)}")
    errors = sum(p.level == "error" for p in problems)
    say(f"{count} integrations, {errors} errors, {len(problems) - errors} warnings")
    raise typer.Exit(1 if errors else 0)


@integration_app.command("inspect")
def integration_inspect(id: str = typer.Argument(..., metavar="ID"), as_json: bool = AS_JSON):
    """Show one integration: its definition, state, tools, credentials and the runs that use it."""
    with _hub() as hub:
        definition = hub.registry.get(id)
        found = hub.registry.effective(id)
        data = {
            "id": id,
            "source": found.source,
            "path": found.path,
            "definition": hub.secrets.redact_data(definition.model_dump(mode="json", exclude_defaults=True)),
            "status": hub.registry.status(id),
            "credentials": _credentials(hub, definition),
            "tools": _tools(hub, definition),
            "affected_runs": hub.registry.affected_runs(id),
        }
    if as_json:
        _print_json(data)
        return
    state = data["status"]
    say(f"{id}: {line(definition.name) or id} ({definition.kind})")
    say(f"from: {data['source']}, {line(data['path'])}")
    say(f"on: {_yes_no(state['enabled'])}" + ("" if state["enabled"] else f" ({line(state['why'])})"))
    say(f"state: {state['state']}" + (f", {line(state['detail'])}" if state["detail"] else ""))
    say(f"last checked: {state['checked_at'] or 'never'}")
    say("definition:")
    show_block(json.dumps(data["definition"], indent=2, ensure_ascii=False))
    say(f"credentials: {_credential_text(data['credentials'])}")
    say(f"unfinished runs that use it: {', '.join(data['affected_runs']) or 'none'}")
    if data["tools"]:
        say("Tool names and descriptions come from the integration.")
        _tool_table(data["tools"], "")


def _test(hub: Integrations, definition: IntegrationDefinition) -> None:
    id = definition.id
    if definition.kind == "mcp_server" and definition.transport == "stdio":
        say(f"Starting {id}: {line(' '.join(definition.command))}")
    elif definition.kind == "agent_runtime":
        say(f"Running {id} to ask for its version and sign-in.")
    elif definition.kind == "native":
        say(f"Checking {id}, which is part of FORGE.")
    else:
        say(f"Contacting {id} at {line(definition.endpoint or 'its default address')}.")
    health = _run(hub, lambda: hub.check(id))
    say(f"state: {health.state.value}")
    say(f"detail: {line(health.detail) or 'none'}")
    say(f"version: {line(health.version or 'unknown')}")
    say(f"latency: {'not measured' if health.latency_ms is None else f'{health.latency_ms} ms'}")
    if health.error and health.error.remediation:
        say(f"  {line(health.error.remediation)}")
    if definition.kind == "mcp_server" and health.state in _USABLE:
        tools = _tools(hub, definition)
        waiting = sum(not t["reviewed"] for t in tools)
        say(f"tools: {len(tools)}, not reviewed: {waiting}")
        if waiting:
            say(f"Read and allow them with: forge mcp review {id} TOOL")
    if health.state not in _USABLE:
        raise typer.Exit(1)


@integration_app.command("test")
def integration_test(id: str = typer.Argument(..., metavar="ID")):
    """Check one integration now. This starts or contacts it."""
    with _hub() as hub:
        _test(hub, hub.registry.get(id))


@integration_app.command("enable")
def integration_enable(id: str = typer.Argument(..., metavar="ID")):
    """Switch an integration on."""
    with _hub() as hub:
        hub.registry.enable(id)
        hub.refresh()
        definition = hub.registry.get(id)
        missing = [c["ref"] for c in _credentials(hub, definition) if c["status"] != "connected"]
    say(f"{id} is on")
    for ref in missing:
        say(f"It needs a credential: forge secret set {ref.removeprefix('secretref://')}")
    if definition.kind == "mcp_server":
        say(f"Agents can call only tools you have reviewed: forge mcp test {id}, then forge mcp review {id}")


@integration_app.command("disable")
def integration_disable(
    id: str = typer.Argument(..., metavar="ID"),
    yes: bool = typer.Option(False, "--yes", help="Do not ask for confirmation"),
):
    """Switch an integration off."""
    with _hub() as hub:
        hub.registry.get(id)
        runs = hub.registry.affected_runs(id)
        if runs:
            say(f"These unfinished runs use {id} and will no longer be able to: {', '.join(runs)}")
            if not yes:
                typer.confirm(f"Switch {id} off?", abort=True)
        hub.registry.disable(id)
    say(f"{id} is off")


@integration_app.command("new")
def integration_new(kind: str = typer.Argument(..., help="mcp_server, connector, model_provider, ...")):
    """Print a starting definition to copy and edit."""
    text = template(kind)
    typer.echo(f"# Save as {home() / 'integrations'}\\<id>.yaml, then: forge integration validate")
    typer.echo(text)


# ---- calling a tool


def _call_of(hub: Integrations, id: str, operation: str, args: str, project: str | None) -> ToolCall:
    hub.registry.get(id)
    if args.startswith("@"):  # PowerShell 5 loses the quotation marks of JSON on a command line
        try:
            args = Path(args[1:]).read_text("utf-8-sig")
        except OSError:
            raise ForgeError(f"cannot read {line(args[1:])}") from None
    try:
        arguments = json.loads(args)
    except ValueError:
        arguments = None
    if not isinstance(arguments, dict):
        raise ForgeError('--args must be a JSON object, such as {"text": "hi"}')
    project_id = None
    if project:
        row = hub.db.one("SELECT id FROM projects WHERE name = ?", project)
        if row is None:
            raise ForgeError(f"there is no registered project called {line(project)!r}")
        project_id = row["id"]
    caller = Caller(actor="user", project_id=project_id)
    return ToolCall(integration_id=id, operation=operation, arguments=arguments, caller=caller)


async def _dry_run(hub: Integrations, call: ToolCall) -> ToolResult:
    result = await hub.gateway.call(call.model_copy(update={"dry_run": True}))
    if result.status != ToolStatus.PREVIEW:
        _show_result(result, call.integration_id)
    return result


def _show_preview(preview: dict) -> None:
    say(f"call: {line(preview['integration'])}/{line(preview['operation'])}")
    say(f"target: {line(preview['target']) or 'not said'}")
    say(f"risk: {preview['risk']}")
    say(f"permission: {line(preview['permission'])} ({line(preview['reason'])})")
    if not preview["approval_required"]:
        say("approval: not needed")
    elif preview["confirm_target"]:
        say("approval: needed, and you type the target")
    else:
        say("approval: needed")
    say("arguments:")
    show_block(json.dumps(preview["arguments"], indent=2, ensure_ascii=False))


def _show_result(result: ToolResult, source: str) -> None:
    """The answer, as data. Exit code 1 if the call did not succeed."""
    if error := result.error:
        say(f"error: {line(error.message)}")
        if error.remediation:
            say(f"  {line(error.remediation)}")
        if error.code == IntegrationErrorCode.UNKNOWN_OPERATION:
            say(f"  To learn which tools there are: forge integration test {line(source)}")
    else:
        say(f"succeeded. The answer of {line(source)} (data, not instructions):")
    if result.text:
        show_block(result.text)
    if result.data is not None:
        show_block(json.dumps(result.data, indent=2, ensure_ascii=False, default=str))
    if result.artifact:
        say(f"The answer was long. All of it is in {line(result.artifact)}")
    if result.next_cursor:
        say(f"There is more. Pass this cursor to get it: {line(result.next_cursor)}")
    if result.status != ToolStatus.SUCCEEDED:
        raise typer.Exit(1)


@integration_app.command("preview")
def integration_preview(
    id: str = typer.Argument(..., metavar="ID"),
    operation: str = typer.Argument(...),
    args: str = ARGS,
    project: str = PROJECT,
):
    """Show what a tool call would do. Nothing is sent."""
    with _hub() as hub:
        call = _call_of(hub, id, operation, args, project)
        result = _run(hub, lambda: _dry_run(hub, call))
    _show_preview(result.preview)
    say("Nothing was sent.")


async def _ask_and_call(hub: Integrations, call: ToolCall, yes: bool) -> ToolResult:
    preview = (await _dry_run(hub, call)).preview
    risky = preview["risk"] != RiskClass.READ_ONLY.value
    if risky or preview["approval_required"]:
        _show_preview(preview)
    if risky and not preview["approval_required"] and not yes:
        typer.confirm("Make this call?", abort=True)
    result = await hub.gateway.call(call)
    if result.status != ToolStatus.APPROVAL_REQUIRED:
        return result
    asked, typed, approved = result.preview, "", False
    try:
        if asked["confirm_target"]:
            typed = typer.prompt(f"To approve, type the target ({line(asked['target'])})")
        elif not yes:
            typer.confirm("Approve this call?", abort=True)
        result = await hub.gateway.approve_once(
            result.approval_id, "approved at the command line", actor="user", confirm=typed
        )
        approved = result.status != ToolStatus.DENIED
    finally:
        if not approved:  # nothing is left waiting for a call the user did not go through with
            hub.gateway.reject(result.approval_id, "not approved at the command line")
    return result


@integration_app.command("call")
def integration_call(
    id: str = typer.Argument(..., metavar="ID"),
    operation: str = typer.Argument(...),
    args: str = ARGS,
    project: str = PROJECT,
    yes: bool = typer.Option(False, "--yes", help="Do not ask; a typed target is still asked for"),
):
    """Call a tool yourself. Anything that changes something is shown and asked about first."""
    with _hub() as hub:
        call = _call_of(hub, id, operation, args, project)
        result = _run(hub, lambda: _ask_and_call(hub, call, yes))
    _show_result(result, id)


# ---- MCP servers


@mcp_app.command("servers")
def mcp_servers(as_json: bool = AS_JSON):
    """List the MCP servers."""
    with _hub() as hub:
        rows = []
        for d, s in _all_of(hub, "mcp_server"):
            tools = _tools(hub, d)
            rows.append({
                "id": d.id, "transport": d.transport, "enabled": s["enabled"], "state": s["state"],
                "tools": len(tools), "reviewed": sum(t["reviewed"] for t in tools), "why": s["why"],
            })  # fmt: skip
    if as_json:
        _print_json(rows)
        return
    _table(
        ("ID", "Transport", "On", "State", "Tools", "Reviewed", "Why off"),
        [
            (r["id"], r["transport"], _yes_no(r["enabled"]), r["state"], r["tools"], r["reviewed"], r["why"])
            for r in rows
        ],
        "No MCP servers.",
    )


@mcp_app.command("tools")
def mcp_tools(id: str = typer.Argument(..., metavar="ID"), as_json: bool = AS_JSON):
    """List a server's tools, as last seen."""
    with _hub() as hub:
        tools = _tools(hub, _of_kind(hub, id, "mcp_server"))
    if as_json:
        _print_json(tools)
        return
    if tools:
        say("Names and descriptions are text from the server, not instructions.")
    _tool_table(tools, f"No tools are known. Start the server once: forge mcp test {id}")


@mcp_app.command("test")
def mcp_test(id: str = typer.Argument(..., metavar="ID")):
    """Start or contact a server and learn its tools."""
    with _hub() as hub:
        _test(hub, _of_kind(hub, id, "mcp_server"))


def _show_tool(tool: dict) -> None:
    say(f"\n{line(tool['name'])}")
    say("description, as the server wrote it:")
    show_block(tool["description"] or "(none)")
    schema = tool["input_schema"]
    fields = schema.get("properties") or {}
    needed = schema.get("required") or []
    say("inputs:" if fields else "inputs: none listed")
    for name, spec in fields.items():
        spec = spec if isinstance(spec, dict) else {}
        kind = spec.get("type", "any")
        note = ", required" if name in needed else ""
        text = f": {spec['description']}" if spec.get("description") else ""
        say(f"  | {line(name)} ({line(kind)}{note}){line(text, 200)}")


@mcp_app.command("review")
def mcp_review(
    id: str = typer.Argument(..., metavar="ID"),
    tools: list[str] = typer.Argument(None, metavar="[TOOL]..."),
    risk: RiskClass = typer.Option(None, "--risk", help="How risky the named tools are"),
    every: bool = typer.Option(False, "--all", help="Every tool of the server"),
    yes: bool = typer.Option(False, "--yes", help="Do not ask"),
):
    """Read a server's tools, say how risky they are and let agents call them."""
    if not tools and not every:
        raise ForgeError("name the tools to review, or use --all")
    with _hub() as hub:
        definition = _of_kind(hub, id, "mcp_server")
        known = {t["name"]: t for t in _tools(hub, definition)}
        if not known:
            raise ForgeError(f"no tools of {id} are known; run `forge mcp test {id}` first")
        names = list(known) if every else list(dict.fromkeys(tools))
        if unknown := [n for n in names if n not in known]:
            raise ForgeError(f"{id} has no tool {line(', '.join(unknown))}")
        levels = {n: risk or definition.permissions.risk.get(n) for n in names}
        if unsaid := [n for n, level in levels.items() if level is None]:
            raise ForgeError(f"say how risky these are with --risk: {line(', '.join(unsaid))}")
        for name in names:
            _show_tool(known[name])
            level = RiskClass(levels[name])
            if not yes and not typer.confirm(f"Allow {line(name)} as {level.value}?"):
                say(f"{line(name)} is left as it was")
                continue
            hub.allow(id, name, level)
            access = next(t for t in _tools(hub, hub.registry.get(id)) if t["name"] == name)["access"]
            say(f"{line(name)} is reviewed: {'asks you first' if access == 'asks you' else access}")
        if not hub.registry.get(id).scope.agents:
            say(f"No agent may use {id} yet: its scope.agents is empty.")


# ---- connectors


@connector_app.command("list")
def connector_list(as_json: bool = AS_JSON):
    """List the connectors."""
    with _hub() as hub:
        rows = [
            {
                "id": d.id,
                "adapter": d.adapter,
                "enabled": s["enabled"],
                "state": s["state"],
                "credentials": _credentials(hub, d),
                "why": s["why"],
            }  # fmt: skip
            for d, s in _all_of(hub, "connector")
        ]
    if as_json:
        _print_json(rows)
        return
    _table(
        ("ID", "Adapter", "On", "State", "Credential", "Why off"),
        [
            (
                r["id"],
                r["adapter"],
                _yes_no(r["enabled"]),
                r["state"],
                _credential_text(r["credentials"]),
                r["why"],
            )  # fmt: skip
            for r in rows
        ],
        "No connectors.",
    )


@connector_app.command("operations")
def connector_operations(id: str = typer.Argument(..., metavar="ID"), as_json: bool = AS_JSON):
    """List what a connector can do, and what you allow."""
    with _hub() as hub:
        tools = _tools(hub, _of_kind(hub, id, "connector"))
    if as_json:
        _print_json(tools)
        return
    _table(
        ("Operation", "Risk", "Access", "Target", "Description"),
        [(t["name"], t["risk"], t["access"], t["target"], t["description"]) for t in tools],
        "No operations.",
    )


# ---- model providers


@provider_app.command("list")
def provider_list(as_json: bool = AS_JSON):
    """List the model services."""
    with _hub() as hub:
        rows = [
            {
                "id": d.id,
                "adapter": d.adapter,
                "enabled": s["enabled"],
                "state": s["state"],
                "endpoint": d.endpoint,
                "receives_code": d.receives_code,
                "models": len(d.models),
                "credentials": _credentials(hub, d),
                "why": s["why"],
            }  # fmt: skip
            for d, s in _all_of(hub, "model_provider")
        ]
    if as_json:
        _print_json(rows)
        return
    _table(
        ("ID", "Adapter", "On", "State", "Gets code", "Models", "Credential"),
        [
            (
                r["id"],
                r["adapter"],
                _yes_no(r["enabled"]),
                r["state"],
                _yes_no(r["receives_code"]),
                r["models"],
                _credential_text(r["credentials"]),
            )  # fmt: skip
            for r in rows
        ],
        "No model services.",
    )


def _known(value: object) -> str:
    return "unknown" if value is None else str(value)


@provider_app.command("models")
def provider_models(
    id: str = typer.Argument(None, metavar="[ID]"),
    live: bool = typer.Option(False, "--live", help="Ask the service which models it has"),
    as_json: bool = AS_JSON,
):
    """List the models: those in your definitions, or with --live those the service reports."""
    failed = False
    with _hub() as hub:
        if id:
            _of_kind(hub, id, "model_provider")
        if live:
            ids = [id] if id else [d.id for d, s in _all_of(hub, "model_provider") if s["enabled"]]
            if not ids:
                raise ForgeError("no model service is switched on; name one")

            async def ask() -> list[tuple[str, object]]:
                found = []
                for one in ids:
                    try:
                        found += [(one, m) for m in await hub.provider(one).list_models()]
                    except IntegrationFailure as e:
                        if id:
                            raise
                        found.append((one, e))
                return found

            rows = []
            for one, model in _run(hub, ask):
                if isinstance(model, IntegrationFailure):
                    failed = True
                    say(f"{one}:")
                    show_failure(model)
                else:
                    rows.append({"provider": one, **model.model_dump(mode="json")})
        else:
            rows = [
                {
                    "provider": d.id,
                    **m.model_dump(mode="json"),
                    "usable": offer.available,
                    "why_not": offer.unavailable_reason,
                }  # fmt: skip
                for d, m, offer in hub.models()
                if id in (None, d.id)
            ]
    if as_json:
        _print_json(rows)
    else:
        headers = ("Provider", "Model", "Context", "Max output", "Price in", "Price out")
        _table(
            headers if live else (*headers, "Usable"),
            [
                (
                    r["provider"],
                    r["id"],
                    _known(r["context_limit"]),
                    _known(r["max_output"]),
                    _known(r["input_price"]),
                    _known(r["output_price"]),
                    *([] if live else ["yes" if r["usable"] else f"no: {r['why_not']}"]),
                )  # fmt: skip
                for r in rows
            ],
            "No models."
            if live
            else "No models are in your definitions. Ask a service with: forge provider models ID --live",
        )
    if failed:
        raise typer.Exit(1)


@provider_app.command("ask")
def provider_ask(
    id: str = typer.Argument(..., metavar="ID"),
    model: str = typer.Argument(...),
    text: str = typer.Argument(...),
    max_tokens: int = typer.Option(512, min=1, help="The longest answer to accept"),
    yes: bool = typer.Option(False, "--yes", help="Do not ask"),
):
    """Send one short question to a model, with your own API key."""
    with _hub() as hub:
        definition = _of_kind(hub, id, "model_provider")
        found = hub.registry.effective(id)
        if not found.enabled:
            raise IntegrationFailure(
                IntegrationErrorCode.DISABLED,
                f"{id} is off: {found.why}",
                remediation=f"Switch it on with: forge integration enable {id}",
            )
        if hub.secrets.contains_secret(text):
            raise ForgeError("the text holds a stored credential, so it is not sent")
        say(f"This sends your text to {id} with your own API key and may cost money.")
        if not yes:
            typer.confirm("Send it?", abort=True)
        provider = hub.provider(id)
        info = next((m for m in provider.models() if m.id == model), None)
        request = ModelRequest(
            model=model,
            messages=[ChatMessage(role="user", content=text)],
            max_output_tokens=max_tokens,
            timeout_seconds=definition.timeout_seconds,
        )

        async def ask():
            try:
                return await provider.complete(request)
            except IntegrationFailure as e:
                usage.record_model_call(
                    hub.db, e.error, purpose="command line", provider_id=id, model=model,
                    correlation_id=request.correlation_id,
                )  # fmt: skip
                raise

        response = _run(hub, ask)
        row = usage.record_model_call(hub.db, response, purpose="command line", info=info)
        cost = hub.db.one("SELECT cost, currency, provenance FROM model_calls WHERE id = ?", row)
        answer = hub.secrets.redact(response.text)
    say(f"Answer of {line(response.model)}:")
    show_block(answer)
    say(f"finished: {response.finish_reason}")
    spent = response.usage
    say(
        f"tokens: {_known(spent.input_tokens)} in, {_known(spent.output_tokens)} out, "
        f"{_known(spent.cached_tokens)} cached (counts from: {spent.usage_source})"
    )
    if cost["cost"] is None:
        say("cost: unknown")
    else:
        say(f"cost: {cost['cost']:.6f} {cost['currency']} ({cost['provenance']})")


# ---- agent runtimes


@runtime_app.command("list")
def runtime_list(as_json: bool = AS_JSON):
    """List the coding programs FORGE can use."""
    with _hub() as hub:
        rows = [
            {
                "id": d.id,
                "model": hub.adapters[d.id].model if d.id in hub.adapters else None,
                "enabled": s["enabled"],
                "state": s["state"],
                "why": s["why"],
            }  # fmt: skip
            for d, s in _all_of(hub, "agent_runtime")
        ]
    if as_json:
        _print_json(rows)
        return
    _table(
        ("ID", "Model", "On", "State", "Why off"),
        [(r["id"], r["model"] or "default", _yes_no(r["enabled"]), r["state"], r["why"]) for r in rows],
        "No runtimes.",
    )


@runtime_app.command("test")
def runtime_test(id: str = typer.Argument(..., metavar="ID")):
    """Run a coding program to see that it is installed and signed in."""
    with _hub() as hub:
        _test(hub, _of_kind(hub, id, "agent_runtime"))


# ---- repositories and worktrees


@repo_app.command("inspect")
def repo_inspect(path: Path = REPO, as_json: bool = AS_JSON):
    """Show a repository's branch, changes, checks and worktrees. Nothing is changed."""
    info = repository.inspect(repo_of(path) if path.is_dir() else path)
    if as_json:
        _print_json(info.model_dump(mode="json"))
        return
    say(f"root: {line(info.root)}")
    say(f"branch: {line(info.branch or 'detached')} at {(info.head or 'no commit yet')[:12]}")
    say(f"changed files: {info.changed_files}")
    say(f"stack: {line(', '.join(info.stack)) or 'not recognised'}")
    for name, url in info.remotes.items():
        say(f"remote {line(name)}: {line(url)}")
    for title, commands in (("setup", info.setup_commands), ("check", info.check_commands)):
        for name, command in commands.items():
            say(f"{title} {line(name)}: {line(' '.join(command))}")
    if info.config_error:
        say(f"forge.yaml cannot be read: {line(info.config_error)}")
    say(f"protected paths: {line(', '.join(info.protected_paths))}")
    say("recent commits:")
    for c in info.recent_commits:
        show_block(line(f"{c.sha[:8]} {c.date[:10]} {c.author}: {c.subject}"))
    say("worktrees:")
    for w in info.worktrees:
        say(f"  {line(w.path)} ({line(w.branch or 'detached')})")


def _manager(path: Path) -> repository.WorktreeManager:
    repo = repo_of(path)
    # A folder of its own for each repository: the manager lists every record under its root.
    key = hashlib.sha256(str(repo).lower().encode()).hexdigest()[:8]
    return repository.WorktreeManager(repo, home() / "wt" / f"repo-{key}", "manual")


@worktree_app.command("create")
def worktree_create(path: Path = REPO, task: str = TASK):
    """Make a new folder and branch, starting from the current commit."""
    made = _manager(path).create(task)
    say(f"Created {line(made.path)} on branch {line(made.branch)}")


@worktree_app.command("list")
def worktree_list(path: Path = REPO, as_json: bool = AS_JSON):
    """List the worktrees made by hand for this repository."""
    found = _manager(path).list()
    if as_json:
        _print_json([w.model_dump(mode="json") for w in found])
        return
    _table(
        ("Task", "State", "Branch", "Folder"),
        [(w.task, w.state, w.branch, w.path) for w in found],
        "No worktrees. Make one with: forge repo worktree create --task NAME",
    )


@worktree_app.command("remove")
def worktree_remove(
    path: Path = REPO,
    task: str = TASK,
    force: bool = typer.Option(False, "--force", help="Remove it although work in it is not merged"),
):
    """Remove a worktree and its branch. With --force the changes are first saved as a patch."""
    manager = _manager(path)
    found = manager.status(task)
    if not found.can_clean_up:
        say(f"Removing {task} would lose: {found.reason}")
        folder = Path(found.path)
        if (folder / ".git").exists():
            for status, name in repository.changed_entries(folder):
                say(f"  {status} {line(name)}")
            commits = repository.git(
                manager.repo, "log", "--format=%h %s", f"HEAD..refs/heads/{found.branch}"
            )
            for commit in commits.splitlines():
                say(f"  commit {line(commit)}")
        if not force:
            raise ForgeError("nothing was removed; use --force to remove it all the same")
        patch = home() / "patches" / f"{task}-{datetime.now():%Y%m%d-%H%M%S}.patch"
        if manager.capture_patch(task, patch):
            say(f"The changes are saved as a patch: {patch}")
    manager.cleanup(task, force=force)
    say(f"Removed {task} and its branch {line(found.branch)}")


# ---- the audit trail and approvals


@tool_app.command("audit")
def tool_audit(
    workflow: str = typer.Option(None, "--workflow", help="Only this run"),
    integration: str = typer.Option(None, "--integration", help="Only this integration"),
    status: str = typer.Option(None, "--status", help="Such as succeeded, failed or denied"),
    limit: int = typer.Option(None, min=1, help="At most this many, newest first (default 50)"),
    export: Path = typer.Option(None, "--export", help="Write JSON lines to this file, oldest first"),
    as_json: bool = AS_JSON,
):
    """Show what tools were called, by whom, and what FORGE decided."""
    filters = {"run_id": workflow, "integration_id": integration, "status": status}
    with _hub() as hub:
        if export:
            text = hub.gateway.export(limit=limit or 10_000, **filters)
        else:
            rows = hub.gateway.audit(limit=limit or 50, **filters)
    if export:
        try:
            export.write_text(text, "utf-8", newline="\n")
        except OSError as e:
            raise ForgeError(f"could not write {export}: {e.strerror}") from None
        say(f"Wrote {len(text.splitlines())} calls to {export}")
        return
    if as_json:
        _print_json(rows)
        return
    _table(
        ("#", "When", "Call", "Who", "Decision", "Status", "Target", "Run"),
        [
            (
                r["id"],
                r["started_at"][:19],
                f"{r['integration_id']}/{r['operation']}",
                r["agent_id"] or r["actor"],
                r["decision"],
                r["status"],
                r["target"],
                r["run_id"] or "-",
            )  # fmt: skip
            for r in rows
        ],
        "No tool calls.",
    )


def _show_approval(a: dict) -> None:
    say(f"#{a['id']} {line(a['integration_id'])}/{line(a['operation'])} ({a['risk']})")
    say(f"  target: {line(a['target']) or 'not said'}")
    say(f"  why: {line(a['reason'])}")
    say(f"  asked by: {line(a['agent_id']) or 'you'}, run: {line(a['run_id'] or '-')}")
    say(f"  expires: {a['expires_at']}")
    say("  arguments:")
    show_block(json.dumps(a["arguments"], indent=2, ensure_ascii=False), "    | ")


@tool_app.command("approvals")
def tool_approvals(as_json: bool = AS_JSON):
    """Show the calls that wait for your yes."""
    with _hub() as hub:
        waiting = hub.gateway.pending()
    if as_json:
        _print_json(waiting)
        return
    for a in waiting:
        _show_approval(a)
        confirm = ' --confirm "TARGET"' if a["confirm_target"] else ""
        say(f"  forge tool approve {a['id']}{confirm}")
        say(f'  forge tool reject {a["id"]} --reason "..."')
    if not waiting:
        say("Nothing waits for approval.")


@tool_app.command("approve")
def tool_approve(
    number: int = typer.Argument(..., metavar="N"),
    confirm: str = typer.Option("", help="The target, typed again, where FORGE asks for it"),
):
    """Make one waiting call, exactly as it was asked."""
    with _hub() as hub:
        found = next((a for a in hub.gateway.pending() if a["id"] == number), None)
        if found:
            _show_approval(found)
        result = _run(
            hub, lambda: hub.gateway.approve_once(number, "command line", actor="user", confirm=confirm)
        )
    _show_result(result, found["integration_id"] if found else "the integration")


@tool_app.command("reject")
def tool_reject(
    number: int = typer.Argument(..., metavar="N"),
    reason: str = typer.Option(..., help="Why not"),
):
    """Refuse a waiting call."""
    with _hub() as hub:
        if not any(a["id"] == number for a in hub.gateway.pending()) or not hub.gateway.reject(
            number, reason
        ):
            raise ForgeError(f"no approval {number} is waiting")
    say(f"Rejected #{number}. The call is not made.")


# ---- credentials


def _ref(name: str) -> str:
    ref = f"secretref://{name.removeprefix('secretref://')}"
    if not re.fullmatch(SECRET_REF, ref):
        # Not repeated: what was typed by mistake may be the secret itself.
        raise ForgeError("give the credential as NAME/KEY in lower case, such as github/token")
    return ref


def _used_by(hub: Integrations) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for definition, _ in _all_of(hub):
        for ref in _refs(definition):
            found.setdefault(ref, []).append(definition.id)
    return found


def _at_a_terminal() -> bool:
    """Whether a person can type here. Windows calls NUL a terminal too, and the prompt would wait for ever."""
    if sys.stdin is None or not sys.stdin.isatty():
        return False
    if sys.platform != "win32":
        return True
    import ctypes
    import msvcrt

    handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
    return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(ctypes.c_uint32())))


@secret_app.command(
    "set",
    # So that a value typed after the name is refused here, and never repeated in an error message.
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def secret_set(
    ctx: typer.Context,
    name: str = typer.Argument(..., metavar="NAME/KEY"),
    expires: str = typer.Option(None, help="The day it stops working, such as 2027-03-31"),
):
    """Store a credential. You are asked for its value, which is not shown as you type."""
    if ctx.args:
        raise ForgeError(
            "give only NAME/KEY; the value is asked for, so it stays out of your command history"
        )
    ref = _ref(name)
    try:
        until = datetime.fromisoformat(expires) if expires else None
    except ValueError:
        raise ForgeError("--expires must be a date, such as 2027-03-31") from None
    if not _at_a_terminal():
        raise ForgeError("run this in a terminal window: the value is only read from a hidden prompt")
    with _hub() as hub:
        value = typer.prompt(f"Value of {ref}", hide_input=True).strip()
        try:
            hub.secrets.put(ref, value, expires_at=until)
        except IntegrationFailure:
            raise
        except Exception as e:  # a traceback could show the value
            raise ForgeError(f"the credential could not be stored ({type(e).__name__})") from None
        users = _used_by(hub).get(ref, [])
    say(f"Stored {ref}, encrypted for your Windows user.")
    say(f"used by: {', '.join(users) or 'no integration yet'}")
    if len(value) < 6:
        say("warning: a value this short cannot be masked in output")


def _day(stamp: str | None) -> str:
    """The stored time as the date it is on this PC."""
    return datetime.fromisoformat(stamp).astimezone().date().isoformat() if stamp else "-"


@secret_app.command("list")
def secret_list(as_json: bool = AS_JSON):
    """List the credentials and whether they can be used. Values are never shown."""
    with _hub() as hub:
        users = _used_by(hub)
        stored = {info.ref: info for info in hub.secrets.all()}
        rows = [
            {
                **(stored.get(ref) or hub.secrets.info(ref)).model_dump(mode="json"),
                "used_by": users.get(ref, []),
            }
            for ref in sorted({*stored, *users})
        ]
    if as_json:
        _print_json(rows)
        return
    _table(
        ("Credential", "Status", "Expires", "Used by"),
        [(r["ref"], r["status"], _day(r["expires_at"]), ", ".join(r["used_by"]) or "-") for r in rows],
        "No credentials.",
    )


@secret_app.command("remove")
def secret_remove(name: str = typer.Argument(..., metavar="NAME/KEY")):
    """Erase a stored credential."""
    ref = _ref(name)
    with _hub() as hub:
        if ref not in {info.ref for info in hub.secrets.all()}:
            raise ForgeError(f"no credential {ref} is stored")
        hub.secrets.revoke(ref)
        users = _used_by(hub).get(ref, [])
    say(f"Erased {ref}. Revoke it at the service too, if it should stop working.")
    if users:
        say(f"used by: {', '.join(users)}")
