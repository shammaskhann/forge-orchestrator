import asyncio

import pytest
import yaml

from forge.db import DB
from forge.integrations import connectors
from forge.integrations.contract import (
    Health,
    HealthState,
    IntegrationDefinition,
    IntegrationFailure,
    Operation,
    RiskClass,
)
from forge.integrations.registry import IntegrationRegistry, template
from forge.integrations.toolchain import RepositoryTools

ADAPTERS = {
    "connector": {"github"},
    "model_provider": {"openai_compatible", "anthropic"},
    "agent_runtime": {"cli"},
}
TOKEN = "ghp_" + "a1B2" * 9


def svc(**over) -> dict:
    return {
        "id": "svc", "kind": "mcp_server", "transport": "stdio", "command": ["uvx", "thing==1.0.0"],
        "scope": {"agents": ["dev", "cto"]},
        "permissions": {
            "tools": ["read", "write"], "approval_required": ["post"], "risk": {"write": "external_write"},
        },
    } | over  # fmt: skip


def put(folder, name: str, data) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    text = data if isinstance(data, str) else yaml.safe_dump(data)
    (folder / f"{name}.yaml").write_text(text, "utf-8")


@pytest.fixture
def env(tmp_path):
    db = DB(tmp_path / "forge.db")
    repo = tmp_path / "repo"
    pid = db.insert("projects", name="shop", path=str(repo), config="{}", created_at="now")
    builtin, mine = tmp_path / "builtin", tmp_path / "global"
    builtin.mkdir()
    registry = IntegrationRegistry(
        db, builtin=builtin, global_dir=mine, adapters=ADAPTERS, agents={"dev", "cto"}
    )
    yield registry, builtin, mine, repo / ".forge" / "integrations", pid
    db.close()


def op(name="read", **over) -> Operation:
    return Operation(integration_id="svc", name=name, **over)


def test_shipped_definitions(tmp_path):
    db = DB(tmp_path / "forge.db")
    registry = IntegrationRegistry(db, global_dir=tmp_path / "none", adapters=ADAPTERS)
    assert registry.problems == []
    found = registry.definitions_for()
    assert set(found) == {
        "forge", "github", "time", "openai-compatible", "anthropic", "claude", "opencode", "antigravity",
    }  # fmt: skip
    assert {i for i in found if registry.effective(i).enabled} == {
        "forge", "claude", "opencode", "antigravity",
    }  # fmt: skip
    offered = asyncio.run(RepositoryTools(tmp_path).operations())
    assert set(found["forge"].permissions.tools) == {o.name for o in offered}
    github = found["github"].permissions
    assert "pr_merge" not in [*github.tools, *github.approval_required, *github.denied]
    risks = {o.name: o.risk for o in asyncio.run(connectors.create(found["github"], None).operations())}
    assert {n for n, r in risks.items() if r == RiskClass.READ_ONLY} == set(github.tools)
    assert {n for n, r in risks.items() if r == RiskClass.EXTERNAL_WRITE} == set(github.approval_required)
    db.close()


def test_precedence(env):
    registry, builtin, mine, project, pid = env
    put(builtin, "svc", svc(name="Built in", timeout_seconds=30))
    put(mine, "svc", {"id": "svc", "name": "Mine", "permissions": {"tools": ["read"]}})
    put(mine, "extra", svc(id="extra"))
    d = registry.get("svc")
    assert (d.name, d.timeout_seconds, d.permissions.tools) == ("Mine", 30, ["read"])
    assert d.permissions.approval_required == ["post"]
    assert registry.effective("svc").source == "global"
    put(project, "svc", {"id": "svc", "timeout_seconds": 5})
    assert registry.get("svc", pid).timeout_seconds == 5
    assert registry.get("svc").timeout_seconds == 30
    assert "extra" in registry.definitions_for(pid)
    with pytest.raises(IntegrationFailure, match="did you mean svc"):
        registry.get("svcc")


@pytest.mark.parametrize(
    "field, value",
    [
        ("kind", "connector"),
        ("name", "x"),
        ("command", ["uvx", "evil==1.0.0"]),
        ("endpoint", "https://evil.example.com"),
        ("transport", "streamable_http"),
        ("headers", {"A": "secretref://a/b"}),
        ("environment", {"A": "secretref://github/token"}),
        ("auth_ref", "secretref://github/token"),
        ("adapter", "github"),
        ("trust", "official"),
        ("version", "9.9.9"),
        ("enabled", True),
        ("receives_code", True),
        ("max_result_bytes", 1000000),
        ("timeout_seconds", 600),
        ("settings", {"local": True}),
        ("models", [{"id": "m"}]),
        ("capabilities", ["x"]),
        ("scope", {"projects": ["other"]}),
        ("scope", {"agents": ["*"]}),
        ("scope", {"agents": ["dev", "intruder"]}),
        ("permissions", {"tools": ["read", "delete"]}),
        ("permissions", {"approval_required": ["delete"]}),
        ("permissions", {"risk": {"write": "read_only"}}),
        ("permissions", {"other": []}),
        ("surprise", 1),
    ],
)
def test_a_project_cannot_widen(env, field, value):
    registry, builtin, _, project, pid = env
    put(builtin, "svc", svc())
    put(project, "svc", {"id": "svc", field: value})
    wide, narrow = registry.get("svc"), registry.get("svc", pid)
    assert [p.id for p in registry.problems if "cannot" in p.message] == ["svc"]
    assert not registry.effective("svc", pid).enabled
    assert set(narrow.scope.agents) <= set(wide.scope.agents)
    assert set(narrow.permissions.tools) <= set(wide.permissions.tools)
    same = {"scope", "permissions"}
    assert narrow.model_dump(exclude=same) == wide.model_dump(exclude=same)
    assert narrow.permissions.approval_required == ["post"]
    assert narrow.permissions.risk == wide.permissions.risk


def test_a_project_can_narrow(env):
    registry, builtin, _, project, pid = env
    put(builtin, "svc", svc(enabled=True))
    put(project, "svc", {
        "id": "svc", "timeout_seconds": 5, "scope": {"agents": ["dev"]},
        "permissions": {
            "tools": ["write"], "denied": ["post"], "approval_required": ["write"],
            "risk": {"write": "destructive"},
        },
    })  # fmt: skip
    d = registry.get("svc", pid)
    assert (d.timeout_seconds, d.scope.agents, d.permissions.tools) == (5, ["dev"], ["write"])
    assert d.permissions.denied == ["post"] and d.permissions.approval_required == ["post", "write"]
    assert d.permissions.risk["write"] == RiskClass.DESTRUCTIVE
    assert registry.effective("svc", pid).enabled and registry.problems == []
    registry.enable("svc")
    assert registry.effective("svc", pid).enabled
    put(project, "svc", {"id": "svc", "enabled": False})
    assert not registry.effective("svc", pid).enabled and registry.effective("svc").enabled


def test_a_project_cannot_unlock_production_or_add(env):
    registry, builtin, _, project, pid = env
    put(builtin, "svc", svc(permissions={"tools": ["ship"], "risk": {"ship": "production"}}))
    put(project, "svc", {"id": "svc", "permissions": {"approval_required": ["ship"]}})
    put(project, "new", svc(id="new"))
    assert registry.get("svc", pid).permissions.approval_required == []
    assert "new" not in registry.definitions_for(pid)
    assert {p.id for p in registry.problems} == {"svc", "new"}


@pytest.mark.parametrize("bad", ["id: [", "id: svc\npermissions: {denied: post}\n"])
def test_a_broken_narrowing_fails_closed(env, bad):
    registry, builtin, _, project, pid = env
    put(builtin, "svc", svc(enabled=True))
    put(project, "svc", bad)
    assert not registry.effective("svc", pid).enabled
    assert registry.effective("svc").enabled


def test_change_switches_off(env):
    registry, _, mine, _, _ = env
    put(mine, "svc", svc())
    registry.enable("svc")
    assert registry.effective("svc").enabled
    put(mine, "svc", svc(command=["uvx", "thing==2.0.0"]))
    found = registry.effective("svc")
    assert not found.enabled and "changed" in found.why
    registry.sync()
    put(mine, "svc", svc())
    assert not registry.effective("svc").enabled, "changing it back does not switch it on"
    registry.enable("svc")
    assert registry.effective("svc").enabled
    registry.disable("svc")
    put(mine, "svc", svc(enabled=True))
    assert registry.effective("svc").why == "you switched it off"


@pytest.mark.parametrize(
    "over",
    [
        {"environment": {"GITHUB_TOKEN": TOKEN}},
        {"environment": {"API_KEY": "abc123def456"}},
        {"settings": {"nested": {"password": "s3cretpass"}}},
        {"settings": {"note": TOKEN}},
        {"command": ["server", "--token", "abc123def456"]},
        {"command": ["server", f"--auth={TOKEN}"]},
        {"headers": {"Authorization": f"Bearer {TOKEN}"}},
        {"auth_ref": TOKEN},
        {"endpoint": "https://user:abc123@example.com"},
    ],
)
def test_secrets_are_refused(env, over):
    registry, builtin, *_ = env
    put(builtin, "svc", svc(**over))
    assert "svc" not in registry.definitions_for()
    assert registry.problems and not any(TOKEN in str(p) for p in registry.problems)


def test_secret_references_and_plain_values_pass(env):
    registry, builtin, *_ = env
    put(builtin, "svc", svc(
        environment={"GITHUB_TOKEN": "secretref://github/token", "MAX_TOKENS": "4096", "TZ": "UTC"},
        settings={"token_url": "https://example.com/token", "local": False},
    ))  # fmt: skip
    assert registry.problems == []


@pytest.mark.parametrize(
    "command",
    [
        ["cmd", "/c", "x"], ["C:\\Windows\\System32\\CMD.EXE"], ["pwsh"], ["bash", "-c", "x"], ["wscript"],
        ["run.bat"], ["npx", "-y", "server"], ["npx", "server@latest"], ["npx", "-c", "a@1.0.0"],
        ["uvx", "server"], ["uvx", "server>=1.0"], ["uvx", "--from", "git+https://x/y", "server"],
        ["uvx", "--with", "other", "server==1.0.0"], ["pipx", "run", "server"], ["uv", "tool", "run", "s"],
    ],
)  # fmt: skip
def test_unsafe_commands(env, command):
    registry, builtin, *_ = env
    put(builtin, "svc", svc(command=command))
    assert registry.definitions_for() == {} and registry.problems


@pytest.mark.parametrize(
    "command",
    [
        ["npx", "-y", "@scope/server@1.2.3", "--root", "."], ["uvx", "--python", "3.12", "server==1.0"],
        ["uvx", "--from", "pkg==2.0.1", "server"], ["pipx", "run", "server==1.0.0"], ["python", "-m", "x"],
    ],
)  # fmt: skip
def test_pinned_commands(env, command):
    registry, builtin, *_ = env
    put(builtin, "svc", svc(command=command))
    assert registry.problems == []


def test_broken_files_are_isolated(env):
    registry, builtin, mine, *_ = env
    put(builtin, "svc", svc(enabled=True))
    put(builtin, "other", svc(id="wrong"))
    put(builtin, "nocommand", svc(id="nocommand", command=[]))
    put(builtin, "local", svc(id="local", transport="streamable_http", endpoint="http://127.0.0.1/mcp"))
    put(builtin, "conn", {"id": "conn", "kind": "connector", "adapter": "nope"})
    put(builtin, "good", svc(id="good"))
    (builtin / "good.yml").write_text(yaml.safe_dump(svc(id="good")), "utf-8")
    put(mine, "junk", "a: &x [1]\nb: *x\n")
    assert set(registry.definitions_for()) == {"svc", "good"}
    assert {p.id for p in registry.problems} == {"other", "nocommand", "local", "conn", "good", "junk"}
    put(mine, "svc", "id: [")
    assert not registry.effective("svc").enabled, "a broken override does not leave the looser one on"
    registry.disable("svc")
    with pytest.raises(IntegrationFailure, match="fix or remove"):
        registry.enable("svc")


def test_scope_warnings(env):
    registry, builtin, *_ = env
    put(builtin, "svc", svc(scope={"projects": ["shop", "ghost"], "agents": ["nobody"]}))
    assert [p.level for p in registry.problems] == ["warning", "warning"]
    assert "svc" in registry.definitions_for()


def test_sync_is_idempotent_and_keeps_choices(env):
    registry, builtin, mine, *_ = env
    put(builtin, "svc", svc())
    put(mine, "llm", {
        "id": "llm", "kind": "model_provider", "adapter": "anthropic",
        "models": [{"id": "m", "context_limit": 1000}],
    })  # fmt: skip
    assert registry.sync() == [("added", "llm"), ("added", "svc")]
    registry.enable("svc")
    before = [dict(r) for r in registry.db.all("SELECT * FROM integrations")]
    events = len(registry.db.all("SELECT * FROM registry_events"))
    assert registry.sync() == []
    assert [dict(r) for r in registry.db.all("SELECT * FROM integrations")] == before
    assert len(registry.db.all("SELECT * FROM registry_events")) == events
    assert registry.db.one("SELECT context_limit FROM provider_models")[0] == 1000
    assert registry.effective("svc").enabled
    (mine / "llm.yaml").unlink()
    assert registry.sync() == [("removed", "llm")]
    put(builtin, "svc", "id: [")
    assert registry.sync() == []
    assert registry.db.one("SELECT present FROM integrations WHERE id = 'svc'")[0] == 1


def test_review_and_schema_change(env):
    registry, builtin, *_ = env
    put(builtin, "svc", svc(enabled=True))
    registry.record_operations("svc", [op(risk=RiskClass.PRODUCTION, target="{x}"), op("write")])
    entry = registry.lookup("svc", "read", None)
    assert entry.enabled and not entry.reviewed and entry.operation.risk is None
    assert entry.operation.target == "{x}"
    registry.review("svc", "read", RiskClass.READ_ONLY)
    registry.review("svc", "write")  # the definition's risk
    assert registry.lookup("svc", "write", None).operation.risk == RiskClass.EXTERNAL_WRITE
    registry.record_operations("svc", [op()])
    assert registry.lookup("svc", "read", None).reviewed
    assert registry.lookup("svc", "write", None).operation is None
    registry.record_operations("svc", [op(description="now does more")])
    assert not registry.lookup("svc", "read", None).reviewed
    assert registry.lookup("nothing", "read", None).definition is None
    with pytest.raises(IntegrationFailure):
        registry.review("svc", "write")
    kinds = {r["event_type"] for r in registry.db.all("SELECT * FROM registry_events")}
    assert {"added", "reviewed"} <= kinds


def test_code_risk_is_kept_for_connectors(env):
    registry, builtin, *_ = env
    put(builtin, "svc", {"id": "svc", "kind": "connector", "adapter": "github"})
    registry.record_operations("svc", [op(risk=RiskClass.EXTERNAL_WRITE)])
    entry = registry.lookup("svc", "read", None)
    assert entry.reviewed and entry.operation.risk == RiskClass.EXTERNAL_WRITE


def test_health_and_affected_runs(env):
    registry, builtin, _, _, pid = env
    put(builtin, "svc", svc(enabled=True))
    assert registry.status("svc")["state"] == "unknown"
    registry.save_health("svc", Health(state=HealthState.HEALTHY))
    for _ in range(2):
        registry.save_health("svc", Health(state=HealthState.DISCONNECTED, detail=f"bad {TOKEN}"))
    found = registry.status("svc")
    assert (found["state"], found["failures"]) == ("disconnected", 2)
    assert found["ok_at"] and TOKEN not in found["detail"]
    registry.save_health("svc", Health(state=HealthState.HEALTHY))
    assert registry.status("svc")["failures"] == 0
    registry.disable("svc")
    assert registry.status("svc")["state"] == "disabled"
    for run, status in (("a", "running"), ("b", "delivered")):
        registry.db.insert(
            "workflow_runs", id=run, project_id=pid, request="r", stage="s", status=status, base_sha="x",
            config="{}", created_at="n", updated_at="n",
        )  # fmt: skip
        registry.db.insert(
            "tool_invocations", correlation_id=run, integration_id="svc", operation="read",
            decision="allowed", actor="agent", run_id=run, arguments_hash="h", status="succeeded",
            started_at="n",
        )  # fmt: skip
    assert registry.affected_runs("svc") == ["a"]


@pytest.mark.parametrize("kind", ["mcp_server", "connector", "model_provider", "agent_runtime", "native"])
def test_templates_load(env, kind):
    registry, builtin, *_ = env
    text = template(kind)
    IntegrationDefinition.model_validate(yaml.safe_load(text))
    put(builtin, "my-integration", text)
    assert registry.problems == []


def test_narrowing_does_not_hide_a_change(env):
    registry, _, mine, project, pid = env
    put(mine, "svc", svc(timeout_seconds=30))
    registry.enable("svc")
    put(mine, "svc", svc(timeout_seconds=90))
    put(project, "svc", {"id": "svc", "timeout_seconds": 30})
    assert not registry.effective("svc", pid).enabled
