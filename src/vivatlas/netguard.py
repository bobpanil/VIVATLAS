"""Fetching addresses that came from outside, without becoming a way into the LAN.

VIVATLAS opens pages on a person's behalf: a saved link is read for its caption, a
README's pictures are downloaded for the card, a Git host is asked for its files.
Every one of those addresses comes from outside (a form, the extension, an
assistant, a README, a host's reply). Left alone, "save this link" is also "make
the server request http://192.168.1.1/ or the cloud's metadata address and show
me what came back".

So the clients made here refuse to connect to anything that is not a public
address: loopback, private ranges, link-local (169.254.169.254 included),
carrier NAT, multicast, and the IPv6 forms that wrap any of those.

The check sits where the connection is made, not where the link is read:

  - the name is resolved once, the answer is checked, and the socket goes to that
    checked address, so a name that answers "public" first and "127.0.0.1" a
    moment later (DNS rebinding) gains nothing;
  - a redirect is just another connection, so "public page that redirects to an
    internal one" is refused at the second hop;
  - TLS still sees the real host name, so certificates are verified as usual.

What a self-hosted install legitimately keeps on its LAN stays reachable:

  - a Git host someone connected as a source: its own host is allowed for the
    requests made to it (`client(allow_hosts=...)`, `allowing(...)`);
  - anything named in FETCH_ALLOW_HOSTS (names, addresses, networks).

The AI providers and the mail server are not fetched through here: an admin
types those addresses, they are not taken from a card.
"""

import contextlib
import contextvars
import ipaddress
import logging
import os
import socket
from collections.abc import Iterable, Iterator
from urllib.parse import urlsplit

import anyio
import httpcore
import httpx

from vivatlas.config import settings

log = logging.getLogger(__name__)

# A page is read for its <head>; a megabyte and a half holds any real one.
PAGE_MAX_BYTES = 1_500_000

_NAT64 = ipaddress.ip_network("64:ff9b::/96")

# Hosts allowed for the work in hand, on top of the setting: the Git host whose
# repository is being read. Set with `allowing(...)`.
_extra: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "vivatlas_fetch_allow", default=frozenset()
)


class Refused(httpcore.ConnectError):
    """The address is not one VIVATLAS will connect to."""


def is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True for an address out on the internet. IPv6 forms that carry an IPv4
    address inside (mapped, 6to4, NAT64) are judged by the address inside; Teredo
    is a tunnel to wherever, so never."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_public(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            return is_public(ip.sixtofour)
        if ip.teredo is not None:
            return False
        if ip in _NAT64:
            return is_public(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return ip.is_global and not ip.is_multicast


def host_of(url: str) -> str:
    """The host of an address, lower-cased, "" if there is none."""
    try:
        return (urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return ""


def _parse_allow(entries: Iterable[str]) -> tuple[frozenset[str], tuple]:
    """Names (exact, or "*.suffix") and networks out of a list of entries."""
    names: set[str] = set()
    nets: list = []
    for raw in entries:
        item = (raw or "").strip().lower().strip("[]")
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            names.add(item.rstrip("."))
    return frozenset(names), tuple(nets)


def _name_allowed(host: str, names: frozenset[str]) -> bool:
    host = host.lower().rstrip(".")
    if host in names:
        return True
    return any(n.startswith("*.") and host.endswith(n[1:]) for n in names)


def _allowed(host: str, ip, names: frozenset[str], nets: tuple) -> bool:
    if _name_allowed(host, names):
        return True
    return any(ip.version == net.version and ip in net for net in nets)


def _allow_now(own: Iterable[str]) -> tuple[frozenset[str], tuple]:
    configured = (settings.fetch_allow_hosts or "").split(",")
    return _parse_allow([*configured, *own, *_extra.get()])


async def resolve_checked(host: str, port: int, own: Iterable[str] = ()) -> list[str]:
    """The addresses `host` may be reached at. Raises Refused if it resolves to
    anything that is neither public nor allowed: one bad answer among good ones is
    enough, since which one the socket would pick is not ours to say."""
    host = (host or "").strip().strip("[]")
    names, nets = _allow_now(own)
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        found = [literal]
    else:
        try:
            infos = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as exc:
            raise httpcore.ConnectError(f"{host} did not resolve: {exc}") from exc
        found = []
        for info in infos:
            try:
                # A scoped address ("fe80::1%eth0") is link-local by definition.
                found.append(ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]))
            except ValueError:
                continue
        if not found:
            raise httpcore.ConnectError(f"{host} has no address")
    for ip in found:
        if not is_public(ip) and not _allowed(host, ip, names, nets):
            log.warning("fetch refused: %s is at %s, which is not a public address", host, ip)
            raise Refused(f"{host} is not a public address")
    return list(dict.fromkeys(str(ip) for ip in found))


class _GuardedBackend(httpcore.AsyncNetworkBackend):
    """Connects only to addresses that passed resolve_checked, and to the very
    address that passed."""

    def __init__(self, own: Iterable[str] = ()) -> None:
        self._inner = httpcore.AnyIOBackend()
        self._own = tuple(own)

    async def connect_tcp(
        self, host, port, timeout=None, local_address=None, socket_options=None
    ):
        addresses = await resolve_checked(host, port, self._own)
        last: Exception | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last = exc
        raise last if last is not None else httpcore.ConnectError(f"{host} did not answer")

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise Refused("unix sockets are not fetched")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class GuardedTransport(httpx.AsyncHTTPTransport):
    """httpx's own transport with the guarded backend under it."""

    def __init__(self, allow_hosts: Iterable[str] = ()) -> None:
        super().__init__()
        limits = httpx.Limits(max_connections=100, max_keepalive_connections=20)
        # The pool httpx just made is replaced by one that connects through the
        # guard. tests/test_netguard.py connects to a real local socket to prove
        # the guard is the one in use, so a library change cannot quietly undo it.
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            network_backend=_GuardedBackend(allow_hosts),
        )


def _env_proxy() -> bool:
    return any(
        os.environ.get(k) or os.environ.get(k.lower())
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
    )


def client(*, allow_hosts: Iterable[str] = (), **kwargs) -> httpx.AsyncClient:
    """An httpx client for addresses that came from outside. Takes what
    httpx.AsyncClient takes. `allow_hosts`: hosts this client may reach even on a
    private address (the Git host it was made for)."""
    own = tuple(h for h in allow_hosts if h)
    if _env_proxy():
        # Behind an outgoing proxy the socket goes to the proxy, which resolves the
        # name itself, so there is no connection of ours to pin. Check the name
        # before each request (each redirect hop included) instead.
        async def preflight(request: httpx.Request) -> None:
            port = request.url.port or (443 if request.url.scheme == "https" else 80)
            await resolve_checked(request.url.host, port, own)

        hooks = dict(kwargs.pop("event_hooks", None) or {})
        hooks["request"] = [preflight, *hooks.get("request", [])]
        return httpx.AsyncClient(event_hooks=hooks, **kwargs)
    return httpx.AsyncClient(transport=GuardedTransport(own), **kwargs)


@contextlib.contextmanager
def allowing(*hosts: str) -> Iterator[None]:
    """Within the block, these hosts may be reached on a private address too: the
    Git host whose repository is being read keeps its README and pictures at home."""
    token = _extra.set(_extra.get() | {h.lower() for h in hosts if h})
    try:
        yield
    finally:
        _extra.reset(token)


async def read_capped(
    http: httpx.AsyncClient,
    url: str,
    max_bytes: int,
    *,
    truncate: bool = False,
    **kwargs,
) -> tuple[httpx.Response, bytes | None]:
    """GET `url`, reading at most `max_bytes` of the answer. Returns the response
    (headers, status, final address) and the body. A body over the limit is None,
    or its first `max_bytes` with `truncate` (a page: the part worth reading is at
    the top). Nothing larger than the limit is ever held in memory."""
    async with http.stream("GET", url, **kwargs) as response:
        declared = response.headers.get("content-length", "")
        if not truncate and declared.isdigit() and int(declared) > max_bytes:
            return response, None
        buf = bytearray()
        async for chunk in response.aiter_bytes():
            buf += chunk
            if len(buf) > max_bytes:
                if truncate:
                    del buf[max_bytes:]
                    break
                return response, None
        return response, bytes(buf)


def text_of(response: httpx.Response, body: bytes | None) -> str:
    """The body as text, in the encoding the server named (UTF-8 otherwise)."""
    if not body:
        return ""
    try:
        return body.decode(response.charset_encoding or "utf-8", errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")
