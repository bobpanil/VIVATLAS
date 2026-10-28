"""Service keys: a program (Maestro's scout) on the MCP endpoint without OAuth.

A key reads what the admin who made it reads, writes only reviews, found sources and
card links in that admin's name ("via <key name>"), expires, can be revoked on its
own, and is shown once: only its hash is stored.
"""

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import Response
from sqlalchemy import select

from tests.test_reviews import call, site, world  # noqa: F401
from vivatlas import auth, mcp_oauth, mcp_server
from vivatlas import service_keys as sk
from vivatlas.config import settings
from vivatlas.models import ServiceKey, User


@pytest.fixture
def keyed(world, monkeypatch):  # noqa: F811
    """The review world, its OAuth provider on the same database, and a key Boris (an
    admin) made for the scout."""
    session, cards = world

    @contextmanager
    def scope():
        yield session
        session.commit()

    monkeypatch.setattr(mcp_oauth, "session_scope", scope)
    row, raw = sk.issue(session, 1, "maestro-scout")
    session.commit()
    return session, cards, row, raw


async def _as_key(monkeypatch, raw):
    """Use the key the way the MCP endpoint does: through the provider's check."""
    tok = await mcp_oauth.provider.load_access_token(raw)
    monkeypatch.setattr(mcp_server, "get_access_token", lambda: tok)
    return tok


# --- the key itself --------------------------------------------------------------


def test_only_the_hash_is_kept(keyed):
    session, _cards, row, raw = keyed
    assert raw.startswith("vvk_") and len(raw) > 40
    assert row.token_hash != raw and raw not in row.token_hash
    assert row.hint == raw[:10]
    assert sk.status(row) == "active"
    left = sk._aware(row.expires_at) - datetime.now(UTC)
    assert timedelta(days=89) < left <= timedelta(days=90)
    stored = session.scalar(select(ServiceKey))
    assert raw not in json.dumps({c.name: str(getattr(stored, c.name))
                                  for c in ServiceKey.__table__.columns})


def test_name_and_days_are_checked(world):  # noqa: F811
    session, _cards = world
    with pytest.raises(sk.ServiceKeyError):
        sk.issue(session, 1, " \n\t ")
    assert sk.clean_days("0") == 1
    assert sk.clean_days("5000") == sk.MAX_DAYS
    assert sk.clean_days("soon") == sk.DEFAULT_DAYS
    assert sk.clean_name("scout\nkey\x07 " + "x" * 200) == ("scout key " + "x" * 200)[:80]


async def test_a_key_signs_in_as_its_maker_with_the_narrow_scope(keyed):
    session, _cards, row, raw = keyed
    tok = await mcp_oauth.provider.load_access_token(raw)
    assert tok.client_id == f"key:{row.id}" and tok.subject == "1"
    assert tok.scopes == [sk.SCOPE_REVIEW]
    assert tok.expires_at == sk.expires_epoch(row)
    assert session.get(ServiceKey, row.id).last_used_at is not None


async def test_revoked_expired_unknown_and_orphaned_keys_are_refused(keyed):
    session, _cards, row, raw = keyed
    provider = mcp_oauth.provider
    assert await provider.load_access_token("vvk_" + "A" * 43) is None
    assert sk.revoke(session, row.id) and sk.status(row) == "revoked"
    session.commit()
    assert await provider.load_access_token(raw) is None
    assert sk.revoke(session, 9999) is False

    old, old_raw = sk.issue(session, 1, "old")
    old.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    session.commit()
    assert sk.status(old) == "expired"
    assert await provider.load_access_token(old_raw) is None

    # The maker is switched off: their key stops with them.
    _k, mia_raw = sk.issue(session, 2, "mia-bot")
    session.get(User, 2).is_active = False
    session.commit()
    assert await provider.load_access_token(mia_raw) is None


# --- what a key may do -------------------------------------------------------------


async def test_a_key_writes_reviews_sources_and_links_in_its_makers_name(keyed, monkeypatch):
    _s, cards, _row, raw = keyed
    await _as_key(monkeypatch, raw)
    aid = cards["shared"].id
    d = await call("set_review", {"artifact_id": aid, "verdict": "source_found"})
    assert d["ok"] and d["by"] == "Boris" and d["via"] == "maestro-scout"
    d = await call("add_source", {"artifact_id": aid, "url": "https://github.com/o/tool",
                                  "kind": "repo", "confidence": 0.9})
    assert d["ok"] and d["via"] == "maestro-scout"
    d = await call("link_cards", {"from_id": aid, "to_id": cards["boris"].id,
                                  "relation": "found_in"})
    assert d["ok"] and d["created"]


async def test_a_key_reads_shared_cards_and_its_makers_private_ones(keyed, monkeypatch):
    _s, cards, _row, raw = keyed
    await _as_key(monkeypatch, raw)
    own = await call("get_artifact", {"artifact_id": cards["boris"].id})
    assert own["id"] == cards["boris"].id
    assert "not found" in (await call("get_artifact", {"artifact_id": cards["mia"].id}))["error"]
    listed = await call("list_artifacts", {"limit": 100})
    assert {i["id"] for i in listed["items"]} == {cards["shared"].id, cards["boris"].id}


# Every tool, sorted by what a key may do with it. A new tool fails
# test_every_tool_is_sorted_for_keys until it is added to one of these.
KEY_WRITES = {"set_review", "add_source", "link_cards"}
KEY_READS = {
    "search_artifacts",
    "recommend_artifact",
    "get_artifact",
    "list_artifacts",
    "list_tags",
    "catalog_overview",
    "list_recent_changes",
    "list_changes",
    "find_stale_artifacts",
}
KEY_REFUSED = {
    "add_to_library": {"url": "https://github.com/o/new"},
    "list_captures": {},
    "edit_card": {"artifact_id": 1, "name": "renamed"},
    "list_folders": {},
    "file_card": {"artifact_id": 1, "folder_id": 1},
}


async def test_every_tool_is_sorted_for_keys():
    names = {t.name for t in await mcp_server.mcp.list_tools()}
    assert names == KEY_WRITES | KEY_READS | set(KEY_REFUSED)


@pytest.mark.parametrize("tool", sorted(KEY_REFUSED))
async def test_a_key_is_refused_by_every_other_writing_tool(keyed, monkeypatch, tool):
    session, cards, _row, raw = keyed
    await _as_key(monkeypatch, raw)
    with pytest.raises(Exception, match="service key may only"):  # noqa: B017 - FastMCP wraps it
        await call(tool, KEY_REFUSED[tool])
    assert session.get(type(cards["shared"]), 1).name == cards["shared"].name


async def test_the_same_tools_still_work_for_an_oauth_sign_in(keyed, monkeypatch):
    from tests.test_reviews import as_user

    _s, _cards, _row, _raw = keyed
    as_user(monkeypatch, 1)
    assert "items" in await call("list_folders", {})


# --- over HTTP, the way the scout calls it ------------------------------------------

_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


def _rpc(client, method, params, key, sid=None, rid: int | None = 1):
    headers = {**_HEADERS, "Authorization": f"Bearer {key}"}
    if sid:
        headers["mcp-session-id"] = sid
    body = {"jsonrpc": "2.0", "method": method, "params": params}
    if rid is not None:
        body["id"] = rid
    return client.post("/mcp", json=body, headers=headers)


def _result(r):
    """The JSON-RPC answer, whether it came as JSON or as one server-sent event."""
    if r.headers.get("content-type", "").startswith("text/event-stream"):
        data = [ln[5:].strip() for ln in r.text.splitlines() if ln.startswith("data:")]
        return json.loads(data[-1])
    return r.json()


def test_the_endpoint_takes_a_key_as_a_bearer_token(site, monkeypatch):  # noqa: F811
    from starlette.testclient import TestClient

    _web, Local, (aid, _rid) = site
    with Local() as s:
        owner = s.scalar(select(User))
        _row, raw = sk.issue(s, owner.id, "maestro-scout")
        _gone, revoked = sk.issue(s, owner.id, "old")
        sk.revoke(s, _gone.id)
        s.commit()
    monkeypatch.setattr(settings, "public_url", "https://vivatlas.example.com")
    monkeypatch.setattr(settings, "mcp_allowed_hosts", "")
    # Built with sign-in the way production builds it (the module's own server was
    # built when the tests started, without a public URL), carrying the same tools.
    server = mcp_server._build_mcp()
    server._tool_manager = mcp_server.mcp._tool_manager
    app = server.streamable_http_app()
    with TestClient(app, base_url="https://vivatlas.example.com") as client:
        init = {"protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "scout", "version": "0"}}
        assert _rpc(client, "initialize", init, revoked).status_code == 401
        r = _rpc(client, "initialize", init, raw)
        assert r.status_code == 200, (r.status_code, r.text)
        sid = r.headers.get("mcp-session-id")
        _rpc(client, "notifications/initialized", {}, raw, sid, rid=None)
        r = _rpc(client, "tools/call", {"name": "set_review", "arguments": {
            "artifact_id": aid, "verdict": "candidate", "note": "seen in a reel"}}, raw, sid, 2)
        answer = json.loads(_result(r)["result"]["content"][0]["text"])
        assert answer["ok"] and answer["via"] == "maestro-scout", answer
        r = _rpc(client, "tools/call", {"name": "edit_card", "arguments": {
            "artifact_id": aid, "name": "renamed"}}, raw, sid, 3)
        res = _result(r)["result"]
        assert res["isError"] and "service key may only" in res["content"][0]["text"]


# --- Admin, Keys ---------------------------------------------------------------------


def test_admin_makes_a_key_and_sees_it_once(site, monkeypatch):  # noqa: F811
    client, Local, _ids = site
    monkeypatch.setattr(settings, "public_url", "https://vivatlas.example.com")
    r = client.post("/admin/keys", data={"name": "maestro-scout", "days": "30"})
    assert r.status_code == 200, r.status_code
    assert r.headers["cache-control"] == "no-store"
    with Local() as s:
        row = s.scalar(select(ServiceKey))
        assert row.name == "maestro-scout"
        left = sk._aware(row.expires_at) - datetime.now(UTC)
        assert timedelta(days=29) < left <= timedelta(days=30)
    shown = [w for w in r.text.replace('"', " ").replace("<", " ").replace(">", " ").split()
             if w.startswith("vvk_") and len(w) > 20]
    assert len(set(shown)) == 1
    raw = shown[0]
    assert row.token_hash != raw and raw.startswith(row.hint)
    assert "https://vivatlas.example.com/mcp-server/mcp" in r.text
    # After that the page lists the key by its first characters only.
    again = client.get("/admin").text
    assert raw not in again and row.hint in again and "maestro-scout" in again
    assert "<h3>Service keys</h3>" in again


def test_a_key_needs_a_name(site):  # noqa: F811
    client, Local, _ids = site
    r = client.post("/admin/keys", data={"name": "  ", "days": "90"})
    assert r.status_code == 200
    assert "vvk_" not in r.text
    with Local() as s:
        assert s.scalar(select(ServiceKey)) is None


def test_admin_revokes_a_key(site):  # noqa: F811
    client, Local, _ids = site
    with Local() as s:
        row, _raw = sk.issue(s, s.scalar(select(User.id)), "maestro-scout")
        s.commit()
        kid = row.id
    r = client.post(f"/admin/keys/{kid}/revoke", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin"
    assert client.post("/admin/keys/9999/revoke", follow_redirects=False).status_code == 404
    with Local() as s:
        assert sk.status(s.get(ServiceKey, kid)) == "revoked"


def test_members_cannot_make_or_revoke_keys(site):  # noqa: F811
    client, Local, _ids = site
    with Local() as s:
        member = User(email="m@x.com", display_name="Mia", password_hash="h")
        s.add(member)
        s.flush()
        row, _raw = sk.issue(s, s.scalar(select(User.id).where(User.is_owner)), "scout")
        req = SimpleNamespace(cookies={}, headers={"user-agent": "test"},
                              url=SimpleNamespace(scheme="https"),
                              client=SimpleNamespace(host="1.2.3.4"))
        token = auth.open_session(s, member, req, Response())
        s.commit()
        kid = row.id
    client.cookies.set(auth.COOKIE_NAME, token)
    assert client.post("/admin/keys", data={"name": "mine"}).status_code == 403
    assert client.post(f"/admin/keys/{kid}/revoke", follow_redirects=False).status_code == 403
    with Local() as s:
        assert [k.name for k in s.scalars(select(ServiceKey))] == ["scout"]
        assert sk.status(s.get(ServiceKey, kid)) == "active"
