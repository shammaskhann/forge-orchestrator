"""The one way connectors and model providers speak HTTP.

Every request is checked, bounded in time and size, and fails only with IntegrationFailure. Nothing of the
request is put into an error, and what the service says is redacted and cut first.
"""

import asyncio
import contextlib
import email.utils
import ipaddress
import json as jsonlib
import re
import time
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx2

from ..context import REDACTED
from ..context import redact as redact_patterns
from .contract import IntegrationErrorCode as Code
from .contract import IntegrationFailure
from .endpoints import LOCAL, _addresses, check_endpoint

MAX_BYTES = 1 << 20
MAX_MESSAGE = 300
MAX_REDIRECTS = 3
# Headers that may follow a redirect. Everything else is taken to be able to carry a credential.
_SAFE = {
    "accept", "accept-language", "anthropic-beta", "anthropic-version", "content-type", "idempotency-key",
    "user-agent", "x-github-api-version",
}  # fmt: skip
_CREDENTIAL = re.compile(r"authorization|cookie|key$|key-|token|secret")

Redact = Callable[[str], str]


@dataclass
class Response:
    status: int
    headers: httpx2.Headers
    body: bytes
    url: str  # where the answer came from, without any pinned address

    def json(self) -> Any:
        try:
            return jsonlib.loads(self.body)
        except (ValueError, RecursionError):
            pass
        raise IntegrationFailure(Code.MALFORMED, "the service's answer is not valid JSON", status=self.status)


def _is_credential(name: str) -> bool:
    name = name.lower()
    return name != "idempotency-key" and bool(_CREDENTIAL.search(name))


def _mask(text: str, secrets: list[str], redact: Redact) -> str:
    for secret in secrets:
        if len(secret) >= 6:
            text = text.replace(secret, REDACTED)
    return redact(text)


def _sent_values(headers: Mapping[str, str]) -> list[str]:
    """The credentials in the request, so that a service that echoes one cannot get it into an error."""
    values = [v for k, v in headers.items() if _is_credential(k)]
    return values + [v.split(" ", 1)[1] for v in values if " " in v]


def retry_after_seconds(headers: Mapping[str, str]) -> float | None:
    """From Retry-After, which holds seconds or a date."""
    value = (headers.get("retry-after") or "").strip()
    if not value:
        return None
    if re.fullmatch(r"\d{1,9}(\.\d{1,6})?", value):
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
        return max(when.timestamp() - time.time(), 0.0)
    except (ValueError, TypeError, OverflowError):
        return None


def _service_message(body: bytes) -> str:
    """What the service says went wrong, if it says it in one of the usual places."""
    try:
        data = jsonlib.loads(body)
    except (ValueError, RecursionError):
        return body.decode("utf-8", "replace")  # cut only after the credentials are masked
    if not isinstance(data, dict):
        return ""
    error = data.get("error")
    found = [data.get("message"), error.get("message") if isinstance(error, dict) else error]
    for item in data.get("errors") if isinstance(data.get("errors"), list) else []:
        found.append(item.get("message") if isinstance(item, dict) else item)
    return "; ".join(x for x in found[:6] if isinstance(x, str) and x)


def failure_for(
    status: int,
    headers: Mapping[str, str],
    body: bytes,
    *,
    sent_credential: bool,
    secrets: list[str] = (),
    redact: Redact = redact_patterns,
) -> IntegrationFailure:
    """The failure that an HTTP status stands for. `headers` must ignore case, as httpx2.Headers does."""
    said = _service_message(body)
    text = _mask(said, list(secrets), redact)  # before cutting, so that no half of a value is left
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())[:MAX_MESSAGE]
    message = f"HTTP {status}" + (f": {text}" if text else "")
    wait, remedy, transient = None, "", False
    limited = status == 429 or (
        status == 403
        and (
            "retry-after" in headers
            or headers.get("x-ratelimit-remaining") == "0"
            or "rate limit" in said.lower()
        )
    )
    if limited:
        code, wait = Code.RATE_LIMIT, retry_after_seconds(headers)
        reset = headers.get("x-ratelimit-reset", "")
        if wait is None and headers.get("x-ratelimit-remaining") == "0" and reset.isdigit():
            wait = max(int(reset) - time.time(), 0.0)
    elif status == 401:
        if not sent_credential:
            code, remedy = Code.AUTH_REQUIRED, "Add a credential."
        else:
            expired = "expired" in (said + headers.get("www-authenticate", "")).lower()
            code = Code.AUTH_EXPIRED if expired else Code.AUTH_REVOKED
            remedy = "Connect it again."
    elif status >= 500:
        code = Code.NETWORK if status in (502, 503, 504, 529) else Code.PROVIDER
        wait, transient = retry_after_seconds(headers), True
    else:
        code = {
            400: Code.INVALID_INPUT, 403: Code.DENIED, 404: Code.NOT_FOUND, 405: Code.CONFLICT,
            408: Code.TIMEOUT, 409: Code.CONFLICT, 410: Code.NOT_FOUND, 412: Code.CONFLICT,
            413: Code.INVALID_INPUT, 422: Code.INVALID_INPUT,
        }.get(status, Code.PROVIDER)  # fmt: skip
    failure = IntegrationFailure(code, message, retry_after_seconds=wait, remediation=remedy, status=status)
    failure.error.retryable = failure.error.retryable or transient
    return failure


def _translated(error: Exception) -> IntegrationFailure:
    """Never with the library's own words: they can quote a header."""
    if isinstance(error, IntegrationFailure):
        return error
    if isinstance(error, TimeoutError | httpx2.TimeoutException):
        return IntegrationFailure(Code.TIMEOUT, "the service did not answer in time")
    if isinstance(error, httpx2.ReadError | httpx2.WriteError | httpx2.RemoteProtocolError):
        return IntegrationFailure(Code.DISCONNECTED, "the connection to the service broke off")
    if isinstance(error, httpx2.NetworkError):
        return IntegrationFailure(Code.NETWORK, "the service could not be reached")
    return IntegrationFailure(Code.PROVIDER, f"the request could not be made ({type(error).__name__})")


def _origin(url: httpx2.URL) -> tuple[str, str, int]:
    return url.scheme, url.host, url.port or (443 if url.scheme == "https" else 80)


async def _targets(url: str, allow_local: bool) -> list[str]:
    """Check the address and return the ones to connect to; an empty string means the name as it is.

    The name is looked up once, checked, and the connection made to that address, so that a second lookup
    cannot answer with a private one.
    """
    found: list[str] = []

    def resolve(host: str, port: int) -> list[str]:
        found.extend(_addresses(host, port))
        return found

    await asyncio.to_thread(check_endpoint, url, allow_local=allow_local, resolve=resolve)
    host = (urlsplit(url).hostname or "").rstrip(".").lower()
    if host in LOCAL:
        return [""]
    with contextlib.suppress(ValueError):
        ipaddress.ip_address(host)
        return [""]
    return list(dict.fromkeys(found))


@contextlib.asynccontextmanager
async def _open(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None,
    params: Mapping[str, Any] | None,
    json: Any,
    allow_local: bool,
    deadline: float,
):
    """(response with its body still unread, address). Follows redirects only within one origin."""
    headers = {"Accept-Encoding": "identity", **(headers or {})}  # a packed answer could unpack to any size
    content = None
    if json is not None:
        content = jsonlib.dumps(json, allow_nan=False).encode()
        headers.setdefault("Content-Type", "application/json")
    failure = None
    try:
        current = httpx2.URL(url)
        if params:
            current = current.copy_merge_params(params)
    except Exception:
        failure = IntegrationFailure(Code.DENIED, "not a valid address")
    if failure:
        raise failure
    async with httpx2.AsyncClient(timeout=None, follow_redirects=False, trust_env=False) as client:
        for _ in range(MAX_REDIRECTS + 1):
            async with asyncio.timeout_at(deadline):
                targets = await _targets(str(current), allow_local)
                for number, address in enumerate(targets, 1):
                    sent, extensions, at = dict(headers), {}, current
                    if address:
                        at = current.copy_with(host=address)
                        sent["Host"] = current.netloc.decode("ascii")
                        extensions["sni_hostname"] = current.raw_host.decode("ascii")
                    request = client.build_request(
                        method, at, headers=sent, content=content, extensions=extensions
                    )
                    try:
                        response = await client.send(request, stream=True)
                        break
                    except httpx2.ConnectError:
                        if number == len(targets):  # nothing was sent, so the next address may be tried
                            raise
            if not 300 <= response.status_code < 400:
                break
            await response.aclose()
            location = response.headers.get("location", "")
            following = current.join(location) if location else None
            if (
                method.upper() not in ("GET", "HEAD")
                or not following
                or _origin(following) != _origin(current)
            ):
                raise IntegrationFailure(
                    Code.DENIED,
                    "the service sent a redirect, which is not followed",
                    status=response.status_code,
                )
            current = following
            headers = {k: v for k, v in headers.items() if k.lower() in _SAFE | {"accept-encoding"}}
        else:
            raise IntegrationFailure(Code.PROVIDER, "the service redirects without end")
        try:
            yield response, str(current)
        finally:
            await response.aclose()


async def _chunks(response: httpx2.Response, max_bytes: int, deadline: float) -> AsyncIterator[bytes]:
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise IntegrationFailure(Code.MALFORMED, "the service packed its answer although asked not to")
    size = 0
    source = response.aiter_raw()
    while True:
        async with asyncio.timeout_at(deadline):
            chunk = await anext(source, None)
        if chunk is None:
            return
        size += len(chunk)
        if size > max_bytes:
            raise IntegrationFailure(Code.TOO_LARGE, f"the answer is longer than {max_bytes} bytes")
        yield chunk


async def request(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, Any] | None = None,
    json: Any = None,
    allow_local: bool = False,
    timeout: float = 30,
    max_bytes: int = MAX_BYTES,
    redact: Redact = redact_patterns,
    check: bool = True,
) -> Response:
    """One request with its whole answer. With `check` off, an error status is returned instead of raised."""
    deadline = asyncio.get_running_loop().time() + timeout
    sent = dict(headers or {})
    failure = None
    try:
        async with _open(
            method, url, headers=sent, params=params, json=json, allow_local=allow_local, deadline=deadline
        ) as (raw, final):
            body = b"".join([c async for c in _chunks(raw, max_bytes, deadline)])
            answer = Response(raw.status_code, raw.headers, body, final)
    except Exception as e:
        failure = _translated(e)
    if failure:  # raised out here so that the request, which holds the credential, is not attached
        raise failure
    if check and not 200 <= answer.status < 300:
        raise failure_for(
            answer.status, answer.headers, answer.body,
            sent_credential=any(map(_is_credential, sent)), secrets=_sent_values(sent), redact=redact,
        )  # fmt: skip
    return answer


async def sse_lines(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, Any] | None = None,
    json: Any = None,
    allow_local: bool = False,
    timeout: float = 120,
    max_bytes: int = 8 * MAX_BYTES,
    redact: Redact = redact_patterns,
) -> AsyncIterator[str]:
    """The lines of a server-sent event stream; an empty line ends an event.

    `timeout` and `max_bytes` are for the whole stream. An error status raises before the first line. Use it
    with `contextlib.aclosing` if you may stop reading early.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    sent = {"Accept": "text/event-stream", **(headers or {})}
    failure = None
    try:
        async with _open(
            method, url, headers=sent, params=params, json=json, allow_local=allow_local, deadline=deadline
        ) as (response, _):
            if not 200 <= response.status_code < 300:
                body = b""
                async for chunk in _chunks(response, max_bytes, deadline):
                    body += chunk
                raise failure_for(
                    response.status_code, response.headers, body,
                    sent_credential=any(map(_is_credential, sent)), secrets=_sent_values(sent), redact=redact,
                )  # fmt: skip
            rest = b""
            async for chunk in _chunks(response, max_bytes, deadline):
                *lines, rest = (rest + chunk).split(b"\n")
                for line in lines:
                    yield _line(line)
            if rest:
                yield _line(rest)
    except Exception as e:
        failure = _translated(e)
    if failure:
        raise failure


def _line(raw: bytes) -> str:
    try:
        return raw.removesuffix(b"\r").decode("utf-8").removeprefix("\ufeff")
    except UnicodeDecodeError:
        pass
    raise IntegrationFailure(Code.MALFORMED, "the stream is not UTF-8 text")
