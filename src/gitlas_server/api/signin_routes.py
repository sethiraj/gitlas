"""HTTP routes for sign-in, browser-session self-service, and SCM webhooks.

* ``GET  /auth/{provider}/login``   -- start a sign-in (redirect to the SCM host).
  ``?connect=1`` while signed in links that host's account to you instead.
* ``GET  /auth/{provider}/callback`` -- finish it; sets the session cookie.
* ``POST /auth/logout``             -- end the session (CSRF).
* ``GET  /api/session``             -- who is signed in, their Spaces, the CSRF token.
* ``GET|POST /api/session/tokens``  -- list / mint your own Space tokens (POST: CSRF).
* ``DELETE /api/session/tokens/{id}`` -- revoke one of your own tokens (CSRF).
* ``POST /hooks/{provider}``        -- authenticated webhook deliveries.

``provider`` is one of ``github``, ``gitlab``, ``bitbucket``, ``azure``.

A browser session can manage only its owner's own tokens. Every graph read still goes
through a Space token, and administration stays in the CLI.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from gitlas_server import audit, policy, scm, scmaccess, signin
from gitlas_server.controlplane.models import (
    ApiToken,
    Membership,
    ScmIdentity,
    Space,
    User,
    now,
)
from gitlas_server.policy import PolicyError, Role
from gitlas_server.scm.base import ScmError
from gitlas_server.signin import CSRF_HEADER, SESSION_COOKIE, STATE_COOKIE, SignInError

__all__ = ["register"]

#: Hosts cap deliveries at about 25 MB; anything we act on is far smaller.
MAX_WEBHOOK_BYTES = 5 * 1024 * 1024
#: Hold the webhook secret in memory briefly, so a burst of deliveries is one audited
#: decryption, not hundreds.
_WEBHOOK_SECRET_SECONDS = 60.0


@dataclass(frozen=True)
class WebCaller:
    user_id: int
    login: str
    display_name: str | None
    is_admin: bool
    csrf: str


class TokenRequest(BaseModel):
    space: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    days: int = Field(default=90, ge=1, le=policy.MAX_TOKEN_DAYS)
    max_role: Role | None = None


def _cookie(response, name: str, value: str, max_age: int) -> None:
    response.set_cookie(
        name, value, max_age=max_age, path="/", secure=True, httponly=True, samesite="lax"
    )


def _refuse(code: int, message: str) -> JSONResponse:
    response = JSONResponse({"detail": message}, status_code=code)
    response.delete_cookie(STATE_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
    return response


def register(app: FastAPI, runtime) -> None:
    def known(provider: str):
        try:
            return scm.spec(provider)
        except KeyError:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such sign-in provider") from None

    def provider_and_redirect(session, name: str):
        module = known(name)
        provider = scm.load(runtime, session, name)
        if provider is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, f"{module.LABEL} sign-in is not configured"
            )
        base = scm.public_url(session)
        if not base:
            provider.close()
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "the server's public URL is not set (gitlas-server scm configure)",
            )
        return provider, f"{base}/auth/{name}/callback"

    # ------------------------------------------------------------------ sign-in

    @app.get("/auth/{provider}/login", tags=["auth"])
    def login(provider: str, request: Request, connect: bool = False) -> RedirectResponse:
        """Sign in through an SCM host, or (``connect=1``) link another host's account."""
        link_user_id = None
        if connect:
            link_user_id = caller(request).user_id
        with runtime.session() as session:
            host, redirect_uri = provider_and_redirect(session, provider)
            try:
                url, state = signin.begin(
                    session, host, redirect_uri=redirect_uri, link_user_id=link_user_id
                )
            finally:
                host.close()
        response = RedirectResponse(url, status_code=status.HTTP_302_FOUND)
        _cookie(response, STATE_COOKIE, state, int(signin.STATE_TTL.total_seconds()))
        return response

    @app.get("/auth/{provider}/callback", tags=["auth"])
    def callback(
        provider: str,
        request: Request,
        code: str | None = None,
        state: str | None = None,
        error: str | None = None,
    ):
        module = known(provider)
        if error:
            return _refuse(400, f"{module.LABEL} did not complete the sign-in ({error[:64]})")
        try:
            with runtime.session() as session:
                pending = signin.consume_state(
                    session, provider, state or "", request.cookies.get(STATE_COOKIE)
                )
        except SignInError as exc:
            return _refuse(403, str(exc))
        if pending.link_user_id is not None:
            # Connecting needs the same signed-in user at both ends of the round trip.
            current = optional_caller(request)
            if current is None or current.user_id != pending.link_user_id:
                return _refuse(403, "sign in again before connecting another account")
        with runtime.session() as session:
            host, redirect_uri = provider_and_redirect(session, provider)
        try:
            signed = signin.complete(
                runtime, host, code=code or "", verifier=pending.verifier,
                redirect_uri=redirect_uri, link_user_id=pending.link_user_id,
            )
        except SignInError as exc:
            return _refuse(403, str(exc))
        except ScmError as exc:
            return _refuse(502, str(exc))
        finally:
            host.close()
        response = RedirectResponse("/api/session", status_code=status.HTTP_303_SEE_OTHER)
        if pending.link_user_id is None:
            with runtime.session() as session:
                cookie, _csrf = signin.start_session(session, signed.user_id)
            _cookie(response, SESSION_COOKIE, cookie, int(signin.SESSION_TTL.total_seconds()))
        response.delete_cookie(STATE_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
        return response

    # ----------------------------------------------------------------- sessions

    def caller(request: Request, *, write: bool = False) -> WebCaller:
        with runtime.session() as session:
            found = signin.resolve_session(session, request.cookies.get(SESSION_COOKIE))
            if found is None:
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "not signed in")
            user, row = found
            if write:
                if not signin.csrf_ok(row, request.headers.get(CSRF_HEADER)):
                    raise HTTPException(
                        status.HTTP_403_FORBIDDEN, f"missing or wrong {CSRF_HEADER}"
                    )
                origin = request.headers.get("origin")
                base = scm.public_url(session)
                if origin and base and _origin(origin) != _origin(base):
                    raise HTTPException(status.HTTP_403_FORBIDDEN, "cross-origin request refused")
            return WebCaller(user.id, user.login, user.display_name, user.is_admin, row.csrf)

    def optional_caller(request: Request) -> WebCaller | None:
        try:
            return caller(request)
        except HTTPException:
            return None

    @app.get("/api/session", tags=["session"])
    def session_info(request: Request) -> dict[str, Any]:
        """The signed-in user, their Spaces and roles, and the CSRF token for writes."""
        me = caller(request)
        with runtime.session() as session:
            user = session.get(User, me.user_id)
            identities = [
                {
                    "provider": i.provider, "host": i.host, "login": i.login,
                    "status": i.status,
                    "last_checked_at": i.last_checked_at.isoformat() + "Z"
                    if i.last_checked_at else None,
                }
                for i in session.scalars(
                    select(ScmIdentity).where(ScmIdentity.user_id == me.user_id)
                )
            ]
            if me.is_admin:
                spaces = list(session.scalars(select(Space).order_by(Space.slug)))
            else:
                spaces = list(
                    session.scalars(
                        select(Space)
                        .join(Membership, Membership.space_id == Space.id)
                        .where(Membership.user_id == me.user_id)
                        .order_by(Space.slug)
                    )
                )
            rows = []
            for space in spaces:
                role = policy.effective_role(session, user, space)
                if role is None:
                    continue
                repos = policy.space_repos(session, space.id)
                rows.append(
                    {
                        "slug": space.slug,
                        "name": space.name,
                        "role": role.value,
                        "repos": sorted(repos),
                        "source_readable": sorted(
                            policy.readable_on_scm(session, me.user_id, repos)
                        ),
                    }
                )
        return {
            "login": me.login,
            "display_name": me.display_name,
            "admin": me.is_admin,
            "identities": identities,
            "spaces": rows,
            "csrf_token": me.csrf,
        }

    @app.get("/api/session/tokens", tags=["session"])
    def my_tokens(request: Request) -> list[dict[str, Any]]:
        me = caller(request)
        with runtime.session() as session:
            rows = session.execute(
                select(ApiToken, Space.slug)
                .join(Space, Space.id == ApiToken.space_id)
                .where(ApiToken.user_id == me.user_id, ApiToken.revoked_at.is_(None))
                .order_by(ApiToken.created_at.desc())
            ).all()
            return [
                {
                    "id": t.id, "name": t.name, "space": slug, "max_role": t.max_role,
                    "created_at": t.created_at.isoformat() + "Z",
                    "expires_at": t.expires_at.isoformat() + "Z",
                    "expired": t.expires_at <= now(),
                    "last_used_at": t.last_used_at.isoformat() + "Z" if t.last_used_at else None,
                }
                for t, slug in rows
            ]

    @app.post("/api/session/tokens", tags=["session"], status_code=201)
    def mint_token(request: Request, body: TokenRequest) -> dict[str, Any]:
        """Mint a Space token for an IDE or agent. The value is shown exactly once."""
        me = caller(request, write=True)
        with runtime.session() as session:
            space = session.scalars(select(Space).where(Space.slug == body.space)).first()
            user = session.get(User, me.user_id)
            if space is None or policy.effective_role(session, user, space) is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, f"no Space {body.space!r}")
            try:
                row, plaintext = policy.create_token(
                    session, user=user, space=space, name=body.name, days=body.days,
                    max_role=body.max_role, actor=me.login,
                )
            except PolicyError as exc:
                raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from None
            return {
                "id": row.id,
                "token": plaintext,
                "space": space.slug,
                "max_role": row.max_role,
                "expires_at": row.expires_at.isoformat() + "Z",
            }

    @app.delete("/api/session/tokens/{token_id}", tags=["session"])
    def revoke_my_token(token_id: str, request: Request) -> dict[str, Any]:
        me = caller(request, write=True)
        with runtime.session() as session:
            row = session.get(ApiToken, token_id)
            if row is None or row.user_id != me.user_id:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "no such token")
            return {"revoked": policy.revoke_token(session, token_id, actor=me.login)}

    @app.post("/auth/logout", tags=["auth"])
    def logout(request: Request) -> JSONResponse:
        me = caller(request, write=True)
        with runtime.session() as session:
            signin.end_session(session, request.cookies.get(SESSION_COOKIE))
            audit.record(session, actor=me.login, action="signout", target=me.login)
        response = JSONResponse({"signed_out": True})
        response.delete_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
        return response

    # ----------------------------------------------------------------- webhooks

    cache: dict[str, tuple[str, float]] = {}

    def webhook_secret(name: str) -> str | None:
        # Only a found secret is cached: a server configured a moment ago must not keep
        # refusing deliveries for a minute.
        hit = cache.get(name)
        if hit and time.monotonic() - hit[1] < _WEBHOOK_SECRET_SECONDS:
            return hit[0]
        if not runtime.secrets.available:
            return None
        secret_name = scm.spec(name).WEBHOOK_SECRET
        with runtime.session() as session:
            if runtime.secrets.describe(session, secret_name) is None:
                return None
            value = runtime.secrets.reveal(
                session, secret_name, actor="api", purpose=f"verify {name} webhooks"
            )
        cache[name] = (value, time.monotonic())
        return value

    def handle_delivery(name: str, event: str, payload: dict[str, Any]) -> dict[str, Any]:
        module = scm.spec(name)
        with runtime.session() as session:
            settings = scm.provider_settings(session, name)
            host = settings.host if settings else urlsplit(module.Settings.DEFAULT_WEB).hostname
            effect = module.interpret_event(event, payload, host)
            if effect.empty:
                return {}
            return scmaccess.apply_webhook(session, name, host, effect)

    @app.post("/hooks/{provider}", tags=["webhooks"], status_code=202)
    async def webhook(provider: str, request: Request) -> JSONResponse:
        module = known(provider)
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > MAX_WEBHOOK_BYTES:
            return JSONResponse({"detail": "delivery too large"}, status_code=413)
        body = await request.body()
        if len(body) > MAX_WEBHOOK_BYTES:
            return JSONResponse({"detail": "delivery too large"}, status_code=413)
        secret = await run_in_threadpool(webhook_secret, provider)
        if not secret:
            # Never accept unauthenticated deliveries, not even when nothing is configured.
            return JSONResponse({"detail": "webhooks are not configured"}, status_code=503)
        if not module.verify_webhook(secret, body, request.headers):
            return JSONResponse({"detail": "bad signature"}, status_code=401)
        if "json" not in request.headers.get("content-type", ""):
            return JSONResponse(
                {"detail": "set the webhook content type to application/json"}, status_code=415
            )
        try:
            payload = json.loads(body)
        except ValueError:
            return JSONResponse({"detail": "body is not JSON"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"detail": "body is not a JSON object"}, status_code=400)
        event = module.webhook_event(request.headers, payload)
        result = await run_in_threadpool(handle_delivery, provider, event, payload)
        return JSONResponse({"event": event, **result}, status_code=202)


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower()
