"""Who may do what. The single place access decisions are made.

REST, MCP (G3) and the answer pipeline (G5) all ask this module; none of them decides on
its own. The output that matters is a core ``Scope``: the core then makes a repository
outside it indistinguishable from one that does not exist (CONTEXT.md invariant 6).

Roles (plan section 2.2):

* **admin**     -- an organisation administrator (``User.is_admin``). Everything.
* **developer** -- explore, source, answers, MCP tokens, trigger re-index. Per Space.
* **viewer**    -- explore, citations and answers; no raw source unless an admin widened
                   the grant, and even then only under the SCM ceiling. Per Space.

The **SCM ceiling**: raw source from a repository is returned only to a user the SCM host
itself says can read that repository, checked within ``SCM_ACCESS_TTL``. The rows come
from SCM providers (G2-B), never from an admin, so no grant in Gitlas can exceed the SCM.
It applies to administrators too. The only exemption is the bootstrap operator token,
which is held by whoever holds the server's environment and so already holds the clones.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session

from gitlas.scope import Scope
from gitlas_server import audit
from gitlas_server.controlplane.models import (
    ApiToken,
    Membership,
    ScmAccess,
    Space,
    SpaceRepo,
    User,
    now,
)

__all__ = [
    "Capability",
    "PolicyError",
    "Principal",
    "Role",
    "authenticate",
    "can",
    "create_token",
    "grant",
    "scope_for",
]

#: How long an SCM "can read" answer is trusted before it must be re-checked.
SCM_ACCESS_TTL = timedelta(hours=1)
TOKEN_PREFIX = "gls_"
MAX_TOKEN_DAYS = 365
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


class PolicyError(PermissionError):
    """A request or an administrative change is not allowed. Safe to show the caller."""


class Role(StrEnum):
    VIEWER = "viewer"
    DEVELOPER = "developer"
    ADMIN = "admin"

    @property
    def rank(self) -> int:
        return _RANK[self]


_RANK = {Role.VIEWER: 0, Role.DEVELOPER: 1, Role.ADMIN: 2}


class Capability(StrEnum):
    EXPLORE = "explore"  # repos, dependencies, pack, trace, impact: citations only
    SOURCE = "source"  # raw file content (still under the SCM ceiling)
    ANSWER = "answer"  # the LLM answer pipeline (G5)
    MCP_TOKEN = "mcp_token"  # mint tokens for IDEs and agents
    REINDEX = "reindex"  # queue a sync of the Space's repositories
    ADMINISTER = "administer"  # repos, Spaces, grants, secrets, settings, audit


MATRIX: dict[Role, frozenset[Capability]] = {
    Role.ADMIN: frozenset(Capability),
    Role.DEVELOPER: frozenset(
        {Capability.EXPLORE, Capability.SOURCE, Capability.ANSWER, Capability.MCP_TOKEN,
         Capability.REINDEX}
    ),
    Role.VIEWER: frozenset({Capability.EXPLORE, Capability.ANSWER, Capability.MCP_TOKEN}),
}


def can(role: Role, capability: Capability) -> bool:
    return capability in MATRIX[role]


@dataclass(frozen=True)
class Principal:
    """The authenticated caller, resolved fresh on every request."""

    actor: str
    role: Role
    user_id: int | None = None
    space_id: int | None = None
    space_slug: str | None = None
    token_id: str | None = None
    #: Membership widened a Viewer to source (still under the SCM ceiling).
    viewer_source: bool = False
    #: The bootstrap operator token: unscoped and exempt from the SCM ceiling.
    operator: bool = False

    @property
    def session(self) -> str:
        """Pack handles are kept per token, so two tokens never share ``n3``."""
        return f"tok:{self.token_id}" if self.token_id else self.actor

    def can(self, capability: Capability) -> bool:
        if capability is Capability.SOURCE and self.viewer_source:
            return True
        return can(self.role, capability)

    def capabilities(self) -> list[str]:
        return sorted(c.value for c in Capability if self.can(c))


# ----------------------------------------------------------------------------- tokens


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def create_token(
    session: Session,
    *,
    user: User,
    space: Space,
    name: str,
    days: int = 90,
    max_role: Role | None = None,
    actor: str,
) -> tuple[ApiToken, str]:
    """Mint a token. Returns the row and the plaintext, which is shown exactly once."""
    if not 1 <= days <= MAX_TOKEN_DAYS:
        raise PolicyError(f"token lifetime must be 1-{MAX_TOKEN_DAYS} days")
    role = effective_role(session, user, space)
    if role is None:
        raise PolicyError(f"{user.login} has no role in Space {space.slug!r}")
    if not can(role, Capability.MCP_TOKEN):
        raise PolicyError(f"{role.value} may not create tokens")
    cap = max_role or role
    if cap.rank > role.rank:
        raise PolicyError("a token cannot carry more than its owner's role")
    token_id, secret = secrets.token_hex(8), secrets.token_urlsafe(32)
    row = ApiToken(
        id=token_id,
        user_id=user.id,
        space_id=space.id,
        name=name,
        max_role=cap.value,
        secret_hash=_hash(secret),
        created_at=now(),
        expires_at=now() + timedelta(days=days),
    )
    session.add(row)
    audit.record(
        session, actor=actor, action="token.create", target=token_id,
        user=user.login, space=space.slug, max_role=cap.value, days=days,
    )
    session.flush()
    return row, f"{TOKEN_PREFIX}{token_id}_{secret}"


def revoke_token(session: Session, token_id: str, *, actor: str) -> bool:
    row = session.get(ApiToken, token_id)
    if row is None or row.revoked_at is not None:
        return False
    row.revoked_at = now()
    audit.record(session, actor=actor, action="token.revoke", target=token_id)
    return True


def authenticate(
    session: Session, presented: str, *, bootstrap_token: str | None
) -> Principal | None:
    """Resolve a bearer token to a Principal, or None. Never raises on bad input."""
    if bootstrap_token and hmac.compare_digest(
        presented.encode("utf-8"), bootstrap_token.encode("utf-8")
    ):
        return Principal(actor="bootstrap-operator", role=Role.ADMIN, operator=True)
    if not presented.startswith(TOKEN_PREFIX):
        return None
    token_id, _, secret = presented[len(TOKEN_PREFIX):].partition("_")
    if not token_id or not secret:
        return None
    row = session.get(ApiToken, token_id)
    if row is None or not hmac.compare_digest(row.secret_hash, _hash(secret)):
        return None
    if row.revoked_at is not None or row.expires_at <= now():
        return None
    user, space = session.get(User, row.user_id), session.get(Space, row.space_id)
    if user is None or space is None or user.disabled:
        return None
    # Re-read the grant every time: removing a membership must take effect immediately,
    # not when the token expires.
    role = effective_role(session, user, space)
    if role is None:
        return None
    cap = Role(row.max_role)
    if cap.rank < role.rank:
        role = cap
    membership = session.get(Membership, (space.id, user.id))
    if row.last_used_at is None or now() - row.last_used_at > timedelta(minutes=1):
        row.last_used_at = now()
    return Principal(
        actor=user.login,
        role=role,
        user_id=user.id,
        space_id=space.id,
        space_slug=space.slug,
        token_id=row.id,
        viewer_source=bool(
            role is Role.VIEWER and membership is not None and membership.allow_source
        ),
    )


# ------------------------------------------------------------------------------ roles


def effective_role(session: Session, user: User, space: Space) -> Role | None:
    if user.disabled:
        return None
    if user.is_admin:
        return Role.ADMIN
    membership = session.get(Membership, (space.id, user.id))
    return Role(membership.role) if membership else None


def space_repos(session: Session, space_id: int) -> frozenset[str]:
    return frozenset(
        session.scalars(select(SpaceRepo.repo_id).where(SpaceRepo.space_id == space_id))
    )


def readable_on_scm(session: Session, user_id: int, repo_ids: frozenset[str]) -> frozenset[str]:
    """Repositories the SCM confirmed this user can read, within the TTL."""
    if not repo_ids:
        return frozenset()
    fresh_after = now() - SCM_ACCESS_TTL
    rows = session.scalars(
        select(ScmAccess.repo_id).where(
            ScmAccess.user_id == user_id,
            ScmAccess.repo_id.in_(repo_ids),
            ScmAccess.can_read.is_(True),
            ScmAccess.checked_at >= fresh_after,
        )
    )
    return frozenset(rows)


def scope_for(session: Session, principal: Principal) -> Scope:
    """The core Scope this caller's requests run under."""
    if principal.operator:
        return Scope(allow_worktree=False)
    if principal.space_id is None or principal.user_id is None:
        raise PolicyError("no Space bound to this credential")
    repos = space_repos(session, principal.space_id)
    allow_source = principal.can(Capability.SOURCE)
    source_repos = (
        readable_on_scm(session, principal.user_id, repos) if allow_source else frozenset()
    )
    return Scope.of(
        repos,
        allow_source=allow_source,
        allow_worktree=False,
        source_repos=source_repos,
    )


# ---------------------------------------------------------------------- administration


def create_user(
    session: Session, login: str, *, actor: str, admin: bool = False, name: str | None = None
) -> User:
    login = login.strip()
    if not login or len(login) > 200:
        raise PolicyError("invalid login")
    if session.scalars(select(User).where(User.login == login)).first():
        raise PolicyError(f"user {login!r} already exists")
    user = User(login=login, display_name=name, is_admin=admin, disabled=False, created_at=now())
    session.add(user)
    audit.record(session, actor=actor, action="user.create", target=login, admin=admin)
    session.flush()
    return user


def create_space(session: Session, slug: str, name: str, *, actor: str) -> Space:
    if not _SLUG.match(slug):
        raise PolicyError("Space slugs are lower-case letters, digits and '-' (max 64)")
    if session.scalars(select(Space).where(Space.slug == slug)).first():
        raise PolicyError(f"Space {slug!r} already exists")
    space = Space(slug=slug, name=name, created_by=actor, created_at=now())
    session.add(space)
    audit.record(session, actor=actor, action="space.create", target=slug)
    session.flush()
    return space


def add_repo_to_space(session: Session, space: Space, repo_id: str, *, actor: str) -> None:
    if session.get(SpaceRepo, (space.id, repo_id)) is None:
        session.add(SpaceRepo(space_id=space.id, repo_id=repo_id, added_by=actor, added_at=now()))
        audit.record(session, actor=actor, action="space.add_repo", target=space.slug, repo=repo_id)


def remove_repo_from_space(session: Session, space: Space, repo_id: str, *, actor: str) -> bool:
    row = session.get(SpaceRepo, (space.id, repo_id))
    if row is None:
        return False
    session.delete(row)
    audit.record(session, actor=actor, action="space.remove_repo", target=space.slug, repo=repo_id)
    return True


@dataclass(frozen=True)
class GrantResult:
    membership: Membership
    #: Repos in the Space whose source the user will NOT get, because the SCM has not
    #: confirmed they can read them. Shown to the admin at grant time.
    source_withheld: frozenset[str]


def grant(
    session: Session,
    space: Space,
    user: User,
    role: Role,
    *,
    actor: str,
    allow_source: bool = False,
    reason: str | None = None,
) -> GrantResult:
    """Give `user` a role in `space`. Source is never granted past the SCM ceiling."""
    if role is Role.ADMIN:
        raise PolicyError("admin is an organisation role (users.is_admin), not a Space role")
    if allow_source and role is not Role.VIEWER:
        raise PolicyError("allow_source widens a Viewer; Developers already have source")
    if allow_source and not (reason and reason.strip()):
        raise PolicyError("widening a Viewer to source requires a reason for the audit log")
    membership = session.get(Membership, (space.id, user.id))
    if membership is None:
        membership = Membership(space_id=space.id, user_id=user.id)
        session.add(membership)
    membership.role, membership.allow_source = role.value, allow_source
    membership.reason = reason
    membership.granted_at, membership.granted_by = now(), actor

    repos = space_repos(session, space.id)
    gets_source = role is Role.DEVELOPER or allow_source
    withheld = repos - readable_on_scm(session, user.id, repos) if gets_source else frozenset()
    audit.record(
        session, actor=actor, action="space.grant", target=space.slug,
        user=user.login, role=role.value, allow_source=allow_source, reason=reason,
        source_withheld=sorted(withheld),
    )
    session.flush()
    return GrantResult(membership, withheld)


def revoke(session: Session, space: Space, user: User, *, actor: str) -> bool:
    membership = session.get(Membership, (space.id, user.id))
    if membership is None:
        return False
    session.delete(membership)
    audit.record(session, actor=actor, action="space.revoke", target=space.slug, user=user.login)
    return True
