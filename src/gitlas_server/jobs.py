"""A job queue in the control-plane database. No Redis, no broker.

Claiming uses ``SELECT ... FOR UPDATE SKIP LOCKED`` on Postgres, so concurrent workers
never wait on each other or take the same job. The claim then re-checks
``status = 'queued'`` in its UPDATE, which is what makes it correct on SQLite too (where
``FOR UPDATE`` is not rendered and the write lock serialises instead).

Lifecycle: ``queued`` -> ``running`` -> ``done`` | ``failed``. A failing job is re-queued
with exponential backoff until ``max_attempts``. A worker that dies mid-job leaves a
lease behind; once the lease expires ``reclaim_expired`` puts the job back in the queue.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from gitlas_server.controlplane.models import Job, now

__all__ = [
    "KINDS",
    "claim",
    "complete",
    "counts",
    "enqueue",
    "fail",
    "reclaim_expired",
]

#: Every kind the worker can run. Enqueueing anything else is refused at the door.
KINDS = frozenset({"sync", "link", "fetch_all", "remove", "scm_check"})
_BACKOFF_SECONDS = 30
_MAX_ERROR = 4000


def enqueue(
    session: Session,
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    dedupe_key: str | None = None,
    requested_by: str = "system",
    max_attempts: int = 3,
) -> Job:
    """Queue a job. With `dedupe_key`, an equivalent queued job is returned instead."""
    if kind not in KINDS:
        raise ValueError(f"unknown job kind {kind!r}")
    if dedupe_key:
        existing = _queued_with_key(session, dedupe_key)
        if existing is not None:
            return existing
    job = Job(
        kind=kind,
        payload=payload or {},
        dedupe_key=dedupe_key,
        requested_by=requested_by,
        max_attempts=max_attempts,
        status="queued",
        attempts=0,
        run_after=now(),
        created_at=now(),
    )
    try:
        with session.begin_nested():
            session.add(job)
            session.flush()
    except IntegrityError:
        # Lost a race with another enqueuer for the same key: theirs is the job.
        existing = _queued_with_key(session, dedupe_key or "")
        if existing is None:
            raise
        return existing
    return job


def _queued_with_key(session: Session, key: str) -> Job | None:
    return session.scalars(
        select(Job).where(Job.dedupe_key == key, Job.status == "queued")
    ).first()


def claim(session: Session, worker_id: str, *, lease_seconds: int = 1800) -> Job | None:
    """Take the oldest runnable job, or None. Commit promptly after calling."""
    current = now()
    candidate = session.scalars(
        select(Job)
        .where(Job.status == "queued", Job.run_after <= current)
        .order_by(Job.run_after, Job.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    ).first()
    if candidate is None:
        return None
    claimed = session.execute(
        update(Job)
        .where(Job.id == candidate.id, Job.status == "queued")
        .values(
            status="running",
            locked_by=worker_id,
            started_at=current,
            lease_until=current + timedelta(seconds=lease_seconds),
            attempts=Job.attempts + 1,
        )
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        return None
    session.refresh(candidate)
    return candidate


def complete(session: Session, job: Job, result: dict[str, Any] | None = None) -> None:
    job.status, job.result, job.error = "done", result or {}, None
    job.finished_at, job.lease_until = now(), None


def fail(session: Session, job: Job, error: str) -> None:
    """Record a failure; retry with backoff unless the job is out of attempts."""
    job.error = error[:_MAX_ERROR]
    job.lease_until = None
    if job.attempts < job.max_attempts and not _has_queued_twin(session, job):
        job.status = "queued"
        job.run_after = now() + timedelta(seconds=_BACKOFF_SECONDS * 2 ** (job.attempts - 1))
    else:
        job.status, job.finished_at = "failed", now()


def _has_queued_twin(session: Session, job: Job) -> bool:
    """A newer equivalent job is already queued; retrying this one would collide with it."""
    if not job.dedupe_key:
        return False
    twin = _queued_with_key(session, job.dedupe_key)
    return twin is not None and twin.id != job.id


def reclaim_expired(session: Session) -> int:
    """Return jobs whose worker died (lease expired) to the queue, or fail them."""
    reclaimed = 0
    for job in session.scalars(
        select(Job).where(Job.status == "running", Job.lease_until < now())
    ):
        fail(session, job, f"lease expired on worker {job.locked_by}")
        reclaimed += 1
    return reclaimed


def counts(session: Session) -> dict[str, int]:
    rows = session.execute(select(Job.status, func.count()).group_by(Job.status)).all()
    return {status: int(n) for status, n in rows}
