"""Which addresses FORGE may connect to. Used by everything that speaks HTTP."""

import ipaddress
import socket
from collections.abc import Callable
from urllib.parse import urlsplit

from .contract import IntegrationErrorCode, IntegrationFailure

LOCAL = {"localhost", "127.0.0.1", "::1"}


def _addresses(host: str, port: int) -> list[str]:
    return [str(info[4][0]) for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


def check_endpoint(
    url: str, *, allow_local: bool = False, resolve: Callable[[str, int], list[str]] | None = _addresses
) -> str:
    """Return the url if it may be used, or raise IntegrationFailure.

    Remote addresses need https and must be public, so that a definition cannot reach into the local network.
    This PC itself is allowed only when the definition says so (`settings.local: true`), also over plain http.
    Pass `resolve=None` to leave out the DNS lookup when only reading a definition.
    """

    def refuse(why: str) -> IntegrationFailure:
        return IntegrationFailure(IntegrationErrorCode.DENIED, f"{host or 'the address'}: {why}")

    host = ""
    try:
        parts = urlsplit(url)
        host, port = (parts.hostname or "").rstrip(".").lower(), parts.port
    except ValueError:
        raise refuse("not a valid address") from None
    if parts.scheme not in ("https", "http") or not host:
        raise refuse("only http and https addresses work")
    if parts.username or parts.password:
        raise refuse("credentials do not belong in an address; use a secret reference")
    if host in LOCAL:
        if not allow_local:
            raise refuse("this PC is not allowed unless settings.local is true")
        return url
    if parts.scheme != "https":
        raise refuse("remote addresses need https")
    try:
        found = [str(ipaddress.ip_address(host))]
    except ValueError:
        if resolve is None:
            return url
        try:
            found = resolve(host, port or 443)
        except OSError:
            raise IntegrationFailure(IntegrationErrorCode.NETWORK, f"{host} could not be found") from None
    if not found or any(not ipaddress.ip_address(a.split("%")[0]).is_global for a in found):
        raise refuse("private and local network addresses are not allowed")
    return url
