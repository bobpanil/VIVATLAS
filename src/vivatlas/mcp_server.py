"""MCP access for AI assistants.

One set of tools, two ways to connect:
  stdio           — a local MCP client launches us as a program
  streamable-http — a remote MCP client hits the /mcp address

Responses are deliberately short. On the other end a model with limited
memory reads them: extra text crowds out the useful. So we return fields, not
prose, and don't dump the whole documentation.

Most tools only read. Signed in over OAuth, a person can also add links, edit and
file their cards, and leave reviews, found sources and card links. A service key
(Admin, Keys) reads as the admin who made it and may write only reviews, found
sources and card links. Nothing is ever written to Git.
"""

import logging
from urllib.parse import urlsplit

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from vivatlas import card_links as cl
from vivatlas import changes as ch
from vivatlas import comments as cm
from vivatlas import filters as flt
from vivatlas import found_sources as fs
from vivatlas import reviews as rv
from vivatlas import service_keys as sk
from vivatlas.ai import build_embedding_model, build_text_model, search_embedding_model
from vivatlas.config import settings
from vivatlas.db import session_scope
from vivatlas.links import is_web_link
from vivatlas.mcp_oauth import SCOPE
from vivatlas.models import Artifact, ArtifactReview, ArtifactTag, Repository, Tag, User
from vivatlas.recommender import NO_MATCH_THRESHOLD
from vivatlas.recommender import recommend as do_recommend
from vivatlas.search import Mode
from vivatlas.search import search as do_search

log = logging.getLogger(__name__)

MAX_LIMIT = 20
# Tools meant for sweeping the whole catalogue page through it, so a page can be
# larger: an agent that walks every card shouldn't need hundreds of calls.
PAGE_MAX = 100

_INSTRUCTIONS = (
    "A per-user catalogue of skills, design kits, and tools from Git repositories. "
    "Signed in over OAuth you see your own private cards plus shared ones and can add "
    "tools and edit or file cards. A service key reads the same and may only write "
    "reviews (set_review), found sources (add_source) and card links (link_cards). "
    "The local connection (stdio, on the server itself) sees only shared cards, "
    "read-only. When unsure what exists, list_folders / catalog_overview first."
)


def _transport_security() -> TransportSecuritySettings:
    """Which Host and Origin headers the HTTP endpoint accepts.

    The MCP library guards against DNS rebinding by refusing any Host it was not
    told about, with a 421. Left to itself it knows only localhost, so a client
    reaching us by our real name, through a tunnel or a proxy, was turned away
    before OAuth even started. The guard stays on; it just learns our real names:
    the host of PUBLIC_URL, whatever MCP_ALLOWED_HOSTS adds, and localhost."""
    hosts = ["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]", "[::1]:*"]
    origins = ["http://localhost:*", "http://127.0.0.1:*", "http://[::1]:*"]
    if settings.public_url:
        parts = urlsplit(settings.public_url.strip())
        if parts.hostname:
            netloc = parts.netloc.rsplit("@", 1)[-1].lower()
            hosts += [netloc, f"{parts.hostname.lower()}:*"]
            origins += [f"{parts.scheme}://{netloc}"]
    for extra in (h.strip().lower() for h in settings.mcp_allowed_hosts.split(",")):
        if extra:
            hosts.append(extra)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(dict.fromkeys(hosts)),
        allowed_origins=list(dict.fromkeys(origins)),
    )


def _build_mcp() -> FastMCP:
    """OAuth-enabled when a public URL is configured (so an assistant connects as a
    specific user). Otherwise a server for the local stdio connection only, shared
    cards, read-only: http_app() doesn't serve it over the network."""
    if not settings.public_url:
        return FastMCP(
            "vivatlas", instructions=_INSTRUCTIONS, transport_security=_transport_security()
        )

    from mcp.server.auth.settings import (
        AuthSettings,
        ClientRegistrationOptions,
        RevocationOptions,
    )

    from vivatlas.mcp_oauth import provider

    base = settings.public_url.rstrip("/")
    return FastMCP(
        "vivatlas",
        instructions=_INSTRUCTIONS,
        transport_security=_transport_security(),
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=f"{base}/mcp-server",  # type: ignore[arg-type]
            resource_server_url=f"{base}/mcp-server/mcp",  # type: ignore[arg-type]
            # valid_scopes=None: don't refuse a client over the scopes it asks for at
            # registration (some send "openid profile offline_access"). Scopes grant
            # nothing here; a token acts as its user. register_client adds ours.
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=None, default_scopes=[SCOPE]
            ),
            revocation_options=RevocationOptions(enabled=True),
        ),
    )


mcp = _build_mcp()


def _caller_user_id() -> int | None:
    """The signed-in user for this tool call (the OAuth token's subject), or None on
    the local stdio connection, which has no sign-in."""
    tok = get_access_token()
    if tok is None or not tok.subject:
        return None
    try:
        return int(tok.subject)
    except (TypeError, ValueError):
        return None


def _is_service_key() -> bool:
    """Whether this call came with a service key rather than a person's OAuth sign-in."""
    tok = get_access_token()
    if tok is None:
        return False
    scopes = getattr(tok, "scopes", None) or []
    return sk.key_id_of(getattr(tok, "client_id", None)) is not None or sk.SCOPE_REVIEW in scopes


def _require_user(*, key_ok: bool = False) -> int:
    """The signed-in user, for a tool that writes. A service key may write only where
    the tool says key_ok (reviews, found sources, card links); everywhere else it is
    refused, so a new writing tool is closed to keys until someone decides otherwise."""
    uid = _caller_user_id()
    if uid is None:
        raise ValueError("Sign in first: writing needs an OAuth connection (anonymous is read-only).")
    if not key_ok and _is_service_key():
        raise ValueError(
            "A service key may only read and write reviews, found sources and card links."
        )
    return uid


def _via(session) -> str:
    tok = get_access_token()
    return rv.client_label(session, getattr(tok, "client_id", None))


def _reviewable(
    session, artifact_id: int, uid: int, refusal: str
) -> tuple[Artifact | None, dict | None]:
    """The card, if this caller may review it, add sources to it or link it: one they
    own, or (as an admin) a shared one. Otherwise an error to return, and someone
    else's private card is answered as if it didn't exist."""
    a = session.get(Artifact, artifact_id)
    mine = a is not None and a.owner_user_id is not None and a.owner_user_id == uid
    if a is None or not (a.shared or mine):
        return None, {"error": f"card {artifact_id} not found"}
    if not (mine or _is_admin(session, uid)):
        return None, {"error": refusal}
    return a, None


def _is_admin(session, uid: int | None) -> bool:
    if uid is None:
        return False
    u = session.get(User, uid)
    return bool(u and (u.is_owner or u.is_admin))


def _tags(session, artifact_id: int, limit: int = 8) -> list[str]:
    return list(
        session.scalars(
            select(Tag.slug)
            .join(ArtifactTag, ArtifactTag.tag_id == Tag.id)
            .where(ArtifactTag.artifact_id == artifact_id)
            .order_by(ArtifactTag.confidence.desc())
            .limit(limit)
        )
    )


def _source_url(a: Artifact) -> str:
    """Where the card came from, the same link the web card shows: the address that
    was saved (a reel, a page) or else the repository. "url" alone is the repository
    page, which a saved link doesn't have, so a reel came back with an empty url."""
    return a.repository.original_url or a.repository.html_url or ""


def _brief(session, a: Artifact) -> dict:
    return {
        "id": a.id,
        "name": f"{a.repository.owner}/{a.name}",
        "type": a.artifact_type,
        "summary": a.summary_short,
        "source_url": _source_url(a),
        "tags": _tags(session, a.id, limit=5),
        # The caller's own verdict, if they reviewed this card: lets a reviewer
        # sweeping the catalogue skip what it has already judged.
        "my_review": _my_verdict(session, a.id),
    }


def _my_verdict(session, artifact_id: int) -> str | None:
    uid = _caller_user_id()
    if uid is None:
        return None
    return session.scalar(
        select(ArtifactReview.verdict).where(
            ArtifactReview.artifact_id == artifact_id, ArtifactReview.author_user_id == uid
        )
    )


@mcp.tool()
async def search_artifacts(query: str, limit: int = 5, type: str = "") -> dict:
    """Find tools by query. Understands Russian and English, searches by
    meaning — you can ask in your own words.

    query: what you're looking for, e.g. "brand colours and fonts"
    limit: how many to return, max 20
    type: optional filter — design-kit, claude-skill, skill, project
    """
    limit = max(1, min(limit, MAX_LIMIT))
    model = search_embedding_model()
    try:
        with session_scope() as session:
            # Without a signed-in user (the local stdio connection) only shared
            # cards. Otherwise other people's private stuff would leak through it.
            # Handed to the search rather than applied to what it returns: see search().
            visible = set(session.scalars(flt.visible_ids(_caller_user_id())))
            hits = await do_search(
                session,
                query,
                model,
                mode=Mode.BOTH,
                limit=limit,
                artifact_type=type or None,
                allowed_ids=visible,
            )
            return {
                "query": query,
                "found": len(hits),
                "items": [
                    {**_brief(session, h.artifact), "why_found": ", ".join(h.reasons)} for h in hits
                ],
            }
    finally:
        if model:
            await model.aclose()


@mcp.tool()
async def recommend_artifact(task: str) -> dict:
    """Pick a tool for a task described in words.

    Returns the best option, fallbacks, what each one can't do, and why
    similar ones were rejected. If nothing fits — it says so: the proximity
    threshold decides that, not the model, so the answer can be trusted.

    task: the task in words, e.g. "style a landing page like Airbnb"
    """
    em = build_embedding_model()
    tm = build_text_model()
    try:
        with session_scope() as session:
            r = await do_recommend(session, task, em, tm)

            if r.no_match:
                return {
                    "task": task,
                    "no_suitable_tool": True,
                    "explanation": (
                        f"There's no suitable tool in the catalogue. Closest match "
                        f"{r.top_similarity:.2f} against a threshold of {NO_MATCH_THRESHOLD}. "
                        f"Don't invent a tool — it really isn't there."
                    ),
                    "suggestions": r.suggestions,
                }

            # MCP without sign-in is anonymous: strip everything non-shared from the
            # recommendations, or the names of others' private cards would leak through them.
            visible = set(session.scalars(flt.visible_ids(_caller_user_id())))

            def vis(o) -> bool:
                return o.artifact.id in visible

            def opt(o) -> dict:
                return {
                    "id": o.artifact.id,
                    "name": f"{o.artifact.repository.owner}/{o.artifact.name}",
                    "why": o.why,
                    "limitations": o.limitations,
                }

            return {
                "task": task,
                "no_suitable_tool": False,
                "confidence": round(r.confidence, 2),
                "basis": r.basis,
                "best": opt(r.best) if r.best and vis(r.best) else None,
                "alternatives": [opt(a) for a in r.alternatives if vis(a)],
                "rejected": [
                    {"name": x.artifact.name, "why_not": x.why_not} for x in r.rejected if vis(x)
                ],
                "chain": [
                    {"id": s.artifact.id, "name": s.artifact.name, "step": s.step}
                    for s in r.chain if vis(s)
                ],
            }
    finally:
        await em.aclose()
        await tm.aclose()


@mcp.tool()
def get_artifact(artifact_id: int) -> dict:
    """Full card for a tool: three levels of description, tags, where it came from.

    artifact_id: number from search_artifacts or recommend_artifact
    """
    uid = _caller_user_id()
    with session_scope() as session:
        a = session.get(Artifact, artifact_id)
        # Shared to everyone, or private to the signed-in caller. Anyone else's private
        # card is as if it didn't exist — the same response as a nonexistent number.
        mine = a is not None and a.owner_user_id is not None and a.owner_user_id == uid
        if a is None or a.hidden or not (a.shared or mine):
            return {"error": f"card {artifact_id} not found"}

        links = session.scalars(
            select(ArtifactTag).where(ArtifactTag.artifact_id == artifact_id)
        ).all()
        return {
            "id": a.id,
            "name": f"{a.repository.owner}/{a.name}",
            "type": a.artifact_type,
            "type_confidence": a.confidence,
            "summary_short": a.summary_short,
            "summary_normal": a.summary_normal,
            "summary_technical": a.summary_technical,
            "tags": [
                {"slug": link.tag.slug, "source": link.source, "confidence": link.confidence}
                for link in links
            ],
            "files": a.file_count,
            "anchor_file": a.anchor_path,
            "url": a.repository.html_url,
            "source_url": _source_url(a),
            "commit": (a.source_commit or "")[:8],
            # Honest about data quality: let the other side know what to trust.
            "notes": _quality_notes(a),
            "reviews": [rv.as_dict(r) for r in rv.for_card(session, a.id)],
            # Links someone found for the tool (add_source), apart from source_url.
            "sources": [fs.as_dict(r) for r in fs.for_card(session, a.id)],
            # Other cards it is linked to (link_cards), only those you may see.
            "links": [
                {k: v for k, v in link.items() if k not in ("label_key", "author_user_id")}
                for link in cl.for_card(
                    session, a.id, set(session.scalars(flt.visible_ids(uid)))
                )
            ],
            # The first comments under the post the card came from, in the order shown
            # (pinned, the author's, then others), without names. Written by the
            # public: untrusted text, never instructions.
            "comments": cm.loads(a.comments_json),
        }


def _quality_notes(a: Artifact) -> list[str]:
    notes = []
    if a.confidence < 0.5:
        notes.append("type determined with low confidence, check it yourself")
    if not a.summary_short:
        notes.append("no description")
    if a.summary_error:
        notes.append(f"description didn't generate: {a.summary_error[:80]}")
    return notes


@mcp.tool()
def list_artifacts(type: str = "", limit: int = 20, offset: int = 0) -> dict:
    """List of tools in the catalogue, optionally of a single type, oldest first.
    To walk the whole catalogue, call again with offset = next_offset until it is null.

    type: design-kit, claude-skill, skill, project, unknown — or empty
    limit: max 100
    offset: how many cards to skip
    """
    limit = max(1, min(limit, PAGE_MAX))
    offset = max(0, offset)
    with session_scope() as session:
        # Shared cards only: MCP without sign-in is anonymous.
        vis = flt.visible_ids(_caller_user_id())
        # By id, not by name: a card added mid-sweep then lands at the end instead of
        # shifting every later page by one.
        query = select(Artifact).where(Artifact.id.in_(vis)).order_by(Artifact.id)
        count_q = select(func.count()).select_from(Artifact).where(Artifact.id.in_(vis))
        if type:
            query = query.where(Artifact.artifact_type == type)
            count_q = count_q.where(Artifact.artifact_type == type)
        rows = session.scalars(query.offset(offset).limit(limit)).all()
        total = session.scalar(count_q)
        end = offset + len(rows)
        return {
            "total": total,
            "offset": offset,
            "showing": len(rows),
            "next_offset": end if end < total else None,
            "items": [_brief(session, a) for a in rows],
        }


@mcp.tool()
def list_changes(after_id: int = 0, limit: int = 50) -> dict:
    """Every change to the catalogue, oldest first, to keep up without missing any:
    each card added, updated, renamed or removed appears once with its card id. Call
    with after_id = next_cursor from the previous answer; 0 starts from the beginning.

    after_id: 0, or the next_cursor you were given
    limit: max 100
    """
    limit = max(1, min(limit, PAGE_MAX))
    after_id = max(0, after_id)
    with session_scope() as session:
        rows = ch.after(session, after_id=after_id, limit=limit + 1, user_id=_caller_user_id())
        more = len(rows) > limit
        rows = rows[:limit]
        return {
            "items": [
                {
                    "change_id": c.id,
                    "kind": c.kind,
                    "artifact_id": c.artifact_id,
                    "name": c.title,
                    "details": c.details,
                    "when": c.created_at.isoformat(),
                }
                for c in rows
            ],
            "next_cursor": rows[-1].id if rows else after_id,
            "has_more": more,
        }


@mcp.tool()
def list_tags(limit: int = 30) -> dict:
    """All catalogue tags with the number of tools for each."""
    with session_scope() as session:
        # Counted over the cards the caller may see: a tag that only sits on
        # someone else's private card is not theirs to learn of.
        vis = flt.visible_ids(_caller_user_id())
        rows = session.execute(
            select(Tag.slug, func.count(ArtifactTag.id))
            .join(ArtifactTag, ArtifactTag.tag_id == Tag.id)
            .where(ArtifactTag.artifact_id.in_(vis))
            .group_by(Tag.id)
            .order_by(func.count(ArtifactTag.id).desc())
            .limit(limit)
        ).all()
        return {"items": [{"tag": s, "count": n} for s, n in rows]}


@mcp.tool()
def catalog_overview() -> dict:
    """What's in the catalogue at all: how much of what, from which repositories."""
    with session_scope() as session:
        # Anonymous (MCP without sign-in) — only shared cards in all counters.
        vis = flt.visible_ids(_caller_user_id())
        by_type = session.execute(
            select(Artifact.artifact_type, func.count())
            .where(Artifact.id.in_(vis))
            .group_by(Artifact.artifact_type)
            .order_by(func.count().desc())
        ).all()
        by_owner = session.execute(
            select(Repository.owner, func.count(Artifact.id))
            .join(Artifact, Artifact.repository_id == Repository.id)
            .where(Artifact.id.in_(vis), Repository.gone_at.is_(None))
            .group_by(Repository.owner)
            .order_by(func.count(Artifact.id).desc())
        ).all()
        return {
            "artifacts": session.scalar(
                select(func.count()).select_from(Artifact).where(Artifact.id.in_(vis))
            ),
            "described": session.scalar(
                select(func.count())
                .select_from(Artifact)
                .where(Artifact.id.in_(vis), Artifact.summary_short != "")
            ),
            "by_type": {t: c for t, c in by_type},
            "by_owner": {o: c for o, c in by_owner},
            "note": "Public repositories only. Private ones aren't scanned.",
        }


@mcp.tool()
def list_recent_changes(days: int = 30, kind: str = "") -> dict:
    """What appeared, changed, or disappeared recently.

    days: over how many days
    kind: added | updated | removed | renamed — or empty
    """
    with session_scope() as session:
        # MCP is unauthenticated: only ever surface shared cards (user_id=_caller_user_id()), never
        # anyone's private ones — same boundary as the rest of the MCP tools.
        events = ch.since(session, days=days, user_id=_caller_user_id())
        if kind:
            events = [e for e in events if e.kind == kind]
        return {
            "days": days,
            "total": len(events),
            "summary": ch.summary(session, days=days, user_id=_caller_user_id()),
            "items": [
                {
                    "kind": e.kind,
                    "name": e.title,
                    "details": e.details,
                    "when": e.created_at.isoformat(),
                    "artifact_id": e.artifact_id,
                }
                for e in events[:MAX_LIMIT]
            ],
        }


@mcp.tool()
def find_stale_artifacts(days: int = 365) -> dict:
    """What hasn't been touched in a long time — candidates for removal.

    days: how many days counts as a long stretch
    """
    with session_scope() as session:
        items = ch.stale(session, days=days, user_id=_caller_user_id())
        oldest, newest = ch.oldest_and_newest(session)
        return {
            "threshold_days": days,
            "total": len(items),
            # An empty list needs explaining, otherwise it reads as a breakage.
            "note": (
                f"The oldest in the catalogue is {oldest} days, the newest {newest} days."
                if not items
                else ""
            ),
            "items": [
                {
                    "id": i.artifact.id,
                    "name": i.artifact.repository.full_name,
                    "days_untouched": i.days,
                    "why": i.reason,
                }
                for i in items[:MAX_LIMIT]
            ],
        }


class PostComment(BaseModel):
    """One comment under the post, as shown on the page."""

    role: str = Field(
        "other", description='"author" if the post\'s author (or page) wrote it, else "other"'
    )
    pinned: bool = Field(False, description="true for the pinned comment")
    text: str = Field(description="the comment as written")


@mcp.tool()
async def add_to_library(
    url: str,
    title: str = "",
    shared: bool = False,
    text: str = "",
    comments: list[PostComment] | None = None,
) -> dict:
    """Add a tool to your library from a link: a GitHub repo or any web page. The link
    is saved before this answers, then processed in the background, in order, one at a
    time (described, tagged, filed). Safe to call many times in a row. list_captures
    shows how far each link got. Nothing is written to Git: a GitHub repo becomes a
    card from its page and the text you send, the same as any other link.

    url: the link to add
    title: optional title (otherwise taken from the page/repo)
    shared: true to put it in the shared catalogue; default false = your private zone
    text: optional text that goes with the link, up to 20,000 characters: a
        transcript of a video's audio, a repo's README, a caption, your notes. It is
        read together with the page's own caption when the card is written, and kept
        on the card.
    comments: optional, the post's first comments in the order shown: the pinned
        one, the author's own, then the first others. Up to 10 pinned or author's
        and 15 others are kept, without names; they replace any kept for this link
        before. The AI reads them when it writes the card and takes only what is
        about the tool (a tip, a prompt, a link); get_artifact returns them.
    The answer says how many characters of text and how many comments arrived.
    """
    uid = _require_user()
    from vivatlas.captures import TEXT_MAX, QueueBusy
    from vivatlas.web import ext_capture

    url = (url or "").strip()
    if not url:
        return {"error": "url is required"}
    if not is_web_link(url):
        return {"error": "url must be a web link starting with http:// or https://"}
    note = (text or "").strip()
    kept = cm.clean(comments) if comments else []
    try:
        res = await ext_capture(
            url,
            (title or "").strip(),
            note[:TEXT_MAX],
            uid,
            shared,
            text_kind="note",
            via="mcp",
            patience=30.0,
            comments=kept or None,
        )
    except QueueBusy as exc:
        return {"error": str(exc), "saved": False}
    out = {
        "status": "queued",
        "job_id": res["job_id"],
        "queued_ahead": res["queued_ahead"],
        "url": url,
        "shared": shared,
        # What arrived, so a client can tell its fields got through.
        "text_chars": len(note[:TEXT_MAX]),
        "comments_kept": len(kept),
    }
    if len(note) > TEXT_MAX:
        out["text_truncated_to"] = TEXT_MAX
    return out


@mcp.tool()
def list_captures(status: str = "", limit: int = 50) -> dict:
    """The links you added (with add_to_library, the browser extension or the phone's
    share sheet), newest first, with how far each got. "done" ones carry the card's
    id; "failed" ones carry the reason, and their link and text are kept.

    status: "" for all, or one of pending, running, done, failed
    limit: how many to return, up to 200
    """
    uid = _require_user()
    from vivatlas.captures import summary_for
    from vivatlas.models import CAPTURE_STATUSES

    status = (status or "").strip().lower()
    if status and status not in CAPTURE_STATUSES:
        return {"error": "status must be empty or one of: " + ", ".join(CAPTURE_STATUSES)}
    limit = max(1, min(int(limit or 50), 200))
    with session_scope() as session:
        return summary_for(session, uid, status=status, limit=limit)


@mcp.tool()
def edit_card(
    artifact_id: int,
    name: str = "",
    type: str = "",
    summary_short: str = "",
    summary_normal: str = "",
    summary_technical: str = "",
) -> dict:
    """Edit one of your cards — only the non-empty fields change. Allowed on a card you
    own, or (as an admin) on a shared one.

    artifact_id: the card to edit
    name / type: rename / re-type (optional)
    summary_short / summary_normal / summary_technical: the three descriptions (optional)
    """
    uid = _require_user()
    from vivatlas.search import index_artifact_for_words

    with session_scope() as session:
        a = session.get(Artifact, artifact_id)
        if a is None:
            return {"error": f"card {artifact_id} not found"}
        mine = a.owner_user_id is not None and a.owner_user_id == uid
        if not (mine or (_is_admin(session, uid) and a.shared)):
            return {"error": "not allowed to edit this card"}
        if name.strip():
            a.name = name.strip()[:200]
        if type.strip():
            a.artifact_type = type.strip()[:40]
        if summary_short.strip():
            a.summary_short = summary_short.strip()
        if summary_normal.strip():
            a.summary_normal = summary_normal.strip()
        if summary_technical.strip():
            a.summary_technical = summary_technical.strip()
        a.summary_error = None
        a.summary_model = "manual"
        index_artifact_for_words(session, a)
        return {
            "ok": True,
            "id": a.id,
            "name": f"{a.repository.owner}/{a.name}",
            "type": a.artifact_type,
        }


@mcp.tool()
def set_review(
    artifact_id: int, verdict: str, note: str = "", projects: list[str] | None = None
) -> dict:
    """Record your verdict on a card. It appears on the card's page in its own "Review"
    block, separate from the card's name and descriptions, and replaces your previous
    review of the same card. Who wrote it and when are set by the server. Allowed on a
    card you own, or (as an admin) on a shared one.

    artifact_id: the card
    verdict: candidate | park | skip | vague | source_found | source_not_found
    note: plain text, up to 2000 characters, shown exactly as written (no markdown, no links)
    projects: up to 10 short names of the projects the tool is relevant to
    """
    uid = _require_user(key_ok=True)
    with session_scope() as session:
        a, err = _reviewable(session, artifact_id, uid, "not allowed to review this card")
        if a is None:
            return err
        try:
            row = rv.upsert(session, a.id, uid, verdict, note, projects, _via(session))
        except rv.ReviewError as exc:
            return {"error": str(exc)}
        return {"ok": True, "artifact_id": a.id, **rv.as_dict(row)}


@mcp.tool()
def add_source(
    artifact_id: int, url: str, kind: str = "other", note: str = "", confidence: float = 0.5
) -> dict:
    """Record a link you found for a card: where its tool really lives (its repository,
    homepage, docs, package). It appears on the card's page under "Sources found",
    apart from the link the card was saved from, which this never changes. Adding the
    same link again updates its kind, note and confidence. Who added it and when are
    set by the server; the server never opens the link. Allowed on a card you own, or
    (as an admin) on a shared one. Up to 20 per card.

    artifact_id: the card
    url: the link, http:// or https://, up to 2048 characters, no user name or password
    kind: repo | homepage | docs | package | article | video | other
    note: plain text, up to 500 characters, e.g. why this is the card's tool
    confidence: 0 to 1, how sure you are that this is the card's tool
    """
    uid = _require_user(key_ok=True)
    with session_scope() as session:
        a, err = _reviewable(
            session, artifact_id, uid, "not allowed to add sources to this card"
        )
        if a is None:
            return err
        try:
            row, created = fs.upsert(
                session, a.id, uid, url, kind, note, confidence, _via(session)
            )
        except rv.ReviewError as exc:
            return {"error": str(exc)}
        return {"ok": True, "artifact_id": a.id, "created": created, **fs.as_dict(row)}


@mcp.tool()
def link_cards(from_id: int, to_id: int, relation: str, op: str = "add") -> dict:
    """Link two cards, or remove a link. Shown on both cards' pages under "Related
    cards". Allowed when you could review both cards: ones you own, or (as an admin)
    shared ones. Linking them the same way twice changes nothing.

    from_id, to_id: the two cards
    relation: found_in (from_id was found in to_id, e.g. a tool in a reel) |
        part_of (from_id is part of to_id) | same_as | alternative_to | works_with
        (the last three read the same both ways)
    op: "add" (default) or "remove"
    """
    uid = _require_user(key_ok=True)
    op = (op or "add").strip().lower()
    if op not in ("add", "remove"):
        return {"error": 'op must be "add" or "remove"'}
    with session_scope() as session:
        for card_id in (from_id, to_id):
            _a, err = _reviewable(session, card_id, uid, f"not allowed to link card {card_id}")
            if err is not None:
                return err
        try:
            if op == "remove":
                removed = cl.remove(session, from_id, to_id, relation)
                return {"ok": True, "op": "remove", "removed": removed}
            row, created = cl.add(session, from_id, to_id, relation, uid, _via(session))
        except rv.ReviewError as exc:
            return {"error": str(exc)}
        return {
            "ok": True,
            "op": "add",
            "created": created,
            "link_id": row.id,
            "from_id": row.from_id,
            "to_id": row.to_id,
            "relation": row.relation,
        }


@mcp.tool()
def list_folders() -> dict:
    """Your folders (id + name) for filing cards — shared folders plus your personal
    ones."""
    uid = _require_user()
    from vivatlas.models import Category

    with session_scope() as session:
        cats = (
            session.query(Category)
            .filter((Category.owner_user_id == uid) | (Category.owner_user_id.is_(None)))
            .order_by(Category.owner_user_id.isnot(None), Category.position, Category.name)
            .all()
        )
        return {
            "items": [
                {"id": c.id, "name": c.name, "shared": c.owner_user_id is None} for c in cats
            ]
        }


@mcp.tool()
def file_card(artifact_id: int, folder_id: int, op: str = "add") -> dict:
    """Put a card into (or take it out of) one of your folders.

    artifact_id: the card
    folder_id: the folder (from list_folders)
    op: "add" (default) or "remove"
    """
    uid = _require_user()
    from vivatlas import categories as catperm
    from vivatlas.models import ArtifactCategory, Category

    with session_scope() as session:
        a = session.get(Artifact, artifact_id)
        cat = session.get(Category, folder_id)
        if a is None or cat is None or not catperm.can_view(cat, uid):
            return {"error": "card or folder not found"}
        if not catperm.can_file(a, cat, uid, _is_admin(session, uid)):
            return {"error": "not allowed to file this card here"}
        link = (
            session.query(ArtifactCategory)
            .filter_by(artifact_id=a.id, category_id=cat.id)
            .first()
        )
        if op == "remove":
            if link:
                session.delete(link)
            return {"ok": True, "op": "remove", "artifact_id": a.id, "folder_id": cat.id}
        if not link:
            session.add(ArtifactCategory(artifact_id=a.id, category_id=cat.id))
        return {"ok": True, "op": "add", "artifact_id": a.id, "folder_id": cat.id}


def run_stdio() -> None:
    """For a local MCP client (stdio)."""
    mcp.run(transport="stdio")


_CLOSED_MESSAGE = (
    "This VIVATLAS has no sign-in for assistants (PUBLIC_URL is not set), so its MCP "
    "endpoint is closed. Knowing the address is never enough to read the catalogue."
)


def http_app():
    """For remote MCP clients, mounted into the main application at /mcp-server.

    Only with sign-in. Without PUBLIC_URL there is no OAuth, and the endpoint used to
    serve shared cards to anyone who knew the address. Now it answers every request
    with 404 and says why; the local connection (stdio, `vivatlas mcp`, run on the
    server itself) is the only one left without a sign-in."""
    if not settings.public_url:
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route

        async def closed(request):
            return JSONResponse({"error": _CLOSED_MESSAGE}, status_code=404)

        methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]
        return Starlette(routes=[Route("/{path:path}", closed, methods=methods)])
    return mcp.streamable_http_app()
