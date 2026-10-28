"""Links between cards: a tool and the reel it was found in, two takes on one thing.

Written through the MCP link_cards tool. A link is shown on both cards, and on each
only to someone who may see the other card too: linking a shared card to a private
one never shows the private one's name to anyone else.

found_in and part_of have a direction ("from is found in to", "from is part of to").
same_as, alternative_to and works_with read the same both ways, so they are stored
with the lower card id first and one row covers both.
"""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from vivatlas.models import CARD_RELATIONS, SYMMETRIC_RELATIONS, Artifact, CardLink
from vivatlas.reviews import VIA_MAX, ReviewError

PER_CARD_MAX = 50

# How each side reads the link: from the "from" card, and from the "to" card.
LABELS = {
    "found_in": ("link.found_in", "link.mentions"),
    "part_of": ("link.part_of", "link.includes"),
    "same_as": ("link.same_as", "link.same_as"),
    "alternative_to": ("link.alternative_to", "link.alternative_to"),
    "works_with": ("link.works_with", "link.works_with"),
}


class LinkError(ReviewError):
    """What was wrong with a card link, in words an agent can act on."""


def clean_relation(relation: str) -> str:
    r = (relation or "").strip().lower()
    if r not in CARD_RELATIONS:
        raise LinkError("relation must be one of: " + ", ".join(CARD_RELATIONS))
    return r


def ordered(from_id: int, to_id: int, relation: str) -> tuple[int, int]:
    if relation in SYMMETRIC_RELATIONS and from_id > to_id:
        return to_id, from_id
    return from_id, to_id


def _find(session: Session, from_id: int, to_id: int, relation: str) -> CardLink | None:
    return session.scalar(
        select(CardLink).where(
            CardLink.from_id == from_id, CardLink.to_id == to_id, CardLink.relation == relation
        )
    )


def _count(session: Session, artifact_id: int) -> int:
    return session.scalar(
        select(func.count())
        .select_from(CardLink)
        .where((CardLink.from_id == artifact_id) | (CardLink.to_id == artifact_id))
    )


def add(
    session: Session, from_id: int, to_id: int, relation: str, author_user_id: int, via: str = ""
) -> tuple[CardLink, bool]:
    """Link two cards. Linking them the same way again changes nothing. Returns the
    row and whether it is new."""
    rel = clean_relation(relation)
    if from_id == to_id:
        raise LinkError("a card can't be linked to itself")
    a, b = ordered(from_id, to_id, rel)
    row = _find(session, a, b, rel)
    if row is not None:
        return row, False
    for card in (a, b):
        if _count(session, card) >= PER_CARD_MAX:
            raise LinkError(f"card {card} already has {PER_CARD_MAX} links")
    row = CardLink(
        from_id=a, to_id=b, relation=rel, author_user_id=author_user_id, via=via[:VIA_MAX]
    )
    session.add(row)
    session.flush()
    return row, True


def remove(session: Session, from_id: int, to_id: int, relation: str) -> bool:
    rel = clean_relation(relation)
    a, b = ordered(from_id, to_id, rel)
    row = _find(session, a, b, rel)
    if row is None:
        return False
    session.delete(row)
    return True


def for_card(session: Session, artifact_id: int, visible: set[int]) -> list[dict]:
    """The card's links as seen from it, only those whose other card is in `visible`."""
    rows = session.scalars(
        select(CardLink)
        .where((CardLink.from_id == artifact_id) | (CardLink.to_id == artifact_id))
        .order_by(CardLink.id)
    ).all()
    out = []
    for row in rows:
        outgoing = row.from_id == artifact_id
        other_id = row.to_id if outgoing else row.from_id
        if other_id not in visible:
            continue
        other = session.get(Artifact, other_id)
        if other is None:
            continue
        author = row.author
        out.append(
            {
                "link_id": row.id,
                "relation": row.relation,
                # Which way it reads from this card: "found_in" outgoing is "Found in",
                # incoming is "Mentions".
                "direction": "out" if outgoing else "in",
                "label_key": LABELS[row.relation][0 if outgoing else 1],
                "card_id": other.id,
                "card_name": other.name,
                "by": (author.display_name or author.email) if author else "",
                "author_user_id": row.author_user_id,
                "via": row.via,
                "created": row.created_at.isoformat() if row.created_at else "",
            }
        )
    return out
