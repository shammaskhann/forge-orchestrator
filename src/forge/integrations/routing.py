"""Which model or runtime gets a piece of work, and why.

`route` is pure: the same needs, offers and policy give the same answer, in whatever order the offers come.
It never replaces a pinned or a preferred target without saying so.
"""

import json
from typing import Literal

from pydantic import Field

from ..api import Candidate
from ..contract import Contract, HealthCheckResult
from ..db import DB, now
from .contract import (
    Health,
    HealthState,
    IntegrationDefinition,
    ModelInfo,
    RuntimeCapabilities,
    Support,
)

Quality = Literal["economy", "balanced", "high"]
Kind = Literal["model_provider", "agent_runtime"]
_QUALITY = ("economy", "balanced", "high")
_CAPABILITIES = {
    "workspace_read": "read files in a workspace",
    "workspace_write": "edit files in a workspace",
    "command_execution": "run commands",
    "tool_calling": "call tools",
    "structured_output": "return structured output",
    "streaming": "stream its answer",
}


class Failure(Contract):
    """A target that already failed at this piece of work."""

    target: str
    reason: str = ""


class Needs(Contract):
    workspace_read: bool = False
    workspace_write: bool = False
    command_execution: bool = False
    tool_calling: bool = False
    structured_output: bool = False
    streaming: bool = False
    modalities: list[str] = ["text"]
    context_tokens: int | None = None  # an estimate
    quality: Quality = "balanced"
    carries_code: bool = True  # repository content is sent along; assumed unless said otherwise
    allowed_providers: list[str] | None = None  # the project's allowlist of ids; None: no restriction
    pin: str | None = None  # "provider/model" or a runtime id
    failures: list[Failure] = []  # oldest first

    @property
    def in_workspace(self) -> bool:
        return self.workspace_read or self.workspace_write or self.command_execution


class Offer(Contract):
    """One thing work could go to. Anything not said is taken as unknown or not allowed."""

    id: str
    kind: Kind
    model: str | None = None
    workspace_read: Support = Support.UNKNOWN
    workspace_write: Support = Support.UNKNOWN
    command_execution: Support = Support.UNKNOWN
    tool_calling: Support = Support.UNKNOWN
    structured_output: Support = Support.UNKNOWN
    streaming: Support = Support.UNKNOWN
    modalities: list[str] = ["text"]
    context_limit: int | None = None
    available: bool = True
    unavailable_reason: str = ""
    cooling_down: bool = False
    quality: Quality | None = None
    input_price: float | None = None  # per million tokens
    output_price: float | None = None
    latency_ms: int | None = None
    receives_code: bool = False

    @property
    def key(self) -> str:
        """What a pin, a preference or a failure names."""
        return f"{self.id}/{self.model}" if self.kind == "model_provider" and self.model else self.id

    @classmethod
    def from_model(
        cls,
        definition: IntegrationDefinition,
        model: ModelInfo,
        health: Health | None = None,
        *,
        cooling_down: bool = False,
    ) -> "Offer":
        blocked = ""
        if not definition.enabled:
            blocked = "it is switched off"
        elif health and health.state in (
            HealthState.DISABLED,
            HealthState.DISCONNECTED,
            HealthState.AUTH_REQUIRED,
        ):
            blocked = f"its connection state is {health.state.value.replace('_', ' ')}"
        return cls(
            id=definition.id,
            kind="model_provider",
            model=model.id,
            workspace_read=Support.NO,
            workspace_write=Support.NO,
            command_execution=Support.NO,
            tool_calling=model.tool_calling,
            structured_output=model.structured_output,
            streaming=model.streaming,
            modalities=model.modalities,
            context_limit=model.context_limit,
            available=not blocked,
            unavailable_reason=blocked,
            cooling_down=cooling_down,
            quality=model.quality,
            input_price=model.input_price,
            output_price=model.output_price,
            latency_ms=health.latency_ms if health else None,
            receives_code=definition.receives_code,
        )

    @classmethod
    def from_runtime(
        cls,
        runtime_id: str,
        capabilities: RuntimeCapabilities,
        health: HealthCheckResult | None = None,
        *,
        receives_code: bool = False,
        model: str | None = None,
        quality: Quality | None = None,
        cooling_down: bool = False,
    ) -> "Offer":
        def known(yes: bool) -> Support:
            return Support.YES if yes else Support.NO

        blocked = ""
        if health and not health.healthy:
            blocked = health.error.message if health.error else "its health check failed"
        engine = capabilities.engine
        return cls(
            id=runtime_id,
            kind="agent_runtime",
            model=model,
            workspace_read=known(capabilities.workspace_read),
            workspace_write=known(capabilities.workspace_write),
            command_execution=known(capabilities.command_execution),
            tool_calling=known(capabilities.mcp),  # FORGE's tools reach a runtime only through MCP
            structured_output=known(engine.structured_output),
            streaming=known(engine.streaming),
            available=not blocked,
            unavailable_reason=blocked,
            cooling_down=cooling_down,
            quality=quality,
            receives_code=receives_code,
        )


class RoutingPolicy(Contract):
    preferred: list[str] = []  # ids or "provider/model", best first
    allow_fallback: bool = True
    allow_unknown_context_models: bool = False
    allow_unknown_context_runtimes: bool = True  # a coding CLI manages its own context window


class Route(Contract):
    needs: Needs
    candidates: list[Candidate] = Field(default_factory=list)  # usable ones first, best first
    chosen: str | None = None
    fallback_from: str | None = None
    reason: str


def route(needs: Needs, candidates: list[Offer], policy: RoutingPolicy) -> Route:
    offers = sorted(candidates, key=lambda o: (o.key, o.kind))
    if len({o.key for o in offers}) != len(offers):
        raise ValueError("two candidates have the same id")
    offers.sort(key=lambda o: _rank(o, needs, policy))

    # A permanent problem rules an offer out; a passing one makes choosing another a fallback.
    permanent = {o.key: _permanent(o, needs, policy) for o in offers}
    passing = {o.key: _passing(o, needs) for o in offers}
    capable = [o for o in offers if not permanent[o.key]]
    usable = [o for o in capable if not passing[o.key]]

    chosen, fallback_from, reason = None, None, ""
    if needs.pin is not None:
        pinned = next((o for o in offers if o.key == needs.pin), None)
        if pinned is None:
            reason = f"The pinned target {needs.pin} is not one of the candidates."
        elif problem := permanent[pinned.key] or passing[pinned.key]:
            reason = f"The pinned target {needs.pin} cannot be used: {problem}."
        else:
            chosen = pinned
            reason = f"Chosen: {needs.pin} is pinned and meets every need."
    elif not usable:
        reason = "No candidate can do this work."
    else:
        first = usable[0]
        left, why = None, ""
        if needs.failures:
            left, why = needs.failures[-1].target, needs.failures[-1].reason or "no reason was given"
            why = f"it failed ({why.rstrip('.')})"
        elif capable[0] is not first:
            left, why = capable[0].key, passing[capable[0].key]
        if left and not policy.allow_fallback:
            reason = f"{left} cannot be used because {why}, and the policy does not allow a fallback."
        elif left:
            chosen, fallback_from = first, left
            reason = f"Chosen as a fallback from {left} because {why}."
        else:
            chosen = first
            reason = f"Chosen: {first.key} ranks first among those that meet every need."

    listed = []
    for o in [*usable, *(o for o in offers if o not in usable)]:
        problem = permanent[o.key] or passing[o.key]
        if o is chosen:
            said = reason
        elif problem:
            said = f"Not usable: {problem}."
        elif needs.pin is not None:
            said = f"Not used: the work is pinned to {needs.pin}."
        elif chosen is None:
            said = "Could do the work, but the policy does not allow a fallback."
        else:
            said = f"Could do the work, but ranks below {chosen.key}."
        if not problem and needs.context_tokens is not None and o.context_limit is None:
            said = f"{said[:-1]}; its context limit is unknown, which the policy allows."
        listed.append(Candidate(id=o.id, kind=o.kind, model=o.model, eligible=not problem, reason=said))
    return Route(
        needs=needs,
        candidates=listed,
        chosen=chosen.key if chosen else None,
        fallback_from=fallback_from,
        reason=reason,
    )


def preview(needs: Needs, candidates: list[Offer], policy: RoutingPolicy) -> Route:
    """What would happen, without recording it."""
    return route(needs, candidates, policy)


def record(db: DB, run_id: str | None, task_id: int | None, decided: Route) -> int:
    return db.insert(
        "routing_decisions",
        run_id=run_id,
        task_id=task_id,
        needs=decided.needs.model_dump_json(),
        chosen=decided.chosen,
        fallback_from=decided.fallback_from,
        candidates=json.dumps([c.model_dump() for c in decided.candidates]),
        at=now(),
    )


def _permanent(o: Offer, needs: Needs, policy: RoutingPolicy) -> str:
    """Why this offer may never do this work, or nothing."""
    if needs.in_workspace and o.kind != "agent_runtime":
        return "it is a text API, and only an agent runtime can work in a workspace"
    for name, words in _CAPABILITIES.items():
        if not getattr(needs, name):
            continue
        support = getattr(o, name)
        if support == Support.NO:
            return f"it cannot {words}"
        if support == Support.UNKNOWN:
            return f"it is not known whether it can {words}, which counts as no"
    if missing := [m for m in needs.modalities if m not in o.modalities]:
        return f"it does not handle {', '.join(missing)}"
    if needs.allowed_providers is not None and o.id not in needs.allowed_providers:
        return "it is not on the project's list of allowed providers"
    if (needs.carries_code or needs.in_workspace) and not o.receives_code:
        return "it may not receive repository content"
    if needs.context_tokens is not None:
        if o.context_limit is None:
            allowed = (
                policy.allow_unknown_context_runtimes
                if o.kind == "agent_runtime"
                else policy.allow_unknown_context_models
            )
            if not allowed:
                return "its context limit is unknown, which the policy does not allow"
        elif o.context_limit < needs.context_tokens:
            return f"the work needs about {needs.context_tokens} tokens and it takes {o.context_limit}"
    return ""


def _passing(o: Offer, needs: Needs) -> str:
    """Why this offer cannot be used right now, or nothing."""
    if failed := next((f for f in reversed(needs.failures) if f.target == o.key), None):
        return f"it already failed at this work ({(failed.reason or 'no reason was given').rstrip('.')})"
    if not o.available:
        return f"it is unavailable ({(o.unavailable_reason or 'no reason was given').rstrip('.')})"
    if o.cooling_down:
        return "it is cooling down after a rate limit"
    return ""


def _rank(o: Offer, needs: Needs, policy: RoutingPolicy) -> tuple:
    named = [i for i, target in enumerate(policy.preferred) if target in (o.key, o.id)]
    wanted = _QUALITY.index(needs.quality)
    if o.quality is None:
        fit = 3  # after anything known to be good enough, before anything known to be too weak
    else:
        gap = _QUALITY.index(o.quality) - wanted
        fit = gap if gap >= 0 else 3 - gap
    price = 0.0
    if needs.quality == "economy":
        known = o.input_price is not None and o.output_price is not None
        price = o.input_price + o.output_price if known else float("inf")
    latency = float("inf") if o.latency_ms is None else o.latency_ms
    return (named[0] if named else len(policy.preferred), fit, price, latency, o.key)
