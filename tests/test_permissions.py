import pytest

from forge.integrations.contract import (
    Caller,
    IntegrationDefinition,
    Operation,
    Permissions,
    RiskClass,
    Scope,
    ToolCall,
)
from forge.integrations.permissions import decide, matrix

R = RiskClass


def definition(kind="connector", agents=("dev",), projects=("*",), **permissions):
    permissions.setdefault("tools", ["do"])
    return IntegrationDefinition(
        id="svc",
        kind=kind,
        scope=Scope(agents=list(agents), projects=list(projects)),
        permissions=Permissions(**permissions),
    )


def op(risk=R.READ_ONLY, name="do"):
    return Operation(integration_id="svc", name=name, risk=risk)


def run(d, o, *, enabled=True, reviewed=True, project="p", name="do", integration="svc", **caller):
    caller.setdefault("agent_id", "dev")
    call = ToolCall(integration_id=integration, operation=name, caller=Caller(**caller))
    return decide(d, o, call, enabled=enabled, reviewed=reviewed, project_name=project)


def test_rules_apply_in_order():
    """Everything is wrong at first; each fix uncovers the next rule."""
    bad = definition(kind="mcp_server", agents=["other"], projects=["x"], tools=[], denied=["do"])
    wrong = dict(enabled=False, reviewed=False, grants=["svc/none"])
    assert run(None, None, **wrong).rule == "unknown_integration"
    assert run(bad, None, **wrong).rule == "disabled"
    wrong["enabled"] = True
    assert run(bad, None, **wrong).rule == "project_scope"
    bad.scope.projects = ["p"]
    assert run(bad, None, **wrong).rule == "agent_scope"
    bad.scope.agents = ["dev"]
    assert run(bad, None, **wrong).rule == "grant"
    wrong["grants"] = ["svc/d*"]
    assert run(bad, None, **wrong).rule == "unknown_operation"
    assert run(bad, op(None), **wrong).rule == "denied_list"
    bad.permissions.denied = []
    assert run(bad, op(None), **wrong).rule == "not_listed"
    bad.permissions.tools = ["do"]
    assert run(bad, op(None), **wrong).rule == "unclassified"
    assert run(bad, op(), **wrong).rule == "unreviewed"
    wrong["reviewed"] = True
    assert run(bad, op(), **wrong).outcome == "allowed"


@pytest.mark.parametrize(
    "risk, listed, asked, outcome",
    [
        (R.READ_ONLY, True, False, "allowed"),
        (R.WRITE_LOCAL, True, False, "allowed"),
        (R.EXTERNAL_WRITE, True, False, "allowed"),
        (R.EXTERNAL_WRITE, False, True, "approval_required"),
        (R.EXTERNAL_WRITE, True, True, "approval_required"),
        (R.READ_ONLY, True, True, "approval_required"),
        (R.DESTRUCTIVE, True, False, "approval_required"),
        (R.DESTRUCTIVE, False, True, "approval_required"),
        (R.PRODUCTION, True, False, "denied"),
        (R.PRODUCTION, False, True, "approval_required"),
    ],
)
def test_risk(risk, listed, asked, outcome):
    d = definition(tools=["do"] if listed else [], approval_required=["do"] if asked else [])
    assert run(d, op(risk)).outcome == outcome


def test_a_definition_cannot_lower_the_risk():
    d = definition(risk={"do": R.READ_ONLY})
    assert run(d, op(R.DESTRUCTIVE)).outcome == "approval_required"
    assert run(definition(risk={"do": R.PRODUCTION}), op()).outcome == "denied"
    assert run(definition(kind="mcp_server", risk={"do": R.READ_ONLY}), op(None)).outcome == "allowed"


def test_attempts_to_widen():
    d = definition()
    assert run(d, op(name="other"), name="other").rule == "not_listed"
    assert run(d, op(), name="DO").rule == "unknown_operation"
    assert run(d, op(), integration="svc2").rule == "unknown_integration"
    assert run(d, op(), agent_id="").rule == "agent_scope"
    assert run(d, op(), agent_id="*").rule == "agent_scope"
    assert run(d, op(), actor="forge", agent_id="").rule == "agent_scope"
    assert run(d, op(), grants=[]).rule == "grant"
    assert run(d, op(), grants=["*"]).rule == "grant"  # a pattern names both halves
    assert run(definition(projects=[]), op()).rule == "project_scope"
    assert run(definition(projects=["p"]), op(), project=None).rule == "project_scope"
    assert run(definition(agents=[]), op()).rule == "agent_scope"


def test_the_user_is_only_free_of_the_agent_list():
    d = definition(agents=[])
    assert run(d, op(), actor="user", agent_id="").outcome == "allowed"
    assert run(d, op(), actor="user", grants=["x/*"]).rule == "grant"
    assert run(d, op(R.DESTRUCTIVE), actor="user").outcome == "approval_required"


def test_matrix_and_reasons():
    rows = matrix({"svc": definition()}, {"svc": [op()]}, ["dev", "qa"], ["p"], enabled={"svc"})
    assert [(r["agent"], r["outcome"]) for r in rows] == [("dev", "allowed"), ("qa", "denied")]
    assert all(r["reason"].endswith(".") for r in rows)
    assert matrix({"svc": definition()}, {"svc": [op()]}, ["dev"], ["p"])[0]["rule"] == "disabled"
