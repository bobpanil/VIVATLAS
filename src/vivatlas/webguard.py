"""What every answer carries, and who may ask for a change.

Three small things that sit in front of every request, in one place so none of
them is forgotten on a new page:

  - a change (POST, PUT, PATCH, DELETE) made with the browser's session cookie is
    accepted only from VIVATLAS's own pages. SameSite=Lax on the cookie already
    stops other sites; it does not stop a page on a neighbouring subdomain
    (demo.example.com against atlas.example.com counts as the "same site"), and
    such a page could otherwise press "Allow" on the assistant consent screen, or
    any other button, in the visitor's name;
  - nothing oversized is taken in: a request that declares a body larger than any
    form here can use is refused before it is read;
  - the answer tells the browser not to show our pages inside another site's
    frame, not to guess content types, not to hand our address to linked sites,
    and to keep using https once it has.

There is no script policy here (Content-Security-Policy script-src): the pages
still carry inline scripts, and a policy that allows those protects nothing.
"""

from fastapi import Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from vivatlas import auth

_CHANGES = {"POST", "PUT", "PATCH", "DELETE"}

# A browser extension's own pages. A web page cannot send these as its Origin, and
# the clipper signs in from one.
_EXTENSION_ORIGINS = ("chrome-extension://", "moz-extension://", "safari-web-extension://")

# The largest thing a person sends is a file on the Add page (20 MB, finder.py)
# inside a multipart form. Anything that declares more than this is not ours.
MAX_REQUEST_BYTES = 32_000_000

# Never shown in a frame, not even our own: one click there hands an assistant
# access to the account. (The sign-in page stays frameable by our own pages: a
# modal window opened after the session ran out shows it.)
_NEVER_FRAMED = ("/mcp/consent",)


def from_elsewhere(request: Request) -> bool:
    """True for a change asked for with the session cookie by a page that is not
    ours.

    The browser says where a request came from in Sec-Fetch-Site, which a page
    cannot set or remove. It is sent to https sites (and localhost) by every
    current browser. Without it (plain http on a LAN, an old browser, a program
    that is not a browser) there is nothing to judge by and the request goes
    through as before; the cookie's SameSite=Lax still applies there.
    """
    if request.method not in _CHANGES:
        return False
    if auth.COOKIE_NAME not in request.cookies:
        return False  # nothing of the visitor's rides along
    if request.headers.get("authorization"):
        return False  # a token in a header is not something another site can add
    if request.headers.get("origin", "").startswith(_EXTENSION_ORIGINS):
        return False
    site = request.headers.get("sec-fetch-site", "").strip().lower()
    return bool(site) and site not in ("same-origin", "none")


def too_large(request: Request) -> bool:
    declared = request.headers.get("content-length", "")
    return declared.isdigit() and int(declared) > MAX_REQUEST_BYTES


def refusal(request: Request) -> Response | None:
    """The answer to a request that is not let in, or None to carry on."""
    is_api = request.url.path.startswith("/api/")
    if too_large(request):
        text = "This is larger than anything VIVATLAS accepts."
        if is_api:
            return JSONResponse({"detail": text}, status_code=413)
        return PlainTextResponse(text, status_code=413)
    if from_elsewhere(request):
        text = (
            "This request came from another site, so it was not carried out. "
            "Open VIVATLAS itself and try again there."
        )
        if is_api:
            return JSONResponse({"detail": text}, status_code=403)
        return PlainTextResponse(text, status_code=403)
    return None


def add_headers(request: Request, response: Response) -> None:
    """The headers every answer carries. A header a route set itself is kept."""
    path = request.url.path
    never = path.startswith(_NEVER_FRAMED)
    # The catalogue opens its own pages in a frame (the modal window), so "self"
    # is allowed there; no other site is, anywhere.
    frame = "'none'" if never else "'self'"
    defaults = {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY" if never else "SAMEORIGIN",
        "Content-Security-Policy": f"frame-ancestors {frame}; base-uri 'self'; object-src 'none'",
        # A click on a card's link does not tell that site where your VIVATLAS lives.
        "Referrer-Policy": "same-origin",
    }
    if auth.is_https(request):
        # Thirty days, this host only: long enough to matter, short enough to undo.
        defaults["Strict-Transport-Security"] = "max-age=2592000"
    for name, value in defaults.items():
        if name not in response.headers:
            response.headers[name] = value
