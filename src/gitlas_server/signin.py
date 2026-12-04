"""Sign-in through an SCM host, and the browser sessions that follow it.

**Who may sign in** (the first rule that applies wins):

1. An SCM account already linked to a Gitlas user signs in as that user. Linking is by
   the host's immutable account id, so renaming an account changes nothing.
2. An account whose login equals a Gitlas user the admin created, and that user has no
   SCM account linked at all yet, is linked to that user. This is how an admin
   pre-provisions people: ``gitlas-server user add <their-login>``. Once a user has any
   linked account, a login match never links another: "alice" on GitHub and "alice" on
   GitLab may be different people.
3. When ``allowed_orgs`` is configured, a member of one of them is provisioned on first
   sign-in, with no Space roles until an admin grants some.
4. Everyone else is refused.

**Connecting a second host.** A signed-in user who starts a sign-in with ``connect``
links the new account to themselves. That is the only way one Gitlas user gains
accounts on two hosts, and it needs both: a live session here and a sign-in there.

``allowed_orgs`` also gates rules 1 and 2: once it is configured, nobody outside those
organisations signs in, which is what makes leaving the organisation an offboarding.

**The flow** is OAuth's authorisation-code flow with PKCE. The ``state`` value is single
use, expires in ten minutes, and must match a cookie set on the browser that started the
flow, so an attacker cannot complete a sign-in in someone else's browser (login CSRF).

**Sessions** last at most 12 hours and end after 2 idle hours. Only a SHA-256 of the
cookie value is stored. Every state-changing request must echo the session's CSRF token
in a header. A session can only manage its owner's own tokens; administration stays in
the CLI (CONTEXT.md, "REST stays read-only").
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from gitlas_server import audit, jobs
from gitlas_server.controlplane.models import OAuthState, ScmIdentity, User, WebSession, now
from gitlas_server.scm.base import ScmError, TokenBundle

__all__ = [
    "CSRF_HEADER",
    "SESSION_COOKIE",
    "STATE_COOKIE",
    "SignInError",
    "begin",
    "complete",
    "end_session",
    "resolve_session",
    "start_session",
    "store_token",
]

STATE_TTL = timedelta(minutes=10)
SESSION_TTL = timedelta(hours=12)
SESSION_IDLE = timedelta(hours=2)
#: ``__Host-`` cookies must be Secure, Path=/ and carry no Domain: no subdomain can
#: plant or read them.
SESSION_COOKIE = "__Host-gitlas-session"
STATE_COOKIE = "__Host-gitlas-oauth"
CSRF_HEADER = "X-Gitlas-CSRF"


class SignInError(PermissionError):
    """Sign-in refused. The message is safe to show the person signing in."""


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def token_secret_name(user_id: int, provider: str) -> str:
    return f"scm/user/{user_id}/{provider}"


# ------------------------------------------------------------------------- the flow


def begin(
    session: Session, provider, *, redirect_uri: str, link_user_id: int | None = None
) -> tuple[str, str]:
    """Start a sign-in. Returns (URL to send the browser to, state for the cookie).

    With `link_user_id`, the account signed in at the host is connected to that user.
    """
    session.execute(delete(OAuthState).where(OAuthState.expires_at < now()))
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    session.add(
        OAuthState(
            state_hash=_hash(state),
            provider=provider.name,
            verifier=verifier,
            link_user_id=link_user_id,
            created_at=now(),
            expires_at=now() + STATE_TTL,
        )
    )
    return provider.authorize_url(state=state, verifier=verifier, redirect_uri=redirect_uri), state


@dataclass(frozen=True)
class Pending:
    verifier: str
    link_user_id: int | None


def consume_state(session: Session, provider_name: str, state: str, cookie: str | None) -> Pending:
    """Check and burn a state value. Returns the PKCE verifier and any user to connect.

    Call in its own transaction, committed before anything else can fail, so that a
    state is spent even when the rest of the sign-in is refused.
    """
    if not state or not cookie or not hmac.compare_digest(state, cookie):
        raise SignInError("this sign-in was not started in this browser; start again")
    row = session.get(OAuthState, _hash(state))
    if row is None or row.provider != provider_name:
        raise SignInError("this sign-in link was already used or is unknown; start again")
    session.delete(row)
    if row.expires_at < now():
        raise SignInError("this sign-in link expired; start again")
    return Pending(row.verifier, row.link_user_id)


@dataclass(frozen=True)
class SignedIn:
    user_id: int
    login: str
    #: identity | login-match | org-provision | connect
    method: str


def complete(
    runtime,
    provider,
    *,
    code: str,
    verifier: str,
    redirect_uri: str,
    link_user_id: int | None = None,
) -> SignedIn:
    """Exchange the code, identify the account and link it to a Gitlas user."""
    label = provider.label
    if not code:
        raise SignInError(f"{label} did not return an authorisation code")
    bundle = provider.exchange_code(code, verifier=verifier, redirect_uri=redirect_uri)
    account = provider.current_user(bundle.access_token)

    allowed = provider.settings.allowed_orgs
    in_allowed_org = False
    if allowed:
        answers = [provider.org_member(bundle.access_token, org) for org in allowed]
        in_allowed_org = any(a is True for a in answers)
        if not in_allowed_org:
            if any(a is None for a in answers):
                raise ScmError(f"{label} did not confirm organisation membership; try again")
            raise SignInError("your account is not a member of an organisation allowed here")

    with runtime.session() as session:
        identity = session.scalars(
            select(ScmIdentity).where(
                ScmIdentity.provider == provider.name,
                ScmIdentity.host == provider.host,
                ScmIdentity.host_user_id == account.host_user_id,
            )
        ).first()
        method = "identity"
        if link_user_id is not None:
            user = session.get(User, link_user_id)
            if identity is not None and identity.user_id != link_user_id:
                raise SignInError(f"this {label} account is already linked to another user")
            if identity is None and user is not None:
                taken = session.scalars(
                    select(ScmIdentity).where(
                        ScmIdentity.user_id == user.id,
                        ScmIdentity.provider == provider.name,
                        ScmIdentity.host == provider.host,
                    )
                ).first()
                if taken is not None:
                    raise SignInError(f"you already have a {label} account linked here")
            method = "connect"
        elif identity is not None:
            user = session.get(User, identity.user_id)
        else:
            user = session.scalars(select(User).where(User.login == account.login)).first()
            if user is not None:
                linked = session.scalars(
                    select(ScmIdentity).where(ScmIdentity.user_id == user.id)
                ).first()
                if linked is not None:
                    # The name belongs to someone who already signs in with another
                    # account (here, or on another host): never link by name again.
                    raise SignInError(
                        "a Gitlas user with this name is linked to a different account; "
                        "sign in with that account and connect this one, or ask an "
                        "administrator"
                    )
                method = "login-match"
            elif in_allowed_org:
                user = User(
                    login=account.login, display_name=account.name, is_admin=False,
                    disabled=False, created_at=now(),
                )
                session.add(user)
                session.flush()
                method = "org-provision"
                audit.record(
                    session, actor=account.login, action="user.provision",
                    target=account.login, provider=provider.name, host=provider.host,
                )
            else:
                raise SignInError(
                    "there is no Gitlas account for you yet; ask an administrator to add "
                    f"{account.login!r}"
                )
        if user is None or user.disabled:
            raise SignInError("this Gitlas account is disabled")
        if identity is None:
            identity = ScmIdentity(
                user_id=user.id, provider=provider.name, host=provider.host,
                host_user_id=account.host_user_id, status="active", linked_at=now(),
            )
            session.add(identity)

        identity.login = account.login
        identity.status = "active"
        identity.last_login_at = now()
        identity.token_secret = store_token(runtime, session, user.id, provider.name, bundle)
        audit.record(
            session, actor=user.login, action="signin", target=user.login,
            provider=provider.name, host=provider.host, method=method,
        )
        # Fill the SCM ceiling now rather than at the next periodic check.
        jobs.enqueue(
            session, "scm_check", {"user_id": user.id},
            dedupe_key=f"scm_check:{user.id}", requested_by=user.login,
        )
        session.flush()
        return SignedIn(user.id, user.login, method)


def store_token(runtime, session: Session, user_id: int, provider: str, bundle: TokenBundle) -> str:
    name = token_secret_name(user_id, provider)
    runtime.secrets.put(session, name, bundle.dumps(), actor="gitlas-server", kind="scm-user-token")
    return name


# ------------------------------------------------------------------------- sessions


def start_session(session: Session, user_id: int) -> tuple[str, str]:
    """Open a browser session. Returns (cookie value, CSRF token)."""
    session.execute(delete(WebSession).where(WebSession.expires_at < now()))
    cookie, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    session.add(
        WebSession(
            id_hash=_hash(cookie), user_id=user_id, csrf=csrf,
            created_at=now(), expires_at=now() + SESSION_TTL, last_seen_at=now(),
        )
    )
    return cookie, csrf


def resolve_session(session: Session, cookie: str | None) -> tuple[User, WebSession] | None:
    if not cookie:
        return None
    row = session.get(WebSession, _hash(cookie))
    if row is None:
        return None
    current = now()
    if row.expires_at <= current or current - row.last_seen_at > SESSION_IDLE:
        session.delete(row)
        return None
    user = session.get(User, row.user_id)
    if user is None or user.disabled:
        return None
    if current - row.last_seen_at > timedelta(minutes=1):
        row.last_seen_at = current
    return user, row


def csrf_ok(row: WebSession, presented: str | None) -> bool:
    return bool(presented) and hmac.compare_digest(row.csrf, presented)


def end_session(session: Session, cookie: str | None) -> None:
    if cookie:
        session.execute(delete(WebSession).where(WebSession.id_hash == _hash(cookie)))


def end_all_sessions(session: Session, user_id: int) -> int:
    result = session.execute(delete(WebSession).where(WebSession.user_id == user_id))
    return int(result.rowcount or 0)
