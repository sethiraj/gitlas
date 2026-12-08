"""FastAPI application: health, read-only views of the graph and the control plane,
sign-in, webhooks, and MCP over HTTPS at ``/mcp``.

The API reads the vault and never writes it (the worker is the single writer). Graphs
built by the worker reach this process through a background reloader that compares
build epochs -- the same mechanism the local refresher uses -- so a request never waits
for a reload (CONTEXT.md invariant 1).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import select, text

from gitlas import __version__
from gitlas.refresher import reload_moved_graphs
from gitlas.surfaces.sdk import Gitlas, GitlasError
from gitlas_server import audit, jobs, policy, scm
from gitlas_server.api import mcp_routes, signin_routes
from gitlas_server.api.auth import requires
from gitlas_server.config import ServerConfig
from gitlas_server.controlplane.models import Job, WorkerBeat, now
from gitlas_server.policy import Capability, Principal
from gitlas_server.runtime import Runtime

__all__ = ["create_app"]

log = logging.getLogger("gitlas.api")

#: A worker that has not checked in for this long is reported as down.
WORKER_STALE = timedelta(minutes=2)
_RELOAD_SECONDS = 5.0
_CONFIG_SECONDS = 30.0

Admin = Annotated[Principal, Depends(requires(Capability.ADMINISTER))]
Explorer = Annotated[Principal, Depends(requires(Capability.EXPLORE))]
SourceReader = Annotated[Principal, Depends(requires(Capability.SOURCE))]


class _Reloader:
    """Swap in graphs the worker rebuilt, and settings an admin changed. Off the read path."""

    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="gitlas-reloader", daemon=True)
        self._since_config = 0.0

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _loop(self) -> None:
        g: Gitlas = self.app.state.gitlas
        runtime: Runtime = self.app.state.runtime
        while not self._stop.wait(_RELOAD_SECONDS):
            try:
                reload_moved_graphs(g.vault)
                self._since_config += _RELOAD_SECONDS
                if self._since_config >= _CONFIG_SECONDS:
                    self._since_config = 0.0
                    g.config = runtime.core_config()
            except Exception:
                log.exception("reload failed")


def create_app(
    config: ServerConfig | None = None,
    *,
    background: bool = True,
    http_transport: Any = None,
) -> FastAPI:
    """`http_transport` replaces the network for calls to SCM hosts (tests only)."""
    runtime = Runtime(config or ServerConfig.from_env(), http_transport=http_transport)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        runtime.migrate()
        app.state.gitlas = Gitlas(runtime.config.vault_home, config=runtime.core_config())
        app.state.mcp = mcp_routes.build(runtime, app.state.gitlas)
        reloader = _Reloader(app) if background else None
        if reloader:
            reloader.start()
        try:
            async with app.state.mcp.session_manager.run():
                yield
        finally:
            if reloader:
                reloader.stop()
            app.state.gitlas.close()

    app = FastAPI(
        title="Gitlas",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.state.runtime = runtime

    @app.middleware("http")
    async def _headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    @app.exception_handler(GitlasError)
    async def _gitlas_error(_request: Request, exc: GitlasError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=status.HTTP_400_BAD_REQUEST)

    def g(request: Request) -> Gitlas:
        return request.app.state.gitlas

    def scope(principal: Principal):
        with runtime.session() as session:
            return policy.scope_for(session, principal)

    @app.get("/api/me", tags=["auth"])
    def me(caller: Explorer) -> dict[str, Any]:
        """Who this token is, where it points, and what it may do."""
        return {
            "actor": caller.actor,
            "role": caller.role.value,
            "space": caller.space_slug,
            "operator": caller.operator,
            "capabilities": caller.capabilities(),
        }

    # ------------------------------------------------------------------- health

    @app.get("/api/health", tags=["health"])
    def health() -> JSONResponse:
        """Liveness for load balancers and compose. Public, so it reveals only booleans."""
        checks = {"database": False, "worker": False}
        try:
            with runtime.session() as session:
                session.execute(text("SELECT 1"))
                checks["database"] = True
                beat = session.scalars(
                    select(WorkerBeat).order_by(WorkerBeat.last_seen.desc())
                ).first()
                checks["worker"] = bool(beat and now() - beat.last_seen < WORKER_STALE)
                checks["signin"] = scm.configured(session)
        except Exception:
            log.exception("health check: database")
        checks["secrets"] = runtime.secrets.available
        checks["bootstrap_token"] = bool(runtime.config.bootstrap_token)
        healthy = checks["database"]
        body = {"status": "ok" if healthy else "unavailable", "version": __version__, **checks}
        return JSONResponse(body, status_code=200 if healthy else 503)

    @app.get("/api/status", tags=["health"])
    def server_status(_: Admin, request: Request) -> dict[str, Any]:
        """Detailed state for administrators."""
        from gitlas.compat import adapter  # the core's seam, never graphify directly

        with runtime.session() as session:
            beats = [
                {
                    "worker_id": b.worker_id,
                    "version": b.version,
                    "seconds_since_seen": int((now() - b.last_seen).total_seconds()),
                    "current_job": b.current_job,
                }
                for b in session.scalars(select(WorkerBeat))
            ]
            queue = jobs.counts(session)
        return {
            "version": __version__,
            "graphify": adapter.graphify_version(),
            "config": runtime.config.redacted(),
            "workers": beats,
            "jobs": queue,
            "repos": len(g(request).vault.list_repos()),
        }

    # -------------------------------------------------------------------- graph

    @app.get("/api/repos", tags=["graph"])
    def repos(caller: Explorer, request: Request) -> list[dict[str, Any]]:
        return [_status(s) for s in g(request).repos(scope=scope(caller))]

    @app.get("/api/repos/{repo_id}", tags=["graph"])
    def repo(repo_id: str, caller: Explorer, request: Request) -> dict[str, Any]:
        for s in g(request).repos(scope=scope(caller)):
            if s.repo_id == repo_id:
                return _status(s)
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no repository {repo_id!r}")

    @app.get("/api/dependencies", tags=["graph"])
    def dependencies(caller: Explorer, request: Request) -> list[dict[str, str]]:
        return [
            {"from": src, "to": dst, "evidence": evidence}
            for src, dst, evidence in g(request).dependencies(scope=scope(caller))
        ]

    @app.get("/api/pack", tags=["graph"])
    def pack(
        caller: Explorer,
        request: Request,
        q: Annotated[str, Query(min_length=1, max_length=2000)],
        repo: str | None = None,
        budget: Annotated[int, Query(ge=1, le=100_000)] = 2000,
        depth: Annotated[int, Query(ge=1, le=8)] = 2,
    ) -> dict[str, Any]:
        result = g(request).pack(
            q, repo=repo, budget_tokens=budget, depth=depth,
            scope=scope(caller), session=caller.session,
        )
        return {
            "question": result.question,
            "text": result.render(),
            "token_count": result.token_count,
            "token_exact": result.token_exact,
            "truncated": result.truncated,
            "freshness": result.freshness,
            "refs": [
                {
                    "handle": r.handle,
                    "node_id": r.node_id,
                    "label": r.label,
                    "source_file": r.source_file,
                    "source_location": r.source_location,
                    "score": round(r.score, 4),
                }
                for r in result.refs
            ],
        }

    @app.get("/api/trace", tags=["graph"])
    def trace(
        caller: Explorer,
        request: Request,
        target: Annotated[str | None, Query(max_length=500)] = None,
        repo: str | None = None,
        direction: str = "auto",
    ) -> dict[str, Any]:
        view = g(request).trace(target, repo=repo, direction=direction, scope=scope(caller))
        return {"target": target, "text": view.render()}

    @app.get("/api/impact", tags=["graph"])
    def impact(
        caller: Explorer,
        request: Request,
        target: Annotated[str, Query(min_length=1, max_length=500)],
        repo: str | None = None,
        depth: Annotated[int, Query(ge=1, le=8)] = 2,
    ) -> dict[str, Any]:
        report = g(request).impact(
            target, repo=repo, depth=depth, scope=scope(caller), session=caller.session
        )
        return {
            "target": report.target,
            "seeded_from": report.seeded_from,
            "text": report.render(),
            "requirements": [list(r) for r in report.requirements],
            "tests": [list(t) for t in report.tests],
            "freshness": report.freshness,
            "token_count": report.token_count,
            "truncated": report.truncated,
            "degraded": report.degraded,
        }

    @app.get("/api/source", tags=["graph"])
    def source(
        caller: SourceReader,
        request: Request,
        refs: Annotated[str, Query(min_length=1, max_length=2000)],
        repo: str | None = None,
        max_lines: Annotated[int, Query(ge=1, le=2000)] = 80,
    ) -> dict[str, Any]:
        report = g(request).source(
            refs, repo=repo, max_lines=max_lines, scope=scope(caller), session=caller.session
        )
        return {
            "text": report.render(),
            "snippets": [
                {"ref": s.ref, "path": s.path, "start": s.start, "end": s.end,
                 "text": s.text, "error": s.error}
                for s in report.snippets
            ],
        }

    # ------------------------------------------------------------ control plane

    @app.get("/api/jobs", tags=["control"])
    def list_jobs(
        _: Admin,
        status_filter: Annotated[str | None, Query(alias="status")] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 50,
    ) -> list[dict[str, Any]]:
        with runtime.session() as session:
            query = select(Job).order_by(Job.id.desc()).limit(limit)
            if status_filter:
                query = query.where(Job.status == status_filter)
            return [_job(j) for j in session.scalars(query)]

    @app.get("/api/jobs/{job_id}", tags=["control"])
    def get_job(job_id: int, _: Admin) -> dict[str, Any]:
        with runtime.session() as session:
            job = session.get(Job, job_id)
            if job is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, f"no job {job_id}")
            return _job(job)

    @app.get("/api/settings", tags=["control"])
    def settings(_: Admin) -> dict[str, Any]:
        return {"core": runtime.core_config().to_dict(), "server": runtime.config.redacted()}

    @app.get("/api/secrets", tags=["control"])
    def secrets(_: Admin) -> list[dict[str, Any]]:
        """Names and metadata only. No endpoint ever returns a secret's value."""
        with runtime.session() as session:
            return [info.as_dict() for info in runtime.secrets.list(session)]

    @app.get("/api/audit", tags=["control"])
    def audit_log(
        _: Admin,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
        action: str | None = None,
    ) -> list[dict[str, Any]]:
        with runtime.session() as session:
            return [
                {
                    "id": e.id,
                    "at": e.at.isoformat() + "Z",
                    "actor": e.actor,
                    "action": e.action,
                    "target": e.target,
                    "detail": e.detail,
                }
                for e in audit.recent(session, limit=limit, action=action)
            ]

    signin_routes.register(app, runtime)
    mcp_routes.register(app, runtime)
    return app


def _status(s) -> dict[str, Any]:
    return {
        "repo_id": s.repo_id,
        "name": s.name,
        "branch": s.branch,
        "nodes": s.nodes,
        "state": s.state,
        "freshness": s.freshness,
        "summary": s.summary,
        "last_error": s.last_error,
        "depends_on": s.depends_on,
    }


def _job(j: Job) -> dict[str, Any]:
    def iso(value):
        return value.isoformat() + "Z" if value else None

    return {
        "id": j.id,
        "kind": j.kind,
        "payload": j.payload,
        "status": j.status,
        "attempts": j.attempts,
        "max_attempts": j.max_attempts,
        "created_at": iso(j.created_at),
        "started_at": iso(j.started_at),
        "finished_at": iso(j.finished_at),
        "run_after": iso(j.run_after),
        "locked_by": j.locked_by,
        "result": j.result,
        "error": j.error,
        "requested_by": j.requested_by,
    }
