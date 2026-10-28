"""Service keys: how a program, not a person, reaches the MCP endpoint.

Maestro's scout runs unattended, so it can't sign in over OAuth and click "Allow".
An admin makes it a key instead (Admin, Keys). The key:

  - reads what its maker can read (shared cards and their own private ones);
  - writes only reviews, found sources and card links (set_review, add_source,
    link_cards), in its maker's name and marked "via <key name>". Every other
    writing tool refuses it: no edits, no filing, no adding to the library;
  - expires (90 days unless the admin picks otherwise, a year at most) and is
    revoked on its own, without touching anyone's sessions or OAuth tokens;
  - stops working the moment its maker is deactivated.

Only its hash is stored, like session keys. The key itself is shown once, when
it is made, and nowhere after.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from vivatlas import security
from vivatlas.models import ServiceKey, User
from vivatlas.reviews import one_line

KEY_PREFIX = "vvk_"
# The scope a key's access token carries. Tools that write anything other than
# reviews, sources and links refuse a token that has it.
SCOPE_REVIEW = "vivatlas:review"
CLIENT_PREFIX = "key:"
DEFAULT_DAYS = 90
MAX_DAYS = 365
NAME_MAX = 80
# last_used_at is written at most this often, not on every tool call.
TOUCH_EVERY = timedelta(minutes=2)


class ServiceKeyError(ValueError):
    """What was wrong with a key request, in words for the admin page."""


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(dt: datetime) -> datetime:
    # SQLite hands datetimes back without a zone; they are stored in UTC.
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def client_id(key: ServiceKey) -> str:
    return f"{CLIENT_PREFIX}{key.id}"


def key_id_of(client: str | None) -> int | None:
    """The key's id from an access token's client_id, or None for an OAuth client."""
    if not client or not client.startswith(CLIENT_PREFIX):
        return None
    try:
        return int(client[len(CLIENT_PREFIX) :])
    except ValueError:
        return None


def clean_name(name: str) -> str:
    text = one_line(name)
    if not text:
        raise ServiceKeyError("name the key, e.g. maestro-scout")
    return text[:NAME_MAX]


def clean_days(days) -> int:
    try:
        n = int(days)
    except (TypeError, ValueError):
        n = DEFAULT_DAYS
    return max(1, min(n, MAX_DAYS))


def issue(session: Session, user_id: int, name: str, days=DEFAULT_DAYS) -> tuple[ServiceKey, str]:
    """Make a key for this user. Returns the row and the key itself, which exists
    only in this return value: the database keeps its hash."""
    raw = KEY_PREFIX + security.new_token()
    row = ServiceKey(
        name=clean_name(name),
        token_hash=security.token_hash(raw),
        hint=raw[: len(KEY_PREFIX) + 6],
        user_id=user_id,
        expires_at=_now() + timedelta(days=clean_days(days)),
    )
    session.add(row)
    session.flush()
    return row, raw


def status(key: ServiceKey, now: datetime | None = None) -> str:
    """active, expired or revoked: what the list shows."""
    if key.revoked_at is not None:
        return "revoked"
    if _aware(key.expires_at) <= (now or _now()):
        return "expired"
    return "active"


def find_active(session: Session, raw: str) -> ServiceKey | None:
    """The key this string is, if it may be used right now: known, not revoked, not
    expired, and its maker still active."""
    if not raw or not raw.startswith(KEY_PREFIX):
        return None
    row = session.scalar(
        select(ServiceKey).where(ServiceKey.token_hash == security.token_hash(raw))
    )
    if row is None or status(row) != "active":
        return None
    maker = session.get(User, row.user_id)
    if maker is None or not maker.is_active:
        return None
    return row


def touch(key: ServiceKey) -> None:
    now = _now()
    if key.last_used_at is None or now - _aware(key.last_used_at) >= TOUCH_EVERY:
        key.last_used_at = now


def expires_epoch(key: ServiceKey) -> int:
    return int(_aware(key.expires_at).timestamp())


def revoke(session: Session, key_id: int) -> bool:
    row = session.get(ServiceKey, key_id)
    if row is None:
        return False
    if row.revoked_at is None:
        row.revoked_at = _now()
    return True


def listing(session: Session) -> list[ServiceKey]:
    return list(
        session.scalars(
            select(ServiceKey).order_by(ServiceKey.created_at.desc(), ServiceKey.id.desc())
        )
    )


def name_of(session: Session, client: str | None) -> str:
    """The key's name for the "via" label, or "" when this is not a key."""
    kid = key_id_of(client)
    if kid is None:
        return ""
    row = session.get(ServiceKey, kid)
    return row.name if row else ""
