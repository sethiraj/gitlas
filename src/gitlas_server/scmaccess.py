"""Filling and invalidating the SCM ceiling (``scm_access``). Worker side.

``refresh_user`` asks the host, as the user, whether they can read each repository in
the Spaces they belong to, and records the answers. It is the only writer of
``scm_access`` rows other than webhook invalidation, which only ever *deletes* them.

Failure always leans towards refusal:

* ``UNKNOWN`` answers (outage, rate limit) write nothing; the old answer ages out of
  ``policy.SCM_ACCESS_TTL`` and source is refused until a check succeeds.
* A token the host rejects, and cannot be renewed, marks the identity ``reauth`` and
  records "not readable" for every repository on that host.
* With ``allowed_orgs`` configured, a definite "not a member" disables the user, ends
  their browser sessions and stops their tokens. An admin can re-enable them.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from gitlas_server import audit, jobs, scm, signin
from gitlas_server.controlplane.models import (
    ApiToken,
    ManagedRepo,
    Membership,
    ScmAccess,
    ScmIdentity,
    SpaceRepo,
    User,
    WebSession,
    now,
)
from gitlas_server.policy import SCM_ACCESS_TTL
from gitlas_server.scm.base import (
    ReadAnswer,
    RepoRef,
    ScmError,
    TokenBundle,
    WebhookEffect,
    owner_covers,
    parse_repo_url,
)

__all__ = ["apply_webhook", "due_users", "managed_refs", "refresh_user"]

log = logging.getLogger("gitlas.scm")

#: Re-check well inside the TTL so an active user's answers never lapse.
RECHECK_AFTER = SCM_ACCESS_TTL / 2
#: Users idle longer than this are not re-checked in the background; their answers lapse
#: and refill at their next sign-in.
ACTIVE_WINDOW = timedelta(days=14)


def managed_refs(session: Session, host: str) -> dict[str, RepoRef]:
    """repo_id -> RepoRef for every managed repository on `host`."""
    refs: dict[str, RepoRef] = {}
    for repo_id, url in session.execute(select(ManagedRepo.repo_id, ManagedRepo.url)):
        ref = parse_repo_url(url)
        if ref is not None and ref.host == host:
            refs[repo_id] = ref
    return refs


def _user_repos(session: Session, user: User) -> set[str]:
    query = select(SpaceRepo.repo_id)
    if not user.is_admin:
        spaces = select(Membership.space_id).where(Membership.user_id == user.id)
        query = query.where(SpaceRepo.space_id.in_(spaces))
    return set(session.scalars(query))


def refresh_user(runtime, user_id: int) -> dict[str, Any]:
    """Re-check one user's read access on every configured host. Returns a summary.

    Each host is checked with the user's own account on that host; repositories on a host
    where the user has no linked account get no answer, so no source.
    """
    with runtime.session() as session:
        names = scm.configured(session)
    totals: dict[str, Any] = {"user_id": user_id, "repos": 0, **{a.value: 0 for a in ReadAnswer}}
    checked_any = False
    for name in names:
        result = _refresh_on(runtime, user_id, name)
        if result is None:
            continue
        checked_any = True
        totals[name] = result
        if result.get("disabled"):
            return {"user_id": user_id, "disabled": True, name: result}
        if result.get("token_rejected"):
            totals["token_rejected"] = True
        for key in ("repos", *(a.value for a in ReadAnswer)):
            totals[key] += result.get(key, 0)
    if not checked_any:
        return {"user_id": user_id, "skipped": True}
    return totals


def _refresh_on(runtime, user_id: int, name: str) -> dict[str, Any] | None:
    """One host. None when the user has nothing to check there."""
    with runtime.session() as session:
        user = session.get(User, user_id)
        if user is None or user.disabled:
            return None
        provider = scm.load(runtime, session, name)
        if provider is None:
            return None
        identity = session.scalars(
            select(ScmIdentity).where(
                ScmIdentity.user_id == user_id,
                ScmIdentity.provider == provider.name,
                ScmIdentity.host == provider.host,
            )
        ).first()
        if identity is None or identity.status != "active" or not identity.token_secret:
            provider.close()
            return None
        identity_id, secret_name, login = identity.id, identity.token_secret, user.login
        wanted = _user_repos(session, user)
        refs = {r: ref for r, ref in managed_refs(session, provider.host).items() if r in wanted}
        raw = runtime.secrets.reveal(
            session, secret_name, actor="worker", purpose=f"{name} access check for {login}"
        )
    try:
        bundle = TokenBundle.loads(raw)
        if bundle.needs_refresh:
            bundle = _renew(runtime, provider, user_id, bundle)
            if bundle is None:
                return _token_rejected(runtime, identity_id, user_id, refs)

        if provider.settings.allowed_orgs:
            member = [
                provider.org_member(bundle.access_token, org)
                for org in provider.settings.allowed_orgs
            ]
            if all(m is False for m in member):
                return _left_org(runtime, user_id, login, provider.label)

        answers: dict[str, ReadAnswer] = {}
        for repo_id, ref in sorted(refs.items()):
            answer = provider.can_read(bundle.access_token, ref)
            if answer is ReadAnswer.TOKEN_INVALID:
                bundle = _renew(runtime, provider, user_id, bundle)
                if bundle is None:
                    return _token_rejected(runtime, identity_id, user_id, refs)
                answer = provider.can_read(bundle.access_token, ref)
                if answer is ReadAnswer.TOKEN_INVALID:
                    return _token_rejected(runtime, identity_id, user_id, refs)
            answers[repo_id] = answer
    finally:
        provider.close()

    with runtime.session() as session:
        checked = now()
        for repo_id, answer in answers.items():
            if answer is ReadAnswer.UNKNOWN:
                continue
            session.merge(
                ScmAccess(
                    user_id=user_id, repo_id=repo_id, provider=name,
                    can_read=answer is ReadAnswer.READABLE, checked_at=checked,
                )
            )
        session.get(ScmIdentity, identity_id).last_checked_at = checked
    counts = {a.value: sum(1 for v in answers.values() if v is a) for a in ReadAnswer}
    return {"repos": len(answers), **counts}


def _renew(runtime, provider, user_id: int, bundle: TokenBundle) -> TokenBundle | None:
    if not bundle.can_refresh:
        return None
    try:
        fresh = provider.refresh(bundle)
    except ScmError as exc:
        log.info("token renewal failed for user %s: %s", user_id, exc)
        return None
    with runtime.session() as session:
        signin.store_token(runtime, session, user_id, provider.name, fresh)
    return fresh


def _token_rejected(runtime, identity_id: int, user_id: int, refs: dict[str, RepoRef]):
    with runtime.session() as session:
        identity = session.get(ScmIdentity, identity_id)
        identity.status, identity.last_checked_at = "reauth", now()
        for repo_id in refs:
            session.merge(
                ScmAccess(user_id=user_id, repo_id=repo_id, provider=identity.provider,
                          can_read=False, checked_at=now())
            )
        audit.record(session, actor="worker", action="scm.token_rejected",
                     target=str(user_id), provider=identity.provider)
    return {"token_rejected": True}


def _left_org(runtime, user_id: int, login: str, label: str) -> dict[str, Any]:
    with runtime.session() as session:
        user = session.get(User, user_id)
        user.disabled = True
        session.execute(delete(ScmAccess).where(ScmAccess.user_id == user_id))
        ended = signin.end_all_sessions(session, user_id)
        audit.record(session, actor="worker", action="user.disabled_by_scm", target=login,
                     reason=f"no longer a member of an allowed {label} organisation",
                     sessions=ended)
    return {"disabled": True}


def due_users(session: Session, *, current=None) -> list[int]:
    """Users whose answers are about to lapse and who are still using Gitlas."""
    current = current or now()
    active_token = select(ApiToken.user_id).where(
        ApiToken.revoked_at.is_(None),
        ApiToken.expires_at > current,
        ApiToken.last_used_at >= current - ACTIVE_WINDOW,
    )
    live_session = select(WebSession.user_id).where(WebSession.expires_at > current)
    query = (
        select(ScmIdentity.user_id)
        .join(User, User.id == ScmIdentity.user_id)
        .where(
            User.disabled.is_(False),
            ScmIdentity.status == "active",
            or_(
                ScmIdentity.last_checked_at.is_(None),
                ScmIdentity.last_checked_at < current - RECHECK_AFTER,
            ),
            or_(ScmIdentity.user_id.in_(active_token), ScmIdentity.user_id.in_(live_session)),
        )
        .distinct()
        .order_by(ScmIdentity.user_id)
    )
    return list(session.scalars(query))


# -------------------------------------------------------------------------- webhooks


def apply_webhook(session: Session, provider_name: str, host: str, effect: WebhookEffect) -> dict:
    """Queue syncs for pushes; forget cached answers whose readers may have changed.

    Forgetting is conservative: a deleted row means "not readable" until the next check,
    which is queued at once for every affected user.
    """
    refs = managed_refs(session, host)
    by_name: dict[tuple[str, str], list[str]] = {}
    for repo_id, ref in refs.items():
        by_name.setdefault((ref.owner, ref.name), []).append(repo_id)

    queued: list[str] = []
    for ref, branch in effect.pushes:
        for repo_id in by_name.get((ref.owner, ref.name), []):
            managed = session.get(ManagedRepo, repo_id)
            if managed is not None and managed.branch == branch:
                jobs.enqueue(session, "sync", {"repo_id": repo_id},
                             dedupe_key=f"sync:{repo_id}", requested_by=f"webhook:{provider_name}")
                queued.append(repo_id)

    stale_repos: set[str] = set()
    for ref in effect.repos:
        stale_repos.update(by_name.get((ref.owner, ref.name), []))
    for owner in effect.owners:
        stale_repos.update(r for r, ref in refs.items() if owner_covers(owner, ref.owner))

    affected_users: set[int] = set()
    if stale_repos:
        affected_users.update(
            session.scalars(select(ScmAccess.user_id).where(ScmAccess.repo_id.in_(stale_repos)))
        )
        session.execute(delete(ScmAccess).where(ScmAccess.repo_id.in_(stale_repos)))

    for host_user_id, owner in effect.users:
        user_id = session.scalars(
            select(ScmIdentity.user_id).where(
                ScmIdentity.provider == provider_name,
                ScmIdentity.host == host,
                ScmIdentity.host_user_id == host_user_id,
            )
        ).first()
        if user_id is None:
            continue
        scope = [r for r, ref in refs.items() if owner is None or owner_covers(owner, ref.owner)]
        session.execute(
            delete(ScmAccess).where(ScmAccess.user_id == user_id, ScmAccess.repo_id.in_(scope))
        )
        affected_users.add(user_id)

    for user_id in sorted(affected_users):
        jobs.enqueue(session, "scm_check", {"user_id": user_id},
                     dedupe_key=f"scm_check:{user_id}", requested_by=f"webhook:{provider_name}")
    if stale_repos or effect.users:
        audit.record(session, actor=f"webhook:{provider_name}", action="scm.invalidate",
                     repos=sorted(stale_repos), users=sorted(affected_users))
    return {"queued": sorted(set(queued)), "invalidated_repos": sorted(stale_repos),
            "rechecking_users": sorted(affected_users)}
