"""Control-plane tables.

The graph itself never lives here: per-repo graphs stay graphify artefacts and our edges
stay in the vault's SQLite (CONTEXT.md invariant 2). Postgres holds what a graph store is
bad at -- a job queue many processes contend on, secrets, settings and the audit log.

Timestamps are naive UTC throughout (``now()``). SQLite has no time zones, and mixing
aware and naive datetimes fails at comparison time rather than at write time.

Any change here needs a new Alembic revision; ``tests/server/test_migrations.py`` fails
when the models and the migrations disagree.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

__all__ = [
    "ApiToken",
    "AuditEvent",
    "Base",
    "Job",
    "ManagedRepo",
    "Membership",
    "OAuthState",
    "ScmAccess",
    "ScmIdentity",
    "Secret",
    "Setting",
    "Space",
    "SpaceRepo",
    "User",
    "WebSession",
    "WorkerBeat",
    "now",
]

# Stable constraint names, so migrations can refer to them on every backend.
_NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=_NAMING)


class Job(Base):
    """One unit of worker work. Claimed with ``FOR UPDATE SKIP LOCKED`` on Postgres."""

    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    #: queued -> running -> done | failed (or back to queued for a retry).
    status: Mapped[str] = mapped_column(String(16), default="queued")
    #: At most one *queued* job per key (partial unique index below), so a burst of
    #: pushes to one repository collapses into one sync rather than a backlog.
    dedupe_key: Mapped[str | None] = mapped_column(String(200))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    run_after: Mapped[datetime] = mapped_column(DateTime, default=now)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    locked_by: Mapped[str | None] = mapped_column(String(100))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    requested_by: Mapped[str] = mapped_column(String(200), default="system")

    __table_args__ = (
        Index("ix_jobs_claim", "status", "run_after"),
        Index(
            "uq_jobs_queued_dedupe",
            "dedupe_key",
            unique=True,
            postgresql_where=text("status = 'queued'"),
            sqlite_where=text("status = 'queued'"),
        ),
    )


class Secret(Base):
    """Envelope-encrypted secret. Only ciphertext and wrapped data keys are stored."""

    __tablename__ = "secrets"

    name: Mapped[str] = mapped_column(String(200), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), default="generic")
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    nonce: Mapped[bytes] = mapped_column(LargeBinary)
    wrapped_key: Mapped[bytes] = mapped_column(LargeBinary)
    wrap_nonce: Mapped[bytes] = mapped_column(LargeBinary)
    #: Fingerprint of the root key that wrapped the data key; drives rotation.
    key_id: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_by: Mapped[str] = mapped_column(String(200))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_used_by: Mapped[str | None] = mapped_column(String(200))


class Setting(Base):
    """Admin-editable settings as JSON documents, e.g. key ``core`` = a GitlasConfig overlay."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_by: Mapped[str] = mapped_column(String(200))


class ManagedRepo(Base):
    """A repository the server clones and keeps current itself."""

    __tablename__ = "managed_repos"

    repo_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    url: Mapped[str] = mapped_column(Text)
    branch: Mapped[str] = mapped_column(String(255))
    checkout: Mapped[str] = mapped_column(Text)
    #: Name of a Secret holding the clone credential, if the repository is private.
    credential: Mapped[str | None] = mapped_column(String(200))
    added_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    added_by: Mapped[str] = mapped_column(String(200))
    last_fetch_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)


class AuditEvent(Base):
    """Append-only. Every secret decryption, settings change and admin action lands here."""

    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    actor: Mapped[str] = mapped_column(String(200))
    action: Mapped[str] = mapped_column(String(64), index=True)
    target: Mapped[str | None] = mapped_column(String(300))
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class WorkerBeat(Base):
    """Liveness of each worker, so ``/api/health`` can say whether anything is syncing."""

    __tablename__ = "worker_beats"

    worker_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=now)
    version: Mapped[str] = mapped_column(String(32))
    current_job: Mapped[int | None] = mapped_column(Integer)


# --------------------------------------------------------------------------- RBAC (G2)


class User(Base):
    """A person. Identities on SCM hosts attach to a user in G2-B."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    login: Mapped[str] = mapped_column(String(200), unique=True)
    display_name: Mapped[str | None] = mapped_column(String(200))
    #: Organisation administrator: manages repos, Spaces, grants, secrets and settings.
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    #: A disabled user's tokens stop working at once; rows are kept for the audit trail.
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Space(Base):
    """An admin-defined knowledge graph: a named set of repositories."""

    __tablename__ = "spaces"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    created_by: Mapped[str] = mapped_column(String(200))


class SpaceRepo(Base):
    __tablename__ = "space_repos"

    space_id: Mapped[int] = mapped_column(
        ForeignKey("spaces.id", ondelete="CASCADE"), primary_key=True
    )
    repo_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    added_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    added_by: Mapped[str] = mapped_column(String(200))


class Membership(Base):
    """A user's role in one Space."""

    __tablename__ = "memberships"

    space_id: Mapped[int] = mapped_column(
        ForeignKey("spaces.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    #: admin | developer | viewer
    role: Mapped[str] = mapped_column(String(16))
    #: An admin may widen a Viewer to source; it still stops at the SCM ceiling.
    allow_source: Mapped[bool] = mapped_column(Boolean, default=False)
    #: Required when a grant is unusual (a Viewer widened to source).
    reason: Mapped[str | None] = mapped_column(Text)
    granted_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    granted_by: Mapped[str] = mapped_column(String(200))


class ScmAccess(Base):
    """What the SCM says a user can read, cached with a check time (the SCM ceiling).

    Written only by SCM providers (G2-B) from the host's own answer. Nothing an admin
    types can create a row here, which is what makes the ceiling a ceiling.
    """

    __tablename__ = "scm_access"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    repo_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    can_read: Mapped[bool] = mapped_column(Boolean)
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    provider: Mapped[str] = mapped_column(String(32))


class ApiToken(Base):
    """A bearer token bound to one user and one Space, for MCP clients and scripts.

    Presented as ``gls_<id>_<secret>``. Only a SHA-256 of the secret is stored: the
    secret is 256 random bits, so a fast hash is sufficient and a slow one buys nothing.
    The effective role is re-read from the membership on every request, so removing a
    grant takes effect immediately; ``max_role`` can only narrow it.
    """

    __tablename__ = "api_tokens"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    space_id: Mapped[int] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(200))
    max_role: Mapped[str] = mapped_column(String(16))
    secret_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)


# ------------------------------------------------------------------ sign-in (G2-B)


class ScmIdentity(Base):
    """A user's account on an SCM host, and the credential Gitlas holds for it.

    Matched on the host's immutable numeric id, never on the login: logins can be renamed
    and re-registered by someone else. The login is kept only for display and for the
    first link to a pre-provisioned user.
    """

    __tablename__ = "scm_identities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    provider: Mapped[str] = mapped_column(String(32))
    #: The host's web origin, e.g. ``github.com`` or a GitHub Enterprise hostname.
    host: Mapped[str] = mapped_column(String(200))
    host_user_id: Mapped[str] = mapped_column(String(64))
    login: Mapped[str] = mapped_column(String(200))
    #: Name of the Secret holding this identity's OAuth token bundle.
    token_secret: Mapped[str | None] = mapped_column(String(200))
    #: active | reauth (the host rejected the token; the user must sign in again).
    status: Mapped[str] = mapped_column(String(16), default="active")
    linked_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (UniqueConstraint("provider", "host", "host_user_id"),)


class OAuthState(Base):
    """One pending sign-in: single use, short-lived, bound to the browser that started it."""

    __tablename__ = "oauth_states"

    #: SHA-256 of the state value; the value itself lives only in the URL and a cookie.
    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    provider: Mapped[str] = mapped_column(String(32))
    #: PKCE code verifier. Useless without the authorisation code, and gone in minutes.
    verifier: Mapped[str] = mapped_column(String(128))
    #: Set when a signed-in user is connecting another SCM account to themselves.
    link_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    expires_at: Mapped[datetime] = mapped_column(DateTime)


class WebSession(Base):
    """A browser session after sign-in. Only a hash of the cookie value is stored."""

    __tablename__ = "web_sessions"

    id_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    #: Sent back in a header on every state-changing request (CSRF).
    csrf: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=now)
