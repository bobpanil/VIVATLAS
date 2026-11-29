"""Which addresses may become a clickable link on a page.

A card's links come from outside: a person pastes one, the browser extension or
an assistant sends one, a Git host reports where a repository lives. Jinja's
escaping keeps such a string from breaking out of the attribute, but it does
nothing about the scheme, and `javascript:...` in an `href` runs in the session
of whoever clicks it. So only an ordinary web address is ever stored as a link
or rendered as one; anything else becomes "" and the page shows no link at all.

Checked twice on purpose: when the address is saved (so the database holds
nothing dangerous) and when it is shown (so rows written before this check, or
by a path that forgot it, are harmless too).
"""

import re
from urllib.parse import urlsplit

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def safe_link(url: object) -> str:
    """The address itself if it is a plain http(s) link with a host, else ""."""
    if not isinstance(url, str):
        return ""
    raw = url.strip()
    if not raw or _CONTROL.search(raw):
        return ""
    if not raw.lower().startswith(("http://", "https://")):
        return ""
    try:
        host = urlsplit(raw).hostname
    except ValueError:
        return ""
    return raw if host else ""


def is_web_link(url: object) -> bool:
    return bool(safe_link(url))


def local_path(target: object, fallback: str = "/") -> str:
    """A "return to" address (?next=...) if it is a path on this site, else the
    fallback. A foreign address there is an open redirect: a link to our own
    sign-in page that ends on someone else's look-alike.

    "//host" is another site, and so is "/\\host": browsers read a backslash as a
    slash. Neither that nor a control character belongs in a path of ours."""
    if not isinstance(target, str):
        return fallback
    if not target.startswith("/") or target.startswith("//"):
        return fallback
    if "\\" in target or _CONTROL.search(target):
        return fallback
    return target
