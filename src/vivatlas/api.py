"""REST API."""

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select, update

from vivatlas import auth, demo, i18n, security, webguard
from vivatlas import filters as flt
from vivatlas.admin_web import router as admin_router
from vivatlas.ai import search_embedding_model
from vivatlas.auth_web import router as auth_router
from vivatlas.config import settings
from vivatlas.db import session_scope
from vivatlas.models import Artifact, ArtifactTag, Repository, ScanRun, Source, Tag, TagSuppression
from vivatlas.search import Mode
from vivatlas.search import search as do_search
from vivatlas.settings_web import router as settings_router
from vivatlas.tagger import add_manual_tag, remove_tag
from vivatlas.web import BASE
from vivatlas.web import router as web_router

log = logging.getLogger(__name__)

# Daily background crawl of connected sources: new repositories arrive as
# cards and get flagged "new". We check once an hour, crawl no more than once
# a day. The last_auto_scan_at marker also acts as a lock between two servers
# (8710 and 8711): whoever sets it first does the crawl.
_AUTOSCAN_EVERY = timedelta(hours=24)
_AUTOSCAN_CHECK_SECONDS = 3600
_AUTOSCAN_WARMUP_SECONDS = 300

# Retry of failed AI summaries: more often than the daily crawl, since a quota
# hiccup should heal within the hour, not the day.
_RETRY_EVERY_SECONDS = 1800
_RETRY_WARMUP_SECONDS = 420
# Cards without a picture heal the same way summaries do. A batch rather than the
# lot: each card costs a README and an image, and a catalogue that has just been
# imported should not answer its first page load by fetching two hundred of them.
_PREVIEW_EVERY_SECONDS = 900   # idle: nothing left to do, look again in a while
_PREVIEW_DRAIN_SECONDS = 5     # busy: a full batch was found, so there is more
_PREVIEW_WARMUP_SECONDS = 30
_PREVIEW_BATCH = 20
# Which models Google and Ollama offer, for the admin's dropdowns. New models appear
# now and then; a few times a day is plenty, and saving new keys refreshes sooner.
_MODELS_WARMUP_SECONDS = 20
_MODELS_CHECK_SECONDS = 600    # look whether the list is due (stale or keys changed)


async def _autoscan_pass() -> None:
    from vivatlas.web import _scan_one_source

    now = datetime.now(UTC)
    edge = now - _AUTOSCAN_EVERY
    due = (Source.last_auto_scan_at.is_(None)) | (Source.last_auto_scan_at < edge)
    claimed: list[int] = []
    with session_scope() as session:
        # Both shared (admin, no owner) and personal sources that carry a token —
        # index_repository files each into the right zone from the source's owner.
        rows = session.execute(
            select(Source.id).where(Source.token_enc != "", due)
        ).all()
        for (sid,) in rows:
            # Claim the source atomically: set a fresh marker only if it's
            # still due. The other server sees a zero rowcount and skips it.
            res = session.execute(
                update(Source).where(Source.id == sid, due).values(last_auto_scan_at=now)
            )
            if res.rowcount:
                claimed.append(sid)
        session.commit()
    for sid in claimed:
        try:
            await _scan_one_source(sid, progress=None)  # quietly, no progress bar
        except Exception:
            log.exception("auto-scan of source %s failed", sid)


async def _autoscan_loop() -> None:
    await asyncio.sleep(_AUTOSCAN_WARMUP_SECONDS)  # don't burden startup itself
    while True:
        try:
            await _autoscan_pass()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("auto-scan: pass failed")
        await asyncio.sleep(_AUTOSCAN_CHECK_SECONDS)


async def _retry_loop() -> None:
    """Cards whose AI summary failed (a quota hiccup, usually) get another try on a
    short cadence — from the docs already stored, so no re-download and working cards
    are untouched. Separate from the daily crawl so a rate-limited batch heals within
    the hour instead of a day later."""
    await asyncio.sleep(_RETRY_WARMUP_SECONDS)
    while True:
        try:
            from vivatlas.web import retry_failed_summaries

            fixed = await retry_failed_summaries()
            if fixed:
                log.info("retry: filled in %d missing summaries", fixed)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("retry: pass failed")
        await asyncio.sleep(_RETRY_EVERY_SECONDS)


def _preview_next(idle: bool, examined: int, batch: int, paused: bool) -> tuple[bool, float]:
    """What the loop does after a pass: (retry covers next time?, how long to wait).

    Drain, then idle. A full batch means there is more of the same behind it, so
    the next pass follows in seconds. A short pass of blank cards means the blanks
    are done — and the covers are gone over NOW, not a quarter-hour later, which is
    what a plain "short pass = sleep" did: the first drawing waited fifteen minutes
    for a queue that was empty. A short pass of covers means a whole lap is done;
    then it sleeps properly and the next lap starts again from the blanks.

    A paused drawer (quota, a stalled queue) turns the cover pass off: revisiting a
    cover re-runs the whole hunt, README fetch included, and doing that every few
    seconds for cards that will only get the same cover back is not work.
    """
    if idle and paused:
        return False, _PREVIEW_EVERY_SECONDS
    if examined >= batch:
        return idle, _PREVIEW_DRAIN_SECONDS
    if not idle:
        return True, _PREVIEW_DRAIN_SECONDS
    return False, _PREVIEW_EVERY_SECONDS


async def _preview_loop() -> None:
    """Cards with no picture get one, by themselves.

    The finding and fetching is the same work a scan does; this is only what makes
    it reach cards the scan is not going to touch — everything that was already in
    the catalogue before pictures existed, and anything whose banner could not be
    read the first time. See _preview_next for the pacing.
    """
    await asyncio.sleep(_PREVIEW_WARMUP_SECONDS)
    idle = False
    while True:
        examined = 0
        paused = False
        try:
            from vivatlas import previews
            from vivatlas.web import fill_missing_previews

            paused = previews._drawing_paused()
            if not (idle and paused):
                filled, examined = await fill_missing_previews(_PREVIEW_BATCH, retry_covers=idle)
                if filled:
                    log.info("previews: %d card(s) got a picture", filled)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("previews: pass failed")
        idle, wait = _preview_next(idle, examined, _PREVIEW_BATCH, paused)
        await asyncio.sleep(wait)


async def _models_loop() -> None:
    """Keep the list of available AI models fresh by itself, so the admin picks a
    model from a dropdown instead of typing its name. Refreshes when the list is
    older than modellist.REFRESH_EVERY, or right after the keys changed."""
    await asyncio.sleep(_MODELS_WARMUP_SECONDS)
    while True:
        try:
            from vivatlas import modellist

            if modellist.is_stale(modellist.cached()):
                await modellist.refresh()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("model list: refresh failed")
        await asyncio.sleep(_MODELS_CHECK_SECONDS)


@contextlib.asynccontextmanager
async def _lifespan(app: FastAPI):
    # Without the secret key the door won't lock: it backs the signatures (2FA,
    # reset links) and the encryption of other users' tokens. The CLI `serve`
    # checks this, but launching straight from the ASGI object
    # (uvicorn vivatlas.api:app) would skip the check and bring up a half-
    # unlocked program. Fail at startup, not on the first password reset.
    security.require_secret()
    # Catch the DB schema up to the current code right at startup — the same as
    # `init-db` does. Otherwise new code on an old database would fail on missing
    # columns (which is what happened with avatar_preset). Idempotent: on an up-
    # to-date database — 0 steps. Do NOT swallow the error: a broken migration
    # should be seen at startup, not caught on the first request.
    from vivatlas.migrate import ensure_schema

    for step in ensure_schema():
        log.info("DB schema: %s", step)
    # Apply config edits from the admin panel on top of .env so that after a
    # restart the saved tokens/models take effect, not just those from the file.
    with contextlib.suppress(Exception):
        from vivatlas import runtime_settings
        from vivatlas.db import session_scope

        with session_scope() as s:
            runtime_settings.apply_config_overrides(s)
    from vivatlas import captures, demo

    if settings.demo_mode:
        # Before the first request: the owner must exist so /setup is never offered.
        demo.startup()
    tasks = [
        asyncio.create_task(_autoscan_loop()),
        asyncio.create_task(_retry_loop()),
        asyncio.create_task(_preview_loop()),
        asyncio.create_task(_models_loop()),
        # Links people add wait in a table until this one worker turns them into
        # cards, so a busy database or a restart can't lose them (captures.py).
        asyncio.create_task(captures.worker_loop()),
    ]
    if settings.demo_mode:
        tasks.append(asyncio.create_task(demo.purge_loop()))
    try:
        async with contextlib.AsyncExitStack() as stack:
            # The mounted MCP application has a lifespan of its own, and that lifespan is
            # what starts the streamable-http session manager's task group. Starlette
            # does not run the lifespan of a mounted app — mounting only wires up
            # routing — so we enter it here, by hand. Without this every request to
            # /mcp-server dies on "Task group is not initialized", which is what the
            # connector did, silently, for as long as it has existed: the health check
            # only ever asks for "/".
            if _mcp_asgi_app is not None:
                await stack.enter_async_context(
                    _mcp_asgi_app.router.lifespan_context(_mcp_asgi_app)
                )
            yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task


app = FastAPI(title="VIVATLAS", version="0.1.0", lifespan=_lifespan)

# Paths open without sign-in. Everything else is behind the lock. The list is
# short deliberately: whatever isn't here is closed, not the other way round.
_OPEN_PREFIXES = (
    "/static/", "/login", "/setup", "/logout", "/forgot", "/reset", "/register", "/join",
    "/lang/", "/mcp-server",
    # "Try it" in demo mode (demo.py); answers only when DEMO_MODE is on.
    "/demo/",
    # The OAuth consent page does its own sign-in check (so it can keep the ?req= id
    # across the login round-trip); require_login must not intercept it first.
    "/mcp/consent",
    # OAuth discovery documents served at the domain root (mcp_web). An MCP client
    # fetches these before it has any token, so they must stay public — otherwise
    # they'd 303 to sign-in and the client reads that as "no OAuth".
    "/.well-known/",
)
_OPEN_EXACT = {
    "/health", "/favicon.png", "/apple-touch-icon.png", "/login/2fa",
    # The extension's sign-in pair — open like the web sign-in; everything else under
    # /api/ext (session, add, logout) stays behind the lock.
    "/api/ext/login", "/api/ext/mfa",
    # Signing a phone in from a scanned code. Open for the same reason: the phone
    # arrives with no session, and the one-time code IS what it presents.
    "/api/ext/qr",
}


@app.middleware("http")
async def require_login(request: Request, call_next):
    """Lock on everything. Not signed in — off to the sign-in page, not inside.

    The MCP server is open for now: an MCP client comes without a cookie and needs its
    own token — that's the next step. Flagged so we don't forget: behind a tunnel it's a hole.
    """
    # Language — for all pages, including open ones (sign-in, reset): from it the
    # template sets lang/dir and substitutes strings. Set it before the lock check.
    request.state.lang = i18n.lang_from_request(request)
    request.state.dir = i18n.dir_for(request.state.lang)

    path = request.url.path
    if path in _OPEN_EXACT or path.startswith(_OPEN_PREFIXES):
        return await call_next(request)

    with session_scope() as session:
        user = auth.current_user(session, request)
        setup_needed = not auth.has_any_user(session)
        if user is not None:
            # Store as plain values, not the object: the session is about to close
            # and the object would become detached. This is enough for templates.
            request.state.user_id = user.id
            name = user.display_name or user.email
            request.state.user_name = name
            request.state.user_email = user.email
            request.state.is_owner = user.is_owner
            # The owner is always an admin; admins are promoted by the owner. Admin
            # powers (admin panel, managing shared content) key off this.
            request.state.is_admin = user.is_owner or user.is_admin
            # Initials for the avatar: from the first letters of the name's words, max two.
            parts = [p for p in name.replace(".", " ").split() if p]
            request.state.user_initials = (
                "".join(p[0] for p in parts[:2]).upper() or name[0].upper()
            )
            # The sandbox rules, in demo mode only (a no-op otherwise).
            refusal = demo.guard(session, request, user)
            if refusal is not None:
                return refusal

    if user is not None:
        return await call_next(request)

    # The program isn't set up yet — lead to creating the owner.
    if setup_needed:
        return RedirectResponse("/setup", status_code=303)

    # For pages — to sign-in, remembering where we were headed. For the API — an
    # honest 401, not a redirect: a client program should get a rejection, not HTML.
    if path.startswith("/api/"):
        return JSONResponse({"detail": "Sign-in required"}, status_code=401)
    nxt = f"?next={path}" if path != "/" else ""
    return RedirectResponse(f"/login{nxt}", status_code=303)


@app.middleware("http")
async def guard(request: Request, call_next):
    """Outermost (added last): refuses what is not let in at all, and puts the
    security headers on every answer, the sign-in redirects included. See webguard."""
    response = webguard.refusal(request)
    if response is None:
        response = await call_next(request)
    webguard.add_headers(request, response)
    return response


class _RevalidatingStatic(StaticFiles):
    """Static files with mandatory revalidation. Without Cache-Control the browser
    caches app.css/js "by heuristic" and after edits shows the old layout (the user
    sees cruft that's no longer in the code). no-cache = "keep it, but ask the
    server every time": with an ETag that's a cheap 304 if the file hasn't changed,
    and a fresh response if it has. That way old CSS no longer sticks."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/static", _RevalidatingStatic(directory=str(BASE / "static")), name="static")
app.include_router(auth_router)
app.include_router(demo.router)
app.include_router(settings_router)
app.include_router(admin_router)
app.include_router(web_router)

# The OAuth consent page for the MCP connector, and the connector itself. Both reach
# into the mcp package — the consent page through mcp_oauth — so both are brought in
# here, together, behind one guard. MCP is one way into the catalogue, not the
# catalogue: if that package moves under us, the site keeps serving and only the
# connector goes dark.
try:
    from vivatlas.mcp_server import http_app as mcp_http_app  # noqa: E402
    from vivatlas.mcp_web import router as mcp_router  # noqa: E402
except Exception:
    mcp_router = None
    mcp_http_app = None
    log.warning("MCP unavailable; serving without it", exc_info=True)

if mcp_router is not None:
    app.include_router(mcp_router)

# The browser extension's JSON API. Imported here (not at the top) so its dependency
# on web.py is resolved after the web router is in place.
from vivatlas.ext_api import router as ext_router  # noqa: E402

app.include_router(ext_router)

# MCP for remote AI assistants. As a separate application: it has its own lifecycle, and
# mixing it with the regular pages isn't allowed. Built once and kept here: _lifespan
# has to start this exact instance, and a second call to http_app() would hand it a
# different one — routing would point at an application nobody ever started.
_mcp_asgi_app = None
if mcp_http_app is not None:
    _mcp_asgi_app = mcp_http_app()
    app.mount("/mcp-server", _mcp_asgi_app)


@app.get("/health")
def health() -> dict:
    with session_scope() as session:
        repo_count = session.scalar(
            select(func.count()).select_from(Repository).where(Repository.gone_at.is_(None))
        )
        artifact_count = session.scalar(select(func.count()).select_from(Artifact))
        described = session.scalar(
            select(func.count()).select_from(Artifact).where(Artifact.summary_short != "")
        )
    return {
        "status": "ok",
        "repositories": repo_count,
        "artifacts": artifact_count,
        "described": described,
    }


@app.get("/api/artifacts")
def list_artifacts(request: Request, type: str | None = None) -> dict:
    with session_scope() as session:
        user_id = getattr(request.state, "user_id", None)
        query = (
            select(Artifact)
            .where(Artifact.id.in_(flt.visible_ids(user_id)))
            .order_by(Artifact.name)
        )
        if type:
            query = query.where(Artifact.artifact_type == type)
        rows = session.scalars(query).all()
        return {
            "total": len(rows),
            "items": [
                {
                    "id": a.id,
                    "name": a.name,
                    "repository": a.repository.full_name,
                    "type": a.artifact_type,
                    "confidence": a.confidence,
                    "summary_short": a.summary_short,
                    "has_preview": bool(a.preview_path),
                }
                for a in rows
            ],
        }


@app.get("/api/artifacts/{artifact_id}")
def get_artifact(request: Request, artifact_id: int) -> dict:
    with session_scope() as session:
        user_id = getattr(request.state, "user_id", None)
        a = session.get(Artifact, artifact_id)
        if a is None:
            raise HTTPException(404, i18n.msg(request, "err.artifact_not_found"))
        # Visible if the card is shared or this user is its owner.
        mine = a.owner_user_id is not None and a.owner_user_id == user_id
        if not (a.shared or mine):
            raise HTTPException(404, i18n.msg(request, "err.artifact_not_found"))
        return {
            "id": a.id,
            "name": a.name,
            "repository": a.repository.full_name,
            "html_url": a.repository.html_url,
            "type": a.artifact_type,
            "confidence": a.confidence,
            "detect_reasons": a.detect_reasons,
            "anchor_path": a.anchor_path,
            "preview_path": a.preview_path,
            "file_count": a.file_count,
            "summary_short": a.summary_short,
            "summary_normal": a.summary_normal,
            "summary_technical": a.summary_technical,
            "summary_model": a.summary_model,
            "summary_error": a.summary_error,
            "source_commit": a.source_commit,
            "updated_at": a.updated_at,
        }


@app.get("/api/search")
async def search_endpoint(
    request: Request,
    q: str,
    mode: Mode = Mode.BOTH,
    limit: int = 10,
    type: str | None = None,
) -> dict:
    model = search_embedding_model() if mode in (Mode.MEANING, Mode.BOTH) else None
    try:
        with session_scope() as session:
            user_id = getattr(request.state, "user_id", None)
            # Zone: we don't hand out others' private items even via the API. Handed to
            # the search rather than applied to what it returns: see search().
            visible = set(session.scalars(flt.visible_ids(user_id)))
            hits = await do_search(
                session, q, model, mode=mode, limit=limit, artifact_type=type, allowed_ids=visible
            )
            return {
                "query": q,
                "mode": mode,
                "total": len(hits),
                "items": [
                    {
                        "id": h.artifact_id,
                        "name": h.artifact.name,
                        "repository": h.artifact.repository.full_name,
                        "type": h.artifact.artifact_type,
                        "summary_short": h.artifact.summary_short,
                        "score": round(h.score, 5),
                        "reasons": h.reasons,
                    }
                    for h in hits
                ],
            }
    finally:
        if model:
            await model.aclose()


def _visible_or_404(session, artifact_id: int, user_id: int | None, lang: str = "en") -> Artifact:
    """The card, if this user is entitled to see it; otherwise 404 (not 403 —
    no need to confirm that someone else's private one exists). The same zone
    boundary as in visible_ids/get_artifact — tags mustn't be a hole around it."""
    a = session.get(Artifact, artifact_id)
    mine = a is not None and a.owner_user_id is not None and a.owner_user_id == user_id
    if a is None or not (a.shared or mine):
        raise HTTPException(404, i18n.translate("err.artifact_not_found", lang))
    return a


@app.get("/api/artifacts/{artifact_id}/tags")
def artifact_tags(request: Request, artifact_id: int) -> dict:
    with session_scope() as session:
        _visible_or_404(
            session,
            artifact_id,
            getattr(request.state, "user_id", None),
            getattr(request.state, "lang", "en"),
        )
        links = session.scalars(
            select(ArtifactTag).where(ArtifactTag.artifact_id == artifact_id)
        ).all()
        banned = session.scalars(
            select(TagSuppression).where(TagSuppression.artifact_id == artifact_id)
        ).all()
        return {
            "tags": [
                {
                    "slug": link.tag.slug,
                    "category": link.tag.category,
                    "source": link.source,
                    "confidence": link.confidence,
                    "origin": link.origin,
                    "manually_confirmed": link.manually_confirmed,
                }
                for link in links
            ],
            "suppressed": [{"slug": b.tag.slug, "reason": b.reason} for b in banned],
        }


def _editable_or_403(session, request: Request, artifact_id: int) -> Artifact:
    """The card, if this user may change it: their own, or (as an admin) a shared
    one. The same rule as editing the card itself. Seeing a shared card is not
    owning it, so a card that is visible but not theirs answers 403; one they
    cannot even see answers 404, as everywhere."""
    user_id = getattr(request.state, "user_id", None)
    a = _visible_or_404(session, artifact_id, user_id, getattr(request.state, "lang", "en"))
    mine = a.owner_user_id is not None and a.owner_user_id == user_id
    if not (mine or (getattr(request.state, "is_admin", False) and a.shared)):
        raise HTTPException(403, "Only the card's owner or an admin can change its tags")
    return a


@app.post("/api/artifacts/{artifact_id}/tags/{slug}")
def add_tag_endpoint(request: Request, artifact_id: int, slug: str) -> dict:
    with session_scope() as session:
        _editable_or_403(session, request, artifact_id)
        tag = add_manual_tag(session, artifact_id, slug)
        return {"ok": True, "slug": tag.slug, "source": "manual"}


@app.delete("/api/artifacts/{artifact_id}/tags/{slug}")
def remove_tag_endpoint(request: Request, artifact_id: int, slug: str, reason: str = "") -> dict:
    """Removes the tag and prevents its return on the next scan."""
    with session_scope() as session:
        _editable_or_403(session, request, artifact_id)
        remove_tag(session, artifact_id, slug, reason=reason)
        return {"ok": True, "slug": slug, "suppressed": True}


@app.get("/api/tags")
def list_tags(request: Request) -> dict:
    """Tags and how many cards carry each, counted over the cards this user may
    see. A tag that only sits on someone else's private card is not listed."""
    with session_scope() as session:
        vis = flt.visible_ids(getattr(request.state, "user_id", None))
        rows = session.execute(
            select(Tag.slug, Tag.category, func.count(ArtifactTag.id))
            .join(ArtifactTag, ArtifactTag.tag_id == Tag.id)
            .where(ArtifactTag.artifact_id.in_(vis))
            .group_by(Tag.id)
            .order_by(func.count(ArtifactTag.id).desc())
        ).all()
        return {
            "total": len(rows),
            "items": [{"slug": s, "category": c, "count": n} for s, c, n in rows],
        }


@app.get("/api/stats")
def stats(request: Request) -> dict:
    with session_scope() as session:
        vis = flt.visible_ids(getattr(request.state, "user_id", None))
        by_type = session.execute(
            select(Artifact.artifact_type, func.count())
            .where(Artifact.id.in_(vis))
            .group_by(Artifact.artifact_type)
            .order_by(func.count().desc())
        ).all()
        failed = session.scalar(
            select(func.count())
            .select_from(Artifact)
            .where(Artifact.id.in_(vis), Artifact.summary_error.is_not(None))
        )
        return {
            "by_type": {t: c for t, c in by_type},
            "summary_failures": failed,
        }


def _repos_visible_to(request: Request):
    """Which repositories this user may hear about. A repository's name and
    description are a card's title and text under another name (a saved link or a
    note is stored as one), so the rule is the cards' rule: one that holds a card
    they can see, or one from a source they connected themselves. An admin also
    sees the install's own source in full, cards or not."""
    user_id = getattr(request.state, "user_id", None)
    seen = Repository.id.in_(
        select(Artifact.repository_id).where(Artifact.id.in_(flt.visible_ids(user_id)))
    )
    if user_id is None:
        return seen
    own = Repository.source_id.in_(select(Source.id).where(Source.owner_user_id == user_id))
    if getattr(request.state, "is_admin", False):
        common = Repository.source_id.in_(
            select(Source.id).where(Source.owner_user_id.is_(None), Source.kind != "draft")
        )
        return seen | own | common
    return seen | own


@app.get("/api/repositories")
def list_repositories(request: Request) -> dict:
    with session_scope() as session:
        rows = session.scalars(
            select(Repository)
            .where(Repository.gone_at.is_(None), _repos_visible_to(request))
            .order_by(Repository.owner, Repository.name)
        ).all()
        return {
            "total": len(rows),
            "items": [
                {
                    "id": r.id,
                    "full_name": r.full_name,
                    "owner": r.owner,
                    "name": r.name,
                    "description": r.description,
                    "size_kb": r.size_kb,
                    "html_url": r.html_url,
                    "updated_at": r.remote_updated_at,
                }
                for r in rows
            ],
        }


@app.get("/api/scan-runs")
def list_scan_runs(request: Request) -> dict:
    """Recent scans: of the sources this user connected, and for an admin of the
    install's own source too. Another person's scans (how many repositories they
    have, what their Git host answered) are theirs."""
    user_id = getattr(request.state, "user_id", None)
    mine = Source.owner_user_id == user_id
    if getattr(request.state, "is_admin", False):
        mine = mine | Source.owner_user_id.is_(None)
    with session_scope() as session:
        rows = session.scalars(
            select(ScanRun)
            .where(ScanRun.source_id.in_(select(Source.id).where(mine)))
            .order_by(ScanRun.started_at.desc())
            .limit(20)
        ).all()
        return {
            "items": [
                {
                    "id": r.id,
                    "started_at": r.started_at,
                    "finished_at": r.finished_at,
                    "status": r.status,
                    "repos_seen": r.repos_seen,
                    "repos_added": r.repos_added,
                    "repos_updated": r.repos_updated,
                    "repos_gone": r.repos_gone,
                    "repos_skipped_private": r.repos_skipped_private,
                    "error": r.error,
                }
                for r in rows
            ]
        }
