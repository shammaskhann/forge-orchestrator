"""What the window can change besides runs and projects: agents, integrations, approvals, settings and copies.

Every function acts for the user who sits at this PC. The rules are those of the command line: tools are called
only through the gateway, and nothing here takes or returns a credential.
"""

import asyncio
import difflib
import shlex
from pathlib import Path

import yaml
from pydantic import ValidationError

from . import api
from .config import Settings, home
from .execution import ForgeError
from .integrations.contract import (
    Caller,
    Health,
    IntegrationErrorCode,
    IntegrationFailure,
    RiskClass,
    ToolCall,
)
from .integrations.hub import Integrations
from .integrations.routing import Needs, Offer, RoutingPolicy, preview
from .integrations.runtimes import CliRuntime
from .lint import check_registry
from .models import Status
from .registry import Registry, _agent
from .workspace import Workspace


def settle(hub: Integrations, work):
    """Run one asynchronous job and let go of every connection it opened."""

    async def go():
        try:
            return await work
        finally:
            await hub.close()

    return asyncio.run(go())


# ---- agents


def agent(orc, id: str, action: str, body: dict) -> dict:
    found = orc.registry.agent(id)
    if action in ("enable", "disable"):
        orc.store.sync(orc.registry)
        orc.store.set_enabled("agent", id, action == "enable")
        return {}
    path, text = Path(found.definition_path), str(body.get("yaml", "")).replace("\r\n", "\n")
    problems = _agent_problems(orc, found, text)
    old = path.read_text("utf-8")
    if action == "check":
        lines = difflib.unified_diff(old.splitlines(), text.splitlines(), "now", "new", lineterm="")
        return {"problems": problems, "diff": "\n".join(lines)}
    if action != "save":
        raise LookupError
    if problems:
        raise ForgeError("; ".join(problems))
    path.write_text(text, "utf-8", newline="\n")
    orc.store.sync(Registry.load(orc.settings, off=orc.store.off()))
    return {}


def _agent_problems(orc, old, text: str) -> list[str]:
    """What is wrong with a new text for an agent, judged by the same rules as the file on disk."""
    folder = home() / "drafts"
    folder.mkdir(parents=True, exist_ok=True)
    draft = folder / f"{old.id}.yaml"
    draft.write_text(text, "utf-8", newline="\n")
    try:
        new = _agent(draft, orc.settings.routing.profiles)
    except (ValidationError, ValueError, OSError, yaml.YAMLError) as e:
        if isinstance(e, ValidationError):
            return [f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()[:8]]
        return [" ".join(str(e).split())]
    finally:
        draft.unlink()
    if new.permissions.shell or new.permissions.network:
        return ["FORGE never gives an agent a shell or the network"]
    if new.content_hash != old.content_hash and new.version == old.version:
        return [f"raise the version: {old.version} is the one in use"]
    agents = {**orc.registry.all_agents, old.id: new}
    trial = Registry(agents, orc.registry.skills, orc.registry.capabilities, [], orc.registry.off)
    before = {str(p) for p in check_registry(orc.registry)}
    return [str(p) for p in check_registry(trial) if p.level == "error" and str(p) not in before]


# ---- approvals


def approval(orc, ref: str, yes: bool, comment: str, confirm: str) -> tuple[dict, str | None]:
    """Answer one question. Returns what to tell the page, and the run that should go on now."""
    kind, _, number = ref.partition(":")
    if kind == "tool":
        gateway = orc.integrations.gateway
        if not yes:
            if not gateway.reject(int(number), comment):
                raise ForgeError("this call was answered already")
            return {}, None
        result = settle(
            orc.integrations, gateway.approve_once(int(number), comment, actor="user", confirm=confirm)
        )
        if result.error:
            raise IntegrationFailure(
                result.error.code, result.error.message, remediation=result.error.remediation
            )
        return {"status": result.status, "text": result.text[:4000], "untrusted": True}, None
    row = orc.db.one(
        "SELECT a.*, t.key FROM approvals a LEFT JOIN tasks t ON t.id = a.task_id WHERE a.id = ?", int(number)
    )
    if kind != "workflow" or row is None:
        raise ForgeError("there is no such question")
    if row["status"] != "pending":
        raise ForgeError("this was answered already")
    if (asked := orc.pending(row["run_id"], row["key"])) is None or asked["id"] != row["id"]:
        raise ForgeError("another question of this workflow comes first")
    if not yes and not comment:
        raise ForgeError("say why not")
    if yes and row["kind"] == "delivery":
        raise ForgeError("choose on the workflow's page whether to merge this delivery")
    if yes:
        go_on = orc.approve(row["run_id"], comment, task=row["key"])
    else:
        go_on = orc.reject(row["run_id"], comment, row["key"])
    return {}, row["run_id"] if go_on else None


# ---- integrations


def definition(body: dict) -> dict:
    """An MCP server as the page describes it, as a definition file would say it."""
    stdio = body.get("transport") != "streamable_http"
    raw = {
        "id": str(body.get("id", "")), "kind": "mcp_server", "name": str(body.get("name", "")),
        "transport": "stdio" if stdio else "streamable_http", "scope": {"projects": ["*"], "agents": ["*"]},
    }  # fmt: skip
    secret = str(body.get("secret") or "").removeprefix("secretref://")
    if stdio:
        words = shlex.split(str(body.get("command", "")), posix=False)  # keeps the backslashes of a path
        raw["command"] = [w[1:-1] if len(w) > 1 and w[0] == w[-1] and w[0] in "\"'" else w for w in words]
        if secret:
            variable, equals, ref = secret.partition("=")
            if not equals:
                raise ForgeError("say which variable the program reads, such as API_TOKEN=myservice/token")
            raw["environment"] = {variable: f"secretref://{ref}"}
    else:
        raw["endpoint"] = str(body.get("endpoint", ""))
        if secret:
            raw["headers"] = {"Authorization": f"secretref://{secret}"}
    return raw


def integration(orc, id: str, action: str, body: dict) -> dict:
    hub = orc.integrations
    if action in ("enable", "disable"):
        getattr(hub.registry, action)(id)
        return {}
    if action == "test":
        health: Health = settle(hub, hub.check(id))
        return {"state": health.state, "detail": health.detail}
    if action == "review":
        hub.allow(id, str(body["operation"]), RiskClass(body["risk"]))
        return {}
    if action == "call":
        call = ToolCall(
            integration_id=id, operation=str(body["operation"]), arguments=body.get("arguments") or {},
            caller=Caller(actor="user"),
        )  # fmt: skip
        result = settle(hub, hub.gateway.call(call))
        return {
            **result.model_dump(mode="json", include={"status", "error", "text", "data"}),
            "untrusted": True,
        }
    raise LookupError


# ---- routing


WORK = {  # the page's kinds of work: the routing profile, and the quality it needs
    "planning": ("planning", "high"),
    "coding": ("code_implementation", "high"),
    "review": ("review", "high"),
    "classification": (None, "economy"),
}


def route(orc, body: dict) -> dict:
    """Where a described piece of work would go. Nothing is started."""
    work, tokens = str(body.get("work", "coding")), body.get("context_tokens") or None
    profile, quality = WORK.get(work, WORK["coding"])
    needs = Needs(
        workspace_read=profile is not None, workspace_write=bool(body.get("edit")), quality=quality,
        tool_calling=bool(body.get("tools")), structured_output=bool(body.get("structured")),
        modalities=["text", "image"] if body.get("images") else ["text"],
        carries_code=profile is not None or bool(body.get("sensitive")), context_tokens=tokens,
        pin=str(body.get("pin") or "").strip() or None,
    )  # fmt: skip
    preferred = orc.settings.routing.profiles[profile].engines if profile else []
    decided = preview(needs, asyncio.run(_offers(orc)), RoutingPolicy(preferred=preferred))
    return {
        "chosen": decided.chosen, "context_tokens": tokens,
        "candidates": [api.Candidate.model_validate(c.model_dump(include=set(api.Candidate.model_fields)))
                       .model_dump() for c in decided.candidates],
    }  # fmt: skip


async def _offers(orc) -> list[Offer]:
    off, offers = orc.integrations.runtimes_off(), [o for _, _, o in orc.integrations.models()]
    for name, adapter in orc.router.adapters.items():
        why = off.get(name) or ("" if adapter.config.enabled else "it is switched off")
        why = why or ("" if adapter.executable() else "it is not installed")
        offer = Offer.from_runtime(
            name, await CliRuntime(adapter).capabilities(), receives_code=True, model=adapter.model,
            cooling_down=orc.router.cooling(name),
        )  # fmt: skip
        offers.append(offer.model_copy(update={"available": not why, "unavailable_reason": why}))
    return offers


# ---- settings


def setting(key: str, value) -> dict:
    """Change one plain setting in ~/.forge/config.yaml. Lists and engine tables are edited in the file."""
    path = home() / "config.yaml"
    raw = (yaml.safe_load(path.read_text("utf-8")) or {}) if path.exists() else {}
    group, _, name = key.rpartition(".")
    now = Settings.model_validate(raw)
    holder = getattr(now, group, None) if group else now
    if group not in ("", "retry") or name not in type(holder).model_fields:
        raise ForgeError(f"{key} is not a setting that can be changed here")
    old = getattr(holder, name)
    if isinstance(value, bool) != isinstance(old, bool) or not isinstance(value, bool | int | float):
        raise ForgeError(f"{key} is changed in {path}")
    (raw.setdefault(group, {}) if group else raw)[name] = value
    Settings.model_validate(raw)
    home().mkdir(parents=True, exist_ok=True)
    draft = path.with_suffix(".new")
    draft.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), "utf-8", newline="\n")
    draft.replace(path)
    return {}


# ---- copies of a repository


def remove_copy(orc, project, run_id: str, task: str) -> dict:
    """Remove a working copy that no unfinished run needs. Its branch stays, and so does unsaved work, as a patch."""
    run = orc.row(run_id)
    if run["project_id"] != project["id"]:
        raise ForgeError("that copy belongs to another project")
    if run["status"] not in (Status.DELIVERED, Status.CANCELLED):
        raise ForgeError("this workflow is not finished and may still need its copy")
    ws = Workspace(Path(project["path"]), home() / "wt", run_id)
    row = orc.db.one("SELECT * FROM tasks WHERE run_id = ? AND key = ?", run_id, task)
    if row and ws.task_dir(task).exists():
        orc.save_partial(run_id, ws, row, "removed")
        ws._remove(ws.task_dir(task))
    elif task == "main":
        ws.close()
    else:
        raise ForgeError("there is no such copy")
    return {}


def refused(error: IntegrationFailure) -> api.ApiError:
    """An integration's own error, in the one shape the page reads."""
    e = error.error
    return api.ApiError(
        code=e.code.value, message=e.message, details=e.details, retryable=e.retryable, remediation=e.remediation,
        permission_required=e.code == IntegrationErrorCode.DENIED,
        approval_required=e.code == IntegrationErrorCode.APPROVAL_REQUIRED,
    )  # fmt: skip
