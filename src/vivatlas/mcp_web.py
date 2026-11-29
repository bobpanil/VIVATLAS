"""The OAuth consent screen for the MCP connector.

The MCP OAuth provider (mcp_oauth) redirects the browser here from `/authorize`. This
page reuses the normal sign-in, shows what the client (e.g. ChatGPT) is asking for, and
on Allow mints the authorization code and bounces back to the client. It's the only
human step in the OAuth handshake.

The route is open (listed in api._OPEN_PREFIXES) and does its own sign-in check, so it
can carry the `req` id through the login round-trip — require_login's redirect keeps
only the path, which would drop it.
"""

from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from vivatlas import auth, i18n, mcp_oauth
from vivatlas.config import settings
from vivatlas.db import session_scope
from vivatlas.mcp_oauth import SCOPE

BASE = Path(__file__).parent
templates = Jinja2Templates(
    directory=str(BASE / "templates"), context_processors=[i18n.template_context]
)
router = APIRouter()


# --- OAuth discovery at the domain root --------------------------------------
#
# The MCP server is mounted at /mcp-server, but an MCP client (ChatGPT) discovers
# OAuth from the DOMAIN ROOT: the 401 on /mcp-server/mcp advertises
# resource_metadata="…/.well-known/oauth-protected-resource/mcp-server/mcp" (RFC 9728
# path-insertion), and the authorization-server metadata is looked up at
# /.well-known/oauth-authorization-server/mcp-server (RFC 8414). The mounted app serves
# those documents *under* its own prefix, so at the root they'd 404 — and require_login
# would 303 them to the sign-in page, which reads to the client as "does not implement
# OAuth". We serve them here at the root instead. Values mirror what the SDK emits.


def _mcp_base() -> str | None:
    return settings.public_url.rstrip("/") if settings.public_url else None


def protected_resource_metadata() -> dict:
    base = _mcp_base()
    if base is None:
        raise HTTPException(404)
    return {
        "resource": f"{base}/mcp-server/mcp",
        "authorization_servers": [f"{base}/mcp-server"],
        # What to ask for: clients that pick scopes from here (per the MCP spec) then
        # request exactly the one we grant.
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
    }


def authorization_server_metadata() -> dict:
    base = _mcp_base()
    if base is None:
        raise HTTPException(404)
    issuer = f"{base}/mcp-server"
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/authorize",
        "token_endpoint": f"{issuer}/token",
        "registration_endpoint": f"{issuer}/register",
        "revocation_endpoint": f"{issuer}/revoke",
        "scopes_supported": [SCOPE],
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        # "none" too: public clients with PKCE (Claude Code, Gemini CLI, desktop apps)
        # register without a secret, which the SDK supports; say so, or a strict
        # client would think it can't connect.
        "token_endpoint_auth_methods_supported": [
            "client_secret_post",
            "client_secret_basic",
            "none",
        ],
        "revocation_endpoint_auth_methods_supported": [
            "client_secret_post",
            "client_secret_basic",
            "none",
        ],
        "code_challenge_methods_supported": ["S256"],
    }


@router.get("/.well-known/oauth-protected-resource/mcp-server/mcp")
@router.get("/.well-known/oauth-protected-resource")
def oauth_protected_resource() -> JSONResponse:
    return JSONResponse(protected_resource_metadata())


@router.get("/.well-known/oauth-authorization-server/mcp-server")
@router.get("/.well-known/oauth-authorization-server")
def oauth_authorization_server() -> JSONResponse:
    return JSONResponse(authorization_server_metadata())


def _current_user(request: Request) -> tuple[int, str] | None:
    with session_scope() as session:
        user = auth.current_user(session, request)
        if user is None:
            return None
        return user.id, (user.display_name or user.email)


@router.get("/mcp/consent", response_class=HTMLResponse)
def consent(request: Request, req: str = ""):
    me = _current_user(request)
    if me is None:
        # Keep the whole URL (with ?req=) across sign-in; _safe_next allows it.
        nxt = quote(f"/mcp/consent?req={req}", safe="")
        return RedirectResponse(f"/login?next={nxt}", status_code=303)
    pending = mcp_oauth.pending_authorization(req)
    if pending is None:
        return templates.TemplateResponse(request, "mcp_consent.html", {"state": "expired"})
    client_id, params = pending
    return templates.TemplateResponse(
        request,
        "mcp_consent.html",
        {
            "state": "ask",
            "req": req,
            "client_name": mcp_oauth.client_label(client_id),
            "goes_to": _destination(str(params.redirect_uri)),
            "account": me[1],
        },
    )


def _destination(redirect_uri: str) -> str:
    """Where the access really goes, for the consent page. The name an app shows is
    whatever it wrote when it registered ("Claude" costs nothing to type); the
    address the sign-in is handed to cannot be made up the same way."""
    try:
        parts = urlsplit(redirect_uri)
    except ValueError:
        return redirect_uri[:200]
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() not in ("http", "https") or not host:
        # An app's own scheme (cursor://...) opens a program, not a website, so
        # what looks like a host there means nothing ("app://claude.ai/" is not
        # claude.ai). Show the address whole, scheme first.
        return redirect_uri.split("?", 1)[0].split("#", 1)[0][:200]
    if host in ("localhost", "127.0.0.1", "::1"):
        return f"{host} (a program on this computer)"
    return host


@router.post("/mcp/consent", response_class=HTMLResponse)
def consent_decide(
    request: Request,
    req: Annotated[str, Form()] = "",
    decision: Annotated[str, Form()] = "",
):
    me = _current_user(request)
    if me is None:
        return RedirectResponse("/login", status_code=303)
    url = (
        mcp_oauth.complete_authorization(req, me[0])
        if decision == "allow"
        else mcp_oauth.deny_authorization(req)
    )
    if url:
        return RedirectResponse(url, status_code=303)
    return templates.TemplateResponse(request, "mcp_consent.html", {"state": "expired"})
