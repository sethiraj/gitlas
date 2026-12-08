"""MCP over HTTPS (G3): the same five tools as ``gitlas-mcp``, for IDEs and agents.

One endpoint, ``/mcp``, speaking MCP Streamable HTTP. The tools are the shared
definitions from ``gitlas.surfaces.tools`` -- the stdio server, LangChain and this
endpoint cannot drift apart -- bound to the caller on every request:

* **Authentication is a Space token** (``Authorization: Bearer gls_...``) or the
  bootstrap operator token, resolved by ``policy.authenticate`` exactly as for REST. The
  role is re-read on every request, so a revoked token or a removed grant stops working
  at once. Browser session cookies are *not* accepted: an agent holds a token it was
  given, never a person's sign-in.
* **Scope is the token's Space** (``policy.scope_for``): another Space's repositories do
  not exist (invariant 6), source is limited by role and the SCM ceiling, and pack
  handles belong to the token (invariant 7).
* **Stateless, JSON responses.** No MCP session lives on the server, so a restart or a
  second API replica loses nothing; the only per-caller state, pack handles, is already
  kept per token. Only POST is routed: the GET event stream and DELETE of a session
  answer 405, which the protocol defines as "not offered" (a stateless server has no
  server-initiated messages to stream, and holding a stream open would tie up a worker).
* **The API never writes the vault** (invariant 8). ``gitlas_repos(action="sync")``
  queues a job for the worker instead of re-indexing in this process, and ``wait=true``
  is refused rather than holding a request open for a rebuild.
* **A browser cannot drive it.** Requests carrying an ``Origin`` other than the server's
  public URL are refused. Native MCP clients send none; a web page always does, so a
  page that somehow holds a token still cannot call the tools from someone's browser.

The SDK's own DNS-rebinding guard is switched off on purpose: it allow-lists
``localhost`` by default, which would refuse every request arriving through the TLS
proxy, and the bearer token plus the Origin check above already cover what it guards.
"""

from __future__ import annotations

import json
import logging
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlsplit

import anyio
from fastapi import FastAPI
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from gitlas.surfaces.mcp_server import build_server
from gitlas.surfaces.sdk import Gitlas, GitlasError
from gitlas_server import jobs, policy, scm
from gitlas_server.policy import Capability, Principal
from gitlas_server.runtime import Runtime

__all__ = ["INSTRUCTIONS", "PATH", "build", "register"]

log = logging.getLogger("gitlas.mcp")

PATH = "/mcp"

INSTRUCTIONS = (
    "Gitlas is a git-native knowledge graph of your team's code, requirements and tests. "
    "Prefer gitlas_pack over grepping or reading files to find your way around; use "
    "gitlas_source for the exact lines you need. Every answer states how fresh the index is."
)

#: The authenticated caller of the MCP request being served. Set by the endpoint before
#: the SDK dispatches; the tools read it through `make_tools`' context hook. Context
#: variables follow the request into the SDK's per-request task and into the worker
#: thread a synchronous tool runs in, so concurrent callers never see each other's.
_caller: ContextVar[Principal | None] = ContextVar("gitlas_mcp_caller", default=None)

_CHALLENGE = (b"www-authenticate", b'Bearer realm="gitlas"')


def _current() -> Principal:
    principal = _caller.get()
    if principal is None:  # only reachable if the SDK stopped propagating context
        raise GitlasError("not authenticated")
    return principal


def build(runtime: Runtime, g: Gitlas):
    """The MCP server for one API process, with tools bound to the calling token."""

    def context() -> dict[str, Any]:
        principal = _current()
        with runtime.session() as session:
            scope = policy.scope_for(session, principal)
        return {"scope": scope, "session": principal.session}

    def sync(repo: str | None, wait: bool) -> str:
        principal = _current()
        if not principal.can(Capability.REINDEX):
            raise GitlasError(
                f"your role ({principal.role.value}) cannot request a re-index; "
                "ask a developer or an administrator of this Space"
            )
        with runtime.session() as session:
            scope = policy.scope_for(session, principal)
        targets = g.sync_targets(repo, scope=scope)
        with runtime.session() as session:
            for repo_id in targets:
                jobs.enqueue(
                    session, "sync", {"repo_id": repo_id},
                    dedupe_key=f"sync:{repo_id}", requested_by=principal.actor,
                )
        note = (
            " wait=true is not available on a server: the worker re-indexes in the "
            "background." if wait else ""
        )
        return (
            f"queued a re-index of {', '.join(targets)}. Answers keep flowing from the "
            f"current graph and report staleness until the new build lands.{note}"
        )

    server = build_server(g, context=context, sync=sync, instructions=INSTRUCTIONS)
    server.streamable_http_app(
        streamable_http_path=PATH,
        stateless_http=True,
        json_response=True,
        transport_security=_no_rebinding_guard(),
    )
    return server


def _no_rebinding_guard():
    from mcp.server.transport_security import TransportSecuritySettings

    return TransportSecuritySettings(enable_dns_rebinding_protection=False)


class _Endpoint:
    """Authenticate, check the Origin, then hand the request to the SDK."""

    def __init__(self, runtime: Runtime) -> None:
        self.runtime = runtime

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}

        origin = headers.get("origin")
        if origin is not None and not await anyio.to_thread.run_sync(self._origin_ok, origin):
            await _reply(send, 403, "requests from a web page are not accepted")
            return

        scheme, _, presented = headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not presented.strip():
            await _reply(send, 401, "missing bearer token", challenge=True)
            return
        principal = await anyio.to_thread.run_sync(self._authenticate, presented.strip())
        if principal is None:
            await _reply(send, 401, "invalid token", challenge=True)
            return
        if not principal.can(Capability.EXPLORE):
            await _reply(send, 403, f"your role ({principal.role.value}) cannot use MCP")
            return

        server = scope["app"].state.mcp
        reset = _caller.set(principal)
        try:
            await server.session_manager.handle_request(scope, receive, send)
        finally:
            _caller.reset(reset)

    def _authenticate(self, presented: str) -> Principal | None:
        with self.runtime.session() as session:
            return policy.authenticate(
                session, presented, bootstrap_token=self.runtime.config.bootstrap_token
            )

    def _origin_ok(self, origin: str) -> bool:
        with self.runtime.session() as session:
            public = scm.public_url(session)
        return public is not None and _origin_of(origin) == _origin_of(public)


def _origin_of(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url.strip().rstrip("/"))
    port = parts.port or {"https": 443, "http": 80}.get(parts.scheme)
    return (parts.scheme.lower(), (parts.hostname or "").lower(), port)


async def _reply(send: Send, status: int, detail: str, *, challenge: bool = False) -> None:
    body = json.dumps({"detail": detail}).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    if challenge:
        headers.append(_CHALLENGE)
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def register(app: FastAPI, runtime: Runtime) -> None:
    """Mount ``/mcp``. The server itself is built in the lifespan, once the vault is open."""
    app.router.routes.append(
        Route(PATH, endpoint=_Endpoint(runtime), methods=["POST"])
    )
