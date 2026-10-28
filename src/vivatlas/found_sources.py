"""Found sources: links someone found for a card, where its tool really lives.

A reel or a post becomes a card; the tool it shows lives somewhere else, on GitHub, a
homepage, a package index. An agent (Maestro's scout, through the MCP add_source
tool) goes looking and records what it found here, with how sure it is. The card's
own link, the one it was saved from, is never changed by this.

The agent has just read untrusted pages, so every field is checked here the same way
for every caller: http(s) links only, no credentials in them, no control or
direction-changing characters, a fixed list of kinds, a short plain-text note. The
server never opens these links. The page shows them escaped, as "found by" their
author, with rel="nofollow noopener noreferrer ugc".
"""

import math
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from vivatlas.models import SOURCE_KINDS, ArtifactSource
from vivatlas.reviews import _CONTROL, VIA_MAX, ReviewError, clean_note

URL_MAX = 2048
NOTE_MAX = 500
PER_CARD_MAX = 20


class SourceError(ReviewError):
    """What was wrong with a found source, in words an agent can act on."""


def clean_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        raise SourceError("url is required")
    if len(raw) > URL_MAX:
        raise SourceError(f"url is longer than {URL_MAX} characters")
    if _CONTROL.search(raw) or any(ch.isspace() for ch in raw):
        raise SourceError("url has spaces or control characters in it")
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise SourceError("url must start with http:// or https://")
    if "@" in parts.netloc:
        raise SourceError("url must not carry a user name or password")
    host = parts.hostname or ""
    if not host:
        raise SourceError("url has no host")
    try:
        port = parts.port
    except ValueError:
        raise SourceError("url has a bad port") from None
    # A host in another script is shown as its xn-- form, so a look-alike name reads
    # as what it is.
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        raise SourceError("url has a host that isn't a valid name") from None
    if ":" in host:  # IPv6
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((scheme, netloc, parts.path, parts.query, parts.fragment))


def clean_kind(kind: str) -> str:
    k = (kind or "other").strip().lower()
    if k not in SOURCE_KINDS:
        raise SourceError("kind must be one of: " + ", ".join(SOURCE_KINDS))
    return k


def clean_confidence(value) -> float:
    try:
        c = float(value)
    except (TypeError, ValueError):
        raise SourceError("confidence must be a number from 0 to 1") from None
    if math.isnan(c) or not 0.0 <= c <= 1.0:
        raise SourceError("confidence must be a number from 0 to 1")
    return round(c, 3)


def upsert(
    session: Session,
    artifact_id: int,
    author_user_id: int,
    url: str,
    kind: str = "other",
    note: str = "",
    confidence=0.5,
    via: str = "",
) -> tuple[ArtifactSource, bool]:
    """Record a found link on the card. The same link again updates it (kind, note,
    confidence, who and when). Returns the row and whether it is new."""
    u = clean_url(url)
    k = clean_kind(kind)
    n = clean_note(note, NOTE_MAX)
    c = clean_confidence(confidence)
    row = session.scalar(
        select(ArtifactSource).where(
            ArtifactSource.artifact_id == artifact_id, ArtifactSource.url == u
        )
    )
    created = row is None
    if row is None:
        count = session.scalar(
            select(func.count())
            .select_from(ArtifactSource)
            .where(ArtifactSource.artifact_id == artifact_id)
        )
        if count >= PER_CARD_MAX:
            raise SourceError(f"this card already has {PER_CARD_MAX} found sources")
        row = ArtifactSource(artifact_id=artifact_id, url=u)
        session.add(row)
    row.kind = k
    row.note = n
    row.confidence = c
    row.author_user_id = author_user_id
    row.via = via[:VIA_MAX]
    session.flush()
    return row, created


def for_card(session: Session, artifact_id: int) -> list[ArtifactSource]:
    return list(
        session.scalars(
            select(ArtifactSource)
            .where(ArtifactSource.artifact_id == artifact_id)
            .order_by(ArtifactSource.confidence.desc(), ArtifactSource.id)
        )
    )


def as_dict(row: ArtifactSource) -> dict:
    author = row.author
    return {
        "source_id": row.id,
        "url": row.url,
        "kind": row.kind,
        "note": row.note,
        "confidence": row.confidence,
        "by": (author.display_name or author.email) if author else "",
        "via": row.via,
        "updated": row.updated_at.isoformat() if row.updated_at else "",
    }
