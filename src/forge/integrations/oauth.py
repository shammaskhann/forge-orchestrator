"""OAuth 2.0 sign-in for connectors: authorization code with PKCE, answered on this PC only.

No token, code or answer from the service is ever put into an error.
"""

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import os
import secrets
import socket
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2
from pydantic import ConfigDict, Field

from ..contract import Contract
from .contract import SECRET_REF, IntegrationFailure, SecretInfo
from .contract import IntegrationErrorCode as Code
from .endpoints import check_endpoint
from .secrets import WindowsSecretStore

HTTP_SECONDS = 30
LOCK_SECONDS = 90
MAX_ANSWER = 64 * 1024
# The only words of a service's answer that may be repeated to the user.
KNOWN_ERRORS = frozenset(
    {
        "access_denied", "invalid_client", "invalid_grant", "invalid_request", "invalid_scope",
        "unauthorized_client", "unsupported_grant_type", "unsupported_response_type", "server_error",
        "temporarily_unavailable", "bad_refresh_token", "bad_verification_code",
    }
)  # fmt: skip
_DEAD_GRANT = {"invalid_grant", "bad_refresh_token", "bad_verification_code"}
_PAGE = b"<!doctype html><meta charset=utf-8><title>FORGE</title><p>You can close this window and go back to FORGE."


class OAuthConfig(Contract):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)  # a secret may be pasted by mistake

    authorize_url: str
    token_url: str
    revoke_url: str | None = None
    client_id: str
    client_secret_ref: str | None = Field(None, pattern=SECRET_REF)
    scopes: list[str] = []
    allow_local: bool = False


class _DeadGrant(IntegrationFailure):
    """The service itself says the code or refresh token is no good."""


@dataclass
class Pending:
    """A sign-in that was started. It can be finished once; close it if it is given up."""

    url: str = field(repr=False)  # open this in the browser
    state: str = field(repr=False)
    verifier: str = field(repr=False)
    redirect_uri: str
    listener: socket.socket = field(repr=False)

    def close(self) -> None:
        self.listener.close()


class OAuthFlow:
    """One connector's credential, stored under `ref`."""

    def __init__(self, config: OAuthConfig, store: WindowsSecretStore, ref: str):
        self.config, self.store, self.ref = config, store, ref
        self.store.path(ref)  # refuses a bad reference now

    def _check(self, url: str) -> str:
        return check_endpoint(url, allow_local=self.config.allow_local)

    # ---- sign-in

    def begin(self) -> Pending:
        """Open the loopback listener and build the address for the browser."""
        for url in (self.config.authorize_url, self.config.token_url):
            self._check(url)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # no other program may share the port
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        redirect = f"http://127.0.0.1:{listener.getsockname()[1]}/callback"
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        query = {
            "response_type": "code", "client_id": self.config.client_id, "redirect_uri": redirect,
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        }  # fmt: skip
        if self.config.scopes:
            query["scope"] = " ".join(self.config.scopes)
        joint = "&" if urlsplit(self.config.authorize_url).query else "?"
        url = f"{self.config.authorize_url}{joint}{urlencode(query)}"
        return Pending(url, state, verifier, redirect, listener)

    async def finish(self, pending: Pending, *, timeout: float = 300) -> SecretInfo:
        """Wait for the browser to come back, trade the code for tokens and store them."""
        try:
            answer = await _one_callback(pending, timeout)
        finally:
            pending.close()
        state = answer.get("state", [""])[0]
        if not hmac.compare_digest(state.encode(), pending.state.encode()):
            raise IntegrationFailure(
                Code.DENIED, "the sign-in answer did not belong to this sign-in", remediation="Sign in again."
            )
        if "error" in answer:
            error = answer["error"][0]
            why = (
                "you did not allow access" if error == "access_denied" else "the service refused the sign-in"
            )
            raise IntegrationFailure(Code.DENIED, why, remediation="Sign in again and allow access.")
        code = answer.get("code", [""])[0]
        if not code:
            raise IntegrationFailure(Code.MALFORMED, "the sign-in answer held no code")
        async with self._lock():
            tokens = await self._grant(
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": pending.redirect_uri,
                    "code_verifier": pending.verifier,
                },  # fmt: skip
                Code.AUTH_EXPIRED,
            )
            self._save(tokens, None, self.config.scopes)
        return self.store.info(self.ref)

    # ---- later

    async def refresh(self) -> SecretInfo:
        """Get a new access token. Callers that arrive together spend the refresh token only once."""
        before = self.store.read_oauth(self.ref)
        async with self._lock():
            old = self.store.read_oauth(self.ref)
            if old != before:  # someone else did it while we waited
                return self.store.info(self.ref)
            spent = old.get("refresh_token")
            if not spent:
                raise IntegrationFailure(
                    Code.AUTH_EXPIRED, f"{self.ref}: it cannot be renewed", remediation="Sign in again."
                )
            scopes = self.store.info(self.ref).scopes
            try:
                tokens = await self._grant(
                    {"grant_type": "refresh_token", "refresh_token": spent}, Code.AUTH_REVOKED
                )
            except _DeadGrant:
                with self.store.db.tx():
                    if self._holds(spent):
                        self.store.revoke(self.ref)
                raise
            with self.store.db.tx():
                kept = self._holds(spent)
                if kept:
                    self._save(tokens, spent, scopes)
            if not kept:  # revoked or replaced meanwhile, so the new tokens must not come back
                with contextlib.suppress(IntegrationFailure):
                    await self._revoke_remote(tokens)
        return self.store.info(self.ref)

    async def revoke(self) -> None:
        """Erase the tokens here and tell the service. Erased here even when the service cannot be told."""
        async with self._lock():
            try:
                tokens = self.store.read_oauth(self.ref)
            except IntegrationFailure:
                tokens = None
            try:
                if tokens and self.config.revoke_url:
                    await self._revoke_remote(tokens)
            finally:
                self.store.revoke(self.ref)

    async def _revoke_remote(self, tokens: dict[str, Any]) -> None:
        if not self.config.revoke_url:
            return
        token = tokens.get("refresh_token") or tokens["access_token"]
        status, _ = await self._post(self.config.revoke_url, {"token": token})
        if not 200 <= status < 300:
            raise IntegrationFailure(
                Code.PROVIDER,
                f"the service did not confirm the revocation (HTTP {status})",
                remediation="Remove FORGE's access in the service's own settings too.",
            )

    # ---- the service

    async def _post(self, url: str, form: dict[str, str]) -> tuple[int, bytes]:
        self._check(url)
        form = form | {"client_id": self.config.client_id}
        if self.config.client_secret_ref:
            form["client_secret"] = self.store.reveal(self.config.client_secret_ref)
        response, failure = None, None
        try:
            async with httpx2.AsyncClient(
                timeout=HTTP_SECONDS, follow_redirects=False, trust_env=False
            ) as client:
                response = await client.post(url, data=form, headers={"Accept": "application/json"})
        except httpx2.TimeoutException:
            failure = IntegrationFailure(Code.TIMEOUT, "the service did not answer in time")
        except httpx2.HTTPError:
            failure = IntegrationFailure(Code.NETWORK, "the service could not be reached")
        if failure:  # raised out here so the request, which holds the tokens, is not attached
            raise failure
        if 300 <= response.status_code < 400:
            raise IntegrationFailure(Code.DENIED, "the service sent a redirect, which is not followed")
        return response.status_code, response.content

    async def _grant(self, form: dict[str, str], dead: Code) -> dict[str, Any]:
        status, body = await self._post(self.config.token_url, form)
        data = None
        if len(body) <= MAX_ANSWER:
            with contextlib.suppress(ValueError, RecursionError):
                data = json.loads(body)
        data = data if isinstance(data, dict) else {}
        error = data.get("error")
        error = error if isinstance(error, str) and error in KNOWN_ERRORS else None
        if error in _DEAD_GRANT:
            why = "access was withdrawn" if dead == Code.AUTH_REVOKED else "the sign-in code was too old"
            raise _DeadGrant(dead, f"{self.ref}: {why}", remediation="Sign in again.")
        if status == 429:
            raise IntegrationFailure(Code.RATE_LIMIT, "the service asks to wait before trying again")
        if error == "invalid_client":
            raise IntegrationFailure(
                Code.AUTH_REQUIRED,
                "the service does not accept this app's client id or secret",
                remediation="Check the client id and client secret.",
            )
        if status >= 400 or "error" in data:
            what = f"HTTP {status}" + (f", {error}" if error else "")
            raise IntegrationFailure(Code.PROVIDER, f"the service refused to give a token ({what})")
        if not isinstance(data.get("access_token"), str) or not data["access_token"]:
            raise IntegrationFailure(Code.MALFORMED, "the service's answer held no access token")
        return data

    # ---- storing

    def _holds(self, refresh_token: str) -> bool:
        try:
            return self.store.read_oauth(self.ref).get("refresh_token") == refresh_token
        except IntegrationFailure:
            return False

    def _save(self, data: dict[str, Any], old_refresh: str | None, old_scopes: list[str]) -> None:
        access = data["access_token"]
        refresh = data.get("refresh_token")
        refresh = refresh if isinstance(refresh, str) and refresh else old_refresh
        expires = None
        with contextlib.suppress(TypeError, ValueError, OverflowError):
            seconds = float(data.get("expires_in"))
            if seconds >= 0:
                expires = datetime.now(UTC) + timedelta(seconds=min(seconds, 10 * 365 * 86400))
        scope = data.get("scope")
        scopes = scope.replace(",", " ").split() if isinstance(scope, str) else list(old_scopes)
        # Scopes go into the database: a service must not be able to put a token there.
        scopes = [s for s in scopes if access not in s and not (refresh and refresh in s)]
        value = {
            "access_token": access, "refresh_token": refresh,
            "expires_at": expires.isoformat() if expires else None,
        }  # fmt: skip
        self.store.put(self.ref, json.dumps(value), kind="oauth", scopes=scopes, expires_at=expires)

    @contextlib.asynccontextmanager
    async def _lock(self):
        """One at a time for this reference, across tasks, stores and processes."""
        import msvcrt

        handle = os.open(self.store.path(self.ref).with_suffix(".lock"), os.O_RDWR | os.O_CREAT)
        try:
            deadline = asyncio.get_running_loop().time() + LOCK_SECONDS
            while True:
                try:
                    msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if asyncio.get_running_loop().time() > deadline:
                        raise IntegrationFailure(
                            Code.TIMEOUT, f"{self.ref}: another sign-in or refresh is still running"
                        ) from None
                    await asyncio.sleep(0.05)
            try:
                yield
            finally:
                msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(handle)


async def _one_callback(pending: Pending, timeout: float) -> dict[str, list[str]]:
    """The query of the first GET /callback. Anything else gets a 404 and is ignored."""
    if pending.listener.fileno() < 0:
        raise IntegrationFailure(Code.INVALID_INPUT, "this sign-in was already finished")
    answer: asyncio.Future = asyncio.get_running_loop().create_future()
    host = urlsplit(pending.redirect_uri).netloc
    open_writers = set()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        open_writers.add(writer)
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            first, *lines = head.decode("latin-1").split("\r\n")
            method, target, _ = first.split(" ")
            headers = {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in lines)}
            parts = urlsplit(target)
            # The Host check stops a web page that points its own name at this PC.
            ours = method == "GET" and parts.path == "/callback" and headers.get("host") == host
            accept = ours and not answer.done()
            if accept:
                answer.set_result(parse_qs(parts.query))
            status, body = ("200 OK", _PAGE) if accept else ("404 Not Found", b"")
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: text/html; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n"
                "Connection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass  # not the answer we wait for
        finally:
            writer.close()

    server = await asyncio.start_server(handle, sock=pending.listener)
    try:
        return await asyncio.wait_for(asyncio.shield(answer), timeout)
    except TimeoutError:
        raise IntegrationFailure(
            Code.TIMEOUT, "nobody finished the sign-in in time", remediation="Sign in again."
        ) from None
    finally:
        server.close()
        await asyncio.sleep(0.05)  # lets the page reach the browser
        for writer in open_writers:
            writer.close()
