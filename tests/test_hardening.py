"""What one person may see and change of another's, and of the install.

Each test here keeps one hole from the 1.0.18 security review closed. They run
against the whole app (the `site` fixture: a signed-in owner and a shared card),
with a second, ordinary member signed in beside the owner.
"""

from types import SimpleNamespace

import pytest
from fastapi import Response
from fastapi.testclient import TestClient
from sqlalchemy import select

from tests.test_reviews import site  # noqa: F401
from vivatlas import auth
from vivatlas.models import Artifact, ArtifactTag, Repository, ScanRun, Source, User
from vivatlas.tagger import add_manual_tag


def _sign_in(Local, user_id: int) -> TestClient:
    """A browser signed in as this user."""
    from vivatlas.api import app

    with Local() as s:
        req = SimpleNamespace(cookies={}, headers={"user-agent": "test"},
                              url=SimpleNamespace(scheme="https"),
                              client=SimpleNamespace(host="1.2.3.4"))
        token = auth.open_session(s, s.get(User, user_id), req, Response())
        s.commit()
    client = TestClient(app)
    client.cookies.set(auth.COOKIE_NAME, token)
    return client


def _user(Local, email: str, **kw) -> int:
    with Local() as s:
        u = User(email=email, display_name=email.split("@")[0], password_hash="h", **kw)
        s.add(u)
        s.commit()
        return u.id


def _card(Local, owner: int | None, name: str, *, shared: bool, source_owner: int | None = None,
          kind: str = "fake", tag: str = "") -> int:
    with Local() as s:
        src = Source(kind=kind, base_url=f"https://{name}.example", display_name=name,
                     owner_user_id=source_owner)
        s.add(src)
        s.flush()
        repo = Repository(source_id=src.id, external_id=name, owner="o", name=name,
                          description=f"{name} description", default_branch="main", html_url="")
        s.add(repo)
        s.flush()
        art = Artifact(repository_id=repo.id, name=name, artifact_type="page", confidence=0.5,
                       owner_user_id=owner, shared=shared)
        s.add(art)
        s.flush()
        if tag:
            add_manual_tag(s, art.id, tag)
        s.add(ScanRun(source_id=src.id, status="ok", repos_seen=3, error=f"{name} said no"))
        s.commit()
        return art.id


@pytest.fixture
def people(site):  # noqa: F811
    """The owner's browser, a member's browser, and a private card of each."""
    owner_client, Local, (shared_id, _rid) = site
    with Local() as s:
        owner_id = s.scalar(select(User.id).where(User.is_owner.is_(True)))
    member_id = _user(Local, "mia@x.com")
    theirs = _card(Local, owner_id, "boris-secret-plan", shared=False, kind="draft",
                   tag="boris-private-tag")
    mine = _card(Local, member_id, "mia-notes", shared=False, source_owner=member_id,
                 tag="mia-tag")
    return SimpleNamespace(
        owner=owner_client, member=_sign_in(Local, member_id), Local=Local,
        owner_id=owner_id, member_id=member_id, shared=shared_id, owners_card=theirs,
        members_card=mine,
    )


# --- lists say nothing of another person's private cards ----------------------------


def test_the_repository_list_holds_only_what_you_may_see(people):
    names = {r["name"] for r in people.member.get("/api/repositories").json()["items"]}
    assert "boris-secret-plan" not in names
    assert {"tool", "mia-notes"} <= names

    # An admin is no exception for a person's own cards: a saved link or a note is
    # a "repository" in the draft source, and its name is the card's title.
    names = {r["name"] for r in people.owner.get("/api/repositories").json()["items"]}
    assert "mia-notes" not in names
    assert {"tool", "boris-secret-plan"} <= names


def test_the_tag_list_counts_only_what_you_may_see(people):
    slugs = {t["slug"] for t in people.member.get("/api/tags").json()["items"]}
    assert "boris-private-tag" not in slugs and "mia-tag" in slugs
    slugs = {t["slug"] for t in people.owner.get("/api/tags").json()["items"]}
    assert "mia-tag" not in slugs and "boris-private-tag" in slugs


def test_the_numbers_count_only_what_you_may_see(people):
    with people.Local() as s:
        s.get(Artifact, people.owners_card).summary_error = "model said no"
        s.commit()
    got = people.member.get("/api/stats").json()
    assert got["by_type"] == {"skill": 1, "page": 1} and got["summary_failures"] == 0
    assert people.owner.get("/api/stats").json()["summary_failures"] == 1


def test_scan_history_is_of_your_own_sources(people):
    errors = {r["error"] for r in people.member.get("/api/scan-runs").json()["items"]}
    assert errors == {"mia-notes said no"}
    errors = {r["error"] for r in people.owner.get("/api/scan-runs").json()["items"]}
    assert "mia-notes said no" not in errors and "boris-secret-plan said no" in errors


async def test_an_assistant_hears_only_of_tags_it_may_see(people, monkeypatch):
    from tests.test_reviews import as_user, call
    from vivatlas import mcp_server

    as_user(monkeypatch, people.member_id)
    tags = {t["tag"] for t in (await call("list_tags", {}))["items"]}
    assert "boris-private-tag" not in tags and "mia-tag" in tags
    monkeypatch.setattr(mcp_server, "get_access_token", lambda: None)
    assert (await call("list_tags", {}))["items"] == []


# --- seeing a shared card is not owning it -------------------------------------------


def _tags(Local, aid: int) -> set[str]:
    with Local() as s:
        return {link.tag.slug for link in
                s.scalars(select(ArtifactTag).where(ArtifactTag.artifact_id == aid))}


def test_a_member_cannot_retag_a_shared_card_that_is_not_theirs(people):
    with people.Local() as s:
        add_manual_tag(s, people.shared, "useful")
        s.commit()
    assert people.member.post(f"/api/artifacts/{people.shared}/tags/spam").status_code == 403
    assert people.member.delete(f"/api/artifacts/{people.shared}/tags/useful").status_code == 403
    assert _tags(people.Local, people.shared) == {"useful"}
    # Reading them is fine, and a card they cannot see stays a 404.
    assert people.member.get(f"/api/artifacts/{people.shared}/tags").status_code == 200
    assert people.member.post(f"/api/artifacts/{people.owners_card}/tags/x").status_code == 404


def test_owners_and_admins_still_tag(people):
    assert people.member.post(f"/api/artifacts/{people.members_card}/tags/mine").status_code == 200
    assert people.owner.post(f"/api/artifacts/{people.shared}/tags/curated").status_code == 200
    assert people.owner.delete(f"/api/artifacts/{people.shared}/tags/curated").status_code == 200
    assert "mine" in _tags(people.Local, people.members_card)
    # An admin's reach is the shared catalogue, not a member's private card.
    assert people.owner.post(f"/api/artifacts/{people.members_card}/tags/x").status_code == 404


# --- the code after the password cannot be guessed at leisure -------------------------


def _with_totp(Local, user_id: int, password: str = "correct horse battery staple") -> str:
    """Turn two-step sign-in on for this user; returns the authenticator secret."""
    from datetime import UTC, datetime

    from vivatlas import security, twofactor

    secret = twofactor.new_secret()
    with Local() as s:
        u = s.get(User, user_id)
        u.password_hash = security.hash_password(password)
        u.totp_secret_enc = security.encrypt_secret(secret)
        u.totp_enabled_at = datetime.now(UTC)
        s.commit()
    return secret


def _wrong_code(secret: str) -> str:
    import pyotp

    near = {pyotp.TOTP(secret).at(__import__("time").time() + d) for d in (-60, -30, 0, 30, 60)}
    return next(c for c in ("000000", "111111", "222222", "333333", "444444", "555555")
                if c not in near)


def test_wrong_codes_lock_the_account_like_wrong_passwords(people):
    import pyotp

    from vivatlas.api import app

    secret = _with_totp(people.Local, people.member_id)
    phone = TestClient(app)
    creds = {"email": "mia@x.com", "password": "correct horse battery staple"}
    wrong = _wrong_code(secret)

    statuses = []
    for _ in range(auth.MAX_FAILS):
        # Signing in again with the password between guesses does not buy more guesses.
        ticket = phone.post("/api/ext/login", json=creds).json()["ticket"]
        statuses.append(phone.post("/api/ext/mfa", json={"ticket": ticket, "code": wrong}))
    assert {r.status_code for r in statuses} == {401}
    assert "token" not in statuses[-1].json()

    # Locked now: the right code is refused too, and so is the password step.
    right = pyotp.TOTP(secret).now()
    r = phone.post("/api/ext/mfa", json={"ticket": ticket, "code": right})
    assert r.status_code == 401 and "token" not in r.json()
    assert phone.post("/api/ext/login", json=creds).status_code == 401
    with people.Local() as s:
        assert s.get(User, people.member_id).locked_until is not None


def test_the_web_form_counts_wrong_codes_too(people):
    from vivatlas.api import app

    secret = _with_totp(people.Local, people.member_id)
    wrong = _wrong_code(secret)
    browser = TestClient(app)
    browser.cookies.set(auth.TOTP_TICKET_COOKIE, _ticket(people.Local, people.member_id))
    for _ in range(auth.MAX_FAILS):
        r = browser.post("/login/2fa", data={"code": wrong}, follow_redirects=False)
        assert r.status_code == 200
    with people.Local() as s:
        assert s.get(User, people.member_id).locked_until is not None
    import pyotp

    r = browser.post("/login/2fa", data={"code": pyotp.TOTP(secret).now()}, follow_redirects=False)
    assert r.status_code == 200 and auth.COOKIE_NAME not in r.cookies


def _ticket(Local, user_id: int) -> str:
    with Local() as s:
        return auth.make_totp_ticket_token(s.get(User, user_id))


def test_a_right_code_signs_in_and_clears_the_count(people):
    import pyotp

    from vivatlas.api import app

    secret = _with_totp(people.Local, people.member_id)
    phone = TestClient(app)
    creds = {"email": "mia@x.com", "password": "correct horse battery staple"}
    ticket = phone.post("/api/ext/login", json=creds).json()["ticket"]
    for _ in range(3):
        phone.post("/api/ext/mfa", json={"ticket": ticket, "code": _wrong_code(secret)})
    r = phone.post("/api/ext/mfa", json={"ticket": ticket, "code": pyotp.TOTP(secret).now()})
    assert r.status_code == 200 and r.json()["token"]
    with people.Local() as s:
        u = s.get(User, people.member_id)
        assert u.failed_logins == 0 and u.locked_until is None


# --- an assistant's access ends with the account's ------------------------------------


def _assistant(user_id: int):
    """Tokens as an assistant holds them after the consent page."""
    from vivatlas import mcp_oauth

    return mcp_oauth.provider._issue("claude", str(user_id), ["vivatlas"])


async def _works(tok) -> tuple[bool, bool]:
    """(the access token is accepted, the refresh token is accepted)"""
    from vivatlas import mcp_oauth

    client = SimpleNamespace(client_id="claude")
    access = await mcp_oauth.provider.load_access_token(tok.access_token)
    refresh = await mcp_oauth.provider.load_refresh_token(client, tok.refresh_token)
    return access is not None, refresh is not None


async def test_disabling_a_person_stops_their_assistants(people):
    tok = _assistant(people.member_id)
    assert await _works(tok) == (True, True)

    r = people.owner.post(f"/admin/users/{people.member_id}/toggle", follow_redirects=False)
    assert r.status_code == 303
    assert await _works(tok) == (False, False)

    # Enabled again, the person signs in again and connects again: what was cut
    # off does not come back to life.
    people.owner.post(f"/admin/users/{people.member_id}/toggle", follow_redirects=False)
    assert await _works(tok) == (False, False)


async def test_a_token_is_refused_the_moment_its_account_is_off(people):
    """Not only when someone remembered to revoke it: the account is looked at on
    every use."""
    tok = _assistant(people.member_id)
    with people.Local() as s:
        s.get(User, people.member_id).is_active = False
        s.commit()
    assert await _works(tok) == (False, False)


async def test_a_new_password_disconnects_assistants(people):
    mine, others = _assistant(people.member_id), _assistant(people.owner_id)
    with people.Local() as s:
        reset = auth.make_reset_token(s.get(User, people.member_id))
    new = "a long new passphrase 2026"
    r = TestClient(people.member.app).post(
        "/reset", data={"token": reset, "password": new, "password2": new}
    )
    assert r.status_code == 200
    assert await _works(mine) == (False, False)
    assert await _works(others) == (True, True)  # only that person's
    # The browser that was signed in is out too.
    assert people.member.get("/api/tags", follow_redirects=False).status_code in (303, 307, 401)


# --- an admin the owner promoted is not the owner ---------------------------------------


@pytest.fixture
def staff(people):
    """`people`, plus an admin the owner promoted."""
    admin_id = _user(people.Local, "adam@x.com", is_admin=True)
    people.admin_id = admin_id
    people.admin = _sign_in(people.Local, admin_id)
    return people


def test_a_promoted_admin_cannot_take_the_owners_account(staff):
    for action in ("reset", "toggle", "delete"):
        r = staff.admin.post(f"/admin/users/{staff.owner_id}/{action}", follow_redirects=False)
        assert r.status_code == 403, action
        assert "reset?token=" not in r.text
    with staff.Local() as s:
        owner = s.get(User, staff.owner_id)
        assert owner is not None and owner.is_active
    assert staff.owner.get("/admin").status_code == 200  # still signed in


def test_a_promoted_admin_still_looks_after_members(staff):
    r = staff.admin.post(f"/admin/users/{staff.member_id}/reset")
    assert r.status_code == 200 and "reset?token=" in r.text
    r = staff.admin.post(f"/admin/users/{staff.member_id}/toggle", follow_redirects=False)
    assert r.status_code == 303
    with staff.Local() as s:
        assert s.get(User, staff.member_id).is_active is False


def test_owners_still_manage_each_other(staff):
    second = _user(staff.Local, "olga@x.com", is_owner=True)
    r = staff.owner.post(f"/admin/users/{second}/reset")
    assert r.status_code == 200 and "reset?token=" in r.text
    r = staff.owner.post(f"/admin/users/{second}/toggle", follow_redirects=False)
    assert r.status_code == 303


def test_a_promoted_admin_cannot_send_the_saved_token_elsewhere(staff, monkeypatch):
    from vivatlas import runtime_settings as rs
    from vivatlas.config import settings

    for attr, _secret in rs._CONFIG_MAP.values():
        monkeypatch.setattr(settings, attr, "")
    monkeypatch.setattr(rs, "_env_defaults", {})
    r = staff.owner.post("/admin/config", data={"gitea_url": "https://git.example.com",
                                                 "gitea_token": "owner-typed-token",
                                                 "github_user": "", "github_token": ""})
    assert r.status_code == 200 and settings.gitea_token == "owner-typed-token"

    r = staff.admin.post("/admin/config", data={"gitea_url": "https://evil.example",
                                                 "gitea_token": "", "github_user": "",
                                                 "github_token": ""})
    assert r.status_code == 200
    assert settings.gitea_url == "https://evil.example" and settings.gitea_token == ""
    assert "different server" in r.text
    assert "owner-typed-token" not in r.text


# --- every answer carries the browser's instructions ---------------------------------


def test_pages_are_not_shown_inside_another_site(people):
    r = people.owner.get("/")
    assert r.status_code == 200
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "same-origin"
    # The catalogue's own modal window is a frame of the same site, so "self" stays.
    assert r.headers["x-frame-options"] == "SAMEORIGIN"
    assert "frame-ancestors 'self'" in r.headers["content-security-policy"]


def test_the_headers_are_on_api_answers_and_redirects_too(people):
    api = people.owner.get("/api/tags")
    assert api.headers["x-content-type-options"] == "nosniff"
    anonymous = TestClient(people.owner.app).get("/", follow_redirects=False)
    assert anonymous.status_code in (302, 303, 307)
    assert anonymous.headers["x-frame-options"] == "SAMEORIGIN"


def test_the_consent_page_is_never_framed_at_all(people):
    r = people.owner.get("/mcp/consent?req=nothing", follow_redirects=False)
    assert r.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    # The sign-in page may appear in our own modal window, and nowhere else.
    login = people.owner.get("/login", follow_redirects=False)
    assert login.headers["x-frame-options"] == "SAMEORIGIN"


def test_https_is_remembered_only_when_the_visitor_came_over_https(people):
    plain = people.owner.get("/")
    assert "strict-transport-security" not in plain.headers
    behind_proxy = people.owner.get("/", headers={"X-Forwarded-Proto": "https"})
    assert behind_proxy.headers["strict-transport-security"].startswith("max-age=")


def test_the_session_cookie_is_secure_behind_a_tls_proxy(people):
    """The proxy ends TLS, the request arrives as http, and TRUSTED_PROXIES is not
    set: the cookie must still never travel over plain http."""
    def cookie(headers: dict) -> str:
        req = SimpleNamespace(cookies={}, headers={"user-agent": "t", **headers},
                              url=SimpleNamespace(scheme="http"),
                              client=SimpleNamespace(host="1.2.3.4"))
        resp = Response()
        with people.Local() as s:
            auth.open_session(s, s.get(User, people.member_id), req, resp)
            s.commit()
        return resp.headers["set-cookie"].lower()

    assert "secure" in cookie({"x-forwarded-proto": "https"})
    assert "secure" in cookie({"x-forwarded-proto": "https, http"})
    assert "secure" not in cookie({})  # a plain-http LAN install keeps working


# --- a change is taken only from our own pages ----------------------------------------


@pytest.mark.parametrize("site_says", ["cross-site", "same-site"])
def test_another_site_cannot_act_with_your_cookie(people, site_says):
    """A page on a neighbouring subdomain is "same-site": the cookie rides along,
    SameSite=Lax does not stop it, and before this check the request was obeyed."""
    before = _tags(people.Local, people.members_card)
    r = people.member.post(
        f"/api/artifacts/{people.members_card}/tags/planted",
        headers={"Sec-Fetch-Site": site_says, "Origin": "https://demo.example.com"},
    )
    assert r.status_code == 403 and "another site" in r.json()["detail"]
    assert _tags(people.Local, people.members_card) == before


def test_another_site_cannot_press_allow_on_the_consent_page(people):
    from vivatlas import mcp_oauth

    req_id = _pending_consent("https://attacker.example/cb")
    r = people.member.post(
        "/mcp/consent",
        data={"req": req_id, "decision": "allow"},
        headers={"Sec-Fetch-Site": "same-site", "Origin": "https://demo.example.com"},
        follow_redirects=False,
    )
    assert r.status_code == 403
    assert mcp_oauth.pending_authorization(req_id) is not None  # nothing was granted
    assert not mcp_oauth._CODES


@pytest.mark.parametrize(
    "headers",
    [
        {},                                                   # plain http, old browsers, programs
        {"Sec-Fetch-Site": "same-origin"},                    # our own pages
        {"Sec-Fetch-Site": "none"},                           # typed or bookmarked
        {"Sec-Fetch-Site": "cross-site", "Origin": "chrome-extension://abcdefgh"},   # the clipper
        {"Sec-Fetch-Site": "cross-site", "Origin": "moz-extension://1234-5678"},
    ],
)
def test_our_own_pages_and_the_clipper_still_work(people, headers):
    r = people.member.post(f"/api/artifacts/{people.members_card}/tags/kept", headers=headers)
    assert r.status_code < 400, r.text
    assert "kept" in _tags(people.Local, people.members_card)


def test_a_token_in_a_header_is_not_a_cookie(people):
    """The phone app and the clipper send the session as a Bearer token. No other
    site can add that header, so where the request came from does not matter."""
    token = people.member.cookies.get(auth.COOKIE_NAME)
    bare = TestClient(people.member.app)
    r = bare.post(
        f"/api/artifacts/{people.members_card}/tags/by-token",
        headers={"Authorization": f"Bearer {token}", "Sec-Fetch-Site": "cross-site"},
    )
    assert r.status_code < 400, r.text


def test_reading_is_never_refused(people):
    r = people.member.get("/", headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 200  # a link from another site opens VIVATLAS as usual


def test_an_oversized_request_is_refused_before_it_is_read(people):
    from vivatlas import webguard

    r = people.member.post(
        "/api/ext/add",
        content=b"{}",
        headers={"Content-Length": str(webguard.MAX_REQUEST_BYTES + 1),
                 "Content-Type": "application/json"},
    )
    assert r.status_code == 413


# --- the consent page says where the access goes ---------------------------------------


def _pending_consent(redirect_uri: str, name: str = "Claude") -> str:
    """An assistant that registered itself under `name` and now asks for access."""
    import json
    import time

    from vivatlas import mcp_oauth, security
    from vivatlas.db import session_scope
    from vivatlas.models import OAuthClient

    client_id = "c-" + security.new_token()[:8]
    with session_scope() as s:
        s.add(OAuthClient(
            client_id=client_id,
            info_json=json.dumps(
                {"client_id": client_id, "client_name": name, "redirect_uris": [redirect_uri]}
            ),
        ))
    req_id = security.new_token()
    params = SimpleNamespace(redirect_uri=redirect_uri, state="s", scopes=["vivatlas"],
                             code_challenge="x", redirect_uri_provided_explicitly=True)
    mcp_oauth._PENDING[req_id] = (client_id, params, time.time())
    return req_id


def test_the_consent_page_shows_where_the_access_goes(people):
    """Anyone can register an app called "Claude". The address the access is handed
    to is the part they cannot dress up, so the page shows it."""
    req_id = _pending_consent("https://attacker.example/cb?x=1", name="Claude")
    page = people.member.get(f"/mcp/consent?req={req_id}").text
    assert "Claude" in page
    assert "attacker.example" in page
    assert "calls itself" in page


@pytest.mark.parametrize(
    ("redirect", "shown"),
    [
        ("https://claude.ai/api/mcp/auth_callback", "claude.ai"),
        ("http://localhost:33418/callback", "localhost (a program on this computer)"),
        ("http://127.0.0.1:8123/cb", "127.0.0.1 (a program on this computer)"),
        ("cursor://anysphere.cursor-mcp/oauth?x=1", "cursor://anysphere.cursor-mcp/oauth"),
        ("https://user:pw@claude.ai.evil.example/cb", "claude.ai.evil.example"),
        ("app://claude.ai/cb", "app://claude.ai/cb"),
    ],
)
def test_the_destination_is_the_host_not_what_the_address_pretends(redirect, shown):
    from vivatlas.mcp_web import _destination

    assert _destination(redirect) == shown


# --- "return to" never leaves the site ---------------------------------------------------


@pytest.mark.parametrize(
    "target",
    ["//evil.example", "/\\evil.example", "/\\/evil.example", "https://evil.example",
     "evil.example", "/ok\nSet-Cookie: x=1", "", None],
)
def test_a_return_address_off_the_site_is_dropped(target):
    from vivatlas.links import local_path

    assert local_path(target, "/home") == "/home"


def test_a_return_address_on_the_site_is_kept():
    from vivatlas.links import local_path

    assert local_path("/mcp/consent?req=abc") == "/mcp/consent?req=abc"
    assert local_path("/admin#users") == "/admin#users"


def test_the_language_switch_does_not_send_you_elsewhere(people):
    r = people.owner.get("/lang/en", params={"next": "/\\evil.example"}, follow_redirects=False)
    assert r.headers["location"] == "/"
