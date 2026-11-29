"""Links and link cards: what a person saves stays theirs, and only a web address
is ever stored or shown as a link.

Two holes these tests keep closed:

  - a card saved from a link was keyed by the link alone, so a second person saving
    the same link took over the first person's card (owner, privacy and all);
  - `javascript:...` was accepted as a link (from the Add form, the extension, an
    assistant, or a Git host a person connected) and rendered as an `href`.
"""

import asyncio

import pytest
from sqlalchemy import select

from tests.test_ext_api import _drain_captures, capture_db  # noqa: F401
from tests.test_reviews import site  # noqa: F401
from vivatlas import captures, web
from vivatlas.config import settings
from vivatlas.links import is_web_link, safe_link
from vivatlas.models import Artifact, CaptureJob, Repository, Source, User
from vivatlas.providers.base import RepoRef
from vivatlas.scanner import _new_row, _update_row
from vivatlas.upstream import detect_from_mirror
from vivatlas.web import ext_capture

# --- which addresses are links --------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/a?b=1#c",
        "http://10.0.0.5:3000/o/r",
        "HTTPS://Example.com",
        "  https://example.com/x  ",
    ],
)
def test_web_addresses_are_links(url):
    assert safe_link(url) == url.strip()
    assert is_web_link(url)


@pytest.mark.parametrize(
    "url",
    [
        "",
        None,
        42,
        "javascript:alert(1)",
        "JaVaScRiPt:alert(1)",
        " javascript:alert(1)",
        "java\tscript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox(1)",
        "file:///etc/passwd",
        "chrome://settings",
        "//example.com/x",
        "/relative",
        "example.com",
        "https://",
        "https:///nohost",
        "https://exa\nmple.com",
        "javascript://github.com/a/b%0aalert(1)",
    ],
)
def test_everything_else_is_not_a_link(url):
    assert safe_link(url) == ""
    assert not is_web_link(url)


# --- a saved link belongs to whoever saved it -----------------------------------


def _second_user(Local) -> int:
    with Local() as s:
        u = User(email="c@x.com", display_name="C", password_hash="h")
        s.add(u)
        s.commit()
        return u.id


def test_two_people_saving_one_link_get_a_card_each(capture_db):  # noqa: F811
    Local, alice = capture_db
    mallory = _second_user(Local)
    url = "https://example.com/private-notes"
    with Local() as s:
        a1 = web._link_card(s, alice, url, "Alice's", "", "alice's own words")
        s.commit()
    with Local() as s:
        a2 = web._link_card(s, mallory, url, "Mallory's", "", "mallory's words")
        s.commit()
    assert a1 != a2
    with Local() as s:
        first, second = s.get(Artifact, a1), s.get(Artifact, a2)
        assert first.owner_user_id == alice and first.name == "Alice's"
        assert first.doc_text == "alice's own words" and first.shared is False
        assert second.owner_user_id == mallory and second.doc_text == "mallory's words"


def test_saving_your_own_link_again_updates_your_card(capture_db):  # noqa: F811
    Local, alice = capture_db
    url = "https://example.com/again"
    with Local() as s:
        a1 = web._link_card(s, alice, url, "One", "", "t")
        s.commit()
    with Local() as s:
        a2 = web._link_card(s, alice, url, "Two", "", "t")
        s.commit()
    assert a1 == a2
    with Local() as s:
        assert s.get(Artifact, a1).name == "Two"
        assert len(s.scalars(select(Artifact)).all()) == 1


def _legacy_card(Local, url: str, owner: int) -> int:
    """A card keyed the old way, by the link alone, as releases up to 1.0.18 wrote it."""
    import hashlib

    with Local() as s:
        src = web.get_or_create_source(s, "draft", "", "Drafts")
        ext = "draft-" + hashlib.md5(url.encode()).hexdigest()[:16]  # noqa: S324
        repo = Repository(source_id=src.id, external_id=ext, owner="example.com", name="old",
                          default_branch="", html_url="", original_url=url)
        s.add(repo)
        s.flush()
        art = Artifact(repository_id=repo.id, name="old", artifact_type="page", confidence=0.0,
                       owner_user_id=owner, shared=False, doc_text="kept from before")
        s.add(art)
        s.commit()
        return art.id


def test_an_old_card_is_reused_by_its_owner_only(capture_db):  # noqa: F811
    Local, alice = capture_db
    mallory = _second_user(Local)
    url = "https://example.com/legacy"
    old = _legacy_card(Local, url, alice)

    with Local() as s:
        theirs = web._link_card(s, mallory, url, "Mine now?", "", "x")
        s.commit()
    assert theirs != old
    with Local() as s:
        art = s.get(Artifact, old)
        assert art.owner_user_id == alice and art.name == "old"
        assert art.doc_text == "kept from before"

    with Local() as s:
        again = web._link_card(s, alice, url, "Renamed", "", "x")
        s.commit()
    assert again == old


async def test_a_capture_cannot_take_over_or_publish_another_persons_card(capture_db):  # noqa: F811
    Local, alice = capture_db
    mallory = _second_user(Local)
    url = "https://example.com/secret"
    await ext_capture(url, "Secret", "alice's private text", alice, shared=False)
    await _drain_captures()
    await ext_capture(url, "Taken", "", mallory, shared=True)
    await _drain_captures()
    with Local() as s:
        cards = s.scalars(select(Artifact).order_by(Artifact.id)).all()
        assert len(cards) == 2
        assert cards[0].owner_user_id == alice and cards[0].shared is False
        assert cards[0].name == "Secret" and "alice's private text" in cards[0].doc_text
        assert cards[1].owner_user_id == mallory
        assert "alice's private text" not in (cards[1].doc_text or "")


# --- nothing but a web address is saved as a link --------------------------------


def test_the_add_form_refuses_a_script_link(site):  # noqa: F811
    client, Local, _ids = site
    r = client.post(
        "/add/link",
        data={"url": "javascript:alert(document.cookie)", "name": "x", "zone": "shared"},
        follow_redirects=False,
    )
    assert r.status_code == 200
    assert "not a web link" in r.text
    with Local() as s:
        assert s.scalars(select(CaptureJob)).all() == []


def test_the_extension_api_refuses_a_script_link(site):  # noqa: F811
    client, Local, _ids = site
    r = client.post("/api/ext/add", json={"url": "javascript:alert(1)", "title": "x", "text": "y"})
    assert r.status_code == 400 and r.json()["ok"] is False
    with Local() as s:
        assert s.scalars(select(CaptureJob)).all() == []


def test_the_queue_itself_never_holds_a_script_link(capture_db):  # noqa: F811
    Local, uid = capture_db
    asyncio.run(captures.enqueue(url="javascript:alert(1)", title="t", text="x", user_id=uid))
    with Local() as s:
        assert s.scalar(select(CaptureJob)).url == ""


def test_a_card_never_stores_a_script_link(capture_db):  # noqa: F811
    Local, uid = capture_db
    with Local() as s:
        aid = web._link_card(s, uid, "javascript:alert(1)", "X", "", "text")
        s.commit()
    with Local() as s:
        assert s.get(Artifact, aid).repository.original_url == ""


# --- a Git host's own answers are not trusted either ------------------------------


def _ref(**kw) -> RepoRef:
    base = dict(external_id="7", owner="o", name="r", default_branch="main", description="",
                html_url="https://git.example.com/o/r", clone_url="", size_kb=1, is_private=False,
                is_archived=False, is_empty=False, original_url="")
    base.update(kw)
    return RepoRef(**base)


def test_the_scanner_drops_script_links_from_a_host():
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    bad = _ref(html_url="javascript:alert(1)", original_url="javascript:alert(2)//github.com/a/b")
    row = _new_row(1, bad, now)
    assert row.html_url == "" and row.original_url == ""

    row = _new_row(1, _ref(original_url="https://github.com/a/b"), now)
    assert row.html_url == "https://git.example.com/o/r"
    assert row.original_url == "https://github.com/a/b"
    _update_row(row, bad, now)
    assert row.html_url == "" and row.original_url == ""


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)//github.com/a/b",
        "https://evil.example/github.com/a/b",
        "https://notgithub.com/a/b",
        "data:text/html,github.com/a/b",
    ],
)
def test_a_mirror_address_must_really_be_github(url):
    assert detect_from_mirror(url) is None


def test_the_mirror_link_is_rebuilt_not_copied():
    ref = detect_from_mirror("git@github.com:Onflow-AI/Avenir-UX.git")
    assert ref is not None and ref.repo == "Onflow-AI/Avenir-UX"
    assert ref.url == "https://github.com/Onflow-AI/Avenir-UX"


def test_the_card_page_renders_no_script_link(site, monkeypatch):  # noqa: F811
    """Rows written before the check (or by hand) are harmless too: the page shows a
    stored address as a link only if it is a web address."""
    client, Local, (aid, _rid) = site
    monkeypatch.setattr(settings, "google_api_key", "")
    with Local() as s:
        art = s.get(Artifact, aid)
        art.repository.html_url = "javascript:alert('html')"
        art.repository.original_url = "javascript:alert('orig')"
        s.commit()
    page = client.get(f"/a/{aid}").text
    assert "javascript:alert" not in page

    with Local() as s:
        art = s.get(Artifact, aid)
        art.repository.html_url = "https://git.example.com/o/tool"
        art.repository.original_url = "https://example.com/where-it-came-from"
        s.commit()
    page = client.get(f"/a/{aid}").text
    assert 'href="https://example.com/where-it-came-from"' in page
    assert 'href="https://git.example.com/o/tool"' in page


def test_sources_exist_for_the_tests_above(capture_db):  # noqa: F811
    # get_or_create_source is what _legacy_card leans on; keep it honest.
    Local, _uid = capture_db
    with Local() as s:
        src = web.get_or_create_source(s, "draft", "", "Drafts")
        s.commit()
        assert s.get(Source, src.id).kind == "draft"
