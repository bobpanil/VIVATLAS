"""Database tables."""

from datetime import UTC, datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _now() -> datetime:
    return datetime.now(UTC)


# The owner a hand-added card is parked under until a link says where it came from.
# Storage, not a name to show — see Repository.owner_label.
DRAFT_OWNER = "draft"


class Base(DeclarativeBase):
    pass


class Source(Base):
    """Connection to a host: Gitea, later GitHub."""

    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    display_name: Mapped[str] = mapped_column(String(128))
    base_url: Mapped[str] = mapped_column(String(512))
    enabled: Mapped[bool] = mapped_column(default=True)

    # Zone. Empty — shared: every tool is visible to everyone. User set — private:
    # the source and its tools are visible only to that user. This way everyone has
    # their own repositories, without mixing with the shared ones.
    owner_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )

    # Access token for a private source — encrypted (like the 2FA secret). Shared
    # sources have it empty: they run under the shared keys from .env. Never stored
    # in plaintext anywhere: steal the database and you steal ciphertext, not the token.
    token_enc: Mapped[str] = mapped_column(String(512), default="")

    # When the source was last crawled automatically (the daily background
    # scan). Empty — never yet. It also serves as a "lock": the server that first
    # stamps a fresh mark is the one that does the crawl; the second sees it fresh and skips.
    last_auto_scan_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    repositories: Mapped[list["Repository"]] = relationship(back_populates="source")

    __table_args__ = (UniqueConstraint("kind", "base_url", name="uq_source"),)


class Repository(Base):
    """Repository. Private ones don't end up here — see scanner.py."""

    __tablename__ = "repositories"

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"))
    external_id: Mapped[str] = mapped_column(String(64))
    owner: Mapped[str] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(256))
    default_branch: Mapped[str] = mapped_column(String(128))
    description: Mapped[str] = mapped_column(Text, default="")
    html_url: Mapped[str] = mapped_column(String(512), default="")
    clone_url: Mapped[str] = mapped_column(String(512), default="")
    size_kb: Mapped[int] = mapped_column(Integer, default=0)
    is_archived: Mapped[bool] = mapped_column(default=False)
    is_empty: Mapped[bool] = mapped_column(default=False)
    # Gitea fills this in if the repository was brought in from somewhere.
    original_url: Mapped[str] = mapped_column(String(512), default="")

    remote_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    remote_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_scanned_commit: Mapped[str | None] = mapped_column(String(64))
    last_scanned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # Set when the repository disappears from the host's listing.
    gone_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # The user deleted the card for good. Kept on the repository, not just on the
    # card (the card is already gone): without this the next scan would see the
    # repository alive and build the card again — "delete forever" would turn into
    # "delete until tomorrow". The scan skips such a repository, not reviving it.
    user_removed: Mapped[bool] = mapped_column(default=False, index=True)

    source: Mapped[Source] = relationship(back_populates="repositories")

    __table_args__ = (UniqueConstraint("source_id", "external_id", name="uq_repo_external"),)

    @property
    def owner_label(self) -> str:
        """Who the card came from, for showing. Empty when there's nobody to name.

        A card added by hand is parked in the "Drafts" bin under the literal owner
        "draft" until a link tells us the site it came from. With no link there never
        is one, and the card still graduates to the catalogue once the AI describes
        it — so without this the bin's name is what the catalogue shows: "draft/…".
        """
        return "" if self.owner == DRAFT_OWNER else self.owner

    @property
    def full_name(self) -> str:
        return f"{self.owner_label}/{self.name}" if self.owner_label else self.name


class Artifact(Base):
    """Tool card. For now one repository = one card."""

    __tablename__ = "artifacts"

    id: Mapped[int] = mapped_column(primary_key=True)
    repository_id: Mapped[int] = mapped_column(ForeignKey("repositories.id"), unique=True)

    name: Mapped[str] = mapped_column(String(256))
    artifact_type: Mapped[str] = mapped_column(String(64))
    confidence: Mapped[float] = mapped_column(default=0.0)
    detect_reasons: Mapped[str] = mapped_column(Text, default="")

    # The purpose someone chose by hand, when the guess from the tags was wrong or
    # said nothing. Empty = keep deriving it. What a thing is FOR is partly a personal
    # call — the same design kit is "design" to one person and "accessibility" to
    # someone who keeps it for its contrast rules — so the person wins over the guess.
    purpose_override: Mapped[str] = mapped_column(String(32), default="")

    # The card in all three languages — {"en": {name, summary_short, ...}, "ru": …} —
    # written when it's described. A card is read as a whole: an English interface with
    # a Russian title over English prose is incoherent, so the name travels with the
    # text. Empty = never translated; the card then shows what it was written with.
    translations_json: Mapped[str] = mapped_column(Text, default="")
    # The first comments under the post the card came from (a reel, a video), as a
    # JSON list of {"role": "author"|"other", "pinned", "text"}, kept apart from the
    # card's own text. Sent by whoever added the link (comments.py). Empty = none.
    comments_json: Mapped[str] = mapped_column(Text, default="")

    # STALE FIELD. The card used to live in exactly one folder — this FK. Now
    # folder membership is stored by the ArtifactCategory table (many-to-many): in
    # both the shared and the private folders at once. The migration moves the old
    # value into ArtifactCategory; new code does NOT read or write this field.
    category_id: Mapped[int | None] = mapped_column(
        ForeignKey("categories.id", ondelete="SET NULL")
    )

    # Private card: if a user is set, only they see it (private zone). Empty —
    # shared, everyone sees it. Set at creation (private/shared) on top of the
    # source's zone: the import comes from the shared Gitea, and it's exactly this
    # mark that makes a card private.
    #
    # STALE FIELD. This one mark used to decide both "who owns" and "who sees".
    # Now this is split into owner_user_id (owner, forever) and shared (whether
    # everyone sees it). The field is kept so as not to break the schema and so the
    # migration can derive the new ones from it. New code does NOT read or write it
    # — see filters.visible_ids.
    private_to_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )

    # Who created the card. Forever: even once it's shared, the owner remains —
    # only they (or an administrator) can delete it, and only they see it among
    # "mine". Empty — a shared seed/scan without an owner (only an administrator
    # touches it). Separate from "whether everyone sees it" (shared): ownership and
    # visibility are two different facts, and they used to be conflated in one field.
    owner_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )

    # Whether everyone sees the card. True — in the shared catalogue, visible to
    # all. False — only to the owner (private). The owner toggles it; an
    # administrator can only take one that's already shared out (unshare). Ownership
    # isn't lost in the process — unlike the old "publish", which nulled out
    # private_to_user_id.
    #
    # False by default — safe: a card left without an explicit shared is better
    # shown to no one than to everyone. "Shared" is assigned explicitly where it
    # fits: building a card from a SHARED source (indexer), the owner's "make
    # shared" button. Private sources and additions stay private.
    shared: Mapped[bool] = mapped_column(default=False, index=True)

    # Hidden from the catalogue, but NOT deleted (the data and the link to the
    # source are intact). This is how the initial "seed" batch is marked: we show
    # only what the user added themselves (by import, draft, or their own source with a token).
    hidden: Mapped[bool] = mapped_column(default=False, index=True)

    # "New arrival": the card was added by a recent scan (manual or daily
    # background) and the user hasn't opened it yet. We show a "new" badge so that
    # at first glance it's clear new repositories were pulled in. Goes out when
    # the card is opened.
    is_new: Mapped[bool] = mapped_column(default=False, index=True)

    anchor_path: Mapped[str | None] = mapped_column(String(512))
    preview_path: Mapped[str | None] = mapped_column(String(512))

    # Where the card's picture came from. Set only when a Preview row exists, so
    # it doubles as "has a picture" — which is what the listing needs, and which
    # it can read without touching the image table at all. Kept as well as the
    # image so a rescan can tell "same source, nothing to redo" from "the project
    # changed its banner".
    preview_src: Mapped[str | None] = mapped_column(String(1024))
    # When we last LOOKED for a picture, whether or not one was found. This is
    # what keeps the filler moving: without it, a batch of cards that have no
    # picture to find — link captures, mostly — sits at the top of "most recently
    # updated" and gets picked again every pass, and every card behind them
    # waits forever. Ordering by this instead means every card gets its turn, and
    # a card that yielded nothing is tried again only after all the others.
    preview_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    doc_text: Mapped[str] = mapped_column(Text, default="")
    file_count: Mapped[int] = mapped_column(Integer, default=0)
    file_paths: Mapped[str] = mapped_column(Text, default="")  # JSON list of paths

    summary_short: Mapped[str] = mapped_column(Text, default="")
    summary_normal: Mapped[str] = mapped_column(Text, default="")
    summary_technical: Mapped[str] = mapped_column(Text, default="")
    summary_model: Mapped[str | None] = mapped_column(String(64))
    summary_error: Mapped[str | None] = mapped_column(Text)

    # Which commit the card was built from. Matches — no need to rebuild.
    source_commit: Mapped[str | None] = mapped_column(String(64))
    content_hash: Mapped[str | None] = mapped_column(String(64))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )

    repository: Mapped[Repository] = relationship()


class Embedding(Base):
    """The card as numbers — for search by meaning.

    The model and dimension are stored in each row: numbers from different models
    can't be compared, so when the model changes rows aren't rewritten, but new
    ones are added.
    """

    __tablename__ = "embeddings"

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifacts.id"))
    model: Mapped[str] = mapped_column(String(64))
    dim: Mapped[int] = mapped_column(Integer)
    vector: Mapped[bytes] = mapped_column(LargeBinary)
    source_hash: Mapped[str] = mapped_column(String(64))  # text unchanged — don't recompute
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (UniqueConstraint("artifact_id", "model", name="uq_embedding"),)


class UpstreamLink(Base):
    """Where the tool came from and how it relates to its source.

    The key thing here is baseline_*: snapshots at the moment we first saw the
    copy and the source. Without them "the files differ" means nothing — it's
    unclear whether a new version came out or the user edited it themselves.
    """

    __tablename__ = "upstream_links"

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifacts.id"), unique=True)

    kind: Mapped[str] = mapped_column(String(32))  # github-file | gitea-mirror
    upstream_repo: Mapped[str] = mapped_column(String(256))
    upstream_path: Mapped[str] = mapped_column(String(512), default="")
    upstream_url: Mapped[str] = mapped_column(String(512), default="")
    discovered_by: Mapped[str] = mapped_column(String(64), default="")

    # A mark: how everything looked when the copy and the source matched.
    baseline_local_sha: Mapped[str] = mapped_column(String(64), default="")
    baseline_upstream_sha: Mapped[str] = mapped_column(String(64), default="")
    baseline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    last_local_sha: Mapped[str] = mapped_column(String(64), default="")
    last_upstream_sha: Mapped[str] = mapped_column(String(64), default="")
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), default="unknown")
    check_error: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    artifact: Mapped["Artifact"] = relationship()


class Tag(Base):
    """Tag dictionary."""

    __tablename__ = "tags"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    label: Mapped[str] = mapped_column(String(128))
    category: Mapped[str] = mapped_column(String(32), default="other")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ArtifactTag(Base):
    """A tag on a card.

    source says where it came from:
      derived — derived from the path, name, files. A rule, always the same.
      ai      — suggested by the model.
      manual  — set by a user. These are never overwritten.
    """

    __tablename__ = "artifact_tags"

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifacts.id"))
    tag_id: Mapped[int] = mapped_column(ForeignKey("tags.id"))

    source: Mapped[str] = mapped_column(String(16))
    confidence: Mapped[float] = mapped_column(default=1.0)
    origin: Mapped[str] = mapped_column(String(64), default="")  # rule or model
    manually_confirmed: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    tag: Mapped[Tag] = relationship()

    __table_args__ = (UniqueConstraint("artifact_id", "tag_id", name="uq_artifact_tag"),)


class TagSuppression(Base):
    """A ban on a tag for a card.

    The user removed an auto-tag — a record is written here, and the tag will
    never come back on rescanning. Without this table the removal would be
    pointless: the next run would put the tag back.
    """

    __tablename__ = "tag_suppressions"

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifacts.id"))
    tag_id: Mapped[int] = mapped_column(ForeignKey("tags.id"))
    reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    tag: Mapped[Tag] = relationship()

    __table_args__ = (UniqueConstraint("artifact_id", "tag_id", name="uq_suppression"),)


class Change(Base):
    """A single event: something appeared, changed, or vanished.

    Written the moment it's noticed, not computed after the fact. Once a
    repository is deleted, there'll be nowhere left to learn that it existed.
    """

    __tablename__ = "changes"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))  # added|updated|removed|renamed
    repository_id: Mapped[int] = mapped_column(ForeignKey("repositories.id"))
    artifact_id: Mapped[int | None] = mapped_column(ForeignKey("artifacts.id"))
    scan_run_id: Mapped[int | None] = mapped_column(ForeignKey("scan_runs.id"))

    title: Mapped[str] = mapped_column(String(512), default="")
    details: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    repository: Mapped[Repository] = relationship()
    artifact: Mapped["Artifact | None"] = relationship()


class ScanRun(Base):
    """A single scan: when, how many were found, what was skipped."""

    __tablename__ = "scan_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), default="running")

    repos_seen: Mapped[int] = mapped_column(Integer, default=0)
    repos_added: Mapped[int] = mapped_column(Integer, default=0)
    repos_updated: Mapped[int] = mapped_column(Integer, default=0)
    repos_gone: Mapped[int] = mapped_column(Integer, default=0)
    repos_skipped_private: Mapped[int] = mapped_column(Integer, default=0)

    error: Mapped[str | None] = mapped_column(Text)


# --- the door --------------------------------------------------------------
#
# Everything below appeared for one reason: the program is going to be exposed
# to the outside through a tunnel. Until now it stood at home and needed no lock.
# Now it does, and there's nothing here "for growth" — only what a door can't be
# a door without.


class User(Base):
    """A person who can sign in.

    The password is never stored anywhere — only its hash. Even we can't learn a
    user's password, and this isn't a convenience but a requirement: the database
    can be stolen, and then hashes are stolen, not passwords.
    """

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)

    # The email is stored in lowercase: Boris@ and boris@ are one person, and
    # otherwise one mailbox would get two accounts.
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(128), default="")

    password_hash: Mapped[str] = mapped_column(String(255))

    # The first to sign in becomes the owner. The owner decides whether to let
    # others in: people install the program for themselves, and open registration
    # by default would mean any passerby could create an account in someone else's catalogue.
    is_owner: Mapped[bool] = mapped_column(default=False)
    # An administrator: the owner can promote others here. Admins reach the admin
    # panel and manage shared content, but only the owner promotes/demotes them and
    # the owner can never be demoted. The owner is implicitly an admin too.
    # server_default so inserts that predate the column (e.g. bulk core inserts) still
    # get a value rather than tripping the NOT NULL constraint.
    is_admin: Mapped[bool] = mapped_column(default=False, server_default="0")
    is_active: Mapped[bool] = mapped_column(default=True)

    # Default avatar from the "busts" set (static/usericons/<key>.webp). Shown if
    # the user hasn't uploaded their own photo. On creation a random one is
    # assigned; it can be changed in settings. Empty — only on very old rows from
    # before the migration (migrate will assign them a random one).
    avatar_preset: Mapped[str] = mapped_column(String(32), default="")

    # Two-step verification. The secret is stored encrypted here: it's equivalent
    # to a second password, and in plaintext it defeats the whole point.
    totp_secret_enc: Mapped[str] = mapped_column(String(512), default="")
    totp_enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # The last accepted code. The same code lives for 30 seconds, and without this
    # mark a glimpsed code could be entered a second time within the same window.
    totp_last_code: Mapped[str] = mapped_column(String(16), default="")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Protection against brute force. We count failures and lock for a while.
    failed_logins: Mapped[int] = mapped_column(default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    sessions: Mapped[list["UserSession"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    backup_codes: Mapped[list["BackupCode"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class UserSession(Base):
    """An open session — what makes a sign-in a sign-in.

    Kept in the database, not just in a signed cookie: otherwise "sign out on all
    devices" is fundamentally impossible — a signed cookie can't be revoked.

    The database holds the hash of the key, not the key itself. Whoever steals the
    database won't get ready-made passes.
    """

    __tablename__ = "user_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)

    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)

    # For the "where am I signed in" page: a user must see someone else's sign-in.
    user_agent: Mapped[str] = mapped_column(String(256), default="")
    ip: Mapped[str] = mapped_column(String(64), default="")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped["User"] = relationship(back_populates="sessions")


class BackupCode(Base):
    """A backup code — in case the phone is lost.

    Stored as a hash. Shown to the user exactly once, when issued: if the code can
    be glimpsed in the database or on the page later, it's no protection.

    Single-use: a used one is marked and no longer works.
    """

    __tablename__ = "backup_codes"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    code_hash: Mapped[str] = mapped_column(String(255))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    user: Mapped["User"] = relationship(back_populates="backup_codes")


class Avatar(Base):
    """Profile photo — already in webp. A separate table rather than a column in
    users: the user row is read on every request, and there's no point dragging
    tens of kilobytes of image along with it for nothing. Here it's fetched only when displayed."""

    __tablename__ = "avatars"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    webp: Mapped[bytes] = mapped_column(LargeBinary)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class Invite(Base):
    """An invitation. The owner invites; not just anyone walks in on their own."""

    __tablename__ = "invites"

    id: Mapped[int] = mapped_column(primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(320), default="")  # empty — for anyone
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    used_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class Setting(Base):
    """Program settings that the owner changes from the interface.

    Not in .env: .env is read at startup, while these things change on the fly and
    survive a restart.
    """

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class OAuthClient(Base):
    """An OAuth client registered (dynamically, RFC 7591) by an MCP client such as
    ChatGPT. The full client metadata is kept verbatim as JSON so the mcp SDK can
    round-trip it — we don't interpret it ourselves."""

    __tablename__ = "oauth_clients"

    client_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    info_json: Mapped[str] = mapped_column(Text)  # OAuthClientInformationFull, verbatim
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class OAuthToken(Base):
    """An issued OAuth access or refresh token, bound to a user. Like UserSession,
    only the token's hash is stored; `user_id` is the subject the token acts as, and
    every MCP tool scopes to it."""

    __tablename__ = "oauth_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(16))  # "access" | "refresh"
    client_id: Mapped[str] = mapped_column(String(255), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    scopes: Mapped[str] = mapped_column(String(512), default="")  # space-separated
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Category(Base):
    """A category-folder for the catalogue.

    Shared (owner_user_id empty): maintained by an administrator, seen by all, one
    order — it's that shared catalogue. Private (owner_user_id set): one person's
    personal folder, seen and arranged only by them; the administrator doesn't see
    it (privacy). Auto-categories (types) aren't written here — every card has them
    anyway; here only one's own, created by hand."""

    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))  # as entered (source)
    # Translations of the name into three languages (JSON {"en","ru","he"}) —
    # filled automatically on creation/rename. Empty/no language — we show the
    # original name. This way a folder is shown translated: Design/עיצוב.
    names_json: Mapped[str] = mapped_column(Text, default="")
    icon: Mapped[str] = mapped_column(String(32), default="")  # key from caticons
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # Owner of a private folder. Empty — shared (admin's). CASCADE: delete a user
    # and their private folders go along with them.
    owner_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )

    __table_args__ = (
        # The name is unique within an owner: two people can each create their own
        # "Design" folder. SQLite treats NULLs as distinct, so uniqueness of SHARED
        # names (owner empty) is held by the separate partial index below.
        UniqueConstraint("owner_user_id", "name", name="uq_category_owner_name"),
        Index(
            "uq_shared_category_name",
            "name",
            unique=True,
            sqlite_where=text("owner_user_id IS NULL"),
        ),
    )


class ArtifactCategory(Base):
    """A card in a folder (many-to-many). It replaced the single
    Artifact.category_id: one card can live both in a shared folder and in
    different people's private folders — each has its own row. Membership in
    someone else's private folder isn't visible to others (privacy rests on the
    owner_user_id of the Category itself)."""

    __tablename__ = "artifact_categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(
        ForeignKey("artifacts.id", ondelete="CASCADE"), index=True
    )
    # CASCADE (not SET NULL, as it was for the stale category_id): delete a folder
    # and the memberships go with it, the cards remain.
    category_id: Mapped[int] = mapped_column(
        ForeignKey("categories.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (
        UniqueConstraint("artifact_id", "category_id", name="uq_artifact_category"),
    )


class Favorite(Base):
    """A favourited card. Everyone has their own: favourites are a personal matter,
    not a shared property of the tool, so it's tied to a user."""

    __tablename__ = "favorites"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    artifact_id: Mapped[int] = mapped_column(
        ForeignKey("artifacts.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (UniqueConstraint("user_id", "artifact_id", name="uq_favorite"),)


class RemovedNotice(Base):
    """A "this went away" notice. When the owner deletes a card that someone kept
    in their favourites, it can't be allowed to vanish silently on them: a
    favourite is a link, not a copy, and the person had a right to know it was deleted.

    Written at the moment of deletion — the card itself will be gone, so we store
    the name as a separate string, not a reference to it. Goes out when the person has closed it."""

    __tablename__ = "removed_notices"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    artifact_name: Mapped[str] = mapped_column(String(256))
    removed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class QrLogin(Base):
    """A one-time pass for signing a phone in by scanning a code.

    Typing a long password on a phone keyboard is the worst place to type one, so
    a machine that is already signed in can show a QR and the phone reads it
    instead. What the code carries is a bearer credential — whoever holds it gets
    in — so it is deliberately the weakest kind of one:

    * short-lived (see qrlogin.TTL_SECONDS) — a code left on screen goes stale by
      itself, and a photograph of it is worth nothing a minute later;
    * single-use — `used_at` is stamped on the first claim, and a second claim of
      the same code is refused, so a shoulder-surfed code is already spent;
    * hashed, like a session key: whoever reads the database finds no live passes.

    We keep who claimed it (address and agent) because this is the one sign-in the
    account holder didn't type themselves — if it was not them, the row says so.
    """

    __tablename__ = "qr_logins"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)

    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    # Stamped on the first claim; a second one is refused.
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    used_ip: Mapped[str] = mapped_column(String(64), default="")
    used_user_agent: Mapped[str] = mapped_column(String(256), default="")


class Preview(Base):
    """The picture shown on a card — already webp, already the card's shape.

    A separate table for the same reason as Avatar: the artifact row is read for
    every card in the catalogue, and dragging tens of kilobytes of image through
    every listing to show a thumbnail would be paying for the picture on every
    query that isn't displaying one.

    Stored rather than hot-linked. A project's banner usually lives on somebody
    else's host (postimg, a CDN, the author's blog): linking there would put a
    dead image on the card the day that host goes away, make a page of cards a
    page of third-party requests, and tell each of those hosts who is browsing
    this catalogue. One fetch at scan time avoids all three.
    """

    __tablename__ = "previews"

    artifact_id: Mapped[int] = mapped_column(
        ForeignKey("artifacts.id", ondelete="CASCADE"), primary_key=True
    )
    webp: Mapped[bytes] = mapped_column(LargeBinary)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


# The fixed set of verdicts a reviewer may give. Checked on the server, so whatever
# the reviewer writes, the page only ever shows one of these as the verdict.
REVIEW_VERDICTS = (
    "candidate",
    "park",
    "skip",
    "vague",
    "source_found",
    "source_not_found",
)


class ArtifactReview(Base):
    """A reviewer's verdict on a card. A record of its own, never written into the
    card's name or descriptions: a review is someone's opinion of the card, not part
    of it, and the reviewer is often an AI agent that has just read untrusted pages.

    Written through the MCP set_review tool, shown on the card page as plain text,
    removable by the card's owner or an admin. One per reviewer per card: a new
    verdict replaces the previous one. Author and time are set by the server."""

    __tablename__ = "artifact_reviews"
    __table_args__ = (UniqueConstraint("artifact_id", "author_user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(
        ForeignKey("artifacts.id", ondelete="CASCADE"), index=True
    )
    author_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    verdict: Mapped[str] = mapped_column(String(32))
    note: Mapped[str] = mapped_column(Text, default="")
    # A JSON list of short project names the tool is relevant to.
    projects_json: Mapped[str] = mapped_column(Text, default="[]")
    # The name the MCP client registered under (e.g. "Claude Code"), so the page can
    # say which assistant wrote it. Client-supplied, so shown as plain text only.
    via: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )

    author: Mapped["User"] = relationship()


# What a found link is. A closed list: the page labels each one from it.
SOURCE_KINDS = ("repo", "homepage", "docs", "package", "article", "video", "other")


class ArtifactSource(Base):
    """A link someone found for a card: where the tool really lives (its repository,
    homepage, docs, package), kept apart from the link the card was saved from.

    Written through the MCP add_source tool, usually by an AI agent that has just read
    untrusted pages, so found_sources.py checks every field and the page shows the link
    as "found by" its author, never as the card's own source. The server never opens
    these links. One row per link per card: adding the same link again updates it."""

    __tablename__ = "artifact_sources"
    __table_args__ = (UniqueConstraint("artifact_id", "url"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(
        ForeignKey("artifacts.id", ondelete="CASCADE"), index=True
    )
    url: Mapped[str] = mapped_column(String(2048))
    kind: Mapped[str] = mapped_column(String(16), default="other")
    note: Mapped[str] = mapped_column(Text, default="")
    # 0..1, how sure the finder is that this is the card's tool.
    confidence: Mapped[float] = mapped_column(default=0.5)
    author_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    via: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )

    author: Mapped["User"] = relationship()


# How two cards relate. found_in and part_of have a direction (from_id is found in /
# part of to_id); the rest read the same both ways and are stored low id first.
CARD_RELATIONS = ("found_in", "part_of", "same_as", "alternative_to", "works_with")
SYMMETRIC_RELATIONS = ("same_as", "alternative_to", "works_with")


class CardLink(Base):
    """A link between two cards, e.g. a tool and the reel it was found in. Written
    through the MCP link_cards tool; shown on both cards, each only to someone who may
    see the other card too."""

    __tablename__ = "card_links"
    __table_args__ = (UniqueConstraint("from_id", "to_id", "relation"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    from_id: Mapped[int] = mapped_column(
        ForeignKey("artifacts.id", ondelete="CASCADE"), index=True
    )
    to_id: Mapped[int] = mapped_column(ForeignKey("artifacts.id", ondelete="CASCADE"), index=True)
    relation: Mapped[str] = mapped_column(String(24))
    author_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    via: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    author: Mapped["User"] = relationship()


class ServiceKey(Base):
    """A key a program (Maestro's scout) uses on the MCP endpoint instead of a person
    signing in. It reads what the person who made it can read and may write only
    reviews, found sources and card links: no edits, no filing, no adding. Only its
    hash is stored; it has an expiry and is revoked on its own, apart from every
    session and OAuth token. See service_keys.py."""

    __tablename__ = "service_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # The first characters of the key, to tell keys apart in the list. Not secret.
    hint: Mapped[str] = mapped_column(String(16), default="")
    # The person who made it: the key reads as them and writes in their name.
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    user: Mapped["User"] = relationship()


CAPTURE_STATUSES = ("pending", "running", "done", "failed")


class CaptureJob(Base):
    """A link someone asked to add, written down before the answer goes back.

    Saves from the browser extension, the phone's share sheet and the MCP
    add_to_library tool used to go straight into a background task. When the
    database was busy, or the server restarted, the save was gone after the caller
    had already been told "processing". Now the link, its title and its text are a
    row here first, and one worker (captures.py) turns the rows into cards in
    order, one at a time. A row that fails is tried again later, and one that keeps
    failing is marked failed with the reason: its link and text stay here."""

    __tablename__ = "capture_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    url: Mapped[str] = mapped_column(Text, default="")
    title: Mapped[str] = mapped_column(Text, default="")
    text: Mapped[str] = mapped_column(Text, default="")
    # "page": the text IS the page, grabbed by the extension or handed over by the
    # share sheet. "note": the text was sent along with the link (an assistant's
    # transcript of a video, say), so it goes next to the page's own caption.
    text_kind: Mapped[str] = mapped_column(String(8), default="page")
    # Comments sent with the link, already cleaned (comments.py); empty = none sent.
    comments_json: Mapped[str] = mapped_column(Text, default="")
    shared: Mapped[bool] = mapped_column(default=False)
    via: Mapped[str] = mapped_column(String(16), default="")  # extension | mcp
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_try_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The card it became. A plain number, not a foreign key: deleting the card later
    # must not touch the record that it was added.
    artifact_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )
