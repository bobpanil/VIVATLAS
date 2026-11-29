"""Pages for humans. The API for programs lives in api.py."""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import case, func, or_, select, text
from sqlalchemy import delete as sa_delete
from sqlalchemy import update as sa_update

from vivatlas import auth, cardtext, caticons, catnames, demo, i18n, security
from vivatlas import card_links as cl
from vivatlas import categories as catperm
from vivatlas import changes as ch
from vivatlas import comments as cm
from vivatlas import filters as flt
from vivatlas import found_sources as fs
from vivatlas import purposes as pur
from vivatlas import reviews as rv
from vivatlas.ai import build_embedding_model, build_text_model, search_embedding_model
from vivatlas.archive import read_archive
from vivatlas.config import settings
from vivatlas.db import session_scope
from vivatlas.detector import detect
from vivatlas.embeddings import (
    compute_embedding,
    embed_artifact,
    store_embedding,
    text_hash,
    to_blob,
)
from vivatlas.finder import MAX_MEDIA_BYTES, Finder, fetch_page_meta, looks_like_link
from vivatlas.indexer import _to_ref, index_repository
from vivatlas.links import local_path, safe_link
from vivatlas.models import (
    Artifact,
    ArtifactCategory,
    ArtifactReview,
    ArtifactSource,
    ArtifactTag,
    CardLink,
    Category,
    Change,
    Embedding,
    Favorite,
    RemovedNotice,
    Repository,
    Source,
    Tag,
    TagSuppression,
    UpstreamLink,
)
from vivatlas.providers.gitea import GiteaProvider
from vivatlas.scanner import get_or_create_source, scan_source
from vivatlas.search import Mode, index_artifact_for_words
from vivatlas.search import search as do_search
from vivatlas.summarizer import summarize
from vivatlas.tagger import (
    ai_tags,
    apply_tag_candidates,
    apply_tags,
    derive_tags,
    tag_artifact,
)
from vivatlas.upstream_sync import discover_for_artifact

BASE = Path(__file__).parent
templates = Jinja2Templates(
    directory=str(BASE / "templates"), context_processors=[i18n.template_context]
)
router = APIRouter()
log = logging.getLogger(__name__)

templates.env.globals["caticon"] = caticons.caticon_svg
# type_name / basis_name / status_name / kind_name — language-dependent labels,
# come from i18n.template_context (context_processors) and are taken from the catalogue.
# Here only the neutral change mark (a symbol, language doesn't matter).
templates.env.globals["kind_mark"] = lambda k: ch.KIND_MARKS.get(k, "·")
# `asset('app.css')` (cache-busting ?v=mtime) is provided to every template by
# i18n.template_context, so modals/auth/consent get it too — not just base.html.


def _combine(params: dict, **extra) -> dict:
    """Add something else to the filter set (usually a search query)."""
    out = dict(params)
    out.update({k: v for k, v in extra.items() if v})
    return out


templates.env.filters["combine"] = _combine
# Only an ordinary web address is ever rendered as a link (links.py).
templates.env.filters["weblink"] = safe_link


def author_of(session, artifact: Artifact) -> str:
    """Who made it.

    The owner in Gitea is our organization (design-lib, skills-lib), not the
    author. The real author is the owner of the source repository. No source —
    the author is unknown, and there's no need to lie about it.
    """
    link = session.scalar(select(UpstreamLink).where(UpstreamLink.artifact_id == artifact.id))
    if link and link.upstream_repo and "/" in link.upstream_repo:
        return link.upstream_repo.split("/")[0]
    return ""


def preview_url(artifact: Artifact) -> str | None:
    """Where the card's picture is served from — our own copy, always.

    It used to be built straight from the repository: `<html_url>/raw/branch/<b>/…`,
    which is Gitea's shape and 404s on GitHub, so every GitHub card that had a
    picture showed a broken one instead. Nothing is hot-linked now (see [Preview]
    for why), so the address is simply ours, and the same for every source.

    preview_src rather than the image table: this is called once per card in a
    listing, and asking the database for a picture we are not going to render is
    the sort of query that only shows up when the catalogue is large.
    """
    if not artifact.preview_src:
        return None
    # The image is cached for a day, so the address must change when the picture
    # does — otherwise a card that traded its identicon for a cover keeps showing
    # the identicon until tomorrow, on every browser that has seen it. The source
    # changes whenever the picture does, so a few characters of its hash will do.
    stamp = hashlib.sha1(artifact.preview_src.encode("utf-8")).hexdigest()[:8]
    return f"/preview/{artifact.id}?v={stamp}"


def _counts(session, user_id: int | None = None) -> dict:
    # Count only what's visible to this user: shared plus their own private.
    vis = flt.visible_ids(user_id)
    by_type = session.execute(
        select(Artifact.artifact_type, func.count())
        .where(Artifact.id.in_(vis))
        .group_by(Artifact.artifact_type)
        .order_by(func.count().desc())
    ).all()
    mine = 0
    if user_id is not None:
        mine = (
            session.scalar(
                select(func.count())
                .select_from(Artifact)
                .where(Artifact.owner_user_id == user_id)
            )
            or 0
        )
    # Favourites — for the badge in the panel: as many as the /?fav=1 view shows
    # (visible to this user). An anonymous user has nothing in favourites.
    favorites = 0
    if user_id is not None:
        favorites = (
            session.scalar(
                select(func.count())
                .select_from(Favorite)
                .join(Artifact, Artifact.id == Favorite.artifact_id)
                .where(Favorite.user_id == user_id, Favorite.artifact_id.in_(vis))
            )
            or 0
        )
    return {
        "artifacts": session.scalar(
            select(func.count()).select_from(Artifact).where(Artifact.id.in_(vis))
        )
        or 0,
        "mine": mine,
        "favorites": favorites,
        "tags": session.scalar(select(func.count(func.distinct(ArtifactTag.tag_id)))) or 0,
        "by_type": by_type,
    }


def _fav_ids(session, user_id: int | None) -> set[int]:
    """Which cards this user has added to favourites."""
    if user_id is None:
        return set()
    return set(
        session.scalars(select(Favorite.artifact_id).where(Favorite.user_id == user_id))
    )


@router.get("/lang/{code}")
def set_language(request: Request, code: str, next: str = "/") -> RedirectResponse:
    """Switch the interface language: set a cookie and return to where we came from.
    Open without sign-in — the language is changed on the sign-in page too."""
    dest = local_path(next)
    resp = RedirectResponse(dest, status_code=303)
    i18n.set_lang_cookie(resp, code, secure=auth.is_https(request))
    return resp


@router.get("/", response_class=HTMLResponse)
async def index(
    request: Request,
    q: str = "",
    type: str = "",
    tag: str = "",
    days: str = "",
    status: str = "",
    owner: str = "",
    fav: str = "",
    cat: str = "",
    purpose: str = "",
    zone: str = "",
    sort: str = "",
    dir: str = "",
) -> HTMLResponse:
    # A link pasted into search — searching for it among names is pointless: such
    # text isn't and can't be in the cards. Previously this silently returned
    # nothing. Now we offer what the user actually wanted — to save it.
    link = looks_like_link(q)
    searching = bool(q) and not link

    # Default the catalogue to newest-added, and remember an explicit sort choice in a
    # cookie so it holds across navigations, tabs and windows — no re-picking on return.
    # A search starts in "best match" order; picking another order there sorts the
    # hits by it, for that search only (the remembered order is the catalogue's).
    if sort not in flt.SORTS:
        sort = ""
    if searching:
        chosen_sort = sort or "relevance"
    else:
        if sort == "relevance":
            sort = ""
        chosen_sort = sort or request.cookies.get("vivatlas_sort") or "added"
        if chosen_sort not in flt.SORTS or chosen_sort == "relevance":
            chosen_sort = "added"
    # The direction is remembered per order, not globally: reversing names says nothing
    # about which way you want dates, and one shared setting would have picking a
    # different order silently turn it upside down.
    chosen_dir = dir or request.cookies.get(f"vivatlas_dir_{chosen_sort}") or ""
    if chosen_dir not in ("asc", "desc") or chosen_sort == "relevance":
        chosen_dir = ""
    f = flt.Filters(
        type=type, tag=tag, days=days, status=status, owner=owner, fav=fav, cat=cat,
        purpose=purpose, zone=zone, sort=chosen_sort, dir=chosen_dir,
    )

    model = search_embedding_model() if searching else None
    try:
        with session_scope() as session:
            user_id = getattr(request.state, "user_id", None)
            lang = getattr(request.state, "lang", "en")
            counts = _counts(session, user_id)
            fav_ids = _fav_ids(session, user_id)
            # The "favourites" counter — only over what's visible: hidden and
            # out-of-zone don't count,
            # otherwise the pill shows more than will actually open.
            fav_visible = (
                session.scalar(
                    select(func.count())
                    .select_from(Artifact)
                    .where(Artifact.id.in_(fav_ids), Artifact.id.in_(flt.visible_ids(user_id)))
                )
                or 0
                if fav_ids
                else 0
            )

            if link:
                items = []
            elif q:
                # Search has already picked by meaning — we apply filters to its results,
                # not to the base: otherwise the order by proximity would be lost. The zone is
                # part of apply, so someone else's private items get filtered out in search too.
                hits = await do_search(session, q, model, mode=Mode.BOTH, limit=200)
                allowed = {
                    a
                    for a in session.scalars(
                        flt.apply(select(Artifact.id), f, fav_ids, user_id, session=session)
                    )
                }
                hits = [h for h in hits if h.artifact.id in allowed][:60]
                if f.sort != "relevance":
                    # The best 60 matches, put in the order picked for them.
                    reasons = {h.artifact.id: h.reasons for h in hits}
                    ordered = session.scalars(
                        select(Artifact)
                        .where(Artifact.id.in_(reasons))
                        .order_by(*flt.sort_order(f.sort, f.dir))
                    )
                    items = [
                        _card(session, a, reasons[a.id], fav_ids, lang, user_id)
                        for a in ordered
                    ]
                else:
                    items = [
                        _card(session, h.artifact, h.reasons, fav_ids, lang, user_id)
                        for h in hits
                    ]
            else:
                query = flt.apply(
                    select(Artifact), f, fav_ids, user_id, session=session
                ).order_by(*flt.sort_order(f.sort, f.dir))
                items = [
                    _card(session, a, [], fav_ids, lang, user_id) for a in session.scalars(query)
                ]

            resp = templates.TemplateResponse(
                request,
                "index.html",
                {
                    "items": items,
                    "q": q,
                    "f": f,
                    "counts": counts,
                    "fav_count": fav_visible,
                    "types": flt.type_options(session, user_id),
                    "categories": flt.category_options(session, user_id, lang),
                    "owners": flt.owner_options(session, user_id),
                    "tag_groups": flt.tag_groups(session, user_id=user_id, lang=lang),
                    "purposes": flt.purpose_options(session, user_id, lang),
                    "periods": flt.period_options(session, user_id, lang),
                    "statuses": flt.status_options(session, user_id, lang),
                    "period_names": {k: i18n.label("period", k, lang) for k in flt.PERIODS},
                    "link": link,
                    "nav": "all",
                    "active_cat": f.cat,
                    "scan": scan_progress(user_id),
                    "zone_counts": flt.zone_counts(session, user_id),
                    "removed_notices": _removed_notices(session, user_id),
                },
            )
            if sort and not searching:  # an explicit sort choice — remember it
                resp.set_cookie(
                    "vivatlas_sort", sort, max_age=180 * 24 * 3600, samesite="lax", path="/"
                )
            if dir and not searching:  # …and which way round, kept per order (see above)
                resp.set_cookie(
                    f"vivatlas_dir_{chosen_sort}", dir,
                    max_age=180 * 24 * 3600, samesite="lax", path="/",
                )
            return resp
    finally:
        if model:
            await model.aclose()


@router.post("/favorite/{artifact_id}")
def toggle_favorite(
    request: Request, artifact_id: int, next: Annotated[str, Form()] = "/"
) -> Response:
    """Add a card to favourites or remove it. Favourites are personal, so
    tied to the signed-in user. Returns JSON for the page, a redirect without a script."""
    user_id = getattr(request.state, "user_id", None)
    if user_id is None:
        raise HTTPException(401, i18n.msg(request, "err.login_required"))
    with session_scope() as session:
        art = session.get(Artifact, artifact_id)
        # Visibility — the same as everywhere: you can favourite only what the
        # user is entitled to see. Otherwise a 200/404 reveals the existence of someone else's
        # private card, and its name later leaks through the removal notice.
        mine = art is not None and art.owner_user_id is not None and art.owner_user_id == user_id
        if art is None or not (art.shared or mine):
            raise HTTPException(404, i18n.msg(request, "err.artifact_not_found"))
        row = session.scalar(
            select(Favorite).where(
                Favorite.user_id == user_id, Favorite.artifact_id == artifact_id
            )
        )
        if row is not None:
            session.delete(row)
            now_fav = False
        else:
            session.add(Favorite(user_id=user_id, artifact_id=artifact_id))
            now_fav = True

    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"favorite": now_fav})
    # Without a script: return to where we came from. Internal path only.
    dest = next if next.startswith("/") else "/"
    return RedirectResponse(dest, status_code=303)


@router.get("/scan/status")
def scan_status(request: Request) -> JSONResponse:
    """State of the running scan — for the progress bar on the home page. Polled
    by the page every couple of seconds while collection is underway."""
    user_id = getattr(request.state, "user_id", None)
    prog = scan_progress(user_id)
    return JSONResponse(prog or {"state": "idle"})


@router.post("/scan/dismiss")
def scan_dismiss(request: Request) -> JSONResponse:
    """Close the bar (the user clicked ✕ or saw the result)."""
    clear_scan(getattr(request.state, "user_id", None))
    return JSONResponse({"ok": True})


@router.get("/scan/cards")
def scan_cards(request: Request, after: int = 0) -> JSONResponse:
    """Ready-made markup for cards added after `after` (id greater than it).
    While a scan runs, the home page polls this and inserts new cards one by one,
    without reloading the page; along the way we return a fresh total count for the pill."""
    user_id = getattr(request.state, "user_id", None)
    lang = getattr(request.state, "lang", "en")
    with session_scope() as session:
        fav_ids = _fav_ids(session, user_id)
        arts = session.scalars(
            select(Artifact)
            .where(
                Artifact.id.in_(flt.visible_ids(user_id)),
                Artifact.id > after,
            )
            .order_by(Artifact.id)
        ).all()
        tmpl = templates.get_template("_carditem.html")
        # request is required: the card computes rights (owner/administrator) from
        # request.state. Without it the template raised UndefinedError on every card.
        html = "".join(
            tmpl.render(
                it=_card(session, a, [], fav_ids, lang, user_id), next_path="/", request=request
            )
            for a in arts
        )
        max_id = arts[-1].id if arts else after
        total = _counts(session, user_id)["artifacts"]
    return JSONResponse({"html": html, "total": total, "max_id": max_id, "count": len(arts)})


_CAT_STOP = {"the", "and", "for", "of"}


def _auto_category(session, art: Artifact, user_id: int | None) -> int | None:
    """Automatically pick a PRIVATE folder for a new tool: for which of this user's
    private folders the words from its name appear in the card's text (name,
    description, purpose, tags). Shared (admin) folders we don't touch — a card is
    put there by hand, and a new card is private for now anyway. If we didn't guess or
    there are no private folders — leave it without a folder, the user will move it by dragging."""
    if user_id is None:
        return None
    cats = session.scalars(
        select(Category).where(Category.owner_user_id == user_id)
    ).all()
    if not cats:
        return None

    purpose = pur.detect_for(session, art.id, art.name)[0].label
    tag_slugs = session.scalars(
        select(Tag.slug).join(ArtifactTag).where(ArtifactTag.artifact_id == art.id)
    )
    text = " ".join(
        [art.name or "", art.summary_short or "", purpose, *(s for s in tag_slugs)]
    ).lower()
    # By whole words, not by substring: otherwise "cli" is found in "clickhouse".
    text_words = set(re.split(r"\W+",text))

    best_id, best_score = None, 0
    for c in cats:
        words = [
            w
            for w in re.split(r"\W+",c.name.lower())
            if len(w) >= 3 and w not in _CAT_STOP
        ]
        score = sum(1 for w in words if w in text_words)
        if score > best_score:
            best_id, best_score = c.id, score
    return best_id


def _zone(a: Artifact) -> str:
    """The card's zone: common if it is shared; otherwise private —
    only the owner sees it."""
    return "common" if a.shared else "private"


def _artifact_categories(session, artifact_id: int, user_id: int | None, lang: str) -> list[dict]:
    """The card's folders that THIS user is entitled to see: shared + their own private.
    Someone else's private membership (someone put a shared card into their own private folder)
    we don't show to others. Shared first, then their own private."""
    rows = session.scalars(
        select(Category)
        .join(ArtifactCategory, ArtifactCategory.category_id == Category.id)
        .where(
            ArtifactCategory.artifact_id == artifact_id,
            Category.id.in_(catperm.visible_category_ids(user_id)),
        )
        .order_by(Category.owner_user_id.is_not(None), Category.position, Category.name)
    ).all()
    return [
        {
            "id": c.id,
            "name": catnames.label(c.names_json, c.name, lang),
            "icon": c.icon,
            "color": caticons.category_color(c.id),
            "owned": c.owner_user_id is not None,
        }
        for c in rows
    ]


def _card(
    session,
    a: Artifact,
    reasons: list[str],
    fav_ids: set[int] = frozenset(),
    lang: str = "en",
    user_id: int | None = None,
) -> dict:
    purpose, _score = pur.detect_for(session, a.id, a.name)
    # The tile speaks the reader's language too — a Russian title over English prose
    # reads as a bug. Falls back to what the card was written with.
    tr = cardtext.localized(a, lang)
    return {
        "categories": _artifact_categories(session, a.id, user_id, lang),
        "id": a.id,
        "name": tr["name"],
        "owner": a.repository.owner_label,
        "type": a.artifact_type,
        "summary_short": tr["summary_short"],
        "preview_url": preview_url(a),
        # We copy the link to the SOURCE (where it was taken from), not to the store in Gitea.
        # The source is what we show and what people share. No source — let it be
        # the store, better than nothing.
        "source_url": safe_link(a.repository.original_url) or safe_link(a.repository.html_url),
        "favorite": a.id in fav_ids,
        "zone": _zone(a),
        # Owner and "shared" — so the template decides whether to show the "make shared"
        # / "unshare" / "delete" buttons. The template computes rights from request.state.
        "owner_id": a.owner_user_id,
        "shared": a.shared,
        "is_new": a.is_new,
        "reasons": reasons,
        "author": author_of(session, a),
        "created": a.repository.remote_created_at,
        "updated": a.repository.remote_updated_at,
        "purpose": purpose,
    }


@router.get("/a/{artifact_id}", response_class=HTMLResponse)
def artifact_page(request: Request, artifact_id: int) -> HTMLResponse:
    with session_scope() as session:
        user_id = getattr(request.state, "user_id", None)
        lang = getattr(request.state, "lang", "en")
        a = session.get(Artifact, artifact_id)
        if a is None:
            raise HTTPException(404, i18n.msg(request, "err.artifact_not_found"))
        # Zone: someone else's private items we don't show even by direct link. "Not found",
        # not "forbidden" — no need to confirm that such a card exists.
        # Visible if the card is shared or this user is its owner.
        mine = a.owner_user_id is not None and a.owner_user_id == user_id
        if not (a.shared or mine):
            raise HTTPException(404, i18n.msg(request, "err.artifact_not_found"))

        # Opened means seen: we clear the "new" badge.
        if a.is_new:
            a.is_new = False

        links = session.scalars(
            select(ArtifactTag).where(ArtifactTag.artifact_id == artifact_id)
        ).all()
        # First manual decisions, then rules, then guesses — by descending
        # reliability, not alphabetically.
        order = {"manual": 0, "derived": 1, "ai": 2}
        tags = sorted(
            (
                {
                    "slug": link.tag.slug,
                    "source": link.source,
                    "confidence": link.confidence,
                    "origin": link.origin,
                }
                for link in links
            ),
            key=lambda t: (order.get(t["source"], 9), -t["confidence"], t["slug"]),
        )
        suppressed = [
            {"slug": s.tag.slug}
            for s in session.scalars(
                select(TagSuppression).where(TagSuppression.artifact_id == artifact_id)
            )
        ]
        upstream = session.scalar(
            select(UpstreamLink).where(UpstreamLink.artifact_id == artifact_id)
        )
        # Reviews: someone's verdict on the card, shown apart from the card's own text.
        # The card's owner (or an admin, on a shared card) may remove any of them; an
        # author may always take back their own.
        moderator = mine or (getattr(request.state, "is_admin", False) and a.shared)
        reviews = [
            {
                **rv.as_dict(r),
                "updated": r.updated_at.strftime("%Y-%m-%d") if r.updated_at else "",
                "can_remove": moderator or r.author_user_id == user_id,
            }
            for r in rv.for_card(session, a.id)
        ]
        # Links someone found for the tool, and other cards this one is linked to (only
        # those this viewer may see). Same rule for removing as reviews.
        sources = [
            {
                **fs.as_dict(r),
                "updated": r.updated_at.strftime("%Y-%m-%d") if r.updated_at else "",
                "confidence_pct": round(r.confidence * 100),
                "can_remove": moderator or r.author_user_id == user_id,
            }
            for r in fs.for_card(session, a.id)
        ]
        related = [
            {
                **link,
                "created": link["created"][:10],
                "can_remove": moderator or link["author_user_id"] == user_id,
            }
            for link in cl.for_card(
                session, a.id, set(session.scalars(flt.visible_ids(user_id)))
            )
        ]

        return templates.TemplateResponse(
            request,
            "artifact.html",
            {
                "a": a,
                "reviews": reviews,
                "sources": sources,
                "related": related,
                # The post's pinned and author's comments (a tip, a prompt), as written.
                "author_comments": cm.from_author(cm.loads(a.comments_json)),
                # The card's own words in the reader's language (name included), or
                # what it was written with where there's no translation.
                "tr": cardtext.localized(a, lang),
                "tags": tags,
                "suppressed": suppressed,
                "upstream": upstream,
                "author": author_of(session, a),
                "purpose": pur.detect_for(session, a.id, a.name)[0],
                # For the picker: a card's purpose can be chosen by hand when the
                # guess abstained or read it differently than its owner would.
                "all_purposes": pur.all_purposes(),
                "preview_url": preview_url(a),
                "zone": _zone(a),
                "is_link_card": _is_link_card(a),
                "counts": _counts(session, user_id),
                "categories": flt.category_options(session, user_id, lang),
                # Folders the card currently sits in (visible to this user) —
                # for the "Folders" section on the card page: remove/add.
                "art_categories": _artifact_categories(session, a.id, user_id, lang),
                "art_id": a.id,
                # Whether this card can be put into SHARED folders: only a shared one
                # and only by an administrator — shared folders are configured by
                # them. Private ones —
                # always your own.
                "can_file_shared": a.shared and getattr(request.state, "is_admin", False),
                "active_cat": "",
            },
        )


@router.get("/dev", response_class=HTMLResponse)
def dev_page(request: Request) -> HTMLResponse:
    """A living reference for the design language: colour tokens, fonts, corner radii, buttons,
    fields, icons, cards, menus — on one screen. So the design can be
    "extracted" and kept unified: you edit the set — you check against this."""
    return templates.TemplateResponse(request, "dev.html", {"nav": "dev"})


@router.post("/artifact/{artifact_id}/category")
def set_category(
    request: Request,
    artifact_id: int,
    cat: Annotated[str, Form()] = "",
    op: Annotated[str, Form()] = "add",
    next: Annotated[str, Form()] = "/",
) -> Response:
    """Put a card into a folder (op=add) or take it out (op=remove). Membership is
    many-to-many: one card can be in both a shared folder and private ones.

    Rights: into a SHARED folder it's filed by the card's owner or an administrator, and
    only a shared card; into YOUR OWN PRIVATE folder anyone puts any
    card they're entitled to see; into someone else's private one — not allowed
    (it isn't even visible)."""
    user_id = getattr(request.state, "user_id", None)
    if user_id is None:
        raise HTTPException(401, i18n.msg(request, "err.login_required"))
    with session_scope() as session:
        art = session.get(Artifact, artifact_id)
        # Card visibility: someone else's private items — "not found", so as not to confirm
        # that it exists.
        mine = art is not None and art.owner_user_id is not None and art.owner_user_id == user_id
        if art is None or not (art.shared or mine):
            raise HTTPException(404, i18n.msg(request, "err.artifact_not_found"))
        category = session.get(Category, int(cat)) if cat.isdigit() else None
        # We don't confirm someone else's private folder's existence — "not found".
        if category is None or not catperm.can_view(category, user_id):
            raise HTTPException(404, i18n.msg(request, "err.category_not_found"))
        is_admin = getattr(request.state, "is_owner", False)
        if not catperm.can_file(art, category, user_id, is_admin):
            raise HTTPException(403, i18n.msg(request, "err.categorize_forbidden"))

        existing = session.scalar(
            select(ArtifactCategory).where(
                ArtifactCategory.artifact_id == art.id,
                ArtifactCategory.category_id == category.id,
            )
        )
        if op == "remove":
            changed = existing is not None
            if existing is not None:
                session.delete(existing)
            member = False
        else:  # add (by default — dragging into a folder)
            changed = existing is None
            if existing is None:
                session.add(ArtifactCategory(artifact_id=art.id, category_id=category.id))
            member = True

    if "application/json" in request.headers.get("accept", ""):
        # changed=false — membership was already like this: the client doesn't move the counters
        # (otherwise a repeat drop onto a folder collapsed into "+N" would double the count).
        return JSONResponse({"ok": True, "cat": int(cat), "member": member, "changed": changed})
    dest = next if next.startswith("/") else "/"
    return RedirectResponse(dest, status_code=303)


@router.post("/artifact/{artifact_id}/visibility")
def toggle_visibility(
    request: Request, artifact_id: int, next: Annotated[str, Form()] = "/"
) -> Response:
    """Toggle the card's zone: private (visible only to the owner) ↔ common
    (everyone sees it).

    ONLY the owner can make something shared — someone else's private items an
    administrator doesn't even
    see, let alone share them on the user's behalf. Unsharing can be done by the owner OR
    an administrator: they're responsible for the shared catalogue. Ownership
    doesn't change in the process —
    a card taken off shared returns to its own owner."""
    user_id = getattr(request.state, "user_id", None)
    if user_id is None:
        raise HTTPException(401, i18n.msg(request, "err.login_required"))
    with session_scope() as session:
        art = session.get(Artifact, artifact_id)
        if art is None:
            raise HTTPException(404, i18n.msg(request, "err.artifact_not_found"))
        is_admin = getattr(request.state, "is_owner", False)
        is_owner = art.owner_user_id is not None and art.owner_user_id == user_id
        if art.shared:
            if not (is_owner or is_admin):
                raise HTTPException(403, i18n.msg(request, "err.unshare_owner_or_admin"))
            art.shared = False
            now_private = True
        else:
            if not is_owner:
                raise HTTPException(403, i18n.msg(request, "err.share_owner_only"))
            art.shared = True
            now_private = False

    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse(
            {"private": now_private, "zone": "private" if now_private else "common"}
        )
    dest = next if next.startswith("/") else "/"
    return RedirectResponse(dest, status_code=303)


def _delete_artifact(session, art: Artifact, actor_user_id: int) -> None:
    """Remove a card from the catalogue entirely — with all its loose ends.

    Whom to warn: a favourite is a link, not a copy, and those who kept the
    card must not have it vanish silently. Plus the owner, if it's deleted
    by someone else (an administrator took down a shared one). We don't notify ourselves.
    """
    aid, name = art.id, art.name

    fav_users = set(
        session.scalars(select(Favorite.user_id).where(Favorite.artifact_id == aid)).all()
    )
    affected = set(fav_users)
    if art.owner_user_id is not None:
        affected.add(art.owner_user_id)
    affected.discard(actor_user_id)
    for uid in affected:
        session.add(RemovedNotice(user_id=uid, artifact_name=name))

    # We delete the related rows ourselves: some foreign keys have no cascade, and without
    # this the database won't let us delete the card. We don't lose the change history — we only
    # detach it from the vanished card.
    session.execute(text("DELETE FROM artifacts_fts WHERE rowid = :id"), {"id": aid})
    session.execute(sa_delete(Embedding).where(Embedding.artifact_id == aid))
    session.execute(sa_delete(ArtifactTag).where(ArtifactTag.artifact_id == aid))
    session.execute(sa_delete(TagSuppression).where(TagSuppression.artifact_id == aid))
    session.execute(sa_delete(UpstreamLink).where(UpstreamLink.artifact_id == aid))
    session.execute(sa_delete(Favorite).where(Favorite.artifact_id == aid))
    session.execute(sa_delete(ArtifactReview).where(ArtifactReview.artifact_id == aid))
    session.execute(sa_delete(ArtifactSource).where(ArtifactSource.artifact_id == aid))
    session.execute(
        sa_delete(CardLink).where((CardLink.from_id == aid) | (CardLink.to_id == aid))
    )
    session.execute(sa_update(Change).where(Change.artifact_id == aid).values(artifact_id=None))

    # We mark the repository as removed by the user and bury it: otherwise the next scan
    # would see it alive and rebuild the card — "forever" would be a lie.
    from datetime import UTC, datetime

    repo = session.get(Repository, art.repository_id)
    if repo is not None:
        repo.user_removed = True
        repo.gone_at = datetime.now(UTC)

    session.delete(art)


@router.post("/artifact/{artifact_id}/delete")
def delete_artifact(
    request: Request, artifact_id: int, next: Annotated[str, Form()] = "/"
) -> Response:
    """Delete a card. The owner can — any of their own; an administrator — only
    a shared one (they don't peek into someone else's private items, so they
    don't delete them). Those who
    had it in favourites will be left with a "removed" notice."""
    user_id = getattr(request.state, "user_id", None)
    if user_id is None:
        raise HTTPException(401, i18n.msg(request, "err.login_required"))
    is_admin = getattr(request.state, "is_owner", False)
    with session_scope() as session:
        art = session.get(Artifact, artifact_id)
        if art is None:
            raise HTTPException(404, i18n.msg(request, "err.artifact_not_found"))
        is_owner = art.owner_user_id is not None and art.owner_user_id == user_id
        if not (is_owner or (is_admin and art.shared)):
            raise HTTPException(403, i18n.msg(request, "err.delete_owner_or_admin"))
        _delete_artifact(session, art, user_id)

    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"ok": True, "deleted": artifact_id})
    dest = next if next.startswith("/") else "/"
    return RedirectResponse(dest, status_code=303)


@router.post("/artifact/{artifact_id}/review/{review_id}/delete")
def delete_review(request: Request, artifact_id: int, review_id: int) -> Response:
    """Remove a review from a card. The card's owner may, an admin may on a shared card,
    and a review's author may always take their own back."""
    user_id = getattr(request.state, "user_id", None)
    if user_id is None:
        raise HTTPException(401, i18n.msg(request, "err.login_required"))
    is_admin = getattr(request.state, "is_admin", False)
    with session_scope() as session:
        art = session.get(Artifact, artifact_id)
        row = session.get(ArtifactReview, review_id)
        mine = art is not None and art.owner_user_id is not None and art.owner_user_id == user_id
        if art is None or row is None or row.artifact_id != art.id or not (art.shared or mine):
            raise HTTPException(404, i18n.msg(request, "err.artifact_not_found"))
        if not (mine or (is_admin and art.shared) or row.author_user_id == user_id):
            raise HTTPException(403)
        session.delete(row)

    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"ok": True, "deleted": review_id})
    return RedirectResponse(f"/a/{artifact_id}", status_code=303)


def _may_moderate(request: Request, session, artifact_id: int, author_user_id) -> bool:
    """The rule for taking a review, a found source or a card link off a card: its
    owner may, an admin may on a shared card, and its author always may. Raises 404
    for a card this person can't see."""
    user_id = getattr(request.state, "user_id", None)
    if user_id is None:
        raise HTTPException(401, i18n.msg(request, "err.login_required"))
    art = session.get(Artifact, artifact_id)
    mine = art is not None and art.owner_user_id is not None and art.owner_user_id == user_id
    if art is None or not (art.shared or mine):
        raise HTTPException(404, i18n.msg(request, "err.artifact_not_found"))
    is_admin = getattr(request.state, "is_admin", False)
    return mine or (is_admin and art.shared) or author_user_id == user_id


@router.post("/artifact/{artifact_id}/source/{source_id}/delete")
def delete_source(request: Request, artifact_id: int, source_id: int) -> Response:
    """Remove a found source from a card. Same rule as removing a review."""
    with session_scope() as session:
        row = session.get(ArtifactSource, source_id)
        if row is not None and row.artifact_id != artifact_id:
            row = None
        allowed = _may_moderate(request, session, artifact_id, row and row.author_user_id)
        if row is None:
            raise HTTPException(404, i18n.msg(request, "err.artifact_not_found"))
        if not allowed:
            raise HTTPException(403)
        session.delete(row)

    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"ok": True, "deleted": source_id})
    return RedirectResponse(f"/a/{artifact_id}", status_code=303)


@router.post("/artifact/{artifact_id}/link/{link_id}/delete")
def delete_card_link(request: Request, artifact_id: int, link_id: int) -> Response:
    """Remove a link between two cards, from the page of either. Same rule as removing
    a review, judged on the card whose page it is; the other card must be one this
    person can see, or they wouldn't have been shown the link."""
    user_id = getattr(request.state, "user_id", None)
    with session_scope() as session:
        row = session.get(CardLink, link_id)
        if row is not None and artifact_id not in (row.from_id, row.to_id):
            row = None
        allowed = _may_moderate(request, session, artifact_id, row and row.author_user_id)
        other = row and (row.to_id if row.from_id == artifact_id else row.from_id)
        if row is None or other not in set(session.scalars(flt.visible_ids(user_id))):
            raise HTTPException(404, i18n.msg(request, "err.artifact_not_found"))
        if not allowed:
            raise HTTPException(403)
        session.delete(row)

    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"ok": True, "deleted": link_id})
    return RedirectResponse(f"/a/{artifact_id}", status_code=303)


def _removed_notices(session, user_id: int | None) -> list[dict]:
    """Unread notices "a card was removed from your favourites"."""
    if user_id is None:
        return []
    rows = session.scalars(
        select(RemovedNotice)
        .where(RemovedNotice.user_id == user_id, RemovedNotice.seen_at.is_(None))
        .order_by(RemovedNotice.removed_at.desc())
    ).all()
    return [{"id": r.id, "name": r.artifact_name} for r in rows]


@router.post("/notices/dismiss")
def dismiss_notices(request: Request) -> JSONResponse:
    """Dismiss the notices about removed cards — all at once."""
    user_id = getattr(request.state, "user_id", None)
    if user_id is None:
        raise HTTPException(401, i18n.msg(request, "err.login_required"))
    from datetime import UTC, datetime

    with session_scope() as session:
        session.execute(
            sa_update(RemovedNotice)
            .where(RemovedNotice.user_id == user_id, RemovedNotice.seen_at.is_(None))
            .values(seen_at=datetime.now(UTC))
        )
    return JSONResponse({"ok": True})


# Hosts the Gitea provider can currently scan. Codeberg is
# Forgejo (a Gitea fork), the same API.
_GITEA_KINDS = {"gitea", "codeberg"}


# Progress of running scans: user_id -> {state, total, done, added, source, error}.
# Lives in the memory of a single server process (8710). A scan is a background task of the same
# loop; the home page polls the status and draws the bar. It's lost on
# restart — that's fine: the bar just disappears, the cards remain.
_SCANS: dict[int, dict] = {}
# We keep a strong reference to the background tasks: create_task holds only a weak one, and
# without this the garbage collector may kill a scan mid-way.
_SCAN_TASKS: set = set()

# Cards being rebuilt right now. A rescan runs in the background (page fetch + AI, which
# retries hard on 429), so the card page asks this to keep a spinner up and reload itself
# the moment the work lands — instead of leaving you to guess and press F5.
_RESCANNING: set[int] = set()


def scan_progress(user_id: int | None) -> dict | None:
    """The scan state of this user for the progress bar. None if there is none."""
    if user_id is None:
        return None
    return _SCANS.get(user_id)


def clear_scan(user_id: int | None) -> None:
    """Remove the bar after the user has closed it or seen the result."""
    if user_id is not None:
        _SCANS.pop(user_id, None)


def precheck_user_scan(user_id: int | None, source_id: int) -> tuple[str, str]:
    """Instant checks without the network: it's your own source, the host is supported, the token
    is present and readable. Returns (error_key, source_name) — the error is
    translated by the caller in the request's language. The network (the
    repository list) and everything
    else — already in the background, so the button responds immediately."""
    with session_scope() as session:
        src = session.get(Source, source_id)
        if src is None or src.owner_user_id != user_id:
            return ("scan.err.source_not_found", "")
        kind, token_enc, name = src.kind, src.token_enc, src.display_name

    if kind not in _GITEA_KINDS:
        return ("scan.err.gitea_only", "")
    if not token_enc:
        return ("scan.err.no_token", "")
    try:
        security.decrypt_secret(token_enc)
    except Exception:
        return ("scan.err.token_unreadable", "")
    return ("", name)


def _provider_for(kind: str, base_url: str, token: str):
    """Build the provider for a source. base_url holds the Gitea host or, for
    GitHub, the account's profile URL (the account is parsed out of it)."""
    if kind == "github":
        from vivatlas.providers.github import GitHubProvider

        return GitHubProvider(user=base_url, token=token, timeout=settings.http_timeout_seconds)
    return GiteaProvider(base_url=base_url, token=token, timeout=settings.http_timeout_seconds)


def launch_user_scan(user_id: int, source_id: int, source_name: str, lang: str = "en") -> None:
    """Start a background scan of one personal source. Sets up the progress bar and
    hands back control immediately — the whole crawl runs as a task of the same loop,
    and the button instantly leads to the home page where the bar is visible."""
    _SCANS[user_id] = {
        "state": "running", "total": 0, "done": 0, "added": 0, "source": source_name, "error": "",
    }
    # Manual launch — a full rebuild (force): the user clicked and is waiting for something fresh.
    task = asyncio.create_task(_scan_task([source_id], _SCANS[user_id], force=True, lang=lang))
    _SCAN_TASKS.add(task)
    task.add_done_callback(_SCAN_TASKS.discard)


def launch_global_scan(
    admin_user_id: int, source_ids: list[int], source_name: str, lang: str = "en"
) -> None:
    """Admin-triggered scan of the SHARED sources (Gitea/GitHub). Progress is keyed
    by the admin who started it, so the bar shows on their home page; the cards are
    shared (the sources have no owner) and appear in everyone's catalogue."""
    _SCANS[admin_user_id] = {
        "state": "running", "total": 0, "done": 0, "added": 0, "source": source_name, "error": "",
    }
    task = asyncio.create_task(_scan_task(source_ids, _SCANS[admin_user_id], force=True, lang=lang))
    _SCAN_TASKS.add(task)
    task.add_done_callback(_SCAN_TASKS.discard)


# Filling in translations for cards described before the catalogue spoke three
# languages. One dict because it's a catalogue-wide job — two at once would only
# race each other for the same quota.
_TRANSLATE: dict = {"state": "idle", "total": 0, "done": 0, "written": 0, "error": ""}


def translate_progress() -> dict:
    return dict(_TRANSLATE)


def launch_translation_backfill() -> dict:
    """Say the older cards again in the other two languages, in the background.

    Cards described before this existed hold text in one language only, so they read
    the same whatever the interface is set to. This walks them once. It skips whatever
    is already translated, so it can be run again after it's interrupted, and it costs
    nothing on a catalogue that's up to date.
    """
    if _TRANSLATE.get("state") == "running":
        return translate_progress()
    _TRANSLATE.update(state="running", total=0, done=0, written=0, error="")
    job = _translate_backfill_task(_TRANSLATE)
    try:
        task = asyncio.create_task(job)
    except RuntimeError as exc:
        # No loop to attach to — called from a worker thread rather than the server's
        # own loop. Say so: the state is already "running", and leaving it there would
        # show a pass that never moves and never ends.
        job.close()
        _TRANSLATE.update(state="error", error=f"couldn't start: {exc}")
        log.exception("translation backfill couldn't be started")
        return translate_progress()
    _SCAN_TASKS.add(task)
    task.add_done_callback(_SCAN_TASKS.discard)
    return translate_progress()


async def _translate_backfill_task(progress: dict) -> None:
    try:
        with session_scope() as session:
            ids = [
                aid
                for (aid,) in session.execute(
                    select(Artifact.id).where(
                        (Artifact.translations_json == "")
                        | (Artifact.translations_json.is_(None))
                    )
                ).all()
            ]
        progress["total"] = len(ids)
        if not ids:
            progress.update(state="done")
            return

        model = build_text_model()
        try:
            for aid in ids:
                with session_scope() as session:
                    art = session.get(Artifact, aid)
                    # Nothing written on it yet — a translation would be inventing one.
                    if art is not None and (art.name or art.summary_short):
                        await cardtext.fill_translations(model, art)
                        if art.translations_json:
                            progress["written"] += 1
                        session.commit()
                progress["done"] += 1
                # The same courtesy the scan pays the model, so a backfill of a large
                # catalogue doesn't spend the day being rate-limited.
                await asyncio.sleep(settings.llm_delay_seconds)
        finally:
            await model.aclose()
        progress.update(state="done")
    except Exception as exc:  # noqa: BLE001 — report it rather than die silently
        log.exception("translation backfill failed")
        progress.update(state="error", error=str(exc)[:300])


async def _scan_task(
    source_ids: list[int], progress: dict, force: bool, lang: str
) -> None:
    """Run several sources under one progress bar, then set the final state."""
    try:
        for sid in source_ids:
            await _scan_one_source(sid, progress, force=force, lang=lang)
        progress.update(state="done")
    except Exception as exc:
        log.exception("scan task failed")
        progress.update(state="error", error=str(exc))


async def _scan_one_source(
    source_id: int,
    progress: dict | None = None,
    force: bool = False,
    lang: str = "en",
) -> None:
    """A full background crawl of one source: fetch the repository list, then one by
    one — download, describe, file into the source's zone. A SHARED source (no owner)
    yields shared cards visible to everyone; a PERSONAL source yields cards private to
    its owner — index_repository sets owner/zone from the source, so we don't override
    it here. With `progress` (manual launch) the home-page bar moves; without it (the
    daily auto-scan) we work quietly. `force` rebuilds even unchanged repos. A failure
    on one repository doesn't take down the rest; a fatal failure is raised to the caller."""

    def bump(key: str, n: int = 1) -> None:
        if progress is not None:
            progress[key] = progress.get(key, 0) + n

    with session_scope() as session:
        src = session.get(Source, source_id)
        if src is None:
            return
        base_url, token_enc, kind, owner_uid = (
            src.base_url, src.token_enc, src.kind, src.owner_user_id
        )
    # Personal sources may pull the owner's private repos; a shared source never does.
    include_private = owner_uid is not None
    try:
        token = security.decrypt_secret(token_enc) if token_enc else ""
    except Exception as exc:
        raise RuntimeError(i18n.translate("scan.err.token_lost", lang)) from exc

    provider = _provider_for(kind, base_url, token)
    text_model = build_text_model()
    embed_model = build_embedding_model()
    try:
        # Fetch and save the repository list. While total is unchanged, the bar
        # honestly says "reading the repository list…".
        with session_scope() as session:
            src = session.get(Source, source_id)
            await scan_source(session, provider, src, include_private=include_private)
            session.commit()
            repo_ids = list(
                session.scalars(
                    select(Repository.id).where(
                        Repository.source_id == source_id, Repository.gone_at.is_(None)
                    )
                )
            )
        bump("total", len(repo_ids))
        # Building a card is almost all waiting — on the archive download and on three
        # AI calls (describe, embed, tag). Doing them one at a time wastes that idle
        # time, so we build several at once. The catch: SQLite holds a write lock for
        # the whole of a write transaction, so we must NOT keep one open across the AI
        # calls, or the workers would just queue on the lock and time out. Hence two
        # phases — a parallel COMPUTE (network/CPU/AI, no DB lock held) and a short,
        # serialized PERSIST that writes the finished card in one quick burst.
        sem = asyncio.Semaphore(max(1, settings.scan_concurrency))
        persist_lock = asyncio.Lock()

        async def _handle(rid: int) -> None:
            try:
                async with sem:
                    plan = await _compute_card(rid, provider, text_model, embed_model, force)
                # "unchanged" (same commit, card already built) — skip the write entirely.
                if plan is not None and not plan.unchanged:
                    async with persist_lock:
                        created = _persist_card(plan, owner_uid)
                    if created:
                        bump("added")
            except Exception:
                log.exception("scan: repository %s failed to build", rid)
            finally:
                bump("done")

        await asyncio.gather(*(_handle(rid) for rid in repo_ids))
    finally:
        await provider.aclose()
        await text_model.aclose()
        await embed_model.aclose()


@dataclass
class _CardPlan:
    """Everything needed to write one card, computed off the DB write path so the
    persist step is a quick, lock-free-until-the-last-moment burst."""

    row_id: int
    unchanged: bool
    head: str
    contents: object | None = None
    detection: object | None = None
    content_hash: str = ""
    summaries: dict | None = None
    summary_error: str | None = None
    summary_model: str | None = None
    tag_origin: str = "model"
    embed_vector: list[float] | None = None
    embed_hash: str = ""
    embed_model_name: str = "unknown"
    embed_dim: int = 0
    ai_tag_candidates: list | None = None


async def _compute_card(
    rid: int, provider, text_model, embed_model, force: bool
) -> _CardPlan | None:
    """The parallel half of a scan: download the archive, detect the type, and make
    the three AI calls (describe, embed, tag). Holds no write transaction, so many of
    these run at once. Returns a plan for _persist_card, or a cheap "unchanged" marker
    when the commit and the summary are already in place (the daily auto-scan case)."""
    with session_scope() as session:
        row = session.get(Repository, rid)
        if row is None:
            return None
        ref = _to_ref(row)
        name = row.name
        art = session.scalar(select(Artifact).where(Artifact.repository_id == rid))
        existing_commit = art.source_commit if art is not None else None
        existing_has_summary = bool(art is not None and art.summary_short)

    head = await provider.get_head_sha(ref)
    if existing_commit == head and existing_has_summary and not force:
        return _CardPlan(row_id=rid, unchanged=True, head=head)

    blob = await provider.download_archive(ref, head)
    # gzip/tar parsing, type detection and hashing are pure CPU — off the event loop
    # so a worker doing them doesn't stall the others' downloads and AI calls.
    contents = await asyncio.to_thread(read_archive, blob)
    detection = await asyncio.to_thread(detect, contents)
    content_hash = await asyncio.to_thread(lambda: hashlib.sha256(blob).hexdigest())

    summaries = {"summary_short": "", "summary_normal": "", "summary_technical": ""}
    summary_error: str | None = None
    summary_model: str | None = None
    if text_model is not None:
        try:
            summaries = await summarize(
                text_model,
                full_name=ref.full_name,
                artifact_type=detection.artifact_type,
                doc_text=detection.doc_text,
                file_count=len(contents.files),
            )
            summary_model = getattr(text_model, "model", None)
        except Exception as exc:  # noqa: BLE001 — the card is kept, minus its summary
            summary_error = str(exc)[:500]
            log.warning("scan: %s summary failed: %s", ref.full_name, exc)

    # The embedding text mirrors embeddings.embedding_text — name plus the summaries,
    # falling back to the name alone when there is no summary yet.
    parts = [
        name,
        detection.artifact_type,
        summaries["summary_short"],
        summaries["summary_normal"],
        summaries["summary_technical"],
    ]
    embed_text = "\n".join(p for p in parts if p) or name
    vector = await embed_model.embed(embed_text)

    shim = SimpleNamespace(
        name=name,
        artifact_type=detection.artifact_type,
        summary_normal=summaries["summary_normal"],
        summary_technical=summaries["summary_technical"],
    )
    tag_candidates = await ai_tags(text_model, shim) if text_model is not None else []

    return _CardPlan(
        row_id=rid,
        unchanged=False,
        head=head,
        contents=contents,
        detection=detection,
        content_hash=content_hash,
        summaries=summaries,
        summary_error=summary_error,
        summary_model=summary_model,
        tag_origin=getattr(text_model, "model", "model"),
        embed_vector=vector,
        embed_hash=text_hash(embed_text),
        embed_model_name=getattr(embed_model, "model", "unknown"),
        embed_dim=embed_model.dim,
        ai_tag_candidates=tag_candidates,
    )


def _persist_card(plan: _CardPlan, owner_uid: int | None) -> bool:
    """The serialized half of a scan: write one finished card in a single short
    transaction. Synchronous by design — nothing awaits inside, so only one runs at a
    time and SQLite never sees competing writers. Returns True when a card is created.
    Mirrors indexer.index_repository plus the embed/tag/file-in steps its caller did."""
    with session_scope() as session:
        row = session.get(Repository, plan.row_id)
        if row is None:
            return False
        detection = plan.detection
        artifact = session.scalar(select(Artifact).where(Artifact.repository_id == row.id))
        if artifact is None:
            # Ownership and "shared" follow the source owner, exactly as index_repository
            # does it: a shared source (no owner) yields shared cards, a personal one
            # yields private cards tied to the owner.
            src_owner = row.source.owner_user_id
            artifact = Artifact(
                repository_id=row.id, owner_user_id=src_owner, shared=src_owner is None
            )
            session.add(artifact)
            created = True
        else:
            created = False

        content_changed = artifact.content_hash not in (None, plan.content_hash)
        previous_type = artifact.artifact_type

        artifact.name = row.name
        artifact.artifact_type = detection.artifact_type
        artifact.confidence = detection.confidence
        artifact.detect_reasons = "; ".join(detection.reasons)
        artifact.anchor_path = detection.anchor_path
        artifact.preview_path = detection.preview_path
        artifact.doc_text = detection.doc_text
        artifact.file_count = len(plan.contents.files)
        artifact.file_paths = json.dumps(plan.contents.paths, ensure_ascii=False)
        artifact.source_commit = plan.head
        artifact.content_hash = plan.content_hash
        artifact.updated_at = datetime.now(UTC)
        if plan.summary_error is None:
            artifact.summary_short = plan.summaries["summary_short"]
            artifact.summary_normal = plan.summaries["summary_normal"]
            artifact.summary_technical = plan.summaries["summary_technical"]
            artifact.summary_model = plan.summary_model
            artifact.summary_error = None
        else:
            artifact.summary_error = plan.summary_error

        row.last_scanned_commit = plan.head
        row.last_scanned_at = datetime.now(UTC)

        session.flush()  # artifact.id is needed below
        discover_for_artifact(
            session, artifact, plan.contents, original_url=row.original_url or ""
        )

        if created:
            ch.record(
                session,
                "added",
                repository_id=row.id,
                artifact_id=artifact.id,
                title=row.full_name,
                details=f"type: {detection.artifact_type}",
            )
        elif content_changed:
            what = "content updated"
            if previous_type and previous_type != detection.artifact_type:
                what += f"; type changed: {previous_type} -> {detection.artifact_type}"
            ch.record(
                session,
                "updated",
                repository_id=row.id,
                artifact_id=artifact.id,
                title=row.full_name,
                details=what,
            )

        # Embedding: upsert, same shape as embeddings.embed_artifact's write half.
        if plan.embed_vector is not None:
            emb = session.scalar(
                select(Embedding).where(
                    Embedding.artifact_id == artifact.id,
                    Embedding.model == plan.embed_model_name,
                )
            )
            if emb is None:
                session.add(
                    Embedding(
                        artifact_id=artifact.id,
                        model=plan.embed_model_name,
                        dim=plan.embed_dim,
                        vector=to_blob(plan.embed_vector),
                        source_hash=plan.embed_hash,
                    )
                )
            else:
                emb.vector = to_blob(plan.embed_vector)
                emb.dim = plan.embed_dim
                emb.source_hash = plan.embed_hash

        # Tags: rule-derived first, then the model's — order matters (see tagger).
        apply_tags(session, artifact, derive_tags(artifact), source="derived", origin="rule")
        if plan.ai_tag_candidates:
            apply_tags(
                session, artifact, plan.ai_tag_candidates, source="ai", origin=plan.tag_origin
            )
        index_artifact_for_words(session, artifact)

        if created:
            artifact.hidden = False
            artifact.is_new = True
            # A personal card is filed into the owner's guessed folder; a shared card is
            # left folderless for the admin to place.
            if owner_uid is not None:
                auto_cid = _auto_category(session, artifact, owner_uid)
                if auto_cid is not None:
                    session.add(
                        ArtifactCategory(artifact_id=artifact.id, category_id=auto_cid)
                    )
        session.commit()
    return created


async def fill_missing_previews(limit: int = 20, retry_covers: bool = False) -> tuple[int, int]:
    """Give a picture to cards that have none. Returns (how many got one, how
    many were examined) — the second is what tells the loop whether there is
    more to do or it can idle.

    The same hunt a scan does, reaching the cards a scan will not: everything that
    was catalogued before pictures existed, and anything whose banner could not be
    read last time. Called on a loop so a catalogue fills itself in rather than
    waiting for someone to run a command — and so it costs nothing at all once
    every card has one.

    `retry_covers` also revisits cards wearing a designed cover, so a drawer that
    was paused or down when they were done gets another go. Only asked for on
    idle passes: it re-runs the whole hunt for each card, README fetch included,
    and that belongs at the slow cadence, not the fast one.
    """
    from vivatlas import previews as pv

    # A vision model to choose between candidates, if one is configured. Built
    # once for the batch rather than per card, and optional throughout: without it
    # the picture is chosen by document order, which is how this worked before.
    try:
        model = build_text_model()
    except Exception:  # noqa: BLE001 — no AI configured is not an error here
        model = None

    filled = 0
    # "No picture" includes a picture that turned out to be somebody's avatar: an
    # earlier pass accepted a git host's og:image, which is the owner's identicon,
    # and those cards need doing again. A cover counts too, on idle passes, when
    # there is a drawer to try — a cover is what a card wears while drawing is
    # down, not a verdict.
    wanted = [Artifact.preview_src.is_(None), Artifact.preview_src.like("%/avatars/%")]
    if retry_covers and (settings.image_model or "").strip():
        wanted.append(Artifact.preview_src == "generated:cover")
    with session_scope() as session:
        # Wrong before blank before covered: an avatar is actively misleading and
        # is what the owner is looking at right now; a blank card is only waiting;
        # a cover is already presentable. Within each: never-checked first, then
        # whoever was checked longest ago — NOT "most recently updated", which put
        # the same twenty link captures at the front of every pass forever.
        rows = (
            session.query(Artifact)
            .filter(or_(*wanted))
            .order_by(
                case(
                    (Artifact.preview_src.like("%/avatars/%"), 0),
                    (Artifact.preview_src == "generated:cover", 2),
                    else_=1,
                ),
                Artifact.preview_checked_at.asc().nulls_first(),
                Artifact.id.asc(),
            )
            .limit(limit)
            .all()
        )
        for art in rows:
            try:
                if await pv.refresh_artifact(session, art, model=model, force=True):
                    filled += 1
            except Exception:  # noqa: BLE001 — one bad card must not stop the batch
                log.debug("preview for %s failed", art.name, exc_info=True)
            # Stamped whether or not a picture came of it — that is the whole point.
            art.preview_checked_at = datetime.now(UTC)
            session.commit()
    if rows and not filled:
        log.info("previews: checked %d card(s), nothing new to show", len(rows))
    return filled, len(rows)


async def retry_failed_summaries(limit: int = 25) -> int:
    """Re-attempt the AI summary for cards that don't have one — a prior Gemini failure
    (usually a rate limit). Uses the documentation ALREADY stored on the card, so there
    is no re-download; working cards (those with a summary) are left untouched. Returns
    how many were fixed. Called periodically so a temporary quota hiccup heals itself
    without waiting for the daily crawl."""
    try:
        text_model = build_text_model()
    except Exception:
        return 0  # no AI key configured — nothing to retry with
    try:
        embed_model = build_embedding_model()
    except Exception:
        embed_model = None
    fixed = 0
    try:
        with session_scope() as session:
            ids = list(
                session.scalars(
                    select(Artifact.id)
                    .where((Artifact.summary_short == "") | (Artifact.summary_short.is_(None)))
                    .limit(limit)
                )
            )
        from vivatlas.captures import run_db

        for aid in ids:
            try:
                # Read what the AI needs, then let go of the database while it works:
                # a write held open across the AI calls locked out every save that
                # arrived meanwhile (see _describe_with_ai).
                with session_scope() as session:
                    art = session.get(Artifact, aid)
                    if art is None or art.summary_short or art.repository is None:
                        continue
                    card = {
                        "name": art.name,
                        "full_name": art.repository.full_name,
                        "artifact_type": art.artifact_type,
                        "doc": cm.doc_for_ai(art.doc_text or "", art.comments_json),
                        "file_count": art.file_count or 0,
                    }
                ai = await _describe_with_ai(text_model, embed_model, **card)
                if not ai["summaries"]:
                    # Still failing (quota again?): leave it for the next pass.
                    log.warning("retry: card %s still without a summary", aid)
                    continue

                def save(aid=aid, ai=ai) -> bool:
                    with session_scope() as session:
                        art = session.get(Artifact, aid)
                        if art is None or art.summary_short:
                            return False
                        _apply_summaries(art, ai)
                        _apply_extras(session, art, ai)
                        index_artifact_for_words(session, art)
                        return True

                if await run_db(save, patience=60):
                    fixed += 1
            except Exception:
                log.warning("retry: card %s still without a summary", aid, exc_info=True)
    finally:
        await text_model.aclose()
        if embed_model is not None:
            await embed_model.aclose()
    return fixed


async def rescan_artifact(artifact_id: int) -> bool:
    """Rebuild ONE card from its source, forced: re-download, re-detect, and (if an AI
    key is set) re-summarize, re-embed and re-tag. For a card's owner or an admin who
    wants a fresh pass now instead of waiting for the daily crawl. Missing AI key isn't
    fatal — detection and rule tags still refresh. Returns False if the card is gone."""
    with session_scope() as session:
        art = session.get(Artifact, artifact_id)
        if art is None or art.repository is None:
            return False
        repo_id = art.repository_id
        src = art.repository.source
        kind, base_url, token_enc = src.kind, src.base_url, src.token_enc
    try:
        token = security.decrypt_secret(token_enc) if token_enc else ""
    except Exception:
        token = ""
    provider = _provider_for(kind, base_url, token)
    try:
        text_model = build_text_model()
    except Exception:
        text_model = None  # no AI key — refresh detection and rule tags anyway
    try:
        embed_model = build_embedding_model()
    except Exception:
        embed_model = None
    try:
        with session_scope() as session:
            repo = session.get(Repository, repo_id)
            if repo is None:
                return False
            await index_repository(session, provider, text_model, repo, force=True)
            art = session.scalar(select(Artifact).where(Artifact.repository_id == repo_id))
            if art is not None:
                if embed_model is not None:
                    await embed_artifact(session, embed_model, art)
                await tag_artifact(session, art, text_model)
                index_artifact_for_words(session, art)
            session.commit()
    finally:
        await provider.aclose()
        if text_model is not None:
            await text_model.aclose()
        if embed_model is not None:
            await embed_model.aclose()
    return True


def _is_link_card(art: Artifact) -> bool:
    """A card saved from a link or a picture, with no repository behind it to
    download again: "Rescan with AI" re-reads its page and text instead."""
    repo = art.repository
    source_kind = repo.source.kind if (repo is not None and repo.source is not None) else ""
    return repo is None or source_kind == "draft" or not repo.html_url


async def reprocess_link_card(artifact_id: int) -> bool:
    """"Rescan with AI" for a card saved from a link. It has no downloadable source,
    so instead of index_repository we re-run the AI over the page text captured for
    it: summarise, embed and tag the stored doc_text. If the AI is unavailable or
    fails, the reason is recorded on the card so it can be tried again. Returns False
    if the card is gone."""
    with session_scope() as session:
        art = session.get(Artifact, artifact_id)
        if art is None:
            return False
        name = art.name
        doc = art.doc_text or ""
        comments_raw = art.comments_json or ""
        source_url = safe_link(art.repository.original_url) if art.repository else ""

    # A card that was captured as a bare link holds nothing to describe but the link,
    # and describing that only ever yields "a link to a Facebook post". Open the page
    # now and take its caption — this is what lets Rescan repair such a card.
    if source_url and len(doc.strip()) < _THIN_CAPTURE_CHARS:
        og = await fetch_page_meta(source_url, timeout=settings.http_timeout_seconds)
        if og:
            doc = _doc_from_meta(source_url, og, doc)
            better = _short_name(_strip_counter_prefix(og.get("title", ""))) or _short_name(
                og.get("description", "")
            )
            # Only replace a name we generated from the URL ourselves — never one
            # someone typed.
            if better and name in ("", source_url, _name_from_url(source_url)):
                name = better

    try:
        text_model = build_text_model()
    except Exception:
        text_model = None
    try:
        embed_model = build_embedding_model()
    except Exception:
        embed_model = None
    try:
        with session_scope() as session:
            art = session.get(Artifact, artifact_id)
            if art is None:
                return False
            # Keep what the page told us: the embedding, the tags and any later rescan
            # all read the card's own text.
            art.doc_text = doc
            art.name = (name or art.name)[:256]
            # Name the site the link came from, not our storage bin ("draft/…").
            if art.repository is not None and art.repository.owner == "draft":
                art.repository.owner = _host_label(source_url) or art.repository.owner
            if text_model is not None:
                try:
                    summaries = await summarize(
                        text_model,
                        full_name=name,
                        artifact_type="page",
                        doc_text=cm.doc_for_ai(doc, comments_raw),
                        file_count=0,
                    )
                    art.summary_short = summaries["summary_short"]
                    art.summary_normal = summaries["summary_normal"]
                    art.summary_technical = summaries["summary_technical"]
                    art.summary_model = getattr(text_model, "model", None)
                    art.summary_error = None
                    await cardtext.fill_translations(text_model, art)
                except Exception as exc:  # noqa: BLE001 - keep the card, note why
                    art.summary_error = str(exc)[:500]
                    log.warning("link rescan: summary failed for %s: %s", artifact_id, exc)
            else:
                art.summary_error = "No AI model configured — set a Google key in admin."
            # Embedding and tagging are extras, and they talk to the same AI that just
            # rate-limited us half the time. Letting one of them throw here rolled the
            # whole transaction back — the page text we fetched and the description we
            # just wrote were both thrown away, and the card came back unchanged.
            if embed_model is not None:
                try:
                    await embed_artifact(session, embed_model, art)
                except Exception as exc:  # noqa: BLE001
                    log.warning("link rescan: embedding failed for %s: %s", artifact_id, exc)
            try:
                await tag_artifact(session, art, text_model)
            except Exception as exc:  # noqa: BLE001
                log.warning("link rescan: tagging failed for %s: %s", artifact_id, exc)
            index_artifact_for_words(session, art)
            session.commit()
    finally:
        if text_model is not None:
            await text_model.aclose()
        if embed_model is not None:
            await embed_model.aclose()
    return True


@router.post("/artifact/{artifact_id}/edit")
async def edit_artifact(
    request: Request,
    artifact_id: int,
    name: Annotated[str, Form()] = "",
    artifact_type: Annotated[str, Form()] = "",
    summary_short: Annotated[str, Form()] = "",
    summary_normal: Annotated[str, Form()] = "",
    summary_technical: Annotated[str, Form()] = "",
) -> Response:
    """Edit a card by hand — the name, type and the three descriptions. For the card's
    owner or an admin on a shared card, whether the AI succeeded or failed. Clears the
    "summary failed" note, re-indexes the words and re-embeds so search reflects the
    edit. A hand-written summary is non-empty, so the failed-summary retry leaves it be."""
    user_id = getattr(request.state, "user_id", None)
    is_admin = getattr(request.state, "is_admin", False)
    with session_scope() as session:
        art = session.get(Artifact, artifact_id)
        if art is None:
            raise HTTPException(404, i18n.msg(request, "err.artifact_not_found"))
        mine = art.owner_user_id is not None and art.owner_user_id == user_id
        if not (mine or (is_admin and art.shared)):
            raise HTTPException(403)
        if name.strip():
            art.name = name.strip()[:200]
        if artifact_type.strip():
            art.artifact_type = artifact_type.strip()[:40]
        art.summary_short = summary_short.strip()
        art.summary_normal = summary_normal.strip()
        art.summary_technical = summary_technical.strip()
        art.summary_error = None
        art.summary_model = "manual"
        # The stored translations describe the text that was just replaced, so they'd
        # contradict it in the other two languages. Drop them and write them again
        # below; if that can't happen, the card falls back to what was typed, which is
        # at least true.
        art.translations_json = ""
        index_artifact_for_words(session, art)
        session.commit()

    # Say it again in the other two languages. Best-effort — an edit must land whether
    # or not a model is around.
    try:
        text_model = build_text_model()
    except Exception:
        text_model = None
    if text_model is not None:
        try:
            with session_scope() as session:
                art = session.get(Artifact, artifact_id)
                if art is not None:
                    await cardtext.fill_translations(text_model, art)
                    session.commit()
        except Exception:  # noqa: BLE001 — never block an edit on translation
            log.warning("edit: translations failed for artifact %s", artifact_id)
        finally:
            await text_model.aclose()

    # Re-embed with the edited text so semantic search matches it. Best-effort: no AI
    # key just means search leans on the old vector until the next pass.
    try:
        embed_model = build_embedding_model()
    except Exception:
        embed_model = None
    if embed_model is not None:
        try:
            with session_scope() as session:
                art = session.get(Artifact, artifact_id)
                if art is not None:
                    await embed_artifact(session, embed_model, art, force=True)
                    session.commit()
        finally:
            await embed_model.aclose()
    return RedirectResponse(f"/a/{artifact_id}", status_code=303)


@router.post("/artifact/{artifact_id}/purpose")
def set_purpose(
    request: Request,
    artifact_id: int,
    purpose: Annotated[str, Form()] = "",
) -> Response:
    """Set what a card is FOR by hand, or clear it back to the guess (purpose="").

    The guess reads the tags, and it abstains rather than invent — which leaves cards
    marked "undetermined" with no way out. It can also be right in general and wrong
    for you: a design kit kept for its contrast rules is accessibility, whatever the
    tags say. So the person gets the final word, and it sticks until they change it.
    """
    user_id = getattr(request.state, "user_id", None)
    is_admin = getattr(request.state, "is_admin", False)
    key = purpose.strip().lower()
    if key and pur.by_key(key) is None:
        raise HTTPException(400, "unknown purpose")
    with session_scope() as session:
        art = session.get(Artifact, artifact_id)
        if art is None:
            raise HTTPException(404, i18n.msg(request, "err.artifact_not_found"))
        mine = art.owner_user_id is not None and art.owner_user_id == user_id
        if not (mine or (is_admin and art.shared)):
            raise HTTPException(403)
        art.purpose_override = key
        session.commit()
    if "application/json" in (request.headers.get("accept") or ""):
        return JSONResponse({"ok": True, "purpose": key})
    return RedirectResponse(f"/a/{artifact_id}", status_code=303)


@router.post("/artifact/{artifact_id}/rescan")
async def rescan_endpoint(request: Request, artifact_id: int) -> Response:
    """Force a fresh pass over one card. Allowed to the card's owner, or to an admin for
    a shared card. Awaits the rebuild, then returns to the (now refreshed) card.

    A card saved from a link has no downloadable source, so "Rescan with AI" re-runs
    the AI over its captured text (reprocess_link_card); everything else re-downloads
    from its source."""
    user_id = getattr(request.state, "user_id", None)
    is_admin = getattr(request.state, "is_admin", False)
    with session_scope() as session:
        art = session.get(Artifact, artifact_id)
        if art is None:
            raise HTTPException(404, i18n.msg(request, "err.artifact_not_found"))
        mine = art.owner_user_id is not None and art.owner_user_id == user_id
        if not (mine or (is_admin and art.shared)):
            raise HTTPException(403)
        # What decides the route is whether there is anything to re-download. A saved
        # link has no repository behind it: sending it to the source-rescan re-downloaded
        # nothing and left the card exactly as it was.
        link_card = _is_link_card(art)

    # Run the rebuild in the background and return at once. A rescan can take tens
    # of seconds (source download + AI, which retries hard on 429), and awaiting it
    # here made the modal's iframe hang and sometimes go blank behind the backdrop
    # (a proxy/browser timeout), forcing an F5. The card refreshes on the next view.
    async def _run() -> None:
        try:
            if link_card:
                await reprocess_link_card(artifact_id)
            else:
                await rescan_artifact(artifact_id)
        except Exception:  # noqa: BLE001 — a failed rescan must not crash the task
            log.exception("rescan failed for artifact %s", artifact_id)
        finally:
            _RESCANNING.discard(artifact_id)

    _RESCANNING.add(artifact_id)
    task = asyncio.create_task(_run())
    _SCAN_TASKS.add(task)
    task.add_done_callback(_SCAN_TASKS.discard)
    # The card page posts this with fetch and then watches /rescan-status, so it can hold
    # a spinner and refresh itself when the rebuild lands. Without JS the redirect still
    # works as before.
    if "application/json" in (request.headers.get("accept") or ""):
        return JSONResponse({"ok": True, "running": True})
    return RedirectResponse(f"/a/{artifact_id}", status_code=303)


@router.get("/artifact/{artifact_id}/rescan-status")
def rescan_status(artifact_id: int) -> JSONResponse:
    """Is this card still being rebuilt? Polled by the card page while it waits."""
    return JSONResponse({"running": artifact_id in _RESCANNING})


@router.get("/recommend")
def recommend_redirect(task: str = "") -> RedirectResponse:
    """"What to pick?" is merged into search: one window for everything. The old link with a task
    we redirect straight into search, so bookmarks don't break.

    Recommendations haven't gone anywhere — they remain for MCP clients, where the
    answer has room for explanations. On the site search already ranks by
    meaning, and a separate page only split "ask the program" in two."""
    q = f"?q={quote(task.strip())}" if task.strip() else ""
    return RedirectResponse(f"/{q}", status_code=308)


@router.get("/help", response_class=HTMLResponse)
def help_page(request: Request) -> HTMLResponse:
    with session_scope() as session:
        user_id = getattr(request.state, "user_id", None)
        return templates.TemplateResponse(
            request, "help.html", {"counts": _counts(session, user_id), "nav": "help"}
        )


@router.get("/changes", response_class=HTMLResponse)
def changes_page(request: Request, kind: str = "", stale: str = "") -> HTMLResponse:
    with session_scope() as session:
        user_id = getattr(request.state, "user_id", None)
        stale_mode = bool(stale)
        # Scope every change/stale query to what THIS user may see: a person must never
        # find another user's private cards through the changes feed.
        stale_items = ch.stale(session, user_id=user_id) if stale_mode else []
        oldest, newest = ch.oldest_and_newest(session)

        by_kind = {}
        for k in ("added", "updated", "removed", "renamed"):
            n = len(ch.recent(session, limit=9999, kind=k, user_id=user_id))
            if n:
                by_kind[k] = n

        return templates.TemplateResponse(
            request,
            "changes.html",
            {
                "items": (
                    ch.recent(session, limit=100, kind=kind, user_id=user_id)
                    if not stale_mode
                    else []
                ),
                "kind": kind,
                "counts_by_kind": by_kind,
                "total": sum(by_kind.values()),
                "stale_mode": stale_mode,
                "stale_items": stale_items,
                "stale_count": len(ch.stale(session, user_id=user_id)),
                "stale_days": ch.STALE_DAYS,
                "nav": "changes",
                "oldest": oldest,
                "newest": newest,
                "counts": _counts(session, user_id),
            },
        )


# --- adding -------------------------------------------------------------
#
# One screen: paste something, say who sees it, Save. A link, on its own or inside a
# note, goes into the capture queue the extension, the phone and the MCP use, and the
# person is back in the catalogue at once; the card turns up there once it is read.
#
# Only what has no link in it (an image, a video, a name typed from memory) needs a
# second look: the finder suggests repositories and the person picks one. A name by
# ear and from a picture is recognized imprecisely, and the model sometimes invents
# an address (on a real reel it produced skills/last-30-day, which doesn't exist), so
# we never pick for them.

# The zone picked last time, so someone who files everything as shared doesn't have
# to say so on every save. Private until they pick otherwise.
ADD_ZONE_COOKIE = "vivatlas_add_zone"

# The first link in what was pasted; the rest of the text is a note kept with it.
_LINK_IN_TEXT = re.compile(r"(?:https?://|(?<![\w.])(?:www\.|github\.com/))[^\s<>\"']+", re.I)


def _add_zone(value: str) -> str:
    # Anything but an explicit "shared" is private: a missing or odd value must
    # never publish a card to everyone.
    return "shared" if value == "shared" else "private"


def _add_page(request: Request, step: str, **extra) -> HTMLResponse:
    zone = _add_zone(extra.pop("zone", "") or request.cookies.get(ADD_ZONE_COOKIE, ""))
    with session_scope() as session:
        user_id = getattr(request.state, "user_id", None)
        return templates.TemplateResponse(
            request,
            "add.html",
            {
                "step": step,
                "zone": zone,
                "counts": _counts(session, user_id),
                "nav": "add",
                **extra,
            },
        )


def _split_link(text: str) -> tuple[str, str]:
    """The first link in `text` and what is left around it. A link copied without
    its scheme ("github.com/o/r", "www.site.com/x") counts; trailing punctuation from
    the sentence it sat in doesn't."""
    s = (text or "").strip()
    m = _LINK_IN_TEXT.search(s)
    if m is None:
        return "", s
    raw = m.group(0).rstrip(".,;:!?)]}»\"'")
    rest = re.sub(r"[ \t]{2,}", " ", s[: m.start()] + " " + s[m.start() + len(raw):]).strip()
    url = raw if raw.lower().startswith(("http://", "https://")) else "https://" + raw
    return url, rest


async def _queue_save(
    request: Request, url: str, title: str, note: str, zone: str
) -> RedirectResponse | HTMLResponse:
    """Write the save into the capture queue and go back to the catalogue, which
    watches the job and shows the card when it is ready."""
    from vivatlas import captures

    user_id = getattr(request.state, "user_id", None)
    try:
        queued = await captures.enqueue(
            url=url,
            title=title,
            text=note,
            user_id=user_id,
            shared=zone == "shared",
            text_kind="note" if note else "page",
            via="web",
            patience=30,
        )
    except captures.QueueBusy:
        return _add_page(
            request, "start", error=i18n.msg(request, "add.err.busy"), source=url, zone=zone
        )
    resp = RedirectResponse(f"/?saving={queued['job_id']}", status_code=303)
    resp.set_cookie(ADD_ZONE_COOKIE, zone, max_age=365 * 24 * 3600, samesite="lax", path="/")
    return resp


@router.get("/add", response_class=HTMLResponse)
def add_start(request: Request, source: str = "") -> HTMLResponse:
    # `?source=` lets a share target (e.g. the Android shell) open the Add form
    # with the link already filled in, so the capture lands visibly.
    return _add_page(request, "start", source=source.strip())


@router.post("/add", response_class=HTMLResponse)
async def add_find(
    request: Request,
    source: Annotated[str, Form()] = "",
    zone: Annotated[str, Form()] = "",
    file: Annotated[UploadFile | None, File()] = None,
):
    """Save what was given. A link (with or without a note around it) is queued
    and the person goes straight back to the catalogue; anything else is read by the
    finder, which suggests what it might be."""
    zone = _add_zone(zone or request.cookies.get(ADD_ZONE_COOKIE, ""))
    src = source.strip()
    has_file = file is not None and bool(file.filename)

    if not has_file:
        if not src:
            return _add_page(
                request, "start", error=i18n.msg(request, "add.err.need_input"), zone=zone
            )
        url, note = _split_link(src)
        if url:
            return await _queue_save(request, url, "", note, zone)

    tmp: Path | None = None
    if has_file:
        # We keep the extension: by it the finder tells a picture from a video.
        suffix = Path(file.filename).suffix or ".bin"
        # Copied piece by piece, never read whole: the size is checked against what
        # the upload says it is, and again against what actually arrives.
        too_big = (file.size or 0) > MAX_MEDIA_BYTES
        if not too_big:
            fd, name = tempfile.mkstemp(suffix=suffix)
            tmp = Path(name)
            written = 0
            with os.fdopen(fd, "wb") as fh:
                while chunk := await file.read(1024 * 1024):
                    written += len(chunk)
                    if written > MAX_MEDIA_BYTES:
                        too_big = True
                        break
                    fh.write(chunk)
        if too_big:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
            return _add_page(
                request,
                "start",
                error=i18n.msg(request, "add.err.file_too_big", mb=MAX_MEDIA_BYTES // 1_000_000),
                source=src,
                zone=zone,
            )
        lookup = str(tmp)
    else:
        # Typed words are only words: the finder would open a path to a file on the
        # server as if it were an upload, so a typed one is read as a name.
        lookup = src
        with contextlib.suppress(OSError, ValueError):
            if Path(src).exists():
                lookup = f"{src} "

    finder = Finder(github_token=settings.github_token)
    model = build_text_model() if settings.google_api_key else None
    try:
        result = await finder.find(lookup, model)
    except Exception as exc:
        return _add_page(
            request,
            "start",
            error=i18n.msg(request, "add.err.parse_failed", err=exc),
            source=source,
            zone=zone,
        )
    finally:
        await finder.aclose()
        if model is not None:
            await model.aclose()
        if tmp is not None:
            tmp.unlink(missing_ok=True)

    return _add_page(
        request,
        "found",
        result=result,
        given=file.filename if has_file else source,
        zone=zone,
    )


@router.post("/add/link")
async def add_link(
    request: Request,
    url: Annotated[str, Form()],
    name: Annotated[str, Form()] = "",
    summary: Annotated[str, Form()] = "",
    zone: Annotated[str, Form()] = "",
):
    """A repository the finder suggested, picked: it is saved like any link, a card
    described by the AI from the repository's page.

    Nothing is written to Git. VIVATLAS reads repositories and never creates or
    changes one; copying a repository somewhere is a different job for a different
    tool."""
    # The address comes from a form field, not from our own finder: anything but a
    # web address (`javascript:` above all) is refused, never saved as a link.
    link = safe_link(url)
    if not link:
        return _add_page(
            request,
            "start",
            error=i18n.msg(request, "add.err.bad_link"),
            source="",
            zone=_add_zone(zone),
        )
    return await _queue_save(request, link, name.strip(), summary.strip(), _add_zone(zone))


@router.post("/add/note")
def add_note(
    request: Request,
    source: Annotated[str, Form()] = "",
    name: Annotated[str, Form()] = "",
    summary: Annotated[str, Form()] = "",
    heard: Annotated[str, Form()] = "",
    zone: Annotated[str, Form()] = "",
) -> RedirectResponse:
    """Nothing the finder suggested fits: save what it read (the words, the picture's
    text, the reel's speech) as a card of its own."""
    user_id = getattr(request.state, "user_id", None)
    zone = _add_zone(zone)
    with session_scope() as session:
        aid = _link_card(
            session, user_id, "", (name or source).strip(), summary.strip(), heard.strip()
        )
        art = session.get(Artifact, aid)
        # In the public demo only the owner and admins may share (demo.py).
        art.shared = zone == "shared" and demo.may_share(session, user_id)
        if not art.shared:
            _file_capture(session, art, user_id)
    resp = RedirectResponse("/?added=1", status_code=303)
    resp.set_cookie(ADD_ZONE_COOKIE, zone, max_age=365 * 24 * 3600, samesite="lax", path="/")
    return resp


@router.get("/add/status")
def add_status(request: Request, job: str = "") -> JSONResponse:
    """How far a save from the Add form got, for the catalogue that waits for it.
    Only the person who saved it can ask. A mangled id is "gone" too, so the page
    stops waiting instead of polling a 422."""
    from vivatlas.models import CaptureJob

    if not job.isdigit():
        return JSONResponse({"status": "gone"}, status_code=404)
    user_id = getattr(request.state, "user_id", None)
    with session_scope() as session:
        row = session.get(CaptureJob, int(job))
        if row is None or row.user_id != user_id:
            return JSONResponse({"status": "gone"}, status_code=404)
        return JSONResponse({"status": row.status, "artifact_id": row.artifact_id})


@router.get("/live")
def live_stamp(request: Request) -> JSONResponse:
    """Whether anything this person can see has changed: open pages poll it while
    they're on screen and fetch themselves again only when the stamp moves (live.js)."""
    from vivatlas import live

    with session_scope() as session:
        v = live.stamp(session, getattr(request.state, "user_id", None))
    return JSONResponse({"v": v}, headers={"Cache-Control": "no-store"})


def _link_card(session, user_id, source_url: str, name: str, summary: str, heard: str) -> int:
    """A card for something saved by hand: a link, or what the finder read from a
    picture or a reel. It has no repository to scan, so it lives in its own source
    (kind "draft", a name kept from when such cards waited in a Drafts pile; they go
    straight into the catalogue now). Private to the person who saved it."""
    src = get_or_create_source(session, "draft", "", "Drafts")
    key = source_url or name or heard or "draft"
    digest = hashlib.md5(key.encode("utf-8")).hexdigest()[:16]  # noqa: S324
    # The card belongs to whoever saved it, so the person is part of its key. It
    # used to be the link alone: a second person saving the same link was handed the
    # first person's card, text and comments included. Cards made before that keep
    # their old key and are found only by their own owner.
    own_ext = f"draft-u{user_id}-{digest}" if user_id is not None else f"draft-{digest}"
    repo = None
    art = None
    for ext in dict.fromkeys((own_ext, f"draft-{digest}")):
        found = session.scalar(
            select(Repository).where(Repository.source_id == src.id, Repository.external_id == ext)
        )
        if found is None:
            continue
        theirs = session.scalar(select(Artifact).where(Artifact.repository_id == found.id))
        if theirs is None and ext != own_ext:
            continue  # an old leftover without a card: not ours to pick up
        if theirs is not None and theirs.owner_user_id != user_id:
            continue  # someone else's card for the same link stays theirs
        repo, art = found, theirs
        break
    if repo is None:
        taken = session.scalar(
            select(Repository.id).where(
                Repository.source_id == src.id, Repository.external_id == own_ext
            )
        )
        if taken is not None:
            # Our key is held by a card that is no longer ours (handed to someone
            # else since): leave it be and start a fresh one.
            own_ext = f"{own_ext}-{security.new_token()[:8]}"
        repo = Repository(
            source_id=src.id,
            external_id=own_ext,
            owner=_host_label(source_url) or "draft",
            name=(name or "draft")[:256],
            default_branch="",
            html_url="",
            original_url=safe_link(source_url),
        )
        session.add(repo)
        session.flush()

    if art is None:
        art = Artifact(
            repository_id=repo.id,
            name=(name or "draft")[:256],
            artifact_type="page",
            is_new=True,
            summary_short=summary or "",
            doc_text=heard or "",
            owner_user_id=user_id,
            shared=False,
        )
        session.add(art)
        session.flush()
        # Links and reels arrive here, not through the scanner, and so never made it
        # into the changes feed: the web "Changes" page and the MCP both missed them.
        ch.record(
            session,
            "added",
            repository_id=repo.id,
            artifact_id=art.id,
            title=art.name,
            details=source_url or "",
        )
    else:
        art.name = (name or art.name)[:256]
        art.summary_short = summary or art.summary_short
        art.owner_user_id = user_id
        art.shared = False
    index_artifact_for_words(session, art)
    return art.id


_GH_RESERVED = {
    "settings", "marketplace", "notifications", "explore", "topics", "trending",
    "sponsors", "features", "about", "pricing", "login", "join", "orgs", "apps",
}


def _is_github_repo_url(url: str) -> bool:
    """A github.com URL that points at a repository (owner/repo), not a profile or a
    site page."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    if parts.netloc.lower().removeprefix("www.") != "github.com":
        return False
    segs = [s for s in parts.path.split("/") if s]
    return len(segs) >= 2 and segs[0].lower() not in _GH_RESERVED


def _host_label(url: str) -> str:
    """The site a captured link came from ('facebook.com'), for the owner slot on the
    card. Cards used to read "draft/…" there, which named our own storage bin rather
    than telling you where the thing is from."""
    try:
        host = urlsplit((url or "").strip()).netloc.lower()
    except ValueError:
        return ""
    return host.removeprefix("www.").split(":")[0]


def _name_from_url(url: str) -> str:
    """A readable name from a URL when the page gave us no title: 'owner/repo' for a
    GitHub link, otherwise the last path segment (tidied) or the bare host. So a capture
    never ends up called just "draft"."""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return ""
    host = parts.netloc.lower().removeprefix("www.")
    segs = [s for s in parts.path.split("/") if s]
    if host == "github.com" and len(segs) >= 2:
        return f"{segs[0]}/{segs[1]}"
    if segs:
        return segs[-1].replace("-", " ").replace("_", " ").strip()
    return host


# Below this much captured text there's no real content in hand — a share from a phone
# hands over the bare link — so it's worth opening the page ourselves for its metadata.
_THIN_CAPTURE_CHARS = 200

# "9.1K views · 67 reactions | <caption>" — a social page in desktop form puts counters
# in front of the caption. The caption is the part that says what the thing is.
_COUNTER_PREFIX = re.compile(r"^[^|]{0,60}\d[^|]{0,60}\|\s*")


def _strip_counter_prefix(text: str) -> str:
    return _COUNTER_PREFIX.sub("", (text or "").strip(), count=1).strip()


def _short_name(text: str, limit: int = 70) -> str:
    """A card-sized name out of a caption. A reel's caption is a paragraph; a card needs
    a title, so we take the first sentence and cut on a word boundary."""
    s = " ".join((text or "").split())
    if not s:
        return ""
    for sep in (". ", "! ", "? ", " — ", " – ", " | "):
        i = s.find(sep)
        if 0 < i <= limit:
            s = s[:i]
            break
    if len(s) > limit:
        s = (s[:limit].rsplit(" ", 1)[0] or s[:limit]).rstrip(" ,;:—–-") + "…"
    return s.strip()


def _doc_from_meta(url: str, og: dict, text: str) -> str:
    """What the AI gets to describe: the caption the page carries, then whatever the
    client grabbed, then the link. On social pages title and description are the same
    caption at two lengths — keeping both would just repeat it, so we keep the fuller."""
    title = _strip_counter_prefix(og.get("title", ""))
    desc = (og.get("description") or "").strip()
    parts = []
    if title:
        parts.append(title)
    if desc and not (title and (desc[:60] in title or title[:60] in desc)):
        parts.append(desc)
    if og.get("site_name"):
        parts.append(f"Published on: {og['site_name']}")
    parts.append(f"Link: {og.get('url') or url}")
    if (text or "").strip():
        parts.append(text.strip())
    return "\n\n".join(parts)


async def ext_capture(
    url: str,
    title: str,
    text: str,
    user_id: int | None,
    shared: bool,
    *,
    text_kind: str = "page",
    via: str = "extension",
    patience: float = 8.0,
    comments: list[dict] | None = None,
) -> dict:
    """"Add this" from the browser extension, the phone's share sheet or the MCP. The
    link is written into the capture queue (captures.py) before this returns, and the
    queue's one worker turns it into a real card, described by the AI from the page
    and the text that came with it (see run_capture). Nothing is left empty: even if
    the AI fails, the card keeps the name, link and text it arrived with.

    Raises captures.QueueBusy when the save could not be written. `patience` is how
    long to wait for a busy database first: the phone gives up on its request after
    15 seconds, an assistant can wait longer. `comments`: the post's first comments,
    already cleaned (comments.clean); they replace the card's stored ones."""
    from vivatlas import captures

    queued = await captures.enqueue(
        url=url,
        title=title,
        text=text,
        user_id=user_id,
        shared=shared,
        text_kind=text_kind,
        via=via,
        patience=patience,
        comments=comments,
    )
    return {"kind": "processing", **queued}


async def run_capture(job: dict) -> int | None:
    """What the capture queue's worker does with one job. Returns the card's id.

    A GitHub repo link becomes a card the same way any page does. VIVATLAS never
    writes to Git: copying a repository somewhere is a different job for a
    different tool."""
    return await _process_web_capture(
        (job.get("url") or "").strip(),
        job.get("title") or "",
        job.get("text") or "",
        job.get("user_id"),
        bool(job.get("shared")),
        text_kind=job.get("text_kind") or "page",
        comments_json=job.get("comments_json") or "",
    )


# Text an assistant sent along with a link (a transcript of the video, its notes)
# goes under the page's own caption, marked, so the AI can tell the two apart.
_NOTE_LABEL = "Sent with the link:"


def _doc_with_note(url: str, og: dict, note: str) -> str:
    base = _doc_from_meta(url, og, "") if og else (f"Link: {url}" if url else "")
    note = (note or "").strip()
    if not note:
        return base
    return f"{base}\n\n{_NOTE_LABEL}\n{note}" if base else note


def _merged_doc(old: str, new: str, note: str = "") -> str:
    """The text a card keeps when its link is added again. A bare link gives way to
    anything fuller, and a note that wasn't there yet is added under what was. What
    the card already had is otherwise kept."""
    old_s, new_s = (old or "").strip(), (new or "").strip()
    if len(old_s) < _THIN_CAPTURE_CHARS:
        return new if len(new_s) > len(old_s) else old
    note = (note or "").strip()
    if note and note not in old:
        return f"{old.rstrip()}\n\n{_NOTE_LABEL}\n{note}"
    return old


async def _describe_with_ai(
    text_model,
    embed_model,
    *,
    name: str,
    artifact_type: str,
    doc: str,
    full_name: str | None = None,
    file_count: int = 0,
    current: dict | None = None,
) -> dict:
    """Everything the AI adds to a card, asked for while no database transaction is open.

    SQLite lets one writer in at a time, and a session that has written anything keeps
    the database locked until it commits. The AI pass used to run inside such a
    session, so a save that arrived during an AI call waited, ran out of patience and
    failed with "database is locked". Here the AI works from plain values, and
    _apply_summaries and _apply_extras write its answers in one short step afterwards.

    `current` holds the card's present descriptions: if the AI can't write new ones,
    the vector and the tags are worked out from those."""
    ai: dict = {
        "summaries": None,
        "summary_model": None,
        "summary_error": None,
        "translations_json": None,
        "embedding": None,
        "ai_tags": None,
        "tag_origin": getattr(text_model, "model", "model"),
    }
    now = current or {}
    card = SimpleNamespace(
        name=name,
        artifact_type=artifact_type,
        summary_short=now.get("summary_short") or "",
        summary_normal=now.get("summary_normal") or "",
        summary_technical=now.get("summary_technical") or "",
        translations_json=None,
    )
    if text_model is not None:
        try:
            summaries = await summarize(
                text_model,
                full_name=full_name or name,
                artifact_type=artifact_type,
                doc_text=doc,
                file_count=file_count,
            )
            ai["summaries"] = {
                key: summaries[key]
                for key in ("summary_short", "summary_normal", "summary_technical")
            }
            ai["summary_model"] = getattr(text_model, "model", None)
            for key, value in ai["summaries"].items():
                setattr(card, key, value)
        except Exception as exc:  # noqa: BLE001 - keep the card, note why
            ai["summary_error"] = str(exc)[:500]
            log.warning("AI description failed for %s: %s", name, exc)
        if ai["summaries"]:
            try:
                await cardtext.fill_translations(text_model, card)
                ai["translations_json"] = card.translations_json
            except Exception as exc:  # noqa: BLE001 - a card without translations is still a card
                log.warning("translation failed for %s: %s", name, exc)
    # Extras, and they share the AI's rate limit: a failure here must not cost the
    # card its description.
    if embed_model is not None:
        try:
            ai["embedding"] = await compute_embedding(embed_model, card)
        except Exception as exc:  # noqa: BLE001
            log.warning("embedding failed for %s: %s", name, exc)
    if text_model is not None:
        try:
            ai["ai_tags"] = await ai_tags(text_model, card)
        except Exception as exc:  # noqa: BLE001
            log.warning("tagging failed for %s: %s", name, exc)
    return ai


def _apply_summaries(art: Artifact, ai: dict) -> bool:
    """The AI's descriptions onto the card. True if there were any."""
    if ai["summaries"]:
        art.summary_short = ai["summaries"]["summary_short"]
        art.summary_normal = ai["summaries"]["summary_normal"]
        art.summary_technical = ai["summaries"]["summary_technical"]
        art.summary_model = ai["summary_model"]
        art.summary_error = None
        if ai["translations_json"]:
            art.translations_json = ai["translations_json"]
    if ai["summary_error"]:
        art.summary_error = ai["summary_error"]
    return bool(ai["summaries"])


def _apply_extras(session, art: Artifact, ai: dict) -> None:
    """The vector and the tags (the derived ones always, the AI's when it answered)."""
    if ai["embedding"]:
        store_embedding(session, art.id, ai["embedding"])
    apply_tag_candidates(session, art, ai["ai_tags"], origin=ai["tag_origin"])


def _file_capture(session, art: Artifact, user_id: int | None) -> None:
    """Put a private capture into one of its owner's folders, once. A card that is
    already in one of their folders stays where it is: a link added again must not
    be filed a second time, and the database refuses the same folder twice."""
    if user_id is None:
        return
    filed = session.scalar(
        select(ArtifactCategory.id)
        .join(Category, Category.id == ArtifactCategory.category_id)
        .where(ArtifactCategory.artifact_id == art.id, Category.owner_user_id == user_id)
        .limit(1)
    )
    if filed is not None:
        return
    auto_cid = _auto_category(session, art, user_id)
    if auto_cid is not None:
        session.add(ArtifactCategory(artifact_id=art.id, category_id=auto_cid))


async def _process_web_capture(
    url: str,
    title: str,
    text: str,
    user_id: int | None,
    shared: bool,
    text_kind: str = "page",
    comments_json: str = "",
) -> int | None:
    """Turn a captured page or link into a real card: described by the AI, embedded,
    tagged, and in the catalogue. Returns the card's id.

    The card is saved first, with the name, link and text in hand, so a failing AI
    leaves a plain card, never nothing. No database lock is held while the page is
    fetched or the AI answers: the card is written in one short step, the AI is asked
    with plain values, and its answers are written in a second short step."""
    from vivatlas.captures import run_db

    note = text_kind == "note"
    text = text or ""
    # Only a web address is opened, named after or kept as the card's link.
    url = safe_link(url)
    # Nothing but the link in hand (a phone share): open the page and read its caption,
    # or the card ends up described as "a link to a Facebook post": accurate and no use.
    # Text an assistant sent WITH a link (a transcript, say) doesn't replace the page's
    # own caption, so then the page is always opened.
    og: dict = {}
    if note or len(text.strip()) < _THIN_CAPTURE_CHARS:
        og = await fetch_page_meta(url, timeout=settings.http_timeout_seconds)

    # A name even without a title or the AI: the page's own caption, else 'owner/repo'
    # or the last path segment of the link. Never the literal "draft".
    display_name = (
        title.strip()
        or _short_name(_strip_counter_prefix(og.get("title", "")))
        or _short_name(og.get("description", ""))
        or _name_from_url(url)
        or url
    )
    if note:
        doc_text = _doc_with_note(url, og, text)
    else:
        doc_text = _doc_from_meta(url, og, text) if og else text

    def save_card():
        with session_scope() as session:
            aid = _link_card(session, user_id, url, display_name, "", doc_text)
            art = session.get(Artifact, aid)
            if art is None:
                return None
            # In the catalogue straight away, so even if the AI is slow or unavailable
            # the card is there.
            art.artifact_type = "page"
            art.owner_user_id = user_id
            art.shared = shared
            art.is_new = True
            art.hidden = False
            merged = _merged_doc(art.doc_text or "", doc_text, text if note else "")
            if merged != (art.doc_text or ""):
                art.doc_text = merged
                index_artifact_for_words(session, art)
            # Comments sent with the link replace the ones kept before; a save
            # without any leaves them as they are.
            if comments_json:
                art.comments_json = comments_json
            current = {
                "summary_short": art.summary_short,
                "summary_normal": art.summary_normal,
                "summary_technical": art.summary_technical,
            }
            # The AI reads the post's comments after its text; the card keeps them apart.
            ai_doc = cm.doc_for_ai(art.doc_text or "", art.comments_json)
            return aid, (art.name or display_name or url), ai_doc, current

    saved = await run_db(save_card, patience=120)
    if saved is None:
        return None
    aid, name, doc, current = saved

    try:
        text_model = build_text_model()
    except Exception:
        text_model = None
    try:
        embed_model = build_embedding_model()
    except Exception:
        embed_model = None
    try:
        ai = await _describe_with_ai(
            text_model, embed_model, name=name, artifact_type="page", doc=doc, current=current
        )

        def save_ai() -> None:
            with session_scope() as session:
                art = session.get(Artifact, aid)
                if art is None:
                    return
                _apply_summaries(art, ai)
                _apply_extras(session, art, ai)
                index_artifact_for_words(session, art)
                if not shared:
                    _file_capture(session, art, user_id)

        await run_db(save_ai, patience=120)
    finally:
        if text_model is not None:
            await text_model.aclose()
        if embed_model is not None:
            await embed_model.aclose()
    return aid
