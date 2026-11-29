"""Fetching what came from outside never reaches into the LAN (netguard.py).

Real sockets on loopback, no mocks: a guard that is only tested against its own
helper functions can be unplugged by a library upgrade without one test noticing.
"""

import asyncio
import ipaddress

import httpx
import pytest

from vivatlas import finder, netguard, previews
from vivatlas.config import settings

PAGE = (
    "<html><head><title>Router admin</title>"
    '<meta property="og:title" content="Router admin">'
    '<meta property="og:description" content="internal page">'
    "</head><body>" + "x" * 800 + "</body></html>"
)


class _Server:
    """A tiny HTTP server on loopback that counts who connected."""

    def __init__(self, host: str, body: bytes = PAGE.encode(), ctype: str = "text/html",
                 redirect: str = "", declare_length: bool = True):
        self.host, self.body, self.ctype = host, body, ctype
        self.redirect, self.declare_length = redirect, declare_length
        self.hits = 0
        self.sent = 0
        self.port = 0
        self._srv = None

    async def _handle(self, reader, writer):
        self.hits += 1
        try:
            while (await reader.readline()).strip():
                pass
            if self.redirect:
                head = f"HTTP/1.1 302 Found\r\nLocation: {self.redirect}\r\nContent-Length: 0\r\n"
                writer.write((head + "Connection: close\r\n\r\n").encode())
            else:
                head = f"HTTP/1.1 200 OK\r\nContent-Type: {self.ctype}\r\nConnection: close\r\n"
                if self.declare_length:
                    head += f"Content-Length: {len(self.body)}\r\n"
                writer.write((head + "\r\n").encode())
                for i in range(0, len(self.body), 65536):
                    writer.write(self.body[i : i + 65536])
                    await writer.drain()
                    self.sent = i + 65536
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    async def __aenter__(self):
        self._srv = await asyncio.start_server(self._handle, self.host, 0)
        self.port = self._srv.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self._srv.close()
        await self._srv.wait_closed()

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"


@pytest.fixture(autouse=True)
def no_allow_list(monkeypatch):
    monkeypatch.setattr(settings, "fetch_allow_hosts", "")
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)


# --- which addresses are public ---------------------------------------------------


@pytest.mark.parametrize(
    "addr",
    [
        "127.0.0.1", "127.8.9.10", "10.0.0.1", "172.16.5.4", "192.168.1.1",
        "169.254.169.254",  # cloud metadata
        "100.64.0.1",       # carrier NAT, tailnets
        "0.0.0.0", "224.0.0.1", "255.255.255.255", "192.0.2.1",
        "::1", "::", "fe80::1", "fc00::1", "fd12:3456::1", "ff02::1",
        "::ffff:127.0.0.1", "::ffff:192.168.1.1",   # IPv4 inside IPv6
        "2002:7f00:0001::1", "2002:c0a8:0101::1",   # 6to4 around loopback, 192.168.1.1
        "64:ff9b::c0a8:0101",                       # NAT64 around 192.168.1.1
        "2001:0000:4136:e378:8000:63bf:3fff:fdd2",  # Teredo
    ],
)
def test_internal_addresses_are_not_public(addr):
    assert netguard.is_public(ipaddress.ip_address(addr)) is False


@pytest.mark.parametrize(
    "addr", ["1.1.1.1", "140.82.112.3", "2606:4700:4700::1111", "::ffff:8.8.8.8"]
)
def test_internet_addresses_are_public(addr):
    assert netguard.is_public(ipaddress.ip_address(addr)) is True


async def test_a_name_that_resolves_inward_is_refused():
    with pytest.raises(netguard.Refused):
        await netguard.resolve_checked("localhost", 80)
    with pytest.raises(netguard.Refused):
        await netguard.resolve_checked("169.254.169.254", 80)
    with pytest.raises(netguard.Refused):
        await netguard.resolve_checked("[::1]", 80)


async def test_the_allow_list_takes_names_addresses_and_networks(monkeypatch):
    monkeypatch.setattr(settings, "fetch_allow_hosts", "wiki.lan, 192.168.1.20, 10.0.0.0/8, *.home")
    assert await netguard.resolve_checked("192.168.1.20", 80) == ["192.168.1.20"]
    assert await netguard.resolve_checked("10.9.8.7", 80) == ["10.9.8.7"]
    with pytest.raises(netguard.Refused):
        await netguard.resolve_checked("192.168.1.21", 80)
    with pytest.raises(netguard.Refused):
        await netguard.resolve_checked("127.0.0.1", 80)


# --- the clients really go through the guard ---------------------------------------


async def test_a_saved_link_is_not_fetched_from_loopback():
    async with _Server("127.0.0.1") as srv:
        assert await finder.fetch_page_meta(srv.url, timeout=5) == {}
        assert srv.hits == 0  # not even a connection

        # The same page, once its host is allowed, is read as before: the guard is
        # what stopped it, not a broken fetch.
        with netguard.allowing("127.0.0.1"):
            og = await finder.fetch_page_meta(srv.url, timeout=5)
        assert og.get("title") == "Router admin"
        assert srv.hits >= 1


async def test_a_redirect_into_the_lan_is_not_followed():
    async with _Server("127.0.0.2") as inner, _Server("127.0.0.1", redirect="") as outer:
        outer.redirect = inner.url
        async with netguard.client(allow_hosts=["127.0.0.1"], follow_redirects=True) as http:
            with pytest.raises(httpx.ConnectError):
                await http.get(outer.url)
        assert outer.hits == 1 and inner.hits == 0


async def test_a_card_picture_is_not_fetched_from_loopback():
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 2000
    async with _Server("127.0.0.1", body=png, ctype="image/png") as srv:
        assert await previews.fetch(srv.url, timeout=5) is None
        assert srv.hits == 0
        with netguard.allowing("127.0.0.1"):
            assert await previews.fetch(srv.url, timeout=5) == png


async def test_a_readme_is_not_fetched_from_loopback():
    async with _Server("127.0.0.1", body=b"# hello", ctype="text/plain") as srv:
        assert await previews.fetch_readme(srv.url.rstrip("/"), timeout=5) == ""
        assert srv.hits == 0
        with netguard.allowing("127.0.0.1"):
            assert await previews.fetch_readme(srv.url.rstrip("/"), timeout=5) == "# hello"


async def test_the_finder_does_not_open_internal_pages():
    async with _Server("127.0.0.1") as srv:
        f = finder.Finder()
        try:
            result = finder.FindResult(kind="web", source=srv.url)
            await f._from_web(srv.url, result, None)
        finally:
            await f.aclose()
        assert srv.hits == 0 and not result.heard


async def test_a_git_host_on_the_lan_still_works_but_only_itself():
    from vivatlas.providers.gitea import GiteaProvider

    async with _Server("127.0.0.1", body=b"[]", ctype="application/json") as srv:
        provider = GiteaProvider(srv.url)
        try:
            r = await provider._client.get("/version")
            assert r.status_code == 200 and srv.hits == 1
            with pytest.raises(httpx.ConnectError):
                await provider._client.get("http://127.0.0.2:9/x")
        finally:
            await provider._client.aclose()


# --- nothing oversized is held in memory ---------------------------------------------


async def test_a_huge_picture_is_refused_from_its_declared_size(monkeypatch):
    monkeypatch.setattr(previews, "MAX_BYTES", 100_000)
    big = b"\x89PNG\r\n\x1a\n" + b"0" * 3_000_000
    async with _Server("127.0.0.1", body=big, ctype="image/png") as srv:
        with netguard.allowing("127.0.0.1"):
            assert await previews.fetch(srv.url, timeout=5) is None
        assert srv.hits == 1


async def test_a_huge_picture_without_a_declared_size_is_cut_off(monkeypatch):
    monkeypatch.setattr(previews, "MAX_BYTES", 100_000)
    big = b"\x89PNG\r\n\x1a\n" + b"0" * 30_000_000
    async with _Server("127.0.0.1", body=big, ctype="image/png", declare_length=False) as srv:
        with netguard.allowing("127.0.0.1"):
            assert await previews.fetch(srv.url, timeout=10) is None
        await asyncio.sleep(0.05)
        assert srv.sent < len(big)  # we hung up long before the end


async def test_a_long_page_is_read_from_the_top_only():
    page = (PAGE + "<p>" + "y" * 4_000_000 + "</p>").encode()
    async with _Server("127.0.0.1", body=page, declare_length=False) as srv:
        with netguard.allowing("127.0.0.1"):
            async with netguard.client(timeout=10) as http:
                r, body = await netguard.read_capped(
                    http, srv.url, netguard.PAGE_MAX_BYTES, truncate=True
                )
        assert r.status_code == 200 and len(body) == netguard.PAGE_MAX_BYTES
        assert "Router admin" in netguard.text_of(r, body)
