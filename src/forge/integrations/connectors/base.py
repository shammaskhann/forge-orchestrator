"""What every connector shares: typed operations, credentials, pages, limits and health.

A connector decides nothing about permission; the gateway has done that before `invoke` is called.
"""

import base64
import binascii
import hashlib
import hmac
import re
import time
import typing
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from pydantic import BaseModel, Field, ValidationError

from ...contract import Contract
from .. import http
from ..contract import (
    CallContext,
    ConnectorInfo,
    Health,
    HealthState,
    IntegrationDefinition,
    IntegrationFailure,
    Operation,
    RateLimit,
    RiskClass,
    SecretInfo,
    SecretStatus,
    SecretStore,
    ToolResult,
    ToolStatus,
)
from ..contract import IntegrationErrorCode as Code
from ..endpoints import check_endpoint
from ..oauth import OAuthConfig, OAuthFlow

# What a next link may tell us. Its host and path are never used, so a service cannot send us elsewhere.
_PAGE_KEYS = {"page", "after"}
_PAGE_VALUE = re.compile(r"[A-Za-z0-9_.=%+/-]{1,512}")
CURSOR = r"^[A-Za-z0-9_-]{1,1000}$"


class Paged(Contract):
    """Input of an operation that lists."""

    per_page: int = Field(30, ge=1, le=100)
    cursor: str | None = Field(
        None, pattern=CURSOR, description="next_cursor of the previous call, same arguments"
    )


class Page(Contract):
    """Output of an operation that lists."""

    next_cursor: str | None = None


@dataclass(frozen=True)
class _Spec:
    method: str
    input: type[BaseModel]
    output: type[BaseModel]
    risk: RiskClass
    idempotent: bool
    scopes: tuple[str, ...]
    target: str
    description: str


def operation(
    *,
    risk: RiskClass,
    idempotent: bool = False,
    scopes: tuple[str, ...] = (),
    target: str = "",
    description: str = "",
):
    """Declare `async def name(self, call: Call, args: Input) -> Output` as an operation."""

    def mark(function):
        hints = typing.get_type_hints(function)
        function._operation = _Spec(
            function.__name__, hints["args"], hints["return"], risk, idempotent, tuple(scopes), target,
            description or (function.__doc__ or "").strip(),
        )  # fmt: skip
        return function

    return mark


def encode_cursor(params: dict[str, str]) -> str:
    return base64.urlsafe_b64encode(urlencode(params).encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> dict[str, str]:
    """The paging parameters in a cursor. Anything else in it is refused."""
    try:
        text = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode("ascii")
        pairs = parse_qsl(text, strict_parsing=True)
    except (binascii.Error, ValueError):
        pairs = []
    if not pairs or any(k not in _PAGE_KEYS or not _PAGE_VALUE.fullmatch(v) for k, v in pairs):
        raise IntegrationFailure(Code.INVALID_INPUT, "not a cursor of this connector")
    return dict(pairs)


class Call:
    """One invocation: sends its requests and remembers what the service said about them."""

    def __init__(self, connector: "Connector", context: CallContext, *, write: bool):
        self.connector, self.context, self.write = connector, context, write
        self.rate_limit: RateLimit | None = None
        self.request_id: str | None = None
        self.deadline = time.monotonic() + context.timeout_seconds

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        read: bool = False,
    ) -> http.Response:
        """`path` is fixed text plus values that were validated. `read` marks a POST that changes nothing."""
        c = self.connector
        headers = dict(c.headers)
        token = c.token()
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        elif self.write and not read:
            raise IntegrationFailure(
                Code.AUTH_REQUIRED, f"{c.integration_id}: changing things needs a credential",
                remediation="Add the credential.",
            )  # fmt: skip
        if self.context.idempotency_key and c.idempotency_header and self.write:
            headers[c.idempotency_header] = self.context.idempotency_key
        response = await http.request(
            method, c.base_url + path, headers=headers, params=params, json=json, allow_local=c.allow_local,
            timeout=max(self.deadline - time.monotonic(), 0.01), max_bytes=c.max_answer(self.context),
            redact=c.store.redact, check=False,
        )  # fmt: skip
        self.rate_limit = c.rate_limit_of(response.headers) or self.rate_limit
        self.request_id = response.headers.get(c.request_id_header) or self.request_id
        if not 200 <= response.status < 300:
            raise c.failure(response, token)
        return response

    async def get(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        return (await self.request("GET", path, params=params)).json()

    async def get_page(
        self, path: str, args: Paged, params: Mapping[str, Any] | None = None
    ) -> tuple[Any, str | None]:
        """(data, next_cursor)."""
        query = dict(params or {}) | {"per_page": args.per_page}
        if args.cursor:
            query |= decode_cursor(args.cursor)
        response = await self.request("GET", path, params=query)
        return response.json(), self.connector.next_cursor(response)

    async def graphql(self, query: str, variables: Mapping[str, Any] | None = None) -> Any:
        """`query` is fixed in code; whatever varies goes into `variables`."""
        response = await self.request(
            "POST",
            self.connector.graphql_path,
            json={"query": query, "variables": dict(variables or {})},
            read=not query.lstrip().startswith("mutation"),
        )
        answer = response.json()
        if not isinstance(answer, dict) or answer.get("errors") or not isinstance(answer.get("data"), dict):
            raise http.failure_for(
                response.status, response.headers, response.body, sent_credential=True,
                redact=self.connector.store.redact,
            )  # fmt: skip
        return answer["data"]


class Connector:
    """Implements contract.ConnectorAdapter. A subclass sets `info` and declares operations."""

    info: ConnectorInfo
    default_endpoint = ""
    graphql_path = "/graphql"
    health_path = "/"
    headers: Mapping[str, str] = {"Accept": "application/json", "User-Agent": "forge"}
    idempotency_header = ""  # set it where the service takes one
    request_id_header = "x-request-id"
    signature_header = "x-hub-signature-256"

    def __init__(self, definition: IntegrationDefinition, store: SecretStore):
        self.integration_id, self.store = definition.id, store
        self.auth_ref = definition.auth_ref
        self.allow_local = definition.settings.get("local") is True
        self.timeout = definition.timeout_seconds
        self.base_url = (definition.endpoint or self.default_endpoint).rstrip("/")
        check_endpoint(self.base_url, allow_local=self.allow_local, resolve=None)
        parts = urlsplit(self.base_url)
        if parts.query or parts.fragment:
            raise IntegrationFailure(Code.INVALID_INPUT, "the endpoint must not carry a query")
        self.oauth: OAuthFlow | None = None
        if self.auth_ref and definition.settings.get("oauth"):
            try:
                config = OAuthConfig.model_validate(
                    {**definition.settings["oauth"], "allow_local": self.allow_local}
                )
            except (ValidationError, TypeError):
                config = None
            if config is None:
                raise IntegrationFailure(Code.INVALID_INPUT, "settings.oauth is not complete")
            self.oauth = OAuthFlow(config, store, self.auth_ref)
        self._closed = False
        self._specs = {
            spec.method: spec
            for cls in reversed(type(self).__mro__)
            for value in vars(cls).values()
            if (spec := getattr(value, "_operation", None))
        }

    # ---- what a subclass may change

    def rate_limit_of(self, headers: Mapping[str, str]) -> RateLimit | None:
        def number(name: str) -> int | None:
            value = headers.get(name, "")
            return int(value) if re.fullmatch(r"\d{1,12}", value) else None

        limit, remaining, reset = map(
            number, ("x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset")
        )
        if limit is None and remaining is None and reset is None:
            return None
        resets_at = datetime.fromtimestamp(reset, UTC) if reset is not None and reset < 1 << 33 else None
        return RateLimit(limit=limit, remaining=remaining, resets_at=resets_at)

    def next_cursor(self, response: http.Response) -> str | None:
        """From a Link header. A link to another origin is ignored altogether."""
        match = re.search(r'<([^<>]*)>\s*;[^,<]*\brel="next"', response.headers.get("link", ""))
        if not match:
            return None
        try:
            here, there = urlsplit(response.url), urlsplit(match[1])
            if (there.scheme, there.netloc) != (here.scheme, here.netloc):
                return None
            found = {k: v for k, v in parse_qsl(there.query) if k in _PAGE_KEYS and _PAGE_VALUE.fullmatch(v)}
        except ValueError:
            return None
        return encode_cursor(found) if found else None

    def failure(self, response: http.Response, token: str | None) -> IntegrationFailure:
        return http.failure_for(
            response.status, response.headers, response.body, sent_credential=token is not None,
            secrets=[token] if token else [], redact=self.store.redact,
        )  # fmt: skip

    def max_answer(self, context: CallContext) -> int:
        """Services send far more than is kept, so the answer may be longer than the result."""
        return max(context.max_result_bytes * 8, http.MAX_BYTES)

    # ---- credentials

    def token(self) -> str | None:
        """Read just before each request and not kept. None: nothing is set up, so ask as a stranger."""
        if not self.auth_ref:
            return None
        if self.info.auth == "optional" and self.store.info(self.auth_ref).status == SecretStatus.MISSING:
            return None
        return self.store.reveal(self.auth_ref)

    async def refresh_auth(self) -> SecretInfo:
        if not self.auth_ref:
            raise IntegrationFailure(Code.AUTH_REQUIRED, f"{self.integration_id}: no credential is set up")
        if self.oauth:
            return await self.oauth.refresh()
        return self.store.info(self.auth_ref)

    def verify_webhook(self, secret_ref: str, headers: Mapping[str, str], body: bytes) -> bool:
        """Whether the body was signed with the secret (HMAC SHA-256, compared in constant time)."""
        sent = next((v for k, v in headers.items() if k.lower() == self.signature_header), "")
        secret = self.store.reveal(secret_ref).encode()
        expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(sent.encode("utf-8", "replace"), expected.encode())

    # ---- the adapter

    async def operations(self) -> list[Operation]:
        return self.listing()

    def listing(self) -> list[Operation]:
        return [
            Operation(
                integration_id=self.integration_id,
                name=name,
                description=spec.description,
                input_schema=spec.input.model_json_schema(),
                output_schema=spec.output.model_json_schema(),
                risk=spec.risk,
                idempotent=spec.idempotent,
                scopes=list(spec.scopes),
                target=spec.target,
            )
            for name, spec in self._specs.items()
        ]

    async def invoke(self, operation: str, arguments: dict[str, Any], context: CallContext) -> ToolResult:
        if self._closed:
            raise IntegrationFailure(Code.DISCONNECTED, f"{self.integration_id} is closed")
        spec = self._specs.get(operation)
        if spec is None:
            raise IntegrationFailure(Code.UNKNOWN_OPERATION, "there is no such operation")
        wrong = None
        try:
            args = spec.input.model_validate(arguments)
        except ValidationError as e:
            # Names of the fields only: a value may be something that must not be repeated.
            wrong = sorted({str(x["loc"][0])[:40] if x["loc"] else "arguments" for x in e.errors()})[:8]
        if wrong:
            raise IntegrationFailure(Code.INVALID_INPUT, f"{operation}: check {', '.join(wrong)}")
        call = Call(self, context, write=spec.risk != RiskClass.READ_ONLY)
        output = None
        try:
            output = await getattr(self, spec.method)(call, args)
            output = spec.output.model_validate(output)
        except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
            output = None
        if output is None:
            raise IntegrationFailure(Code.MALFORMED, f"{operation}: the answer is not in the expected shape")
        data = output.model_dump(mode="json")
        cursor = data.pop("next_cursor", None) if isinstance(output, Page) else None
        return ToolResult(
            status=ToolStatus.SUCCEEDED,
            data=self.store.redact_data(data),
            next_cursor=cursor,
            rate_limit=call.rate_limit,
            provider_request_id=call.request_id and self.store.redact(call.request_id[:200]),
            correlation_id=context.correlation_id,
        )

    async def health(self) -> Health:
        started = time.monotonic()
        context = CallContext(correlation_id="health", timeout_seconds=min(self.timeout, 30))
        state, detail, error = HealthState.HEALTHY, "", None
        try:
            if self._closed:
                raise IntegrationFailure(Code.DISCONNECTED, f"{self.integration_id} is closed")
            await Call(self, context, write=False).request("GET", self.health_path)
            if self.info.auth != "none" and self.token() is None:
                detail = "no credential: public reads only"
        except IntegrationFailure as e:
            error, detail = e.error, e.error.message
            if e.error.code in (Code.AUTH_REQUIRED, Code.AUTH_EXPIRED, Code.AUTH_REVOKED):
                state = HealthState.AUTH_REQUIRED
            elif e.error.code in (Code.NETWORK, Code.TIMEOUT, Code.DISCONNECTED):
                state = HealthState.DISCONNECTED
            else:
                state = HealthState.DEGRADED
        return Health(
            state=state, detail=detail, error=error, version=self.info.version,
            latency_ms=int((time.monotonic() - started) * 1000),
        )  # fmt: skip

    async def connect(self) -> Health:
        self._closed = False
        return await self.health()

    async def close(self) -> None:
        """Nothing is kept open between calls."""
        self._closed = True
