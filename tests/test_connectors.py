import asyncio
import contextlib
import hashlib
import hmac
import sys
import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx2
import pytest
from fake_github import ROUTES, serve

from forge.db import DB
from forge.integrations import http
from forge.integrations.connectors import KNOWN, create
from forge.integrations.connectors.base import decode_cursor, encode_cursor
from forge.integrations.contract import (
    CallContext,
    HealthState,
    IntegrationDefinition,
    IntegrationFailure,
    RiskClass,
    SecretStatus,
)
from forge.integrations.contract import IntegrationErrorCode as Code
from forge.integrations.secrets import WindowsSecretStore

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows only")

REF, HOOK = "secretref://github/token", "secretref://github/webhook"
TOKEN = "ghp_" + "FAKEfake0123456789" * 2
AT = {"owner": "o", "repo": "r"}


@pytest.fixture
def server():
    server = serve()
    server.tokens[TOKEN] = "ok"
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def store(tmp_path):
    return WindowsSecretStore(DB(tmp_path / "forge.db"), tmp_path / "secrets")


def definition(url, **more):
    fields = {"id": "github", "kind": "connector", "adapter": "github", "auth_ref": REF, "endpoint": url}
    return IntegrationDefinition(**fields | {"settings": {"local": True}} | more)


@pytest.fixture
def github(server, store):
    return create(definition(server.url), store)


def call(connector, operation, arguments=None, **context):
    context = CallContext(correlation_id="c1", **context)
    return asyncio.run(connector.invoke(operation, AT if arguments is None else arguments, context))


def failure(connector, operation, arguments=None, **context):
    with pytest.raises(IntegrationFailure) as caught:
        call(connector, operation, arguments, **context)
    assert TOKEN not in str(caught.value.error.model_dump()) + str(caught.value)
    assert caught.value.__context__ is None or TOKEN not in str(caught.value.__context__)
    return caught.value.error


ARGUMENTS = {
    "repo_get": AT,
    "issue_list": AT | {"labels": ["bug", "ui"]},
    "issue_get": AT | {"number": 1},
    "issue_comments": AT | {"number": 1},
    "pr_list": AT | {"base": "main"},
    "pr_get": AT | {"number": 2},
    "pr_files": AT | {"number": 2},
    "checks_list": AT | {"ref": "feature/x"},
    "search_issues": {"query": "bug is:issue"},
    "issue_create": AT | {"title": "t", "labels": ["bug"]},
    "comment_create": AT | {"number": 1, "body": "hi"},
    "pr_create": AT | {"title": "t", "head": "o:topic", "base": "main"},
    "pr_merge": AT | {"number": 2, "sha": "a" * 40},
}


def test_every_operation_answers_in_its_own_shape(server, store, github):
    store.put(REF, TOKEN)
    operations = asyncio.run(github.operations())
    assert {o.name for o in operations} == set(ARGUMENTS)
    for op in operations:
        result = call(github, op.name, ARGUMENTS[op.name])
        assert result.ok and set(result.data) <= set(op.output_schema["properties"]), op.name
    sent = server.requests[0]["headers"]
    assert sent["x-github-api-version"] == "2026-03-10" and sent["authorization"] == f"Bearer {TOKEN}"
    assert server.requests[-1]["json"] == {"sha": "a" * 40, "merge_method": "merge"}
    assert [i["number"] for i in call(github, "issue_list").data["items"]] == [1]
    assert len(call(github, "issue_get", ARGUMENTS["issue_get"]).data["body"]) < 4100


def test_risk_and_repeating(github):
    operations = {o.name: o for o in asyncio.run(github.operations())}
    writes = {n for n, o in operations.items() if o.risk != RiskClass.READ_ONLY}
    assert writes == {"issue_create", "comment_create", "pr_create", "pr_merge"}
    assert operations["pr_merge"].risk == RiskClass.DESTRUCTIVE
    assert all(o.idempotent == (n not in writes) for n, o in operations.items())
    assert operations["issue_get"].target == "{owner}/{repo}#{number}"
    assert not any("delete" in n for n in operations)
    assert KNOWN["github"] is type(github)


def test_no_credential_reads_but_does_not_write(server, store, github):
    assert call(github, "repo_get").ok
    assert "authorization" not in server.requests[-1]["headers"]
    before = len(server.requests)
    assert failure(github, "issue_create", ARGUMENTS["issue_create"]).code == Code.AUTH_REQUIRED
    assert len(server.requests) == before
    assert asyncio.run(github.connect()).detail == "no credential: public reads only"


def test_credential_life(server, store, github):
    store.put(REF, TOKEN)
    assert asyncio.run(github.health()).state == HealthState.HEALTHY
    server.tokens[TOKEN] = "expired"
    assert failure(github, "repo_get").code == Code.AUTH_EXPIRED
    server.tokens[TOKEN] = "revoked"  # withdrawn at the service between two calls
    assert failure(github, "repo_get").code == Code.AUTH_REVOKED
    health = asyncio.run(github.health())
    assert health.state == HealthState.AUTH_REQUIRED and TOKEN not in health.model_dump_json()
    assert asyncio.run(github.refresh_auth()).status == SecretStatus.CONNECTED
    store.put(REF, TOKEN, expires_at=datetime.now(UTC) - timedelta(minutes=1))
    before = len(server.requests)
    assert failure(github, "repo_get").code == Code.AUTH_EXPIRED
    store.revoke(REF)
    assert failure(github, "repo_get").code == Code.AUTH_REVOKED
    assert len(server.requests) == before  # a dead credential is never sent, nor replaced by none


def test_token_is_not_in_results(server, store, github):
    store.put(REF, TOKEN)
    server.answer = (200, ROUTES["GET", "/repos/o/r"] | {"description": f"leak {TOKEN}"}, {})
    assert TOKEN not in call(github, "repo_get").model_dump_json()


def test_pages(server, github):
    link = f'<{server.url}/repositories/9/issues?after=Y3Vy%3D&per_page=2>; rel="next"'
    server.headers = {"Link": link}
    first = call(github, "issue_list", AT | {"per_page": 2})
    assert first.next_cursor and "next_cursor" not in first.data
    server.headers = {}
    assert call(github, "issue_list", AT | {"per_page": 2, "cursor": first.next_cursor}).next_cursor is None
    assert server.requests[-1]["path"] == "/repos/o/r/issues"
    assert server.requests[-1]["query"] == {"state": "open", "per_page": "2", "after": "Y3Vy="}


def test_a_next_link_cannot_lead_elsewhere(server, github):
    server.headers = {"Link": '<https://evil.example/x?page=2>; rel="next"'}
    assert call(github, "issue_list").next_cursor is None
    for cursor in ["https://evil.example/", encode_cursor({"url": "https://evil.example"}), "bm9wZQ"]:
        assert failure(github, "issue_list", AT | {"cursor": cursor}).code == Code.INVALID_INPUT
    assert decode_cursor(encode_cursor({"page": "3"})) == {"page": "3"}


@pytest.mark.parametrize(
    "bad",
    [
        {"owner": "..", "repo": "r"},
        {"owner": "o/x", "repo": "r"},
        {"owner": "o", "repo": ".."},
        {"owner": "o", "repo": "r/../../user"},
        {"owner": "o", "repo": "r?x=1"},
        {"owner": "o", "repo": "r%2f"},
        {"owner": "o", "repo": "r\n"},
        AT | {"ref": "../../user"},
        AT | {"ref": "a/./b"},
        AT | {"ref": "a#b"},
        AT | {"ref": "/a"},
        AT | {"extra": 1},
    ],
)
def test_names_cannot_change_the_path(server, github, bad):
    operation = "checks_list" if "ref" in bad else "repo_get"
    assert failure(github, operation, bad).code == Code.INVALID_INPUT
    assert not server.requests


def test_rate_limits(server, github):
    server.headers = {
        "x-ratelimit-limit": "60",
        "x-ratelimit-remaining": "59",
        "x-ratelimit-reset": "2000000000",
    }
    assert call(github, "repo_get").rate_limit.remaining == 59
    server.answer = (429, {"message": "slow down"}, {"Retry-After": "7"})
    error = failure(github, "repo_get")
    assert (error.code, error.retry_after_seconds, error.retryable) == (Code.RATE_LIMIT, 7, True)
    later = format_datetime(datetime.now(UTC) + timedelta(seconds=100), usegmt=True)
    server.answer = (403, {"message": "x"}, {"Retry-After": later})
    assert 90 < failure(github, "repo_get").retry_after_seconds <= 100
    reset = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(time.time()) + 50)}
    server.answer = (403, {"message": "API rate limit exceeded"}, reset)
    assert 40 < failure(github, "repo_get").retry_after_seconds <= 50
    server.answer = (403, {"message": "You have exceeded a secondary rate limit"}, {})
    assert failure(github, "repo_get").retry_after_seconds == 60
    server.answer = (403, {"message": "Resource not accessible"}, {})
    assert failure(github, "repo_get").code == Code.DENIED


@pytest.mark.parametrize(
    "status, code, retryable",
    [
        (404, Code.NOT_FOUND, False),
        (409, Code.CONFLICT, False),
        (422, Code.INVALID_INPUT, False),
        (500, Code.PROVIDER, True),
        (503, Code.NETWORK, True),
    ],
)
def test_service_errors(server, store, github, status, code, retryable):
    store.put(REF, TOKEN)
    server.answer = (status, {"message": f"no {TOKEN} " + "z" * 1000}, {})
    error = failure(github, "repo_get")
    assert (error.code, error.retryable) == (code, retryable) and len(error.message) < 320


def test_refused_merge(server, store, github):
    store.put(REF, TOKEN)
    server.answer = (405, {"message": "Pull Request is not mergeable"}, {})
    error = failure(github, "pr_merge", ARGUMENTS["pr_merge"])
    assert error.code == Code.CONFLICT and error.remediation


@pytest.mark.parametrize("body", [b"<html>", b"{}", b"[1]", b"[" * 100000])
def test_malformed_answers(server, github, body):
    server.answer = (200, body, {})
    assert failure(github, "repo_get").code == Code.MALFORMED


def test_oversize_answer(server, github):
    server.answer = (200, b'"' + b"a" * (2 << 20) + b'"', {})
    assert failure(github, "repo_get", max_result_bytes=1024).code == Code.TOO_LARGE


def test_redirects(server, store, github):
    store.put(REF, TOKEN)
    other = serve()
    try:
        server.answer = (301, b"", {"Location": f"{other.url}/repos/o/r"})
        assert failure(github, "repo_get").code == Code.DENIED
        assert not other.requests
    finally:
        other.shutdown()
        other.server_close()
    server.answer = (301, b"", {"Location": "/repos/o/r"})
    before = len(server.requests)
    assert failure(github, "repo_get").code == Code.PROVIDER  # round and round
    first, *followed = server.requests[before:]
    assert "authorization" in first["headers"] and followed
    assert not any("authorization" in r["headers"] for r in followed)
    assert failure(github, "issue_create", ARGUMENTS["issue_create"]).code == Code.DENIED


def test_where_it_may_connect(store, monkeypatch):
    with pytest.raises(IntegrationFailure):
        create(definition("http://127.0.0.1:1", settings={}), store)
    with pytest.raises(IntegrationFailure):
        create(definition("http://api.github.com"), store)
    monkeypatch.setattr(http, "_addresses", lambda host, port: ["10.0.0.5"])
    github = create(definition("https://name.example"), store)
    assert failure(github, "repo_get").code == Code.DENIED


def test_the_checked_address_is_the_one_used(monkeypatch):
    seen = []

    async def send(client, request, **more):
        seen.append(request)
        return httpx2.Response(200, stream=httpx2.ByteStream(b"{}"))

    lookups = []
    monkeypatch.setattr(http, "_addresses", lambda host, port: lookups.append(host) or ["93.184.215.14"])
    monkeypatch.setattr(httpx2.AsyncClient, "send", send)
    answer = asyncio.run(http.request("GET", "https://name.example:8443/a", params={"q": "1"}))
    assert answer.json() == {} and lookups == ["name.example"]
    assert str(seen[0].url) == "https://93.184.215.14:8443/a?q=1"
    assert seen[0].headers["host"] == "name.example:8443"
    assert seen[0].extensions["sni_hostname"] == "name.example"
    assert answer.url == "https://name.example:8443/a?q=1"


def test_timeout_and_no_server(store):
    async def silent():
        server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        try:
            await http.request("GET", url, allow_local=True, timeout=0.3)
        finally:
            server.close()

    with pytest.raises(IntegrationFailure) as caught:
        asyncio.run(silent())
    assert caught.value.error.code == Code.TIMEOUT
    assert (
        asyncio.run(create(definition("http://127.0.0.1:1"), store).health()).state
        == HealthState.DISCONNECTED
    )


def test_event_stream(server):
    async def read(**more):
        async with contextlib.aclosing(http.sse_lines("GET", server.url, allow_local=True, **more)) as lines:
            return [line async for line in lines]

    server.answer = (200, "data: é\r\n\r\ndata: 2\n\nend".encode(), {})
    assert asyncio.run(read()) == ["data: é", "", "data: 2", "", "end"]
    for answer, more, code in [
        ((200, b"x" * 100, {}), {"max_bytes": 10}, Code.TOO_LARGE),
        ((200, b"\xff\n", {}), {}, Code.MALFORMED),
        (
            (429, {"error": {"message": f"bad {TOKEN}"}}, {}),
            {"headers": {"x-api-key": TOKEN}},
            Code.RATE_LIMIT,
        ),
    ]:
        server.answer = answer
        with pytest.raises(IntegrationFailure) as caught:
            asyncio.run(read(**more))
        assert caught.value.error.code == code and TOKEN not in caught.value.error.message


def test_webhook(store, github):
    store.put(HOOK, "It's a Secret to Everybody")
    body = b"Hello, World!"
    # The example of GitHub's own page about validating deliveries.
    signature = "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"
    assert github.verify_webhook(HOOK, {"X-Hub-Signature-256": signature}, body)
    assert not github.verify_webhook(HOOK, {"X-Hub-Signature-256": signature}, body + b" ")
    assert not github.verify_webhook(HOOK, {"X-Hub-Signature-256": "sha256=é"}, body)
    assert not github.verify_webhook(HOOK, {}, body)
    other = "sha256=" + hmac.new(b"wrong", body, hashlib.sha256).hexdigest()
    assert not github.verify_webhook(HOOK, {"x-hub-signature-256": other}, body)


def test_closed_and_unknown(store, github):
    assert failure(github, "nothing").code == Code.UNKNOWN_OPERATION
    asyncio.run(github.close())
    assert failure(github, "repo_get").code == Code.DISCONNECTED
    with pytest.raises(IntegrationFailure):
        create(definition("http://127.0.0.1:1", adapter="nothing"), store)
