"""Who may call which tool. Pure functions: everything that is not named is refused."""

from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Literal

from .contract import Caller, IntegrationDefinition, Operation, RiskClass, ToolCall

Outcome = Literal["allowed", "denied", "approval_required"]


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    risk: RiskClass | None
    reason: str  # one sentence for a person
    rule: str  # which rule decided


def effective_risk(definition: IntegrationDefinition, operation: Operation) -> RiskClass | None:
    """The higher of what the code says and what the definition says, so neither can lower the other.

    For an MCP tool `operation.risk` must never come from what the server says about itself.
    """
    given = [r for r in (operation.risk, definition.permissions.risk.get(operation.name)) if r is not None]
    return max(given, key=lambda r: r.rank, default=None)


def _granted(grants: list[str], integration_id: str, operation: str) -> bool:
    for pattern in grants:
        integration, slash, name = pattern.partition("/")
        if slash and fnmatchcase(integration_id, integration) and fnmatchcase(operation, name):
            return True
    return False


def decide(
    definition: IntegrationDefinition | None,
    operation: Operation | None,
    call: ToolCall,
    *,
    enabled: bool,
    reviewed: bool,
    project_name: str | None,
) -> Decision:
    """The first rule that applies wins."""
    what = f"{call.integration_id}/{call.operation}"
    caller = call.caller

    def no(rule: str, reason: str, risk: RiskClass | None = None) -> Decision:
        return Decision("denied", risk, reason, rule)

    if definition is None or definition.id != call.integration_id:
        return no("unknown_integration", f"There is no integration called {call.integration_id}.")
    if not enabled:
        return no("disabled", f"The integration {definition.id} is switched off.")
    projects = definition.scope.projects
    if "*" not in projects and (project_name is None or project_name not in projects):
        return no("project_scope", f"The integration {definition.id} is not available to this project.")
    agents = definition.scope.agents
    if caller.actor != "user" and "*" not in agents and caller.agent_id not in agents:
        return no("agent_scope", f"This agent may not use the integration {definition.id}.")
    if caller.grants is not None and not _granted(caller.grants, call.integration_id, call.operation):
        return no("grant", f"This workflow was not granted {what}.")
    if operation is None or operation.name != call.operation or operation.integration_id != definition.id:
        return no("unknown_operation", f"{definition.id} has no tool called {call.operation}.")
    allowed = definition.permissions
    name = operation.name
    if name in allowed.denied:
        return no("denied_list", f"The definition of {definition.id} forbids {name}.")
    if name not in allowed.tools and name not in allowed.approval_required:
        return no("not_listed", f"The definition of {definition.id} does not list {name}.")
    risk = effective_risk(definition, operation)
    if risk is None:
        return no("unclassified", f"Nobody has said how risky {what} is.")
    if definition.kind == "mcp_server" and not reviewed:
        return no("unreviewed", f"{what} is new or has changed since it was reviewed.", risk)
    listed_to_ask = name in allowed.approval_required

    def ask(rule: str, reason: str) -> Decision:
        return Decision("approval_required", risk, reason, rule)

    if risk == RiskClass.PRODUCTION:
        if not listed_to_ask:
            return no("production", f"{what} touches production and is not named in approval_required.", risk)
        return ask("production", f"{what} touches production, so you are asked every time.")
    if risk == RiskClass.DESTRUCTIVE:
        return ask("destructive", f"{what} can be hard to undo, so you are asked every time.")
    if listed_to_ask:
        return ask("approval_list", f"The definition of {definition.id} asks for your approval for {name}.")
    return Decision("allowed", risk, f"The definition of {definition.id} allows {name}.", "allowed")


def matrix(
    definitions: dict[str, IntegrationDefinition],
    operations: dict[str, list[Operation]],
    agents: list[str],
    projects: list[str],
    *,
    enabled: set[str] | None = None,
    unreviewed: set[tuple[str, str]] = frozenset(),
) -> list[dict]:
    """One row for each tool, agent and project, for a screen that shows who may do what."""
    rows = []
    for integration_id, definition in sorted(definitions.items()):
        on = definition.enabled if enabled is None else integration_id in enabled
        for operation in operations.get(integration_id, []):
            for agent in agents:
                for project in projects:
                    call = ToolCall(
                        integration_id=integration_id, operation=operation.name, caller=Caller(agent_id=agent)
                    )
                    d = decide(
                        definition,
                        operation,
                        call,
                        enabled=on,
                        reviewed=(integration_id, operation.name) not in unreviewed,
                        project_name=project,
                    )
                    rows.append(
                        {
                            "integration": integration_id,
                            "operation": operation.name,
                            "agent": agent,
                            "project": project,
                            "outcome": d.outcome,
                            "risk": d.risk.value if d.risk else None,
                            "reason": d.reason,
                            "rule": d.rule,
                        }
                    )
    return rows
