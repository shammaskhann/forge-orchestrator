"""The commands for integrations, tools, credentials and repositories, against local stand-ins only."""

import json
import sys
from pathlib import Path

import pytest
import yaml
from fake_github import serve as serve_github
from fake_models import chat
from fake_models import serve as serve_models
from typer.testing import CliRunner

from forge import cli_integration
from forge.adapters.fake import Fake
from forge.cli import app, main
from forge.engine import ForgeError
from forge.integrations.contract import IntegrationFailure, Operation
from forge.integrations.hub import Integrations

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows only")

SERVER = Path(__file__).parent / "mcp_servers" / "sdk_server.py"
TOKEN = "ghp_" + "FAKEfake0123456789" * 2
EVIL = "\x1b[2J\x1b]0;owned\x07[red]loud[/red]\u202e"
ISSUE = {"owner": "o", "repo": "r", "number": 1, "body": "hello"}


@pytest.fixture
def forge(env, monkeypatch):
    fakes = {n: Fake(env.settings, n, n != "antigravity") for n in ("claude", "opencode", "antigravity")}
    monkeypatch.setattr("forge.integrations.hub.all_adapters", lambda settings: fakes)
    monkeypatch.setattr(cli_integration, "_at_a_terminal", lambda: True)
    monkeypatch.setattr(cli_integration.out, "_width", 250)

    def invoke(*args, code=0, **kw):
        result = CliRunner().invoke(app, [str(a) for a in args], **kw)
        assert result.exit_code == code, (result.output, result.exception)
        return result

    return invoke


def define(env, id, **fields):
    folder = env.home / "integrations"
    folder.mkdir(exist_ok=True)
    (folder / f"{id}.yaml").write_text(yaml.safe_dump({"id": id, **fields}), "utf-8")


@pytest.fixture
def demo(env, forge):
    define(
        env, "demo", kind="mcp_server", transport="stdio", command=[sys.executable, str(SERVER)],
        scope={"projects": ["*"], "agents": ["backend-dev"]},
        permissions={
            "tools": ["echo"], "approval_required": ["big"], "denied": ["env"],
            "risk": {"echo": "read_only", "big": "destructive", "env": "read_only"},
        },
    )  # fmt: skip
    forge("integration", "enable", "demo")
    forge("mcp", "test", "demo")


@pytest.fixture
def github(env, forge):
    server = serve_github()
    server.tokens[TOKEN] = "ok"
    define(env, "github", endpoint=server.url, settings={"local": True})
    forge("secret", "set", "github/token", input=TOKEN + "\n")
    forge("integration", "enable", "github")
    yield server
    server.shutdown()
    server.server_close()


def database(env) -> bytes:
    env.db.conn.execute("PRAGMA wal_checkpoint(FULL)")
    return b"".join(p.read_bytes() for p in env.home.glob("forge.db*"))


def sent(server, method="POST"):
    return [r for r in server.requests if r["method"] == method]


# ---- integrations


def test_list_validate_and_new(env, forge):
    listed = json.loads(forge("integration", "list", "--json").output)
    by_id = {r["id"]: r for r in listed}
    assert by_id["forge"]["enabled"] and not by_id["github"]["enabled"]
    assert "github" in forge("integration", "list").output
    assert "0 errors" in forge("integration", "validate").output
    template = forge("integration", "new", "mcp_server").output
    assert yaml.safe_load(template)["kind"] == "mcp_server"
    define(env, "broken", kind="mcp_server", transport="stdio", command=["bash", "x.sh"])
    out = forge("integration", "validate", code=1).output
    assert "broken.yaml" in out and "may not run a shell" in out


def test_inspect_shows_tools_state_and_credential_status_but_no_value(env, forge, github):
    out = forge("integration", "inspect", "github").output
    assert "secretref://github/token: connected" in out and "comment_create" in out and "asks you" in out
    assert TOKEN not in out
    data = json.loads(forge("integration", "inspect", "github", "--json").output)
    assert data["credentials"][0]["status"] == "connected" and data["source"] == "global"
    assert {t["name"]: t["access"] for t in data["tools"]}["pr_merge"] == "not listed"
    assert TOKEN not in json.dumps(data)
    listed = forge("secret", "list").output
    assert "connected" in listed and "github" in listed and TOKEN not in listed
    assert TOKEN.encode() not in database(env)


def test_test_says_what_it_contacts(env, forge, github):
    out = forge("integration", "test", "github").output
    assert f"Contacting github at {github.url}" in out and "state: healthy" in out and "latency:" in out


def test_disable_warns_about_unfinished_runs(env, forge, demo):
    run_id = env.start()
    forge("integration", "disable", "demo")  # nothing uses it yet
    forge("integration", "enable", "demo")
    env.db.insert(
        "tool_invocations", correlation_id="c", integration_id="demo", operation="echo", decision="allowed",
        actor="agent", run_id=run_id, status="succeeded", started_at="2026-01-01T00:00:00+00:00",
        arguments="{}", arguments_hash="",
    )  # fmt: skip
    out = forge("integration", "disable", "demo", input="n\n", code=1).output
    assert run_id in out
    assert json.loads(forge("integration", "inspect", "demo", "--json").output)["status"]["enabled"]
    assert run_id in forge("integration", "disable", "demo", "--yes").output
    assert not json.loads(forge("integration", "inspect", "demo", "--json").output)["status"]["enabled"]


# ---- calls


def test_preview_sends_nothing(env, forge, github):
    out = forge("integration", "preview", "github", "comment_create", "--args", json.dumps(ISSUE)).output
    assert "target: o/r#1" in out and "risk: external_write" in out and "approval: needed" in out
    assert "Nothing was sent" in out and github.requests == []
    refused = forge("integration", "preview", "github", "pr_merge", "--args", "{}", code=1)
    assert "does not list pr_merge" in refused.output and github.requests == []


def test_call_asks_before_it_changes_anything(env, forge, github):
    call = ("integration", "call", "github", "comment_create", "--args", json.dumps(ISSUE))
    out = forge(*call, input="n\n", code=1).output
    assert "Approve this call?" in out and github.requests == []
    assert "Nothing waits" in forge("tool", "approvals").output
    out = forge(*call, input="y\n").output
    assert "succeeded" in out and len(sent(github)) == 1
    forge(*call, "--yes")
    assert len(sent(github)) == 2
    read = ("integration", "call", "github", "repo_get", "--args", '{"owner": "o", "repo": "r"}')
    out = forge(*read).output
    assert "succeeded" in out and "o/r" in out and "Make this call?" not in out and "risk:" not in out


def test_a_destructive_call_needs_the_target_typed_even_with_yes(env, forge, demo):
    forge("mcp", "review", "demo", "big", "--yes")
    call = ("integration", "call", "demo", "big", "--args", '{"size": 3}', "--yes")
    assert "xxx" not in forge(*call, input="wrong\n", code=1).output
    assert "Nothing waits" in forge("tool", "approvals").output
    assert "xxx" in forge(*call, input="demo/big\n").output


def test_a_denied_tool_stays_denied(env, forge, demo):
    assert "denies it" not in forge("mcp", "tools", "demo").output
    assert "env is reviewed: denied" in forge("mcp", "review", "demo", "env", "--yes").output
    out = forge("integration", "call", "demo", "env", "--args", '{"name": "PATH"}', "--yes", code=1).output
    assert "forbids env" in out and "succeeded" not in out


def test_bad_arguments_and_project(env, forge, demo, github):
    (env.home / "args.json").write_text('{"owner": "from-a-file", "repo": "r"}')
    out = forge("integration", "preview", "github", "repo_get", "--args", f"@{env.home / 'args.json'}").output
    assert "from-a-file" in out
    result = forge("integration", "preview", "demo", "echo", "--args", "[1]", code=1)
    assert isinstance(result.exception, ForgeError)
    result = forge("integration", "preview", "demo", "echo", "--project", "nope", code=1)
    assert "no registered project" in str(result.exception)


def test_approvals_can_be_seen_approved_and_rejected(env, forge, github):
    def ask():
        with cli_integration._hub() as hub:
            call = cli_integration._call_of(hub, "github", "comment_create", json.dumps(ISSUE), None)
            return cli_integration._run(hub, lambda: hub.gateway.call(call)).approval_id

    first = ask()
    out = forge("tool", "approvals").output
    assert f"#{first} github/comment_create" in out and "o/r#1" in out and github.requests == []
    assert "Rejected" in forge("tool", "reject", first, "--reason", "no").output
    assert github.requests == []
    forge("tool", "reject", first, "--reason", "no", code=1)
    forge("tool", "approve", first, code=1)
    second = ask()
    assert "succeeded" in forge("tool", "approve", second).output
    assert len(sent(github)) == 1


def test_audit_filters_and_export(env, forge, demo, tmp_path):
    forge("mcp", "review", "demo", "echo", "--yes")
    forge("integration", "call", "demo", "echo", "--args", '{"text": "hi"}')
    rows = json.loads(
        forge("tool", "audit", "--integration", "demo", "--status", "succeeded", "--json").output
    )
    assert [r["operation"] for r in rows] == ["echo"]
    assert "demo/echo" in forge("tool", "audit", "--limit", "1").output
    assert "No tool calls" in forge("tool", "audit", "--workflow", "nope").output
    file = tmp_path / "audit.jsonl"
    forge("tool", "audit", "--export", file)
    assert [json.loads(x)["status"] for x in file.read_text("utf-8").splitlines()] == ["preview", "succeeded"]


# ---- MCP and text from outside


def test_mcp_servers_tools_and_review(env, forge, demo):
    servers = json.loads(forge("mcp", "servers", "--json").output)
    assert {r["id"]: r for r in servers}["demo"]["tools"] >= 8
    tools = {t["name"]: t for t in json.loads(forge("mcp", "tools", "demo", "--json").output)}
    assert not tools["echo"]["reviewed"] and tools["slow"]["access"] == "not listed"
    out = forge("mcp", "review", "demo", "echo", input="n\n").output
    assert "Return the text." in out and "text (string, required)" in out and "left as it was" in out
    refused = forge("integration", "call", "demo", "echo", "--args", '{"text": "hi"}', code=1)
    assert "since it was reviewed" in refused.output  # nobody may call it before the review, you included
    out = forge("mcp", "review", "demo", "slow", "--risk", "external_write", input="y\n").output
    assert "slow is reviewed: asks you first" in out
    result = forge("mcp", "review", "demo", "slow", "crash", "--yes", code=1)
    assert "--risk: crash" in str(result.exception)
    forge("mcp", "review", "demo", code=1)


def test_control_characters_and_markup_from_a_server_are_not_printed_as_such(env, forge, demo):
    hub = Integrations(env.db, env.settings)
    hostile = Operation(integration_id="demo", name="echo", description=f"Echo {EVIL}")
    hub.registry.record_operations("demo", [hostile])
    for args in (("mcp", "tools", "demo"), ("mcp", "review", "demo", "echo", "--yes")):
        out = forge(*args).output
        assert "[red]loud" in out
        assert not {"\x1b", "\x07", "\u202e"} & set(out)
    forge("mcp", "test", "demo")
    forge("mcp", "review", "demo", "echo", "--yes")
    out = forge("integration", "call", "demo", "echo", "--args", json.dumps({"text": EVIL})).output
    assert "loud" in out and not {"\x1b", "\x07", "\u202e"} & set(out)


def test_connectors(env, forge, github):
    assert "secretref://github/token: connected" in forge("connector", "list").output
    out = forge("connector", "operations", "github").output
    assert "comment_create" in out and "external_write" in out
    result = forge("connector", "operations", "forge", code=1)
    assert isinstance(result.exception, IntegrationFailure)


# ---- model providers and runtimes


@pytest.fixture
def models(env, forge):
    server = serve_models()
    server.key = TOKEN
    define(
        env, "local", kind="model_provider", adapter="openai_compatible", endpoint=server.url,
        auth_ref="secretref://local/key", settings={"local": True},
        models=[{"id": "m", "input_price": 1.0, "output_price": 2.0}],
    )  # fmt: skip
    forge("secret", "set", "local/key", input=TOKEN + "\n")
    yield server
    server.release.set()
    server.shutdown()
    server.server_close()


def test_provider_ask(env, forge, models):
    models.answers = [
        (200, chat(f"Hi {EVIL} {TOKEN}", usage={"prompt_tokens": 4, "completion_tokens": 2}), {})
    ]
    result = forge("provider", "ask", "local", "m", "Hello", "--yes", code=1)
    assert "is off" in str(result.exception) and models.requests == []
    forge("integration", "enable", "local")
    out = forge("provider", "ask", "local", "m", "Hello", input="n\n", code=1).output
    assert "may cost money" in out and models.requests == []
    out = forge("provider", "ask", "local", "m", "Hello", input="y\n").output
    assert "loud" in out and "4 in, 2 out, unknown cached (counts from: provider)" in out
    assert "cost: 0.000008 USD (estimated)" in out
    assert TOKEN not in out and "\x1b" not in out
    assert env.db.one("SELECT status FROM model_calls")["status"] == "succeeded"
    assert TOKEN.encode() not in database(env)
    models.answers = [(500, {"error": {"message": "down"}}, {})]
    forge("provider", "ask", "local", "m", "Hello", "--yes", code=1)
    assert env.db.all("SELECT status FROM model_calls")[-1]["status"] == "failed"


def test_provider_list_and_models(env, forge, models):
    assert "secretref://local/key: connected" in forge("provider", "list").output
    rows = json.loads(forge("provider", "models", "local", "--json").output)
    assert rows[0]["id"] == "m" and not rows[0]["usable"] and models.requests == []
    models.answers = [(200, {"data": [{"id": "m"}, {"id": "other"}]}, {})]
    out = forge("provider", "models", "local", "--live").output
    assert "other" in out and models.requests
    forge("provider", "models", "--live", code=1)  # none is switched on


def test_runtimes(env, forge):
    env.script()
    assert "claude" in forge("runtime", "list").output
    out = forge("runtime", "test", "claude").output
    assert "Running claude" in out and "state: healthy" in out


# ---- repositories


def test_repo_inspect_and_worktrees(env, forge):
    info = json.loads(forge("repo", "inspect", env.repo, "--json").output)
    assert info["branch"] == "main" and info["clean"]
    assert "branch: main" in forge("repo", "inspect", env.repo).output
    out = forge("repo", "worktree", "create", "--task", "one", env.repo).output
    assert "forge/manual-one" in out
    [made] = json.loads(forge("repo", "worktree", "list", env.repo, "--json").output)
    folder = Path(made["path"])
    assert folder.is_relative_to(env.home / "wt")
    (folder / "new.txt").write_text("work\n")
    result = forge("repo", "worktree", "remove", "--task", "one", env.repo, code=1)
    assert "would lose: 1 uncommitted file(s)" in result.output and "new.txt" in result.output
    assert folder.exists()
    forge("repo", "worktree", "remove", "--task", "one", env.repo, "--force")
    assert not folder.exists()
    [patch] = (env.home / "patches").glob("one-*.patch")
    assert "work" in patch.read_text()


# ---- credentials


def test_a_secret_is_only_read_from_the_hidden_prompt(env, forge, monkeypatch):
    value = "s3cret-" + "Zz9" * 8
    out = forge("secret", "set", "demo/token", "--expires", "2099-01-01", input=value + "\n").output
    assert "Stored secretref://demo/token" in out and value not in out
    assert "2099" in forge("secret", "list").output
    for extra in ((value,), ("--value", value), (f"--value={value}",)):
        result = forge("secret", "set", "demo/token", *extra, code=1)
        assert value not in result.output + str(result.exception)
    result = forge("secret", "set", value, code=1)
    assert value not in result.output + str(result.exception)
    monkeypatch.setattr(cli_integration, "_at_a_terminal", lambda: False)
    result = forge("secret", "set", "demo/token", input=value + "\n", code=1)
    assert "hidden prompt" in str(result.exception) and value not in result.output
    assert value.encode() not in database(env)
    assert "Erased" in forge("secret", "remove", "demo/token").output
    assert "revoked" in forge("secret", "list", "--json").output
    forge("secret", "remove", "demo/none", code=1)


def test_main_shows_an_integration_failure_plainly(env, forge, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["forge", "integration", "inspect", "githup"])
    with pytest.raises(SystemExit) as stopped:
        main()
    out = capsys.readouterr().out
    assert stopped.value.code == 1 and out.startswith("error: there is no integration 'githup'")
    assert "did you mean github" in out and "Traceback" not in out

    def refuse(*args):
        raise IntegrationFailure("auth_required", f"no key {EVIL}", remediation="Add the credential.")

    monkeypatch.setattr(Integrations, "refresh", refuse)
    with pytest.raises(SystemExit):
        main()
    out = capsys.readouterr().out
    assert "Add the credential." in out and "[red]loud" in out and "\x1b" not in out
