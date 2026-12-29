import asyncio
import base64
import hashlib
import json
import logging
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

from forge.db import DB
from forge.integrations.contract import IntegrationErrorCode as Code
from forge.integrations.contract import IntegrationFailure, SecretStatus
from forge.integrations.oauth import OAuthConfig, OAuthFlow
from forge.integrations.secrets import WindowsSecretStore

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows only")

REF, CLIENT = "secretref://demo/oauth", "secretref://demo/client"


class Server(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.requests: list[tuple[str, dict]] = []
        self.issued = 0
        self.expires_in = 3600
        self.answer = None  # (status, body, headers) to send instead of tokens
        self.during = None  # runs while a token request is open
        self.delay = threading.Event()
        self.delay.set()
        self.url = f"http://127.0.0.1:{self.server_address[1]}"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        server = self.server
        form = {
            k: v[0]
            for k, v in parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).items()
        }
        server.requests.append((self.path, form))
        server.delay.wait(5)
        status, body, headers = 200, {}, {}
        if server.answer:
            status, body, headers = server.answer
        elif self.path == "/token":
            server.issued += 1
            body = {
                "access_token": f"FAKE-access-{server.issued}",
                "refresh_token": f"FAKE-refresh-{server.issued}",
                "expires_in": server.expires_in,
                "scope": f"read FAKE-access-{server.issued}",
            }
        data = json.dumps(body).encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def server():
    server = Server()
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def db(tmp_path):
    db = DB(tmp_path / "forge.db")
    yield db
    db.close()


@pytest.fixture
def store(db, tmp_path):
    store = WindowsSecretStore(db, tmp_path / "secrets")
    store.put(CLIENT, "FAKE-client-secret")
    return store


def config(server, **changes) -> OAuthConfig:
    values = dict(
        authorize_url=f"{server.url}/authorize", token_url=f"{server.url}/token",
        revoke_url=f"{server.url}/revoke", client_id="forge-test", client_secret_ref=CLIENT,
        scopes=["read", "write"], allow_local=True,
    )  # fmt: skip
    return OAuthConfig(**values | changes)


async def sign_in(flow, *, timeout=5, **query):
    """Plays the browser: comes back to the listener with a code and the right state unless told otherwise."""
    pending = flow.begin()
    sent = {k: v[0] for k, v in parse_qs(urlsplit(pending.url).query).items()}
    query = {"code": "FAKE-code", "state": sent["state"]} | query
    waiting = asyncio.create_task(flow.finish(pending, timeout=timeout))
    async with httpx2.AsyncClient(trust_env=False) as browser:
        stray = await browser.get(pending.redirect_uri.replace("/callback", "/favicon.ico"))
        foreign = await browser.get(pending.redirect_uri, headers={"Host": "evil.example"})
        assert (stray.status_code, foreign.status_code) == (404, 404)
        page = await browser.get(pending.redirect_uri, params=query)
    assert page.status_code == 200 and "FAKE" not in page.text
    return await waiting, sent, pending


def failure(coroutine) -> IntegrationFailure:
    with pytest.raises(IntegrationFailure) as caught:
        asyncio.run(coroutine)
    shown = "".join(traceback.format_exception(caught.value)) + repr(caught.value.error)
    assert "FAKE-access" not in shown and "FAKE-refresh" not in shown and "FAKE-client" not in shown
    return caught.value


def test_sign_in(server, store, db, caplog):
    caplog.set_level(logging.DEBUG)
    flow = OAuthFlow(config(server), store, REF)
    info, sent, pending = asyncio.run(sign_in(flow))
    assert (info.status, info.kind, info.scopes) == (SecretStatus.CONNECTED, "oauth", ["read"])
    assert info.expires_at and store.reveal(REF) == "FAKE-access-1"
    form = server.requests[0][1]
    assert form["code_verifier"] == pending.verifier and form["client_secret"] == "FAKE-client-secret"
    assert form["redirect_uri"] == pending.redirect_uri and pending.redirect_uri.startswith(
        "http://127.0.0.1:"
    )
    challenge = base64.urlsafe_b64encode(hashlib.sha256(pending.verifier.encode()).digest()).decode()
    assert sent["code_challenge"] == challenge.rstrip("=") and sent["code_challenge_method"] == "S256"
    assert sent["scope"] == "read write"
    assert pending.state not in repr(pending) and pending.verifier not in repr(pending)
    everything = "\n".join(db.conn.iterdump()) + caplog.text + repr(flow.config)
    assert "FAKE-access" not in everything and "FAKE-refresh" not in everything
    assert "FAKE-client" not in everything
    assert "FAKE-refresh-1" not in store.redact("got FAKE-refresh-1 and FAKE-access-1")
    assert failure(flow.finish(pending)).error.code == Code.INVALID_INPUT


@pytest.mark.parametrize(
    "query", [{"state": "wrong"}, {"state": "é"}, {"error": "access_denied", "code": ""}]
)
def test_wrong_state_and_denied_consent(server, store, query):
    assert failure(sign_in(OAuthFlow(config(server), store, REF), **query)).error.code == Code.DENIED
    assert not server.requests and store.info(REF).status == SecretStatus.MISSING


def test_timeout(server, store):
    flow = OAuthFlow(config(server), store, REF)
    pending = flow.begin()
    assert failure(flow.finish(pending, timeout=0.1)).error.code == Code.TIMEOUT
    assert pending.listener.fileno() == -1


def test_refresh_once_when_raced(server, store, tmp_path):
    server.expires_in = 0
    flow = OAuthFlow(config(server), store, REF)
    info = asyncio.run(sign_in(flow))[0]
    assert info.status == SecretStatus.REFRESH_NEEDED
    server.expires_in = 3600
    second_db = DB(tmp_path / "forge.db")
    other = OAuthFlow(config(server), WindowsSecretStore(second_db, tmp_path / "secrets"), REF)

    async def race():
        server.delay.clear()
        tasks = [asyncio.create_task(f.refresh()) for f in (flow, flow, other)]
        await asyncio.sleep(0.3)
        server.delay.set()
        return await asyncio.gather(*tasks)

    assert {i.status for i in asyncio.run(race())} == {SecretStatus.CONNECTED}
    assert server.issued == 2 and store.reveal(REF) == "FAKE-access-2"
    assert server.requests[-1][1]["refresh_token"] == "FAKE-refresh-1"
    second_db.close()


def test_refresh_keeps_the_old_refresh_token(server, store):
    flow = OAuthFlow(config(server), store, REF)
    asyncio.run(sign_in(flow))
    server.answer = (200, {"access_token": "FAKE-access-new"}, {})
    info = asyncio.run(flow.refresh())
    assert store.read_oauth(REF)["refresh_token"] == "FAKE-refresh-1"
    assert info.expires_at is None and info.scopes == ["read"]


def test_revoked_grant(server, store):
    flow = OAuthFlow(config(server), store, REF)
    asyncio.run(sign_in(flow))
    server.answer = (400, {"error": "invalid_grant", "error_description": "FAKE-refresh-1"}, {})
    error = failure(flow.refresh()).error
    assert error.code == Code.AUTH_REVOKED and error.remediation
    assert store.info(REF).status == SecretStatus.REVOKED


@pytest.mark.parametrize(
    "answer, code",
    [
        ((307, {}, {"Location": "http://127.0.0.1:1/token"}), Code.DENIED),
        ((500, {"error": "FAKE-access-1"}, {}), Code.PROVIDER),
        ((429, {}, {}), Code.RATE_LIMIT),
        ((200, {"nothing": "FAKE-access-1"}, {}), Code.MALFORMED),
        ((401, {"error": "invalid_client"}, {}), Code.AUTH_REQUIRED),
    ],
)
def test_bad_answers_keep_the_credential(server, store, answer, code):
    flow = OAuthFlow(config(server), store, REF)
    asyncio.run(sign_in(flow))
    server.answer = answer
    server.requests.clear()
    assert failure(flow.refresh()).error.code == code
    assert len(server.requests) == 1 and store.reveal(REF) == "FAKE-access-1"


def test_revoked_while_refreshing_stays_revoked(server, store):
    flow = OAuthFlow(config(server), store, REF)
    asyncio.run(sign_in(flow))

    async def run():
        server.delay.clear()
        task = asyncio.create_task(flow.refresh())
        await asyncio.sleep(0.3)
        store.revoke(REF)
        server.delay.set()
        return await task

    assert asyncio.run(run()).status == SecretStatus.REVOKED
    assert server.requests[-1] == ("/revoke", server.requests[-1][1])
    assert server.requests[-1][1]["token"] == "FAKE-refresh-2"


def test_revoke(server, store):
    flow = OAuthFlow(config(server), store, REF)
    asyncio.run(sign_in(flow))
    asyncio.run(flow.revoke())
    assert server.requests[-1][1]["token"] == "FAKE-refresh-1"
    assert store.info(REF).status == SecretStatus.REVOKED


def test_revoke_erases_even_when_the_service_fails(server, store):
    flow = OAuthFlow(config(server), store, REF)
    asyncio.run(sign_in(flow))
    server.answer = (503, {}, {})
    assert failure(flow.revoke()).error.code == Code.PROVIDER
    assert store.info(REF).status == SecretStatus.REVOKED


def test_addresses_are_checked(server, store):
    with pytest.raises(IntegrationFailure):
        OAuthFlow(config(server, allow_local=False), store, REF).begin()
    with pytest.raises(IntegrationFailure):
        OAuthFlow(config(server, token_url="http://example.com/token"), store, REF).begin()
    with pytest.raises(ValueError) as caught:
        config(server, client_secret_ref="FAKE-pasted-secret")
    assert "FAKE" not in str(caught.value)


def test_a_lost_client_secret_does_not_erase_the_tokens(server, store):
    flow = OAuthFlow(config(server), store, REF)
    asyncio.run(sign_in(flow))
    store.revoke(CLIENT)
    assert failure(flow.refresh()).error.code == Code.AUTH_REVOKED
    assert store.info(REF).status == SecretStatus.CONNECTED
