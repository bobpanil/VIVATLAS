"""Found sources and card links: the MCP add_source and link_cards tools and the card
page's "Sources found" and "Related cards" blocks.

Both are written by an AI agent that has just read untrusted pages, so the server
checks every field the same way for everyone, never opens a found link, and the page
shows them escaped. A link between cards shows on each card only to someone who may
see the other one.
"""

import json

import pytest
from sqlalchemy import func, select

from tests.test_reviews import as_user, call, site, world  # noqa: F401
from vivatlas import found_sources as fs
from vivatlas.models import Artifact, ArtifactSource, CardLink, User

# --- add_source --------------------------------------------------------------


async def test_owner_adds_a_source_and_the_same_link_again_updates_it(world, monkeypatch):  # noqa: F811
    session, cards = world
    as_user(monkeypatch, 1)
    aid = cards["shared"].id
    d = await call(
        "add_source",
        {"artifact_id": aid, "url": "HTTPS://GitHub.com/o/tool", "kind": "repo",
         "note": "The repo the reel shows.", "confidence": 0.8},
    )
    assert d["ok"] and d["created"] is True
    # Scheme and host are lower-cased, the path is kept as given.
    assert d["url"] == "https://github.com/o/tool"
    assert d["kind"] == "repo" and d["confidence"] == 0.8 and d["by"] == "Boris"
    assert d["via"] == "Claude <b>Code</b>"
    d2 = await call(
        "add_source",
        {"artifact_id": aid, "url": "https://github.com/o/tool", "kind": "docs",
         "confidence": 0.4},
    )
    assert d2["created"] is False and d2["kind"] == "docs" and d2["note"] == ""
    assert session.scalar(select(func.count()).select_from(ArtifactSource)) == 1
    # The card's own link and text are untouched.
    a = session.get(Artifact, aid)
    assert a.repository.html_url == "https://git.example.com/o/shared"
    assert a.summary_short == "shared card"


async def test_sources_show_in_card_details(world, monkeypatch):  # noqa: F811
    _s, cards = world
    as_user(monkeypatch, 1)
    aid = cards["shared"].id
    await call("add_source", {"artifact_id": aid, "url": "https://a.example/x", "confidence": 0.3})
    await call("add_source", {"artifact_id": aid, "url": "https://b.example/y", "confidence": 0.9})
    card = await call("get_artifact", {"artifact_id": aid})
    assert [s["url"] for s in card["sources"]] == ["https://b.example/y", "https://a.example/x"]
    assert card["source_url"] == "https://git.example.com/o/shared"


@pytest.mark.parametrize(
    "url, needle",
    [
        ("", "url is required"),
        ("javascript:alert(1)", "http:// or https://"),
        ("data:text/html,hi", "http:// or https://"),
        ("ftp://x.example/a", "http:// or https://"),
        ("//x.example/a", "http:// or https://"),
        ("https://user:pw@x.example/", "user name or password"),
        ("https://x.example@evil.example/", "user name or password"),
        ("https:///path", "no host"),
        ("https://x.example:99999/", "bad port"),
        ("https://x.example/a b", "spaces or control"),
        ("https://x.example/‮gnp.exe", "spaces or control"),
        ("https://x.example/\x00", "spaces or control"),
        ("https://x.example/" + "a" * 2048, "longer than 2048"),
    ],
)
def test_bad_links_are_refused(url, needle):
    with pytest.raises(fs.SourceError, match=needle):
        fs.clean_url(url)


def test_a_look_alike_host_is_kept_in_its_xn_form():
    # A Cyrillic "і" in place of the Latin "i": stored in the form that shows it.
    assert fs.clean_url("https://g\u0456thub.com/o/t") == "https://xn--gthub-n2e.com/o/t"


@pytest.mark.parametrize(
    "args, needle",
    [
        ({"kind": "exploit"}, "kind must be one of"),
        ({"confidence": 1.5}, "from 0 to 1"),
        ({"confidence": -0.1}, "from 0 to 1"),
        ({"confidence": float("nan")}, "from 0 to 1"),
        ({"note": "x" * 501}, "limit is 500"),
    ],
)
async def test_bad_sources_are_refused_with_a_reason(world, monkeypatch, args, needle):  # noqa: F811
    session, cards = world
    as_user(monkeypatch, 1)
    d = await call(
        "add_source", {"artifact_id": cards["shared"].id, "url": "https://x.example/", **args}
    )
    assert needle in d["error"]
    assert session.scalar(select(func.count()).select_from(ArtifactSource)) == 0


async def test_a_card_holds_at_most_twenty_sources(world, monkeypatch):  # noqa: F811
    _s, cards = world
    as_user(monkeypatch, 1)
    aid = cards["shared"].id
    for i in range(fs.PER_CARD_MAX):
        d = await call("add_source", {"artifact_id": aid, "url": f"https://x.example/{i}"})
        assert d["ok"], d
    d = await call("add_source", {"artifact_id": aid, "url": "https://x.example/one-more"})
    assert "already has 20" in d["error"]
    # Updating one already there still works.
    d = await call("add_source", {"artifact_id": aid, "url": "https://x.example/3", "kind": "docs"})
    assert d["ok"] and d["created"] is False


async def test_who_may_add_sources_where(world, monkeypatch):  # noqa: F811
    _s, cards = world
    as_user(monkeypatch, 2)  # a plain member
    url = {"url": "https://x.example/"}
    d = await call("add_source", {"artifact_id": cards["shared"].id, **url})
    assert d["error"] == "not allowed to add sources to this card"
    d = await call("add_source", {"artifact_id": cards["boris"].id, **url})
    assert "not found" in d["error"]
    d = await call("add_source", {"artifact_id": cards["mia"].id, **url})
    assert d["ok"]
    as_user(monkeypatch, None)
    with pytest.raises(Exception, match="Sign in first"):  # noqa: B017 - FastMCP wraps it
        await call("add_source", {"artifact_id": cards["shared"].id, **url})


# --- link_cards ----------------------------------------------------------------


async def test_link_two_cards_and_read_it_from_both_sides(world, monkeypatch):  # noqa: F811
    session, cards = world
    as_user(monkeypatch, 1)
    tool, reel = cards["shared"].id, cards["boris"].id
    d = await call("link_cards", {"from_id": tool, "to_id": reel, "relation": "found_in"})
    assert d["ok"] and d["created"] is True
    again = await call("link_cards", {"from_id": tool, "to_id": reel, "relation": "found_in"})
    assert again["created"] is False
    a = await call("get_artifact", {"artifact_id": tool})
    b = await call("get_artifact", {"artifact_id": reel})
    assert [(x["relation"], x["direction"], x["card_id"]) for x in a["links"]] == [
        ("found_in", "out", reel)
    ]
    assert [(x["relation"], x["direction"], x["card_id"]) for x in b["links"]] == [
        ("found_in", "in", tool)
    ]
    assert session.scalar(select(func.count()).select_from(CardLink)) == 1


async def test_symmetric_links_are_stored_once_whichever_way_round(world, monkeypatch):  # noqa: F811
    session, cards = world
    as_user(monkeypatch, 1)
    lo, hi = sorted((cards["shared"].id, cards["boris"].id))
    await call("link_cards", {"from_id": hi, "to_id": lo, "relation": "same_as"})
    d = await call("link_cards", {"from_id": lo, "to_id": hi, "relation": "same_as"})
    assert d["created"] is False and (d["from_id"], d["to_id"]) == (lo, hi)
    gone = await call(
        "link_cards", {"from_id": hi, "to_id": lo, "relation": "same_as", "op": "remove"}
    )
    assert gone["removed"] is True
    assert session.scalar(select(func.count()).select_from(CardLink)) == 0


async def test_bad_links_between_cards_are_refused(world, monkeypatch):  # noqa: F811
    _s, cards = world
    as_user(monkeypatch, 1)
    aid = cards["shared"].id
    d = await call("link_cards", {"from_id": aid, "to_id": aid, "relation": "same_as"})
    assert "itself" in d["error"]
    d = await call("link_cards", {"from_id": aid, "to_id": cards["boris"].id, "relation": "owns"})
    assert "relation must be one of" in d["error"]
    d = await call(
        "link_cards",
        {"from_id": aid, "to_id": cards["boris"].id, "relation": "same_as", "op": "swap"},
    )
    assert "op must be" in d["error"]
    # Someone else's private card can't be linked, and isn't confirmed to exist.
    d = await call("link_cards", {"from_id": aid, "to_id": cards["mia"].id, "relation": "same_as"})
    assert d["error"] == f"card {cards['mia'].id} not found"


async def test_a_link_to_a_private_card_is_hidden_from_everyone_else(world, monkeypatch):  # noqa: F811
    _s, cards = world
    # Boris (an admin) links the shared card to his own private one.
    as_user(monkeypatch, 1)
    await call(
        "link_cards",
        {"from_id": cards["shared"].id, "to_id": cards["boris"].id, "relation": "found_in"},
    )
    as_user(monkeypatch, 2)
    seen_by_mia = await call("get_artifact", {"artifact_id": cards["shared"].id})
    assert seen_by_mia["links"] == []
    as_user(monkeypatch, 1)
    seen_by_boris = await call("get_artifact", {"artifact_id": cards["shared"].id})
    assert [x["card_id"] for x in seen_by_boris["links"]] == [cards["boris"].id]


async def test_a_member_may_link_only_cards_they_could_review(world, monkeypatch):  # noqa: F811
    _s, cards = world
    as_user(monkeypatch, 2)
    d = await call(
        "link_cards",
        {"from_id": cards["mia"].id, "to_id": cards["shared"].id, "relation": "found_in"},
    )
    assert d["error"] == f"not allowed to link card {cards['shared'].id}"


# --- the card page -------------------------------------------------------------


def _seed_page(Local, aid):
    """A found source with markup in it, and a second card linked both ways: one the
    viewer may see and one private to someone else."""
    from vivatlas.models import Repository

    with Local() as s:
        owner = s.scalar(select(User).where(User.email == "o@x.com"))
        other = User(email="z@x.com", display_name="Zed", password_hash="h")
        s.add(other)
        s.flush()
        art = s.get(Artifact, aid)
        made = {}
        for key, owner_id, shared in (("reel", owner.id, False), ("secret", other.id, False)):
            repo = Repository(source_id=art.repository.source_id, external_id=key, owner="o",
                              name=key, default_branch="main")
            s.add(repo)
            s.flush()
            card = Artifact(repository_id=repo.id, name=f"{key}-card", artifact_type="skill",
                            confidence=0.9, owner_user_id=owner_id, shared=shared)
            s.add(card)
            s.flush()
            made[key] = card.id
        src = ArtifactSource(
            artifact_id=aid, url="https://github.com/o/tool?a=1&b=2", kind="repo",
            note="<script>alert(3)</script>", confidence=0.75, author_user_id=owner.id,
            via="<i>scout</i>",
        )
        s.add(src)
        s.add_all([
            CardLink(from_id=aid, to_id=made["reel"], relation="found_in",
                     author_user_id=owner.id, via="scout"),
            CardLink(from_id=aid, to_id=made["secret"], relation="same_as",
                     author_user_id=other.id),
        ])
        s.commit()
        return src.id, made


def test_card_page_shows_sources_and_related_cards_safely(site):  # noqa: F811
    client, Local, (aid, _rid) = site
    _sid, made = _seed_page(Local, aid)
    html = client.get(f"/a/{aid}").text
    assert "art-sources" in html and "art-related" in html
    assert 'href="https://github.com/o/tool?a=1&amp;b=2"' in html
    assert 'rel="nofollow noopener noreferrer ugc"' in html
    assert "<script>alert(3)</script>" not in html and "&lt;script&gt;alert(3)" in html
    assert "<i>scout</i>" not in html
    assert "75% sure" in html
    # The reel is linked and visible to its owner; the other person's private card isn't.
    assert f'href="/a/{made["reel"]}"' in html and "Found in" in html
    assert "secret-card" not in html and f"/a/{made['secret']}" not in html
    # Seen from the reel, the same link reads the other way.
    back = client.get(f"/a/{made['reel']}").text
    assert "Mentions" in back and f'href="/a/{aid}"' in back


def test_owner_removes_a_source_and_a_link(site):  # noqa: F811
    client, Local, (aid, _rid) = site
    sid, made = _seed_page(Local, aid)
    with Local() as s:
        lid = s.scalar(select(CardLink.id).where(CardLink.to_id == made["reel"]))
        hidden_lid = s.scalar(select(CardLink.id).where(CardLink.to_id == made["secret"]))
    r = client.post(f"/artifact/{aid}/source/{sid}/delete", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/a/{aid}"
    r = client.post(f"/artifact/{made['reel']}/link/{lid}/delete", follow_redirects=False)
    assert r.status_code == 303
    # A link to a card this person can't see is answered as not found.
    r = client.post(f"/artifact/{aid}/link/{hidden_lid}/delete", follow_redirects=False)
    assert r.status_code == 404
    # A source id that belongs to another card is not found either.
    r = client.post(f"/artifact/{made['reel']}/source/{sid}/delete", follow_redirects=False)
    assert r.status_code == 404
    with Local() as s:
        assert s.get(ArtifactSource, sid) is None
        assert s.get(CardLink, lid) is None and s.get(CardLink, hidden_lid) is not None


def test_signed_out_visitors_cannot_remove_anything(site):  # noqa: F811
    client, Local, (aid, _rid) = site
    sid, _made = _seed_page(Local, aid)
    client.cookies.clear()
    # The sign-in gate answers before the route does.
    r = client.post(f"/artifact/{aid}/source/{sid}/delete", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    with Local() as s:
        assert s.get(ArtifactSource, sid) is not None


def test_removing_a_card_removes_its_sources_and_links_on_both_sides(site):  # noqa: F811
    client, Local, (aid, _rid) = site
    sid, made = _seed_page(Local, aid)
    r = client.post(f"/artifact/{aid}/delete", follow_redirects=False)
    assert r.status_code == 303, r.status_code
    with Local() as s:
        assert s.get(ArtifactSource, sid) is None
        assert s.scalar(select(func.count()).select_from(CardLink)) == 0
        assert s.get(Artifact, made["reel"]) is not None


def test_live_stamp_moves_when_a_source_is_added(site):  # noqa: F811
    from vivatlas import live

    _client, Local, (aid, _rid) = site
    with Local() as s:
        before = live.stamp(s, None)
        uid = s.scalar(select(User.id))
        s.add(ArtifactSource(artifact_id=aid, url="https://x.example/", author_user_id=uid))
        s.commit()
        assert live.stamp(s, None) != before


def test_get_artifact_answer_is_json_serialisable(world):  # noqa: F811
    session, cards = world
    session.add(ArtifactSource(artifact_id=cards["shared"].id, url="https://x.example/",
                               author_user_id=1))
    session.commit()
    json.dumps(fs.as_dict(fs.for_card(session, cards["shared"].id)[0]))
