"""The worker: the only process that writes the vault.

It claims jobs from the control plane, runs them against the vault, and records the
result. Jobs execute *outside* the claiming transaction, so a sync that takes minutes
holds no database locks; the lease, not a transaction, marks the job as taken.

Kinds:

* ``sync``      -- ``{"repo_id"}``: clone or fetch a managed repo, then incremental sync,
                   then relink cross-repo edges if the graph changed.
* ``link``      -- recompute cross-repo edges for the whole vault.
* ``fetch_all`` -- the backstop: queue a sync for every managed repo. Webhooks (G2) make
                   this a safety net rather than the main path.
* ``remove``    -- ``{"repo_id"}``: forget a repository everywhere -- vault rows, graphs,
                   cross-repo edges, the managed clone and its registration.
* ``scm_check`` -- ``{"user_id"}``: ask the SCM host which of the user's repositories
                   they can read, and record the answers (the SCM ceiling). Queued at
                   sign-in, by webhooks, and on the backstop tick for active users.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy import select

from gitlas import __version__
from gitlas import sync as _sync
from gitlas.config import Settings
from gitlas.crossrepo.link import link_all
from gitlas.vault import Vault, VaultError
from gitlas_server import audit, jobs, mirrors, scmaccess
from gitlas_server.config import ServerConfig
from gitlas_server.controlplane.models import Job, ManagedRepo, WorkerBeat, now
from gitlas_server.locks import writer_lock
from gitlas_server.runtime import Runtime

__all__ = ["Worker", "register_managed_repo"]

log = logging.getLogger("gitlas.worker")


def register_managed_repo(
    runtime: Runtime, url: str, branch: str, *, actor: str, credential: str | None = None
) -> tuple[ManagedRepo, Job]:
    """Record a repository for the worker to clone, and queue its first sync.

    Nothing is cloned here: cloning writes the vault's neighbourhood and belongs to the
    worker. This only validates the location and writes two rows.
    """
    mirrors.validate_source(url, branch)
    repo_id = mirrors.repo_id_for(url)
    checkout = mirrors.checkout_path(runtime.config.checkouts_dir, repo_id, branch)
    with runtime.session() as session:
        row = session.get(ManagedRepo, repo_id)
        if row is None:
            row = ManagedRepo(repo_id=repo_id, added_by=actor, added_at=now())
            session.add(row)
        row.url, row.branch, row.checkout, row.credential = url, branch, str(checkout), credential
        audit.record(session, actor=actor, action="repo.register", target=repo_id, branch=branch)
        job = jobs.enqueue(
            session, "sync", {"repo_id": repo_id}, dedupe_key=f"sync:{repo_id}", requested_by=actor
        )
    return row, job


class Worker:
    def __init__(self, runtime: Runtime, worker_id: str | None = None) -> None:
        self.runtime = runtime
        self.config: ServerConfig = runtime.config
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}"
        self._handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "sync": self._sync,
            "link": self._link,
            "fetch_all": self._fetch_all,
            "remove": self._remove,
            "scm_check": self._scm_check,
        }
        self._last_backstop = 0.0

    # ------------------------------------------------------------------------- loop

    def run_forever(self, stop: threading.Event | None = None, poll: float = 2.0) -> None:
        stop = stop or threading.Event()
        with writer_lock(self.config.vault_home):
            self.runtime.migrate()
            log.info("worker %s started", self.worker_id)
            while not stop.is_set():
                self._maybe_backstop()
                try:
                    worked = self.run_once() is not None
                except Exception:  # a broken job must not stop the worker
                    log.exception("worker loop error")
                    worked = False
                if not worked:
                    stop.wait(poll)

    def _maybe_backstop(self) -> None:
        if time.monotonic() - self._last_backstop < self.config.backstop_seconds:
            return
        self._last_backstop = time.monotonic()
        with self.runtime.session() as session:
            jobs.enqueue(session, "fetch_all", dedupe_key="fetch_all")
            for user_id in scmaccess.due_users(session):
                jobs.enqueue(session, "scm_check", {"user_id": user_id},
                             dedupe_key=f"scm_check:{user_id}")

    def run_once(self) -> Job | None:
        """Claim and run one job. Synchronous; this is what the tests drive."""
        with self.runtime.session() as session:
            jobs.reclaim_expired(session)
            job = jobs.claim(session, self.worker_id, lease_seconds=self.config.job_lease_seconds)
            self._beat(session, job.id if job else None)
        if job is None:
            return None

        log.info("job %s %s %s", job.id, job.kind, job.payload)
        try:
            handler = self._handlers[job.kind]
            result, error = handler(dict(job.payload or {})), None
        except Exception as exc:
            result, error = None, f"{type(exc).__name__}: {exc}"
            log.warning("job %s failed: %s\n%s", job.id, error, traceback.format_exc())

        with self.runtime.session() as session:
            fresh = session.get(Job, job.id)
            if error is None:
                jobs.complete(session, fresh, result)
            else:
                jobs.fail(session, fresh, error)
            self._beat(session, None)
        return fresh

    def _beat(self, session, job_id: int | None) -> None:
        beat = session.get(WorkerBeat, self.worker_id)
        if beat is None:
            beat = WorkerBeat(worker_id=self.worker_id, version=__version__)
            session.add(beat)
        beat.last_seen, beat.current_job = now(), job_id

    # --------------------------------------------------------------------- handlers

    def _vault(self) -> Vault:
        return Vault(Settings.resolve(self.config.vault_home), config=self.runtime.core_config())

    def _sync(self, payload: dict[str, Any]) -> dict[str, Any]:
        repo_id = str(payload.get("repo_id") or "")
        if not repo_id:
            raise ValueError("sync job without repo_id")
        with self.runtime.session() as session:
            managed = session.get(ManagedRepo, repo_id)
            target = (managed.url, managed.branch, managed.checkout) if managed else None

        head = None
        if target is not None:
            url, branch, checkout = target
            try:
                head = mirrors.ensure_checkout(url, branch, Path(checkout))
                fetch_error = None
            except mirrors.MirrorError as exc:
                fetch_error = str(exc)
            with self.runtime.session() as session:
                row = session.get(ManagedRepo, repo_id)
                row.last_fetch_at, row.last_error = now(), fetch_error
            if fetch_error:
                raise mirrors.MirrorError(fetch_error)

        with self._vault() as vault:
            known = {r.repo_id for r in vault.list_repos()}
            if repo_id not in known:
                if target is None:
                    raise VaultError(f"unknown repository {repo_id!r}")
                record = vault.add_repo(Path(target[2]))
                if record.repo_id != repo_id:
                    vault.remove_repo(record.repo_id)
                    raise VaultError(
                        f"clone registered as {record.repo_id!r}, expected {repo_id!r}"
                    )
            result = _sync.sync_repo(vault, repo_id)
            linked = None
            if result.graph_changed and len(vault.list_repos()) > 1:
                linked = link_all(vault)
            return {
                "repo_id": repo_id,
                "kind": result.kind,
                "head": result.head or head,
                "files_rebuilt": result.files_rebuilt,
                "files_pruned": result.files_pruned,
                "commits_recorded": result.commits_recorded,
                "graph_changed": result.graph_changed,
                "relinked": linked is not None,
            }

    def _link(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._vault() as vault:
            result = link_all(vault)
        return {"repos": result.repos}

    def _remove(self, payload: dict[str, Any]) -> dict[str, Any]:
        repo_id = str(payload.get("repo_id") or "")
        if not repo_id:
            raise ValueError("remove job without repo_id")
        with self._vault() as vault:
            indexed = repo_id in {r.repo_id for r in vault.list_repos()}
            if indexed:
                vault.remove_repo(repo_id)
            if indexed and len(vault.list_repos()) > 1:
                link_all(vault)
        checkout_root = self.config.checkouts_dir / repo_id
        mirrors.remove_tree(checkout_root)
        with self.runtime.session() as session:
            row = session.get(ManagedRepo, repo_id)
            if row is not None:
                session.delete(row)
            audit.record(session, actor="worker", action="repo.removed", target=repo_id)
        return {"repo_id": repo_id, "was_indexed": indexed}

    def _scm_check(self, payload: dict[str, Any]) -> dict[str, Any]:
        user_id = payload.get("user_id")
        if not isinstance(user_id, int):
            raise ValueError("scm_check job without user_id")
        return scmaccess.refresh_user(self.runtime, user_id)

    def _fetch_all(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.runtime.session() as session:
            removing = set(
                session.scalars(
                    select(Job.dedupe_key).where(
                        Job.kind == "remove", Job.status.in_(("queued", "running"))
                    )
                )
            )
            repo_ids = [
                r for r in session.scalars(select(ManagedRepo.repo_id))
                if f"remove:{r}" not in removing
            ]
            for repo_id in repo_ids:
                jobs.enqueue(session, "sync", {"repo_id": repo_id}, dedupe_key=f"sync:{repo_id}")
        return {"queued": len(repo_ids)}
